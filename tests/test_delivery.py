import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import UUID

from adapters.gitea import Gitea
from adapters.http import ApiError, JsonApi
from adapters.plane import Plane
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, JournalConflict
from simple_pm.transports import Transport


ITEM = str(UUID(int=2))
PAYLOAD = dict(item=ITEM, state="In Progress", expected_state="Approved / Ready")


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / "remote.git"
        self.repo = self.root / "repo"
        self.git("init", "--bare", self.remote)
        self.git("clone", self.remote, self.repo)
        self.journal = Journal(self.repo, "T", "origin")
        self.now = 1000

    def git(self, *args):
        return subprocess.run(["git", *args], check=True, capture_output=True).stdout.decode().strip()

    def test_retry_after_survives_restart_and_dependencies(self):
        calls = []

        class Service:
            def send(self, operation, body):
                calls.append(body["item"])
                if len(calls) == 1:
                    raise ApiError(429, "600")
                return {"item": body["item"]}

        def advance(seconds):
            self.now += seconds

        def restart():
            return Delivery(self.journal, Service(), clock=lambda: self.now, sleep=advance)

        queue = restart()
        queue.enqueue("plane.sync", PAYLOAD, "state")
        queue.enqueue("plane.sync", dict(PAYLOAD, item=str(UUID(int=3))), "label", ["state"])
        self.assertEqual(queue.process()[0]["status"], "retry")
        advance(100)
        dependent = restart().wait("label")
        self.assertEqual((dependent["status"], self.now), ("local", 1300))
        waiting = restart().wait("state")
        self.assertEqual(waiting["status"], "local")
        self.assertEqual((self.now, waiting["next_at"]), (1300, 1600))
        self.assertEqual(calls, [ITEM])
        advance(300)
        self.assertEqual([r["status"] for r in restart().process()], ["confirmed", "confirmed"])
        self.assertEqual(calls, [ITEM, ITEM, str(UUID(int=3))])
        self.assertEqual(restart().pending(), [])

    def test_conflict_is_not_retried_and_does_not_block_other_items(self):
        class Service:
            def send(self, operation, body):
                if body["item"] == ITEM:
                    raise ApiError(409)
                return {}

        queue = Delivery(self.journal, Service())
        queue.enqueue("plane.sync", PAYLOAD, "state")
        queue.enqueue("plane.sync", dict(PAYLOAD, item=str(UUID(int=3))), "other")
        self.assertEqual([r["status"] for r in queue.process()], ["blocked", "confirmed"])
        self.assertEqual(queue.process(), [])
        with self.assertRaises(JournalConflict):
            queue.enqueue("plane.sync", dict(PAYLOAD, state="Acceptance Review"), "state")
        with self.assertRaises(ValueError):
            queue.enqueue("plane.sync", dict(PAYLOAD, token="secret"), "unsafe")
        with self.assertRaises(ValueError):
            queue.enqueue("git.push", dict(ref="refs/heads/main", revision="a" * 40), "main")

    def test_git_delivery_pins_commit_and_recovers_in_clean_clone(self):
        self.git("-C", self.repo, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Result")
        revision = self.git("-C", self.repo, "rev-parse", "HEAD")
        queue = Delivery(self.journal)
        payload = dict(ref="refs/heads/spm/topic", revision=revision)
        queue.enqueue("git.push", payload, "publish")
        self.assertEqual(self.git("-C", self.repo, "rev-parse", f"refs/simple-pm/pins/T/{revision}"), revision)
        with patch("simple_pm.transports.os", environ={"SIMPLE_PM_GITEA_REMOTE": str(self.remote),
                                                       "SIMPLE_PM_GITEA_APPROVAL_REF": "refs/heads/approved"}):
            self.assertEqual(queue.process()[0]["status"], "confirmed")
        self.assertEqual(self.git("-C", self.remote, "rev-parse", payload["ref"]), revision)
        self.git("clone", self.remote, self.root / "new")
        clean = Delivery(Journal(self.root / "new", "T", "origin"))
        self.assertEqual(clean.process(), [])
        self.assertEqual(clean.pending(), [])
        self.assertEqual(clean.journal.events(), self.journal.events())

    def test_shared_task_branch_already_contains_result(self):
        ref = "refs/heads/task"
        for subject in ("First", "Second"):
            self.git("-C", self.repo, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
                     "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", subject)
        older = self.git("-C", self.repo, "rev-parse", "HEAD^")
        newest = self.git("-C", self.repo, "rev-parse", "HEAD")
        self.git("-C", self.repo, "push", "origin", f"{newest}:{ref}")
        queue = Delivery(self.journal)
        queue.enqueue("git.push", dict(ref=ref, revision=older), "materials")
        with patch("simple_pm.transports.os", environ={"SIMPLE_PM_GITEA_REMOTE": str(self.remote),
                                                       "SIMPLE_PM_GITEA_APPROVAL_REF": "refs/heads/approved"}):
            self.assertEqual(queue.process()[0]["status"], "confirmed")
        self.assertEqual(self.git("-C", self.remote, "rev-parse", ref), newest)

    def test_done_requires_current_decision_for_the_same_card(self):
        queue = Delivery(self.journal)
        payload = dict(item=ITEM, state="Done", expected_state="Acceptance Review",
                       revision="a" * 40, materials_path="result.yaml")
        with self.assertRaises(ValueError):
            queue.enqueue("plane.sync", payload, "close")
        self.journal.append("acceptance.decided", "bot", dict(
            decision="accepted", role="automation", automatic=True, plane_item=ITEM, plane_request="close",
            materials_sha=payload["revision"], materials_path=payload["materials_path"]))
        payload["journal_revision"] = self.journal.head()
        with self.assertRaises(ValueError):
            queue.enqueue("plane.sync", dict(payload, item=str(UUID(int=3))), "close")
        with self.assertRaises(ValueError):
            queue.enqueue("plane.sync", dict(payload, revision="b" * 40), "close")
        queue.enqueue("plane.sync", payload, "close")
        self.journal.append("replanning.activated", "planner", {})
        self.assertEqual(queue.process()[0]["status"], "blocked")

    def test_lost_creation_response_reconciles_exact_pull(self):
        repo = Gitea("https://git.example", "owner/repo", "")
        revision = "a" * 40
        payload = dict(head="spm/topic", base="main", revision=revision, title="Task")
        pulls = []

        def request(method, path, body=None):
            if method == "POST":
                pulls.append(dict(number=7, title=body["title"], state="open", base={"ref": body["base"]},
                                  head=dict(ref=body["head"], sha=revision, repo={"full_name": repo.repo})))
                raise TimeoutError()
            if "/git/refs/" in path:
                return [{"object": {"sha": revision}}]
            return pulls if path.endswith("page=1") else []

        service = Transport(self.journal)
        queue = Delivery(self.journal, service, clock=lambda: self.now)
        queue.enqueue("gitea.pr", payload, "pr")
        with patch.object(service, "_gitea", return_value=repo), patch.object(repo.api, "request", request):
            retry = queue.process()[0]
            self.now = retry["next_at"]
            self.assertEqual(queue.process()[0]["result"]["number"], 7)
            self.assertEqual(len(pulls), 1)


class PlaneChecks(unittest.TestCase):
    def setUp(self):
        self.gitea = Gitea("https://git.example", "example/project", "")
        self.url = self.gitea.commit_link("a" * 40, "task.yaml")
        self.plane = Plane("https://plane.example", "workspace", UUID(int=1), "", self)
        self.card = dict(state="ready", description_html=f'{self.url} <a href="{self.url}.bak">Backup</a>')
        self.patch_count = 0
        self.ignore = False
        self.edit = False

    def request(self, method, path, body=None):
        if path.endswith("states/"):
            return [dict(name="In Progress", group="started", id="active")]
        if method == "PATCH":
            self.patch_count += 1
            if not self.ignore:
                self.card.update(body)
        snapshot = self.card.copy()
        if self.edit:
            self.card["description_html"] = "Owner notes"
        return snapshot

    def test_exact_href_and_ignored_patch(self):
        self.ignore = True
        with self.assertRaises(ValueError):
            self.plane.links(ITEM, self.gitea, "a" * 40, "task.yaml")
        self.ignore = False
        for _ in range(2):
            self.plane.links(ITEM, self.gitea, "a" * 40, "task.yaml")
        self.assertEqual(self.patch_count, 2)

    def test_state_or_description_changed_before_patch(self):
        with self.assertRaises(ValueError):
            self.plane.sync(ITEM, "In Progress", expected_state="done")
        self.edit = True
        with self.assertRaises(ValueError):
            self.plane.sync(ITEM, "In Progress", expected_state="ready")
        self.assertEqual(self.patch_count, 0)
        self.assertEqual(self.card["description_html"], "Owner notes")

    def test_http_no_redirect_and_retry_after(self):
        api = JsonApi("https://example.invalid", {"Authorization": "private"})
        with patch.object(api.opener, "open", side_effect=HTTPError(
                api.base, 302, "Moved", {"Location": "https://elsewhere.invalid", "Retry-After": "25"},
                io.BytesIO())) as call:
            with self.assertRaises(ApiError) as caught:
                api.request("GET", "/api")
            self.assertEqual(caught.exception.retry_after, "25")
            call.assert_called_once()
