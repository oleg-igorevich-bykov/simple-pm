import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from simple_pm.context import ContextRegistry
from simple_pm.delivery import Delivery
from simple_pm.service import Service
from simple_pm.journal import Journal, JournalConflict, _git, _text
from simple_pm.lifecycle import Lifecycle, trusted_repositories
from simple_pm.materials import Materials


class Repository:
    def __init__(self):
        self.heads = {}

    def _pull_record(self, number):
        return {"number": number, "head": {"sha": self.heads[number]}, "state": "open",
                "base": {"ref": "main", "repo": {"full_name": "demo/app"}}}


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _git(self.root, "init", "-b", "main")
        self.roles = {"plan": ["planner", "reviewer"], "review": ["reviewer"],
                      "dev": ["developer", "tester", "automation"], "qa": ["tester", "reviewer"],
                      "bot": ["automation"], "owner": ["owner"]}
        self.repo = Repository()
        self.journal = Journal(self.root, "CSV")
        self.flow = Lifecycle(self.journal, self.roles, repositories={"demo/app": self.repo})
        self.criteria = {"c": {"expected": "3", "check": "sum(1,2)", "evidence": "test output"}}
        self.points = {"p": {"title": "Sum", "criteria": ["c"], "depends_on": [], "code": False}}
        self.passed = {"c": {"state": "passed", "actual": "3", "evidence": "test output"}}

    def plan(self, **kwargs):
        data = dict(version="1", criteria=self.criteria, points=self.points)
        self.flow.apply("propose", "plan", **{**data, **kwargs})
        self.flow.apply("review", "review", version="1", decision="approved", reason="Measurable")

    def document(self):
        event = self.flow.apply("complete", "dev", point="p", result="3", next_step="Review",
                                evidence="1 + 2 = 3")
        return event["data"]["revision"]

    def commit(self, text):
        (self.root / "code").write_text(text, encoding="utf-8")
        _git(self.root, "add", "code")
        _git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", text)
        return _text(self.root, "rev-parse", "HEAD")

    def test_remote_documented_no_code_cycle_and_delivery(self):
        remote = self.root / "remote.git"
        _git(self.root, "init", "--bare", str(remote))
        _git(self.root, "remote", "add", "origin", str(remote))
        self.journal = Journal(self.root, "CSV", "origin")
        self.flow = Lifecycle(self.journal, self.roles)
        with patch("simple_pm.transports.os", environ={"SIMPLE_PM_GITEA_REMOTE": str(remote),
                                                       "SIMPLE_PM_GITEA_APPROVAL_REF": "refs/heads/approved"}):
            self.plan()
            revision = self.document()
            self.flow.apply("report", "qa", revision=revision, results=self.passed)
            with self.assertRaisesRegex(ValueError, "Independent"):
                self.flow.apply("accept", "dev")
            decision = self.flow.apply("accept", "bot")
            self.assertTrue(decision["data"]["automatic"])
            done = self.flow.apply("close", "bot")
            delivery = Delivery(self.journal)
            delivery.process()
            self.assertEqual(delivery.pending(), [])
            self.assertTrue(self.journal.published())
            self.assertEqual(_text(remote, "rev-parse", "refs/heads/task"), done["data"]["materials_sha"])
            self.assertEqual(self.flow.apply("status", "dev")["closed"], True)
            self.assertNotIn("code", _text(remote, "ls-tree", "--name-only", "task"))

    def test_independent_review_pinned_version_and_instruction(self):
        self.flow.apply("propose", "plan", version="v1", points=self.points, criteria=self.criteria,
                        instruction_required=True)
        with self.assertRaisesRegex(ValueError, "independent"):
            self.flow.apply("review", "plan", version="v1", decision="approved", reason="mine")
        self.flow.apply("review", "review", version="v1", decision="returned", reason="Unclear")
        with self.assertRaises(ValueError):
            self.document()
        self.plan(instruction_required=True)
        revision = self.document()
        with self.assertRaisesRegex(ValueError, "Independent"):
            self.flow.apply("report", "dev", revision=revision, results=self.passed)
        self.flow.apply("report", "qa", revision=revision, results=self.passed)
        self.flow.apply("accept", "bot")
        with self.assertRaisesRegex(ValueError, "instruction"):
            self.flow.apply("close", "bot")

    def test_unreachable_requires_independent_exception_and_escalation(self):
        self.plan()
        revision = self.document()
        exception = dict(state="unreachable", actual="blocked", evidence="fixture",
                         reason="external restriction", attempts="A and B", constraint="hardware", impact="partial")
        report = self.flow.apply("report", "qa", revision=revision, results={"c": exception})
        with self.assertRaisesRegex(ValueError, "Unconfirmed"):
            self.flow.apply("accept", "bot")
        with self.assertRaisesRegex(ValueError, "Independent"):
            self.flow.apply("exception", "qa", report_id=report["event_id"], reason="Self")
        self.flow.apply("exception", "review", report_id=report["event_id"], reason="Confirmed")
        with self.assertRaisesRegex(ValueError, "Escalation"):
            self.flow.apply("accept", "bot")
        event = self.flow.apply("escalate", "bot", attempts=[dict(action="retry", result="Unavailable")],
                                reason="Confirmed limitation", question="Accept with restriction?")
        result = self.flow.apply("manual", "owner", escalation_id=event["event_id"], reason="Accepted restriction")
        self.assertEqual(result["data"]["exceptions"], ["c"])
        self.assertFalse(result["data"]["automatic"])

    def test_two_returns_and_multiple_required_prs(self):
        spec = {**self.points["p"], "code": True}
        pulls = {key: dict(repository="demo/app", points=["p"], base="main") for key in ("client", "server")}
        self.plan(points={"p": spec}, pulls=pulls)
        revision = self.commit("initial version")
        self.flow.apply("complete", "dev", point="p", revision=revision, branch="main",
                        result="implemented", next_step="QA")

        def link(pull, number, head):
            self.repo.heads[number] = head
            self.flow.apply("link", "dev", pull=pull, number=number, revision=head, environment="fixture",
                            commands=["check"], constraints="fixture only", evidence="test report")

        failed = dict(state="failed", problem="Unexpected sum", expected="3", actual="2",
                      reproduce="sum(1,2)", evidence="report")
        for iteration in (1, 2):
            link("client", 8, revision)
            defect = self.flow.apply("report", "qa", pull="client", revision=revision, results={"c": failed})
            with self.assertRaisesRegex(ValueError, "correction"):
                self.flow.apply("report", "qa", pull="client", revision=revision, results=self.passed)
            revision = self.commit(f"fix {iteration}")
            self.flow.apply("complete", "dev", point=f"fix-{iteration}", finding=defect["event_id"],
                            branch="main", revision=revision, result="corrected", next_step="repeat QA")
        link("client", 8, revision)
        self.flow.apply("report", "qa", pull="client", revision=revision, results=self.passed)
        with self.assertRaisesRegex(ValueError, "required PR"):
            self.flow.apply("accept", "bot")
        link("server", 9, revision)
        self.flow.apply("report", "qa", pull="server", revision=revision, results=self.passed)
        self.repo.heads[8] = "f" * 40
        with self.assertRaisesRegex(ValueError, "changed"):
            self.flow.apply("accept", "bot")
        self.repo.heads[8] = revision
        decision = self.flow.apply("accept", "bot")
        self.assertEqual([info["number"] for info in decision["data"]["verified"]], [8, 9])
        reports = [e["data"] for e in self.journal.events() if e["kind"] == "qa.reported"]
        self.assertEqual([item["outcome"] for item in reports], ["failed", "failed", "passed", "passed"])
        self.assertEqual(len({item["criteria_digest"] for item in reports}), 1)

    def test_local_planning_needs_no_gitea_api_token(self):
        settings = {"SIMPLE_PM_GITEA_REPOSITORY": "demo/app", "SIMPLE_PM_GITEA_URL": "https://git.invalid"}
        flow = Lifecycle(self.journal, self.roles, repositories=trusted_repositories(settings))
        proposed = flow.apply("propose", "plan", version="1", points=self.points, criteria=self.criteria)
        self.assertEqual(proposed["kind"], "plan.proposed")
        with self.assertRaisesRegex(PermissionError, "Gitea access"):
            flow._verify_pull({"repository": "demo/app", "number": 1})

    def test_accept_and_correct_before_plane_has_an_item(self):
        profiles = {actor: dict(user="user", agent=actor, token="key-" + actor, session="session-" + actor,
                                tasks=["CSV"], roles=[*roles, "read"], settings={})
                    for actor, roles in self.roles.items()}
        registry = ContextRegistry(profiles)
        service = Service(self.root, registry)
        calls = []

        def send(action, actor, **data):
            calls.append(action)
            return service.handle(dict(token="key-" + actor, task="CSV", operation_id=f"op-{len(calls)}",
                                       action=action, data=data))

        def handoff(revision):
            self.repo.heads[8] = revision
            send("link", "dev", pull="api", number=8, revision=revision, environment="fixture",
                 commands=["run"], constraints="Private fixture", evidence="Test report")

        with patch("simple_pm.service.trusted_repositories", return_value={"demo/app": self.repo}), \
                patch("simple_pm.transports.Transport.send", side_effect=AssertionError("synchronous delivery")):
            send("propose", "plan", version="v1", points={"p": {**self.points["p"], "code": True}},
                 criteria=self.criteria, pulls={"api": dict(repository="demo/app", points=["p"], base="main")})
            send("review", "review", version="v1", decision="approved", reason="Reviewed")
            initial = self.commit("first")
            for branch in ("main", "approved"):
                with self.subTest(branch=branch), self.assertRaises(PermissionError):
                    send("complete", "dev", point="p", revision=initial, branch=branch,
                         result="Denied", next_step="QA")
            _git(self.root, "switch", "-c", "spm/csv")
            send("complete", "dev", point="p", revision=initial, branch="spm/csv", result="First", next_step="QA")
            handoff(initial)
            failed = dict(state="failed", actual="2", evidence="report", problem="Sum",
                          expected="3", reproduce="sum(1,2)")
            report = send("report", "qa", pull="api", revision=initial, results={"c": failed})
            service = Service(self.root, registry)
            corrected = self.commit("corrected")
            send("complete", "dev", point="fix", finding=report["event_id"], revision=corrected, branch="spm/csv",
                 result="Fixed", next_step="Repeat QA")
            handoff(corrected)
            send("report", "qa", pull="api", revision=corrected, results=self.passed)
            decision = send("accept", "bot")
            self.assertEqual(decision["data"]["decision"], "accepted")
            send("close", "bot")
            state = send("status", "bot")
            self.assertTrue(state["closed"])
            self.assertEqual(len(state["pending"]), 9)
            self.assertTrue(all(op["operation"] == "plane.sync" and op["payload"]["item"] is None
                                for op in state["pending"]))

    def test_shared_materials_use_private_index_and_orphan_history(self):
        self.commit("code")
        (self.root / "pending").write_text("staged", encoding="utf-8")
        _git(self.root, "add", "pending")
        before = _text(self.root, "write-tree")
        first, second = [Materials(self.root, task) for task in ("one", "two")]
        first.write("result.json", {"text": "first"}, "First task")
        revision = second.write("result.json", {"text": "second"}, "Second task")
        self.assertEqual(json.loads(first.read(revision, "result.json")), {"text": "first"})
        self.assertEqual(_text(self.root, "ls-tree", "--name-only", revision), "tasks")
        self.assertEqual(before, _text(self.root, "write-tree"))
        with self.assertRaises(JournalConflict):
            first.write("result.json", {"text": "changed"}, "Overwrite")
