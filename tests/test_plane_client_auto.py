"""Offline contracts for the standalone Plane package."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from simple_pm import auto_accept, plane_client
from simple_pm.core import fingerprint
from simple_pm.network import execute


class FakePlane:
    origin = "https://plane.example"
    workspace = "demo"

    def __init__(self, project, item):
        self.project = project
        self.item = item
        self.card = {"id": item, "state": "review", "description_html": "<p>Plan-Version: 1</p>"}
        self.patches = 0
        self.blocker = None

    def listing(self, path):
        if path.endswith("states/"):
            return [{"id": "review", "name": "Acceptance Review", "group": "started"},
                    {"id": "done", "name": "Done", "group": "completed"}]
        if path == "projects/":
            return [{"id": self.project, "name": "org/demo", "identifier": "DEMO"}]
        return []

    def request(self, method, path, value=None):
        assert path.startswith(f"projects/{self.project}/")
        if path.endswith("relations/"):
            return {"blocked_by": [self.blocker] if self.blocker else []}
        if method == "PATCH":
            self.patches += 1
            self.card["state"] = value["state"]
        return dict(self.card)


class TransportTests(unittest.TestCase):
    def test_origin_and_missing_credentials(self):
        # Restoring the process environment with patch.dict on Windows removes
        # empty variables, including Git's explicit empty credential.helper.
        settings = {"SIMPLE_PM_PLANE_URL": "https://plane.example", "SIMPLE_PM_PLANE_TOKEN": "fake"}
        with patch.object(plane_client, "os", SimpleNamespace(environ=settings, name=os.name)):
            self.assertEqual(plane_client.token_for("codex", origin="https://plane.example"), "fake")
            with self.assertRaises(ValueError):
                plane_client.token_for("codex", origin="https://other.example")
            with self.assertRaises(ValueError):
                plane_client.token_for("../codex", origin="https://plane.example")
        with self.assertRaises(ValueError):
            plane_client.Plane("demo", "fake", origin="http://plane.example")
        client = plane_client.Plane("demo", "fake", origin="https://plane.example")
        for path in ("https://other.example", "../other", "/other", "projects/../other"):
            with self.assertRaises(ValueError):
                client.request("GET", path)

    def test_managed_read_only_whitelist_and_direct_call(self):
        declared = [{"name": "simple_pm_status", "inputSchema": {"type": "object"}},
                    {"name": "simple_pm_mutate", "inputSchema": {"type": "object"}}]
        for whitelist in ((), ("simple_pm_status",)):
            calls = []
            messages = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "simple_pm_status"}},
                        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                         "params": {"name": "simple_pm_mutate"}},
                        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                         "params": {"name": "plane_set_work_item_state"}}]
            output = io.StringIO()
            with tempfile.TemporaryDirectory() as directory, patch("sys.stdin", io.StringIO("\n".join(map(json.dumps, messages)))), patch("sys.stdout", output):
                plane_client.serve("codex", "demo", plane=FakePlane(str(uuid4()), str(uuid4())),
                    journal_path=Path(directory) / "journal.sqlite", managed=lambda name,*args: calls.append(name),
                    read_only=True, managed_tools=declared, managed_read_only=whitelist)
            rows = [json.loads(line)["result"] for line in output.getvalue().splitlines()]
            names = {tool["name"] for tool in rows[0]["tools"]}
            self.assertEqual(names, {"plane_list_projects", "plane_project_queue", *whitelist})
            self.assertTrue(rows[2]["isError"])
            self.assertTrue(rows[3]["isError"])
            self.assertEqual(calls, list(whitelist))
            self.assertEqual(bool(rows[1].get("isError")), not bool(whitelist))


    def test_executor_has_no_plane_tools_or_direct_calls(self):
        messages = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "plane_list_projects"}},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "plane_project_queue"}}]
        output = io.StringIO()
        executor = SimpleNamespace(environ={"CC_RULES_EXECUTOR": "1"}, name=os.name)
        with patch.object(plane_client, "os", executor), patch("sys.stdin", io.StringIO("\n".join(map(json.dumps, messages)))), patch("sys.stdout", output), patch.object(plane_client, "token_for", side_effect=AssertionError("Executor requested credential")):
            plane_client.serve("codex", "demo", read_only=True)
        rows = [json.loads(line)["result"] for line in output.getvalue().splitlines()]
        self.assertEqual(rows[0]["tools"], [])
        self.assertTrue(rows[1]["isError"])
        self.assertTrue(rows[2]["isError"])

class AcceptanceTests(unittest.TestCase):
    def test_two_projects_idempotence_and_error(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "journal.sqlite"
            for _ in range(2):
                project, item = str(uuid4()), str(uuid4())
                plane = FakePlane(project, item)
                proof = lambda history, card: {"project": project, "item": item, "review": "verified"}
                self.assertEqual(auto_accept.accept(plane, database, "demo", project, item, "1", proof)["state"], "Done")
                self.assertTrue(auto_accept.accept(plane, database, "demo", project, item, "1", proof)["replayed"])
                self.assertEqual(plane.patches, 1)
                with self.assertRaises(ValueError):
                    auto_accept.accept(plane, database, "demo", project, item, "1", lambda *_: {"conflict": True})

    def test_blockers_wrong_version_and_manual_bypass(self):
        project, item = str(uuid4()), str(uuid4())
        plane = FakePlane(project, item)
        plane.blocker = {"project_id": str(uuid4()), "issue_id": str(uuid4())}
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "journal.sqlite"
            with self.assertRaises(ValueError):
                auto_accept.accept(plane, database, "demo", project, item, "1", lambda *_: {})
            plane.blocker = None
            with self.assertRaises(ValueError):
                auto_accept.accept(plane, database, "demo", project, item, "2", lambda *_: {})
            with self.assertRaises(ValueError):
                execute(SimpleNamespace(project={"acceptance": "auto"}), None, None, None,
                        SimpleNamespace(action="accept"))
            self.assertEqual(plane.patches, 0)

    def test_policy_scope_and_independent_roles(self):
        passport = {"acceptance": "auto", "id": "DEMO", "tracker": {"project": str(uuid4()),
                    "workspace": "demo", "url": "https://plane.example"},
                    "repository": {"url": "https://git.example/org/repo.git"}}
        policy = {"acceptance": "auto", "owner": "owner", "project_digest": fingerprint(passport),
                  "project": passport["tracker"]["project"], "repository": passport["repository"]["url"],
                  "workspace": "demo", "plane_url": "https://plane.example", "identifier": "DEMO",
                  "target_ref": "refs/heads/main", "reviewers": {"qa": ["codex"]},
                  "developers": {"dev": ["codex"]}, "merger_ids": [17]}
        auto_accept.validate_policy(policy, passport, {"owner"})
        with self.assertRaises(ValueError):
            auto_accept.validate_policy({**policy, "project": str(uuid4())}, passport, {"owner"})
        history = [{"action": "start", "role": "developer", "client": "codex"},
                   {"action": "start", "role": "tester", "client": "codex", "run_id": "run", "version": "1"},
                   {"action": "finish", "client": "codex", "version": "1", "revision": "sha", "result": "PASS"}]
        qa = {"run_id": "run", "run_version": "1", "checked_revision": "sha", "developer": "dev", "reviewer": "qa"}
        with self.assertRaises(ValueError):
            auto_accept.authorize_run(history, qa, policy)
        auto_accept.authorize_run(history, qa, policy, signed_attestation=True)
        with self.assertRaises(ValueError):
            auto_accept.authorize_run(history, {**qa, "reviewer": "dev"}, policy, signed_attestation=True)

    def test_closed_unmerged_pr_never_posts(self):
        class API:
            def request(self, *args):
                raise AssertionError("Unexpected write")
        class Gitea:
            api = API()
            def _pull_record(self, number):
                return {"base": {"ref": "main", "repo": {"full_name": "org/repo"}},
                        "head": {"sha": "a" * 40}, "merged": False, "state": "closed"}
        with self.assertRaises(ValueError):
            auto_accept.verify_merge(Gitea(), None, {"repository": "https://git.example/org/repo.git",
                                     "merger_ids": [17], "merge": True}, 1, "a" * 40, True)


if __name__ == "__main__":
    unittest.main()
