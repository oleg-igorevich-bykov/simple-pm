from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from simple_pm.__main__ import main
from simple_pm.core import Workflow, fingerprint, validate_task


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

    def test_status_is_read_only(self):
        with patch("sys.argv", ["simple_pm", "--root", str(self.workflow.root), "status"]), patch("builtins.print") as output:
            main()
            output.assert_called_once_with("{}")
        self.assertFalse(self.workflow.path.exists())
        record = self.workflow.approve(self.plan, "owner", "CSV@1")
        before = self.workflow.path.read_bytes()
        self.assertEqual(self.workflow.status()["plan:CSV@1"], record)
        self.assertEqual(self.workflow.path.read_bytes(), before)

    def test_old_review_binds_both_decisions_to_initial_passport(self):
        self.workflow.approve(self.plan, "owner", "CSV@1")
        run = self.workflow.start(self.task, "dev", self.sha, "run")
        self.workflow.transition(self.task, run["run"], "dev", "finish", {
            "summary": "Tested", "reviewer": "qa", "revision": self.sha,
            "verified_revision": self.sha, "passed": True})
        with self.workflow.state() as state:
            state["task:CSV-1"]["events"][-1].pop("project_digest")
        before = self.workflow.status()
        self.workflow.project["id"] = "Changed"
        for decision in ("returned", "accepted"):
            with self.assertRaisesRegex(ValueError, "Passport"):
                self.workflow.accept(self.task, "owner", decision, self.sha)
            self.assertEqual(self.workflow.status(), before)
        self.workflow.project["id"] = "CSV"
        self.assertEqual(self.workflow.accept(self.task, "owner", "returned", self.sha)["run"], run["run"])

    def test_invalid_task_plan_and_local_merge_have_no_side_effects(self):
        for fields, field in (({"kind": "unknown"}, "kind"), ({"mode": "remote"}, "plane_item"),
                              ({"depends_on": ["CSV-1"]}, "depends_on")):
            with self.assertRaisesRegex(ValueError, field):
                validate_task({**self.task, **fields})
        for fields, field in (({"version": 1}, "version"), ({"task_digests": ["CSV-1"]}, "task_digests")):
            with self.assertRaisesRegex(ValueError, field):
                self.workflow.approve({**self.plan, **fields}, "owner", "CSV@1")
        self.workflow.project.update(acceptance="confirmed_merge", allowed_merger_ids=[1])
        for task in (self.task, {**self.task, "mode": "local"}):
            with self.assertRaisesRegex(ValueError, "confirmed_merge"):
                self.workflow.start(task, "dev", self.sha, "run")
        self.assertFalse(self.workflow.path.exists())

    def test_in_plan_predecessor_must_match_accepted_task(self):
        self.workflow.approve(self.plan, "owner", "CSV@1")
        run = self.workflow.start(self.task, "dev", self.sha, "run")
        self.workflow.transition(self.task, run["run"], "dev", "finish", {
            "summary": "Ready", "reviewer": "qa", "revision": self.sha,
            "verified_revision": self.sha, "passed": True})
        self.workflow.accept(self.task, "owner", "accepted", self.sha)
        for version, predecessor in (("2", {**self.task, "version": "2"}), ("3", self.task)):
            task = {**self.task, "id": "CSV-2", "version": version, "depends_on": ["CSV-1"]}
            plan = {**self.plan, "version": version, "tasks": ["CSV-1", "CSV-2"],
                    "task_digests": {"CSV-1": fingerprint(predecessor), "CSV-2": fingerprint(task)}}
            self.workflow.approve(plan, "owner", "CSV@" + version)
            if version == "2":
                with self.assertRaisesRegex(ValueError, "dependency"):
                    self.workflow.start(task, "dev", self.sha, "new")
            else:
                self.assertEqual(self.workflow.start(task, "dev", self.sha, "new")["event"], "start")

    def test_malformed_payload_rejected_before_writing(self):
        for action, field in (("transfer", "recipient"), ("finish", "reviewer")):
            with self.assertRaisesRegex(ValueError, field):
                self.workflow.transition(self.task, "run", "dev", action,
                                         {"summary": "Ready", "revision": self.sha, field: None})
        self.assertFalse(self.workflow.path.exists())

    def test_network_arguments_checked_before_connecting(self):
        args = ["simple_pm", "--root", str(self.workflow.root), "network", "finish", "task.yaml",
                "--approval", "approved.yaml", "--actor", "qa", "--revision", self.sha, "--request-id", "r1"]
        with patch("sys.argv", args), patch("simple_pm.network.run") as network, patch("sys.stderr.write") as error:
            with self.assertRaises(SystemExit) as exit_info:
                main()
            self.assertEqual(exit_info.exception.code, 2)
            self.assertIn("run", "".join(call.args[0] for call in error.call_args_list))
            network.assert_not_called()
        self.assertFalse(self.workflow.path.exists())

    def test_confirmed_merge_requires_positive_integer_ids(self):
        root = self.workflow.root
        path = root / ".agents/project.yaml"
        project = path.read_text(encoding="utf-8") + "acceptance: confirmed_merge\n"
        for value in ("", "allowed_merger_ids: null", "allowed_merger_ids: []",
                      "allowed_merger_ids: 1", "allowed_merger_ids: [1, null]",
                      "allowed_merger_ids: [true]", "allowed_merger_ids: [0]",
                      "allowed_merger_ids: [-1]", "allowed_merger_ids: ['1']",
                      "allowed_merger_ids: [1.0]"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "allowed_merger_ids"):
                path.write_text(project + value, encoding="utf-8")
                Workflow(root)
        path.write_text(project + "allowed_merger_ids: [1, 12]", encoding="utf-8")
        self.assertEqual(Workflow(root).project["allowed_merger_ids"], [1, 12])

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
