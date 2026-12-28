import json
from io import StringIO
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from simple_pm import audit
from simple_pm.context import ContextRegistry
from simple_pm.journal import Journal, _git
from simple_pm.lifecycle import Lifecycle
from simple_pm.service import Service


class AuditTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        _git(self.root, "init", "-b", "main")
        self.request = dict(request_id=str(uuid4()), action="admission", version=1, mode="observe",
                            activation="active", operation="edit", classification="edit",
                            session=dict(client="codex", id="session-private", agent_id=None, turn_id=None),
                            repository=dict(host="git.example.org", id=88, name="owner/project-private"),
                            branch="spm/private-branch", worktree=r"D:\private-worktree")

    def test_delivery_race_and_uuid_conflict(self):
        def submit(_):
            return audit.record(self.root, self.request, "worktree_mismatch", {"task": "A"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertTrue(all(pool.map(submit, range(8))))
        self.assertFalse(audit.record(self.root, dict(self.request, branch="other"), "admitted", {}))
        self.assertEqual(list(audit.export(self.root, summary=True)),
                         [dict(category="violation", operation="edit", reason="worktree_mismatch", count=1)])
        self.assertEqual(next(audit.export(self.root))["request_id"], self.request["request_id"])

    def test_context_redaction_and_utc_export(self):
        for reason in ("admitted", "unknown_activation", "ambiguous_session", "internal_error",
                       "role_mismatch", "worktree_mismatch"):
            request = dict(self.request, request_id=str(uuid4()), command="cat private-file",
                           authorization="raw-secret")
            self.assertTrue(audit.record(self.root, request, reason,
                                         dict(actor="private-user", task="private-task", token="raw-secret")))
        rows = list(audit.export(self.root, since="2020-01-01", until="2200-01-01"))
        self.assertEqual(len(rows), 5)
        self.assertEqual({row["category"] for row in rows}, {"violation", "uncertainty", "error"})
        self.assertEqual(len(list(audit.export(self.root, "violation"))), 2)
        self.assertEqual(len(list(audit.export(self.root, "all"))), 6)
        self.assertFalse(list(audit.export(self.root, until="2020-01-01")))
        self.assertTrue(all(row["utc"].endswith("+00:00") and row["allowed"] is False for row in rows))
        stored = audit._database(self.root).read_bytes()
        for private in ("private-user", "private-task", "raw-secret", "cat private-file", "project-private",
                        "private-branch", "session-private", "private-worktree"):
            self.assertNotIn(private.encode(), stored)
            self.assertNotIn(private, json.dumps(rows))

    def test_direct_and_service_failures_do_not_duplicate_or_change_state(self):
        journal = Journal(self.root, "PM1")
        flow = Lifecycle(journal, {"dev": ["developer"]})
        with self.assertRaisesRegex(ValueError, "Unauthorized"):
            flow.apply("review", "dev", reason="private-payload")
        profiles = {"dev": dict(enabled=True, user="owner", agent="dev", token="private-token",
                                tasks=["PM1"], session="session", roles=["reviewer"], settings={})}
        service = Service(self.root, ContextRegistry(profiles))
        with self.assertRaises(ValueError):
            service.handle(dict(token="private-token", task="PM1", operation_id="review01",
                                action="review", data={"version": "unknown"}))
        rows = list(audit.export(self.root))
        self.assertEqual([row["reason"] for row in rows], ["role_mismatch", "stale_plan"])
        self.assertIsNone(journal.head())
        self.assertNotIn(b"private-token", audit._database(self.root).read_bytes())
        self.assertNotIn(b"private-payload", audit._database(self.root).read_bytes())

    def test_audit_outage_preserves_lifecycle_error(self):
        flow = Lifecycle(Journal(self.root, "PM1"), {"dev": ["developer"]})
        with patch.object(audit, "_database", side_effect=OSError("audit unavailable")):
            self.assertFalse(audit.record(self.root, self.request, "admitted", {}))
            with self.assertRaisesRegex(ValueError, "Unauthorized"):
                flow.apply("review", "dev")

    def test_cli_filters_violations_and_omits_identity(self):
        for reason in ("admitted", "unknown_activation", "worktree_mismatch"):
            request = dict(self.request, request_id=str(uuid4()))
            self.assertTrue(audit.record(self.root, request, reason, {"actor": "private-user"}))
        with patch("sys.argv", ["audit", "--root", str(self.root), "--category", "violation"]), \
                patch("sys.stdout", new_callable=StringIO) as output:
            audit.main()
        event = json.loads(output.getvalue())
        self.assertEqual(event["reason"], "worktree_mismatch")
        self.assertEqual(event["request_id"], request["request_id"])
        self.assertNotIn("private", output.getvalue())
