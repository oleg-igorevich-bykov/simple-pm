import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from simple_pm.journal import Journal
from simple_pm.replanning import Replanning, _validate


def plan(version, names):
    return {"version": version, "criteria_digest": version * 64,
            "criteria": {"C": {"expected": "ok", "check": "inspect", "evidence": "report"}},
            "points": {p: {"title": p, "criteria": ["C"], "depends_on": [], "code": False}
                       for p in names}}


class ReplanningTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        subprocess.check_output(["git", "init", "-b", "main", str(self.root)])
        self.journal = Journal(self.root, "T1")
        self.service = Replanning(self.journal, {"author": ["planner", "reviewer"],
                                                 "peer": ["reviewer"], "qa": ["tester"]})
        self.journal.append("plan.proposed", "author", plan("1", ["P", "Q"]))
        self.approve("1")
        self.journal.append("point.completed", "dev", {"version": "1", "point": "P", "result": "done"})
        self.journal.append("plan.proposed", "author", plan("2", ["P", "Q", "R"]))
        self.mapping = {"P": {"action": "reuse", "targets": ["P"]},
                        "Q": {"action": "split", "targets": ["Q", "R"]}}

    def approve(self, version):
        self.journal.append("plan.reviewed", "peer", {"version": version, "decision": "approved",
                                                       "criteria_digest": version * 64})

    def test_transition_requires_both_approvals_and_preserves_results(self):
        self.service.propose("author", "1", "2", self.mapping)
        with self.assertRaises(ValueError):
            self.service.review("author", "2", "approved", "self")
        self.service.review("peer", "2", "approved", "covered")
        with self.assertRaises(ValueError):
            self.service.activate("author", "2")
        self.approve("2")
        result = self.service.activate("author", "2")
        self.assertEqual(result["data"]["reused"]["P"]["source_version"], "1")
        self.assertEqual(result["data"]["reused"]["P"]["result"], "done")
        with self.assertRaises(ValueError):
            self.service.activate("author", "2")
        self.service.reopen("peer", "2", "P", "Regression")
        with self.assertRaises(ValueError):
            self.service.reopen("peer", "2", "P", "Repeat")

    def test_invalid_maps(self):
        for mapping in ({}, {"Q": self.mapping["Q"]},
                        {"P": self.mapping["P"], "Q": {"action": "defer", "owner": "dev"}},
                        {"P": self.mapping["P"], "Q": {"action": "cancel"}},
                        {"P": self.mapping["P"], "Q": {"action": "transfer", "targets": ["Q"]}},
                        {"P": self.mapping["P"], "Q": {"action": "split", "targets": ["R", "R"]}}):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                self.service.propose("author", "1", "2", mapping)
        events = self.journal.events()
        # P is unchanged, but its prerequisite Q is split instead of being reused.
        for event in events:
            if event["kind"] == "plan.proposed":
                event["data"]["points"]["P"]["depends_on"] = ["Q"]
        with self.assertRaisesRegex(ValueError, "dependency"):
            _validate(events, "1", "2", self.mapping)
        events[-1]["data"]["points"]["Q"]["depends_on"] = ["P"]
        with self.assertRaisesRegex(ValueError, "cycle"):
            _validate(events, "1", "2", self.mapping)

    def test_all_dispositions_except_transfer(self):
        for row in (dict(action="carry", targets=["P"]), dict(action="revise", targets=["R"], reason="fix"),
                    dict(action="replace", targets=["R"], reason="replacement"),
                    dict(action="historical"), dict(action="cancel", reason="obsolete"),
                    dict(action="defer", owner="team", return_when="supplier ready"),
                    dict(action="block", targets=["P"], reason="Missing supplier response",
                         owner="team", return_when="confirmation received", impact="No input for P")):
            mapping = {"P": row, "Q": {"action": "carry", "targets": ["Q"]}}
            with self.subTest(row=row):
                _validate(self.journal.events(), "1", "2", mapping)

    def test_supplier_contract_and_independent_point(self):
        contract = dict(contract_id="A", source="client", supplier="service", recipient="team",
                        goal="return price", inputs="SKU", outputs="price in cents", criteria="positive",
                        check="GET product", impact="missing price", reply_to="request portal")
        request = self.service.handoff("author", "1", "Q", contract)["data"]
        content = self.service.materials.read(request["materials_sha"], request["path"]).decode()
        for text in ("author", "T1", "team", "price in cents", "GET product"):
            self.assertIn(text, content)
        self.assertEqual(set(p.name for p in self.root.iterdir()), {".git"})
        self.mapping["Q"] = {"action": "transfer", "targets": ["R"], "contract_id": "A"}
        self.approve("2")
        self.service.propose("author", "1", "2", self.mapping)
        self.service.review("peer", "2", "approved", "covered")
        data = self.service.activate("author", "2")["data"]
        self.assertEqual(data["blocked"], {"R": "contract:A"})
        self.assertIn("P", data["reused"])
        confirmation = self.service.delivered("qa", "A", "supplier report")
        self.assertEqual(confirmation["data"]["point"], "R")

    def test_reopen_deferred_or_cancelled_requires_a_new_destination(self):
        self.journal.append("plan.proposed", "author", plan("3", ["X"]))
        self.approve("3")
        self.service.propose("author", "1", "3", {
            "P": {"action": "cancel", "reason": "obsolete"},
            "Q": {"action": "defer", "owner": "team", "return_when": "ready"}})
        self.service.review("peer", "3", "approved", "covered")
        self.service.activate("author", "3")
        for key in ("P", "Q"):
            event = self.service.reopen("peer", "1", key, "Restored")
            self.assertEqual(event["data"]["source_version"], "1")
            self.assertTrue(event["data"]["pending_plan"])
            with self.assertRaises(ValueError):
                self.service.reopen("peer", "1", key, "Repeat")
        self.journal.append("plan.proposed", "author", plan("4", ["X", "Y", "Z"]))
        mapping = {"X": {"action": "carry", "targets": ["X"]}}
        with self.assertRaises(ValueError):
            self.service.propose("author", "3", "4", mapping)
        mapping["P"] = {"action": "revise", "targets": ["Y"], "reason": "back"}
        mapping["Q"] = {"action": "revise", "targets": ["Z"], "reason": "back"}
        self.service.propose("author", "3", "4", mapping)
