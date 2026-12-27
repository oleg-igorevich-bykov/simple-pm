"""ENV-01 G1. Exercise real local history and both delivery transports with simulated denials."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from adapters.http import ApiError, JsonApi
from simple_pm.context import ContextRegistry
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, _git, _text
from simple_pm.lifecycle import Lifecycle
from simple_pm.transports import Transport


class GitAccessTests(TestCase):
    def setUp(self):
        workspace = Path(__file__).resolve().parents[1]
        directory = TemporaryDirectory(dir=workspace)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        _git(self.root, "init", "-b", "main")
        self.journal = Journal(self.root, "ENV-01-G1")
        self.settings = dict(SIMPLE_PM_GITEA_URL="https://git.example.invalid",
                             SIMPLE_PM_GITEA_REPOSITORY="fixture/test",
                             SIMPLE_PM_GITEA_REMOTE="https://git.example.invalid/fixture/test.git",
                             SIMPLE_PM_GITEA_APPROVAL_REF="refs/heads/approved",
                             SIMPLE_PM_GITEA_USER="fixture", SIMPLE_PM_GITEA_TOKEN="expired")
        self.profile = dict(token="input", user="fixture", agent="author", session="worker",
                            tasks=["ENV-01-G1"], roles=["developer", "planner", "reviewer"],
                            settings=self.settings)
        self.registry = ContextRegistry({"profile": self.profile})

    def test_self_review_and_reviewer_code_change_stop_locally(self):
        actors = {"author": ["planner", "developer", "reviewer"], "checker": ["reviewer"]}
        flow = Lifecycle(self.journal, actors)
        plan = dict(version="v1", criteria={"a": dict(expected="OK", check="Check", evidence="Report")},
                    points={"p": dict(title="Scope", criteria=["a"], depends_on=[], code=False)})
        with (patch.object(JsonApi, "request", side_effect=AssertionError("Unexpected API call")) as api,
              patch.object(Transport, "send", side_effect=AssertionError("Unexpected delivery")) as send):
            flow.apply("propose", "author", **plan)
            before = self.journal.head()
            with self.assertRaisesRegex(ValueError, "independent review"):
                flow.apply("review", "author", version="v1", decision="approved", reason="Own work")
            with self.assertRaisesRegex(ValueError, "Unauthorized"):
                flow.apply("complete", "checker", version="v1", point="p", result="change",
                           files=["product.py"], next_step="Review")
            self.assertEqual(self.journal.head(), before)
            self.assertEqual(Delivery(self.journal).pending(), [])
            api.assert_not_called()
            send.assert_not_called()

    def test_push_then_pr_denied_and_recovered_under_same_profile(self):
        _git(self.root, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Synthetic code")
        revision = _text(self.root, "rev-parse", "HEAD")
        self.journal.remote = "origin"
        binding = self.registry.authenticate("input", "link-1", self.journal.task_id).binding("link")
        queue = Delivery(self.journal, resolver=self.registry.resolve)
        head = "spm/env-01-g1"
        ref = "refs/heads/" + head
        queue.enqueue("git.push", dict(ref=ref, revision=revision), "publish", binding=binding)
        queue.enqueue("gitea.pr", dict(head=head, base="main", revision=revision, title="ENV-01 G1"),
                      "pr", depends_on=["publish"], binding=binding)
        published, pulls = [], []
        attempts = []

        def git_text(root, *args):
            if args[0] == "remote" or "--get-url" in args:
                return self.settings["SIMPLE_PM_GITEA_REMOTE"]
            self.assertEqual(args[0], "ls-remote")
            self.assertEqual(args[-1], ref)
            return f"{revision}\t{ref}" if published else ""

        def git_command(root, *args, **kwargs):
            if args[0] in {"check-ref-format", "cat-file"}:
                return _git(root, *args, **kwargs)
            self.assertEqual(args[0], "push")
            self.assertEqual(args[-1], f"{revision}:{ref}")
            attempts.append("push")
            if self.settings["SIMPLE_PM_GITEA_TOKEN"] == "expired":
                raise PermissionError("Git rejected the credentials")
            published.append(revision)

        def api_request(client, method, path, body=None):
            self.assertEqual(client.headers["Authorization"], "token " + self.settings["SIMPLE_PM_GITEA_TOKEN"])
            if method == "POST":
                attempts.append("pr")
                if self.settings["SIMPLE_PM_GITEA_TOKEN"] == "git-only":
                    raise ApiError(403)
                pulls.append(dict(number=7, state="open", head=dict(ref=head, sha=revision,
                                                                  repo={"full_name": "fixture/test"}),
                                  base={"ref": "main"}, title=body["title"]))
                return pulls[0]
            self.assertEqual(method, "GET")
            if "/git/refs/" in path:
                return [{"object": {"sha": published[0]}}]
            if "/pulls/7" in path:
                return pulls[0]
            self.assertIn("/pulls?", path)
            return pulls if path.endswith("page=1") else []

        with (patch("simple_pm.transports._text", side_effect=git_text),
              patch("simple_pm.transports._git", side_effect=git_command),
              patch.object(JsonApi, "request", new=api_request),
              patch.object(self.journal, "sync")):
            denied, = queue.process()
            self.assertEqual((denied["request_id"], denied["status"]), ("publish", "blocked"))
            self.assertEqual([r["status"] for r in queue.pending()], ["blocked", "pending"])
            self.assertEqual((attempts, published), (["push"], []))
            self.settings["SIMPLE_PM_GITEA_TOKEN"] = "git-only"
            self.assertEqual([r["status"] for r in queue.process()], ["confirmed", "blocked"])
            blocked, = queue.pending()
            self.assertEqual((blocked["request_id"], blocked["reason"]), ("pr", "HTTP 403"))
            self.assertEqual(queue.process(), [])
            self.assertEqual((published, pulls), ([revision], []))
            self.settings["SIMPLE_PM_GITEA_TOKEN"] = "restored"
            recovered, = queue.process()
            self.assertEqual(recovered["result"], dict(number=7, head=revision))
            self.assertEqual(Delivery(self.journal, resolver=self.registry.resolve).process(), [])
        self.assertEqual(queue.pending(), [])
        self.assertEqual((attempts, published, len(pulls)), (["push", "push", "pr", "pr"], [revision], 1))
        self.assertEqual(_text(self.root, "rev-parse", "HEAD"), revision)
