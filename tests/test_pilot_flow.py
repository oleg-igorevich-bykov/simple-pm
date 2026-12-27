"""Run the pilot against a private local bare Git remote and an in-memory tracker."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from adapters.http import ApiError
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, _git, _text
from simple_pm.lifecycle import Lifecycle
from simple_pm.transports import Transport, check_acceptance
from simple_pm.worktrees import Worktrees


class PilotTransport(Transport):
    def __init__(self, journal):
        super().__init__(journal)
        self.state = "Draft / Planning"
        self.history = []
        self.outage = False

    def _plane(self, item, state, expected_state, request_id=None, **fields):
        if self.outage:
            self.outage = False
            raise ApiError(502)
        if expected_state != self.state:
            raise AssertionError("Tracker updated out of order")
        if state == "Done":
            payload = dict(item=item, state=state, expected_state=expected_state, **fields)
            check_acceptance(self.journal, payload, request_id)
        self.state = state
        self.history.append(state)
        return {"item": item, "state": state}


class PilotTest(unittest.TestCase):
    def test_interrupted_result_new_clone_two_executors_and_automatic_decision(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        remote, first, second = base / "remote.git", base / "first", base / "second"
        first.mkdir()
        _git(first, "init", "--bare", str(remote))
        _git(first, "init", "-b", "main")
        _git(first, "remote", "add", "origin", str(remote))
        (first / "example").write_text("fixture", encoding="utf-8")
        _git(first, "add", "example")
        _git(first, "-c", "user.name=Pilot", "-c", "user.email=pilot@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", "Fixture")
        _git(first, "push", "origin", "main")
        env = {"SIMPLE_PM_GITEA_REMOTE": str(remote), "SIMPLE_PM_GITEA_APPROVAL_REF": "refs/heads/approved"}
        settings = patch("simple_pm.transports.os", environ=env)
        settings.start()
        self.addCleanup(settings.stop)
        task = "CSV-1"
        item = str(uuid4())
        roles = {"planner": ["planner"], "peer": ["reviewer"], "alice": ["developer"],
                 "bob": ["developer"], "qa": ["tester"], "bot": ["automation"]}
        trees = Worktrees(first, task)
        flow = Lifecycle(trees.journal, roles, plane_item=item)
        service = PilotTransport(trees.journal)
        clock = [1000]
        worker = Delivery(trees.journal, service, clock=lambda: clock[0])
        plan = {point: dict(title=point, criteria=[point], code=False, depends_on=[]) for point in ("csv", "sum")}
        criteria = {point: dict(expected="3", check="Add two rows", evidence="Worksheet") for point in plan}
        flow.apply("propose", "planner", version="1", points=plan, criteria=criteria)
        worker.process()
        flow.apply("review", "peer", version="1", decision="approved", reason="Measurable")
        worker.process()
        alice = trees.enter(["csv", "sum"], "alice")
        bob = trees.enter(["csv", "sum"], "bob")
        self.assertNotEqual(alice["path"], bob["path"])
        self.assertEqual((alice["point"], bob["point"]), ("csv", "sum"))
        note = Path(bob["path"]) / "local.txt"
        note.write_text("Bob's in-progress work", encoding="utf-8")

        # Interrupt exactly after the point and its intent are durable, before any enqueue.
        with patch.object(Delivery, "enqueue", side_effect=InterruptedError("worker stopped")):
            with self.assertRaises(InterruptedError):
                flow.apply("complete", "alice", point="csv", run_id=alice["run_id"],
                           result="Two rows", next_step="Sum", evidence="1, 2")
        point = trees.journal.events()[-1]
        self.assertEqual(point["kind"], "point.completed")
        self.assertEqual(trees.journal.sync(), trees.journal.head())
        _git(base, "clone", "--branch", "main", str(remote), str(second))
        restored = Journal(second, task, "origin")
        resume = Lifecycle(restored, roles, plane_item=item)
        shared = _text(remote, "rev-parse", restored.remote_ref)
        status = resume.apply("status", "bob")
        self.assertEqual(_text(remote, "rev-parse", restored.remote_ref), shared)
        self.assertEqual(status["next_point"], "sum")
        self.assertEqual(status["completed"]["csv"]["revision"], point["data"]["revision"])
        self.assertEqual(len(status["pending"]), 2)
        self.assertEqual(resume.apply("status", "bob")["pending"], status["pending"])
        self.assertEqual(note.read_text(encoding="utf-8"), "Bob's in-progress work")

        service.journal = restored
        service.outage = True
        worker = Delivery(restored, service, clock=lambda: clock[0])
        worker.process()
        self.assertEqual([op["operation"] for op in worker.pending()], ["plane.sync"])
        self.assertEqual(worker.pending()[0]["attempts"], 1)
        last = resume.apply("complete", "bob", point="sum", run_id=bob["run_id"], result="3",
                            next_step="Validate", evidence="1 + 2 = 3")
        clock[0] += 10
        worker.process()
        self.assertFalse(worker.pending())
        report = {key: dict(state="passed", actual="3", evidence="Worksheet") for key in criteria}
        resume.apply("report", "qa", revision=last["data"]["revision"], results=report)
        worker.process()
        accepted = resume.apply("accept", "bot")
        self.assertTrue(accepted["data"]["automatic"])
        worker.process()
        self.assertEqual(service.history, ["Draft / Planning", "Approved / Ready", "In Progress",
                                          "In Progress", "Acceptance Review", "Done"])
        resume.apply("close", "bot")
        worker.process()
        self.assertFalse(worker.pending())
        self.assertTrue(restored.published())
        self.assertTrue(resume.apply("status", "bot")["closed"])
        events = restored.events()
        self.assertEqual([e["data"]["point"] for e in events if e["kind"] == "point.completed"], ["csv", "sum"])
        requested = [e["data"]["request_id"] for e in events if e["kind"] == "delivery.requested"]
        self.assertEqual(len(requested), len(set(requested)))
        self.assertCountEqual(requested, [e["data"]["request_id"] for e in events if e["kind"] == "delivery.confirmed"])
