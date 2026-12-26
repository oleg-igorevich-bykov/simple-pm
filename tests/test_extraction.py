from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase

from simple_pm.journal import Journal
from simple_pm.replanning import Replanning, _validate


class ExtractionTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        subprocess.check_output(["git", "init", "-b", "main", str(self.root)])
        self.journal = Journal(self.root, "API1")
        self.roles = {"plan": ["planner", "reviewer"], "peer": ["reviewer"],
                      "owner": ["owner"], "other": ["owner"]}
        self.service = Replanning(self.journal, self.roles)
        self.points = {"P": {"depends_on": []}, "Q": {"depends_on": ["P"]},
                       "R": {"depends_on": ["Q"]}, "S": {"depends_on": []}}
        self.journal.append("plan.proposed", "plan", {"version": "1", "points": self.points})
        self.journal.append("plan.reviewed", "peer", {"version": "1", "decision": "approved"})
        self.proposal = dict(name="Pricing", reason="Separate maintainers", scope="Price calculation",
                             excluded="Checkout", owner="owner", resources="Two developer days",
                             links="API1 product card", supplier="Price in cents", consumer="Provide SKU",
                             impact="Hold pricing, continue copy", catalog="Catalog snapshot 1",
                             existing=[dict(id="X", name="Users", why_unsuitable="Identity only")])

    def test_local_assignment_and_recovery_after_lost_reply(self):
        event = self.service.extract("plan", "1", "P", self.proposal)
        data = event["data"]
        self.assertEqual(data["independent"], ["S"])
        self.assertEqual(data["affected"], ["P", "Q", "R"])
        body = self.service.materials.read(data["materials_sha"], data["path"]).decode()
        for text in ("Price in cents", "Provide SKU", "Identity only", "API1", "Two developer days"):
            self.assertIn(text, body)
        self.assertEqual([entry.name for entry in self.root.iterdir()], [".git"])
        key = data["request_id"]
        self.assertEqual(self.service.extract("plan", "1", "P", self.proposal), event)
        receipt = dict(request_id=key, external_id="X2", name="Pricing", owner="owner",
                       status="confirmed", evidence="Catalog entry X2")
        with self.assertRaises(ValueError):
            self.service.decide("plan", key, "approved", "self")
        with self.assertRaises(ValueError):
            self.service.authorize("owner", key, "too early")
        self.service.decide("peer", key, "approved", "Boundary verified")
        with self.assertRaises(ValueError):
            self.service.authorize("other", key, "unrelated owner")
        with self.assertRaises(ValueError):
            self.service.reconcile("peer", key, receipt)
        self.service.authorize("owner", key, "Resources committed")
        for wrong in ({"request_id": "another"}, {"name": "Users"}, {"external_id": "X"},
                      {"status": "pending"}, {"evidence": ""}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.service.reconcile("peer", key, {**receipt, **wrong})
        saved = self.service.reconcile("peer", key, receipt)
        restart = Replanning(Journal(self.root, "API1"), self.roles)
        self.assertEqual(restart.reconcile("peer", key, receipt), saved)
        self.assertEqual(sum(e["kind"] == "project.confirmed" for e in self.journal.events()), 1)
        with self.assertRaises(ValueError):
            restart.reconcile("peer", key, {**receipt, "external_id": "X3"})

    def test_catalog_scope_and_duplicate_proposals(self):
        for invalid in ({"name": "users"}, {"scope": ""}, {"resources": ""}, {"owner": ""},
                        {"links": ""}, {"existing": None}, {"existing": [{"name": "Users", "id": "X"}]}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.service.extract("plan", "1", "P", {**self.proposal, **invalid})
        self.assertFalse(any(e["kind"] == "project.proposed" for e in self.journal.events()))
        self.service.extract("plan", "1", "P", self.proposal)
        with self.assertRaises(ValueError):
            self.service.extract("plan", "1", "S", self.proposal)
        with self.assertRaises(ValueError):
            self.service.extract("plan", "1", "P", {**self.proposal, "name": "Another"})

    def test_block_requires_explanation_and_return_condition(self):
        self.journal.append("plan.proposed", "plan", {"version": "2", "points": self.points})
        row = dict(action="block", targets=["P"], reason="Missing price API", impact="Cannot verify totals",
                   owner="supplier", return_when="Contract test passes")
        mapping = {key: dict(action="cancel", reason="obsolete") for key in ("Q", "R", "S")}
        events = self.journal.events()
        for field in ("reason", "impact", "owner", "return_when"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                _validate(events, "1", "2", {**mapping, "P": {**row, field: ""}})
        state = _validate(events, "1", "2", {**mapping, "P": row})
        self.assertIn("Contract test passes", state["blocked"]["P"])
