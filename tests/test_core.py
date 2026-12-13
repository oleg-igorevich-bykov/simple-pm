from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from simple_pm.core import Workflow, fingerprint


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / ".agents").mkdir()
        (root / ".agents/project.yaml").write_text(
            "id: CSV\nprofile: generic\ntracker: {provider: plane}\nrepository: {provider: gitea}\n", encoding="utf-8")
        self.workflow = Workflow(root)
        self.task = {"id": "CSV-1", "plan": "CSV", "version": "1"}
        self.plan = {"id": "CSV", "version": "1", "tasks": ["CSV-1"],
                     "task_digests": {"CSV-1": fingerprint(self.task)}}
        self.sha = "a" * 40

    def test_blocked_dependency_and_transfer_policy(self):
        blocked = {**self.task, "depends_on": ["CSV-2"]}
        plan = {**self.plan, "task_digests": {"CSV-1": fingerprint(blocked)}}
        self.workflow.approve(plan, "owner", "CSV@1")
        with self.assertRaisesRegex(ValueError, "Unresolved dependency"):
            self.workflow.start(blocked, "dev", self.sha, "blocked")
        next_task = {**self.task, "version": "2"}
        self.workflow.approve({**self.plan, "version": "2",
                               "task_digests": {"CSV-1": fingerprint(next_task)}}, "owner", "CSV@2")
        run = self.workflow.start(next_task, "dev", self.sha, "run")
        handoff = {"recipient": "qa", "revision": self.sha, "summary": "Prepared", "exports": ["raw"]}
        with self.assertRaisesRegex(ValueError, "Export category"):
            self.workflow.transition(next_task, run["run"], "dev", "transfer", handoff)
        self.workflow.project["allowed_exports"] = ["raw"]
        with self.assertRaisesRegex(ValueError, "Passport differs"):
            self.workflow.transition(next_task, run["run"], "dev", "transfer", handoff)
        self.workflow.project.pop("allowed_exports")
        self.workflow.transition(next_task, run["run"], "dev", "stop", {"summary": "Blocked"})
        self.workflow.start(next_task, "dev", self.sha, "retry")

    def test_approval_transfer_verification_and_acceptance(self):
        with self.assertRaises(ValueError):
            self.workflow.approve(self.plan, "owner", "CSV@2")
        self.workflow.approve(self.plan, "owner", "CSV@1")
        with self.assertRaises(ValueError):
            self.workflow.start({**self.task, "depends_on": ["other"]}, "dev", self.sha, "changed")
        run = self.workflow.start(self.task, "dev", self.sha, "dev-request")
        self.assertEqual(self.workflow.start(self.task, "dev", self.sha, "dev-request"), run)
        with self.assertRaises(ValueError):
            self.workflow.start(self.task, "another", self.sha, "concurrent")
        self.workflow.transition(self.task, run["run"], "dev", "transfer", {
            "recipient": "another", "revision": self.sha, "summary": "Fixture available"})
        other = self.workflow.start(self.task, "another", self.sha, "another-request")
        with self.assertRaises(ValueError):
            self.workflow.transition(self.task, run["run"], "dev", "stop", {"summary": "Stale"})
        payload = {"summary": "Verified", "revision": self.sha, "verified_revision": self.sha,
                   "reviewer": "another", "passed": True, "exports": []}
        with self.assertRaises(ValueError):
            self.workflow.transition(self.task, other["run"], "another", "finish", payload)
        with self.assertRaises(ValueError):
            self.workflow.transition(self.task, other["run"], "another", "finish",
                                     {**payload, "reviewer": "qa", "exports": ["raw_data"]})
        done = self.workflow.transition(self.task, other["run"], "another", "finish",
                                        {**payload, "reviewer": "qa"})
        self.assertEqual(done["verification"], "independent")
        with self.assertRaises(ValueError):
            self.workflow.accept(self.task, "owner", "accepted", "b" * 40)
        self.assertEqual(self.workflow.accept(self.task, "owner", "accepted", self.sha)["event"], "accepted")

    def test_transferred_tester_is_independent_of_developer(self):
        self.workflow.approve(self.plan, "owner", "CSV@1")
        run = self.workflow.start(self.task, "dev", self.sha, "run")
        self.workflow.transition(self.task, run["run"], "dev", "transfer", {
            "recipient": "qa", "revision": self.sha, "summary": "Prepared"})
        tester = self.workflow.start(self.task, "qa", self.sha, "qa-run", "tester")
        result = {"summary": "Verified", "revision": self.sha, "verified_revision": self.sha,
                  "reviewer": "dev", "passed": True}
        with self.assertRaisesRegex(ValueError, "active tester"):
            self.workflow.transition(self.task, tester["run"], "qa", "finish", result)
        result["reviewer"] = "qa"
        value = self.workflow.transition(self.task, tester["run"], "qa", "finish", result)
        self.assertEqual(value["verification"], "independent")
