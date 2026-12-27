import unittest
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from uuid import UUID
from unittest.mock import patch

from adapters.gitea import Gitea, RunConflict, RunRef
from adapters.http import origin
from adapters.plane import Plane


class FakeApi:
    def request(self, method, path, body=None):
        if path.endswith("/pulls/1"):
            return {"head": {"sha": "a" * 40}, "merged": True, "merged_by": {"id": 12}}
        if path.endswith("/states/"):
            return [{"id": "state", "name": "In Progress"}]
        if path.endswith("/work-items/"):
            return {"results": [{"id": "task", "name": "Synthetic", "sequence_id": 3, "state": "state"}]}
        raise AssertionError(path)


class AdaptersTest(unittest.TestCase):
    def test_fixture_number_survives_failed_read_and_closure_requires_confirmation(self):
        class PullApi:
            state = "open"

            def request(self, method, path, body=None):
                if method == "POST":
                    return {"number": 5}
                if method == "GET":
                    return {"merged": False, "state": self.state}

        api = PullApi()
        repo = Gitea("https://git.example", "example/repo", "", api)
        number = repo.create_pull_number("Fixture", "fixture", "main")
        self.assertEqual(number, 5)
        with self.assertRaises(KeyError):
            repo.pull(number)
        with self.assertRaisesRegex(ValueError, "closure"):
            repo.close_fixture_pull(number)
        api.state = "closed"
        repo.close_fixture_pull(number)

    def test_git_failure_is_not_a_claim_conflict(self):
        refs = RunRef(".", "https://git.example/example/repo.git")
        with patch.object(refs, "_git", side_effect=ValueError("Transport")):
            with self.assertRaisesRegex(ValueError, "Transport") as caught:
                refs.transition("T", "start", "q", "qa", "a" * 40, expected_ref=None)
            self.assertNotIsInstance(caught.exception, RunConflict)

    def test_plane_queue(self):
        plane = Plane("https://tracker.example", "example", UUID(int=1), "", FakeApi())
        self.assertEqual(plane.queue()[0]["state"], "In Progress")

    def test_gitea_confirmed_merge(self):
        repo = Gitea("https://git.example", "example/test", "", FakeApi())
        self.assertEqual(repo.confirmed_merge(1, "a" * 40, {12}, "confirmed_merge")["head"], "a" * 40)
        self.assertTrue(repo.confirmed_merge(1, "a" * 40, [1, 12], "confirmed_merge")["merged"])
        for revision, owners, mode in (("b" * 40, {12}, "confirmed_merge"),
                                       ("a" * 40, {13}, "confirmed_merge"),
                                       ("a" * 40, {12}, "manual_plane")):
            with self.assertRaises(ValueError):
                repo.confirmed_merge(1, revision, owners, mode)

    def test_gitea_rejects_invalid_merger_ids(self):
        class MergeApi:
            def request(self, method, path, body=None):
                return {"head": {"sha": "a" * 40}, "merged": True, "merged_by": self.merged_by}

        api = MergeApi()
        repo = Gitea("https://git.example", "example/test", "", api)
        for merged_by in (None, {}, "owner", {"id": None}, {"id": True}, {"id": 1.0}, {"id": "1"}):
            api.merged_by = merged_by
            with self.subTest(merged_by=merged_by), self.assertRaises(ValueError):
                repo.confirmed_merge(1, "a" * 40, [1], "confirmed_merge")
        for merger_id, owners in ((None, [None]), (1, [True]), (1, [1, None]), (1, [1.0]),
                                  (0, [0]), (-1, [-1]), (1, None), (1, []), (1, {1: "owner"})):
            api.merged_by = {"id": merger_id}
            with self.subTest(owners=owners), self.assertRaises(ValueError):
                repo.confirmed_merge(1, "a" * 40, owners, "confirmed_merge")

    def test_origin_and_paths(self):
        repo = Gitea("https://git.example", "example/test", "", FakeApi())
        with self.assertRaises(ValueError):
            repo.commit_link("a" * 40, "../secret")
        with self.assertRaises(ValueError):
            origin("https://example:password@git.example")
        self.assertIn("a" * 40, repo.commit_link("a" * 40, "doc/task.md"))

    def test_sync_is_idempotent_and_preserves_unmanaged_labels(self):
        class SyncApi:
            def __init__(self):
                self.card = {"state": "ready", "labels": ["subject", "old"], "description_html": "<p>Existing</p>"}

            def request(self, method, path, body=None):
                if path.endswith("/states/"):
                    return [{"id": "active", "name": "In Progress", "group": "started"}]
                if path.endswith("/labels/"):
                    return [{"id": "old", "name": "simple-pm:role:old"},
                            {"id": "new", "name": "simple-pm:role:developer"}]
                if method == "PATCH":
                    self.card.update(body)
                return self.card.copy()
        api = SyncApi()
        plane = Plane("https://tracker.example", "example", UUID(int=1), "", api)
        repo = Gitea("https://git.example", "example/test", "", FakeApi())
        details = dict(gitea=repo, revision="a" * 40, materials_path="doc/task.md", role="developer")
        self.assertTrue(plane.sync(UUID(int=2), "In Progress", **details)["changed"])
        self.assertFalse(plane.sync(UUID(int=2), "In Progress", **details)["changed"])
        self.assertEqual(set(api.card["labels"]), {"subject", "new"})
        self.assertIn("Existing", api.card["description_html"])

    def test_initialization_preview_and_add_only(self):
        class InitApi:
            def __init__(self):
                self.rows = {"states": [], "labels": [{"name": "User label", "id": "user"}]}
                self.writes = []

            def request(self, method, path, body=None):
                resource = path.rstrip("/").rsplit("/", 1)[-1]
                if method == "POST":
                    self.rows[resource].append(body)
                    self.writes.append(body)
                return self.rows[resource]
        api = InitApi()
        plane = Plane("https://tracker.example", "example", UUID(int=1), "", api)
        self.assertTrue(plane.initialize()["states"])
        self.assertEqual(api.writes, [])
        plane.initialize(apply=True)
        self.assertEqual(plane.initialize(), {"applied": False, "states": [], "labels": []})
        self.assertIn({"name": "User label", "id": "user"}, api.rows["labels"])

    def test_relations_require_blocker_shape(self):
        class RelationsApi:
            def request(self, method, path):
                self.path = path
                return {"blocked_by": [dict(project_id=str(UUID(int=1)), issue_id=str(UUID(int=3)))]}
        api = RelationsApi()
        plane = Plane("https://tracker.example", "example", UUID(int=1), "", api)
        self.assertEqual(plane.relations(UUID(int=2))[0]["issue_id"], str(UUID(int=3)))
        self.assertIn(f"/work-items/{UUID(int=2)}/relations/", api.path)

    @unittest.skipUnless(which("git"), "Git unavailable")
    def test_remote_claim_handoff_and_replay(self):
        with TemporaryDirectory() as directory:
            left = RunRef(directory, "https://git.example/example/repo.git")
            left.remote = str(Path(directory) / "remote")
            left._git("init")
            left._git("init", "--bare", left.remote)
            right = RunRef(directory, "https://git.example/example/repo.git")
            right.remote = left.remote
            revision = "a" * 40
            first = left.transition("T1", "start", "r1", "codex", revision, expected_ref=None)
            self.assertEqual(right.transition("T1", "start", "r1", "codex", revision, expected_ref=None), first)
            with self.assertRaises(RunConflict):
                right.transition("T1", "start", "r2", "opencode", revision, expected_ref=None)
            left.transition("T1", "transfer", "r3", "codex", revision, run=first["run"], recipient="opencode")
            second = right.transition("T1", "start", "r4", "opencode", revision)
            with self.assertRaisesRegex(ValueError, "earlier"):
                left.transition("T1", "start", "r1", "codex", revision)
            right.transition("T1", "finish", "r5", "opencode", revision, run=second["run"])
            self.assertEqual(left.transition("T1", "accept", "r6", "owner", revision)["state"], "accepted")

    def test_old_request_in_long_history_uses_two_git_processes(self):
        refs = RunRef(".", "https://git.example/example/repo.git")
        commits = [f"{i:040x}" for i in range(1000)]
        records = []
        for i, commit in enumerate(commits):
            data = '{"request_id":"request-%s"}' % i
            records.append(f"{commit} blob {len(data)}\n{data}\n")
        with patch.object(refs, "_git", side_effect=["\n".join(commits), "".join(records)]) as git:
            self.assertTrue(refs._request_used(commits[0], "request-999"))
            self.assertEqual(git.call_count, 2)
