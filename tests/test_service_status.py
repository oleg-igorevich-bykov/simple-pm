"""Local projection freshness, permissions and outbound retry deadlines."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from simple_pm.context import ContextRegistry
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, _git
from simple_pm.service import Service


class ServiceStatusTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        _git(self.root, "init", "-b", "main")
        self.profiles = {}
        for actor, role in (("a", "planner"), ("b", "reviewer")):
            self.profiles[actor] = dict(user="u", agent=actor, session="session-" + actor, settings={},
                                        tasks=["T"], roles=[role, "read"], token="synthetic-" + actor)
        self.registry = ContextRegistry(self.profiles)
        self.service = Service(self.root, self.registry)
        self.service.warm()

    def send(self, action="status", actor="a", **data):
        return self.service.handle(dict(token="synthetic-" + actor, task="T", operation_id="op-" + action,
                                        action=action, data=data))

    def test_reflects_writes_and_requires_current_access_even_when_warm(self):
        self.send("propose", version="1", criteria={"c": dict(expected="3", check="Add", evidence="report")},
                  points={"p": dict(title="Count", code=False, depends_on=[], criteria=["c"])})
        self.send("review", "b", version="1", decision="approved", reason="Clear")
        with patch("simple_pm.journal._git", side_effect=AssertionError("Unexpected Git read")):
            first = self.send()
            self.assertEqual(first["next_point"], "p")
            first["remaining"].clear()
            self.assertEqual(self.send(actor="b")["remaining"], ["p"])
            self.profiles["b"]["enabled"] = False
            with self.assertRaises(PermissionError):
                self.send(actor="b")

    def test_in_process_status_never_contacts_origin(self):
        self.service = Service(self.root, self.registry, remote="origin")
        with patch("simple_pm.service.git_session", side_effect=AssertionError("Network access")):
            self.assertEqual(self.send()["task_id"], "T")
            with patch("simple_pm.journal._git", side_effect=AssertionError("Unexpected Git read")):
                self.assertFalse(self.send()["closed"])

    def test_worker_refresh_and_recovery_recalculate_pending_deadline(self):
        journal = Journal(self.root, "T")
        sender = Delivery(journal)
        sender.enqueue("plane.sync", dict(item=None, state="In Progress", expected_state="Draft / Planning"), "one")
        journal.append("delivery.failed", "worker",
                       dict(request_id="one", status="retry", since=10, next_at=17, attempts=1))
        view = self.service.views["T"]
        view.refresh()
        view.delivery.clock = lambda: 11
        view.delivery.timeout = 20
        with patch("simple_pm.journal._git", side_effect=AssertionError("Unexpected Git access")):
            self.assertEqual(self.send()["pending"][0]["status"], "retry")
            view.delivery.clock = lambda: 30
            self.assertEqual(self.send()["pending"][0]["status"], "local")
        journal.append("delivery.confirmed", "worker", dict(request_id="one", status="confirmed", result={}))
        view.refresh()
        self.assertEqual(self.send()["pending"], [])
        rebooted = Service(self.root, self.registry)
        rebooted.warm()
        message = dict(token="synthetic-a", task="T", operation_id="after-boot", action="status", data={})
        self.assertEqual(rebooted.handle(message), self.send())
