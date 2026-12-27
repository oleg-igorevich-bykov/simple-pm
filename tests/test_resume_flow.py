"""Integrated recovery and concurrent publication using isolated Git repositories."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import UUID

from adapters.http import ApiError, JsonApi
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, _git, _text
from simple_pm.lifecycle import Lifecycle
from simple_pm.materials import Materials
from simple_pm.worktrees import Worktrees


class PlaneFixture:
    def __init__(self):
        self.card = {"state": "draft", "description_html": "<p>Owner text</p>"}
        self.states = [{"id": "draft", "name": "Draft / Planning", "group": "unstarted"},
                       {"id": "ready", "name": "Approved / Ready", "group": "unstarted"},
                       {"id": "active", "name": "In Progress", "group": "started"}]
        self.fail = False
        self.updates = []

    def request(self, method, path, body=None):
        if method == "GET" and path.endswith("/states/"):
            return self.states
        if method == "GET" and "/work-items/" in path:
            return self.card.copy()
        if method == "PATCH" and "/work-items/" in path:
            if self.fail:
                raise ApiError(502, "600")
            self.updates.append(body)
            self.card.update(body)
            return self.card.copy()
        raise AssertionError(f"Unexpected fixture request {method} {path}")


class ResumeFlow(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.remote = self.base / "origin.git"
        self.root = self.base / "first"
        _git(self.base, "init", "--bare", "-b", "main", str(self.remote))
        _git(self.base, "clone", str(self.remote), str(self.root))
        _git(self.root, "config", "user.name", "Fixture")
        _git(self.root, "config", "user.email", "fixture@example.invalid")
        _git(self.root, "config", "commit.gpgsign", "false")
        _git(self.root, "commit", "--allow-empty", "-m", "Initial")
        _git(self.root, "push", "origin", "main")
        self.roles = {"planner": ["planner"], "review": ["reviewer"], "first": ["developer"],
                      "second": ["developer"], "replacement": ["developer"]}
        self.item = str(UUID(int=3))

    def test_resume_committed_point_after_worker_and_clone_loss(self):
        env = dict(SIMPLE_PM_GITEA_REMOTE=str(self.remote), SIMPLE_PM_GITEA_APPROVAL_REF="refs/heads/approved",
                   SIMPLE_PM_GITEA_URL="https://git.invalid", SIMPLE_PM_GITEA_REPOSITORY="demo/app",
                   SIMPLE_PM_GITEA_TOKEN="fixture", SIMPLE_PM_PLANE_URL="https://plane.invalid",
                   SIMPLE_PM_PLANE_WORKSPACE="demo", SIMPLE_PM_PLANE_PROJECT=str(UUID(int=1)),
                   SIMPLE_PM_PLANE_TOKEN="fixture")
        plane = PlaneFixture()
        with patch("simple_pm.transports.os", environ=env), patch.object(JsonApi, "request", plane.request):
            self.resume(plane)

    def resume(self, plane):
        trees = Worktrees(self.root, "T")
        flow = Lifecycle(trees.journal, self.roles, plane_item=self.item)
        criteria = {"c": dict(expected="Files", check="Read files", evidence="Git tree")}
        points = {key: dict(title=key, criteria=["c"], depends_on=[], code=True) for key in ("A", "B")}
        pulls = {"source": dict(repository="demo/app", base="main", points=["A", "B"])}
        flow.apply("propose", "planner", version="1", criteria=criteria, points=points, pulls=pulls)
        queue = Delivery(trees.journal, clock=lambda: 1000)
        queue.process()
        self.assertEqual(queue.pending(), [])
        flow.apply("review", "review", version="1", decision="approved", reason="Verifiable")
        queue.process()
        self.assertEqual(plane.card["state"], "ready")
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE, cwd=self.root) as child:
            first = trees.enter(["A", "B"], "first", pid=child.pid)
            second = trees.enter(["A", "B"], "second")
            self.assertEqual((first["point"], second["point"]), ("A", "B"))
            self.assertNotEqual(first["branch"], second["branch"])
            a, b = Path(first["path"]), Path(second["path"])
            self.assertNotEqual(a, b)
            (b / "draft").write_bytes(b"staged")
            _git(b, "add", "draft")
            (b / "draft").write_bytes(b"unfinished")
            (b / "notes").write_bytes(b"private")
            (a / "result").write_bytes(b"finished")
            _git(a, "add", "result")
            _git(a, "commit", "-m", "Implement A")
            revision = _text(a, "rev-parse", "HEAD")
            completed = flow.apply("complete", "first", point="A", revision=revision, branch=first["branch"],
                                   run_id=first["run_id"], result="Committed", next_step="Verify")
            request = completed["data"]["plane_request"]
            plane.fail = True
            attempts = queue.process()
            retry = next(entry for entry in attempts if entry["request_id"] == request)
            self.assertEqual((retry["status"], retry["reason"], retry["next_at"]), ("retry", "HTTP 502", 1600))
            self.assertEqual(plane.card["state"], "ready")
            self.assertEqual(_text(self.remote, "rev-parse", first["branch"]), revision)
            self.assertTrue(trees.journal.published())
            child.stdin.close()
            child.wait(timeout=10)

        # The new agent reads the same clone before attempting to claim work.
        journal = Journal(self.root, "T", "origin")
        replacement = Lifecycle(journal, self.roles, plane_item=self.item)
        status = replacement.apply("status", "replacement")
        self.assertEqual(status["completed"]["A"]["revision"], revision)
        self.assertEqual(status["next_point"], "B")
        with self.assertRaisesRegex(ValueError, "No available point"):
            Worktrees(self.root, "T").enter(status["remaining"], "replacement")
        with self.assertRaisesRegex(ValueError, "already completed"):
            replacement.apply("complete", "replacement", point="A", revision=revision, branch=first["branch"],
                              result="Duplicate", next_step="Verify")
        self.assertEqual(_text(a, "rev-parse", "HEAD"), revision)

        # A separate clone has neither the former process nor its SQLite lock file.
        clean = self.base / "recovered"
        _git(self.base, "clone", str(self.remote), str(clean))
        fresh = Journal(clean, "T", "origin")
        fresh.sync(publish=False)
        self.assertFalse((clean / ".git" / "simple-pm-T.sqlite3").exists())
        plane.fail = False
        worker = Delivery(fresh, clock=lambda: 1600)
        self.assertEqual([entry["request_id"] for entry in worker.pending()], [request])
        self.assertEqual(worker.process()[0]["status"], "confirmed")
        self.assertEqual(plane.card["state"], "active")
        self.assertIn(completed["data"]["materials_sha"], plane.card["description_html"])
        self.assertIn("Owner text", plane.card["description_html"])
        self.assertEqual(worker.process(), [])
        self.assertEqual(len(plane.updates), 3)
        journal.sync(publish=False)
        self.assertEqual(Delivery(journal).pending(), [])
        self.assertEqual(sum(e["kind"] == "point.completed" for e in journal.events()), 1)
        self.assertEqual(_text(b, "show", ":draft"), "staged")
        self.assertEqual((b / "draft").read_bytes(), b"unfinished")
        self.assertEqual((b / "notes").read_bytes(), b"private")

    def test_concurrent_task_materials_from_two_clones_preserve_both(self):
        other = self.base / "second"
        _git(self.base, "clone", str(self.remote), str(other))
        barrier = Barrier(2, timeout=45)

        class RacingMaterials(Materials):
            reads = 0

            def _remote_head(self):
                head = super()._remote_head()
                self.reads += 1
                if self.reads == 1:
                    barrier.wait()
                return head

        writers = [RacingMaterials(self.root, "A", "origin"), RacingMaterials(other, "B", "origin")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(writer.write, "result.txt", writer.task_id, "Publish " + writer.task_id)
                       for writer in writers]
            revisions = [future.result() for future in futures]
        head = _text(self.remote, "rev-parse", "refs/heads/task")
        self.assertGreater(max(writer.reads for writer in writers), 1)
        for writer, revision in zip(writers, revisions):
            _git(self.remote, "merge-base", "--is-ancestor", revision, head)
            self.assertEqual(Materials(self.remote, writer.task_id).read(head, "result.txt"), writer.task_id.encode())
