"""Exercise the adapter independently of lifecycle fixtures."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from simple_pm import admission_client as client, admission_ipc as ipc
from simple_pm.service import Service


def request(tree):
    return dict(version=1, action="admission", request_id=str(uuid4()), mode="observe",
                activation="active", repository={"host": "git.example.org", "name": "test/sample", "id": 31},
                worktree=str(tree), branch="spm/T", operation="edit", classification="edit",
                session=dict(client="codex", id="exam", agent_id=None, turn_id=None))


def line(data):
    return json.dumps(data).encode("utf-8") + b"\n"


class AdapterTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(directory.cleanup)
        path = Path(directory.name).resolve()
        self.repo = path / "clone"
        (self.repo / ".git").mkdir(parents=True)
        self.host = Service(self.repo, None)
        self.home = path / "home"
        self.enterContext(patch.object(Path, "home", return_value=self.home))

    def test_named_channel_separate_from_status_and_one_reply_per_request(self):
        linked = self.repo / ".worktree" / "test"
        linked.mkdir(parents=True)
        metadata = self.repo / ".git" / "worktrees" / "test"
        metadata.mkdir(parents=True)
        (linked / ".git").write_text(f"gitdir: {metadata}\n", encoding="utf8")
        (metadata / "commondir").write_text("../..\n", encoding="utf8")
        self.assertEqual(ipc._registration(linked), ipc._registration(self.repo))
        with ipc.observe_channel(self.host):
            for reason in ("admitted", "unknown_activation", "worktree_mismatch"):
                current = request(linked)
                with patch("simple_pm.admission.evaluate", return_value=(reason, {})) as examine:
                    answer = client.exchange(line(current))
                self.assertEqual(examine.call_args.args[1], current)
                self.assertEqual(json.loads(answer), client.decision(current["request_id"], reason))
                self.assertEqual(answer.count(b"\n"), 1)
                self.assertTrue(answer.endswith(b"\n"))
            with patch("simple_pm.admission.evaluate", side_effect=RuntimeError("sensitive")):
                data = client.exchange(line(request(self.repo)))
            self.assertNotIn(b"sensitive", data)
            self.assertEqual(json.loads(data)["reason"], "internal_error")
        self.assertFalse(ipc._registration(self.repo).exists())

    def test_malformed_input_is_silent_and_never_approved(self):
        current = request(self.repo)
        for payload in (line(current) * 2, b"{}\n", b"\xff\n", line(dict(current, version=True)),
                        line(dict(current, request_id="foreign")), line(dict(current, mode="enforce")),
                        line(dict(current, token="private")), line(dict(current, worktree="relative")),
                        line(dict(current, session={"role": "developer"})), b" " * 65537 + b"\n"):
            output = BytesIO()
            with patch.object(client.sys, "argv", ["adapter"]), \
                    patch.object(client.sys, "stdin", SimpleNamespace(buffer=BytesIO(payload))), \
                    patch.object(client.sys, "stdout", SimpleNamespace(buffer=output)):
                self.assertNotEqual(client.main(), 0)
                self.assertEqual(output.getvalue(), b"")

    def test_untrusted_response_does_not_leak_to_caller(self):
        current = request(self.repo)
        expected = client.decision(current["request_id"], "admitted")
        for case in (dict(expected, allowed=1), dict(expected, request_id=str(uuid4())),
                     dict(expected, reason="role_mismatch"), dict(expected, debug="private"),
                     dict(expected, version=True), dict(expected, action="status")):
            with patch.object(ipc, "query", return_value=line(case)), self.assertRaises(ValueError):
                client.exchange(line(current))

    def test_independent_clients_use_matching_responses_and_record_once(self):
        attempts = [request(self.repo) for _ in range(4)]
        with ipc.observe_channel(self.host), patch("simple_pm.admission.evaluate",
                                                   return_value=("unknown_activation", {})) as evaluate:
            with ThreadPoolExecutor(4) as threads:
                replies = list(threads.map(client.exchange, map(line, attempts)))
            self.assertEqual([json.loads(raw)["request_id"] for raw in replies],
                             [row["request_id"] for row in attempts])
            evaluate.return_value = "admitted", {}
            self.assertEqual(client.exchange(line(attempts[1])), replies[1])
            self.assertEqual(json.loads(client.exchange(line(dict(attempts[1], branch="other"))))["reason"],
                             "internal_error")

    def test_private_directory_and_routes_by_clone(self):
        other = self.repo.parent / "other"
        (other / ".git").mkdir(parents=True)
        with ipc.observe_channel(self.host), ipc.observe_channel(Service(other, None)):
            self.assertEqual(ipc._route(other), ipc._registration(other))
            self.assertEqual(ipc._route(self.repo), ipc._registration(self.repo))
            with self.assertRaises(ValueError):
                ipc._route(self.repo.parent)
            if os.name != "nt":
                self.assertEqual(ipc._registration(other).stat().st_mode & 0o077, 0)

    def test_audit_failure_keeps_internal_rejection_and_cannot_yield_positive_evaluation(self):
        with patch("simple_pm.audit.internal", side_effect=OSError("unavailable")):
            with self.assertRaises(ValueError):
                self.host.handle({"action": "accept"})
        with patch("simple_pm.admission.evaluate", return_value=("admitted", {})), \
                patch("simple_pm.audit.record", side_effect=OSError("unavailable")):
            self.assertEqual(self.host.handle(request(self.repo))["reason"], "internal_error")
