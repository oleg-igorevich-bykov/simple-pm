"""Recover a commit after the branch was advanced but before saving the result."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from simple_pm.journal import JournalConflict, _git, _text
from simple_pm.lifecycle import Lifecycle
from simple_pm.worktrees import Worktrees


class ManagedPointTest(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(fixture.cleanup)
        base = Path(fixture.name)
        self.root = base / "clone"
        origin = base / "origin.git"
        _git(base, "init", "--bare", "-b", "main", str(origin))
        _git(base, "clone", str(origin), str(self.root))
        _git(self.root, "config", "user.name", "Fixture")
        _git(self.root, "config", "user.email", "fixture@example.invalid")
        _git(self.root, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "initial")
        _git(self.root, "push", "origin", "main")
        trees = Worktrees(self.root, "T")
        self.journal = trees.journal
        self.roles = {"plan": ["planner"], "peer": ["reviewer"], "dev": ["developer"]}
        self.flow = Lifecycle(self.journal, self.roles, plane_item=True)
        self.flow.apply("propose", "plan", version="1",
                        criteria={"c": dict(expected="sum", check="inspect", evidence="source")},
                        points={"A": dict(title="sum", criteria=["c"], depends_on=[], code=True)},
                        pulls={"app": dict(repository="org/app", base="main", points=["A"])})
        self.flow.apply("review", "peer", version="1", decision="approved", reason="Clear")
        self.run_info = trees.enter(["A"], "dev")
        self.path = Path(self.run_info["path"])
        (self.path / "sum.py").write_bytes(b"result = 3\n")
        self.command = dict(point="A", run_id=self.run_info["run_id"], files=["sum.py"],
                            operation_id="sum-1", result="3", next_step="QA")

    def complete(self, **changes):
        return self.flow.apply("complete", "dev", **{**self.command, **changes})

    def test_recovery_and_replay(self):
        (self.path / "unrelated").write_bytes(b"staged")
        _git(self.path, "add", "unrelated")
        (self.path / "unrelated").write_bytes(b"unstaged")
        with patch.object(self.flow, "_save", side_effect=RuntimeError("power loss")):
            with self.assertRaisesRegex(RuntimeError, "power loss"):
                self.complete()
        revision = _text(self.path, "rev-parse", "HEAD")
        self.flow = Lifecycle(self.journal, self.roles, plane_item=True)
        event = self.complete()
        self.assertEqual(event["data"]["revision"], revision)
        self.assertEqual(self.complete(), event)
        self.assertEqual(_text(self.path, "rev-list", "--count", "main..HEAD"), "1")
        self.assertEqual(_text(self.path, "ls-tree", "--name-only", "HEAD"), "sum.py")
        self.assertEqual(_text(self.path, "show", ":unrelated"), "staged")
        self.assertEqual((self.path / "unrelated").read_bytes(), b"unstaged")
        with self.assertRaisesRegex(ValueError, "Operation ID"):
            self.complete(result="other")
        events = self.journal.events()
        self.assertEqual(sum(e["kind"] == "point.completed" for e in events), 1)
        syncs = [e["data"] for e in events if e["kind"] == "delivery.requested"
                 and e["data"]["operation"] == "plane.sync"]
        self.assertEqual(len(syncs), 3)
        self.assertTrue(all(e["payload"]["item"] is None for e in syncs))

    def test_ref_changed_after_intent(self):
        with patch("simple_pm.transactions._advance", side_effect=RuntimeError("power loss")):
            with self.assertRaises(RuntimeError):
                self.complete()
        _git(self.path, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "another writer")
        other = _text(self.path, "rev-parse", "HEAD")
        with self.assertRaisesRegex(JournalConflict, "branch moved"):
            self.complete()
        self.assertEqual(_text(self.path, "rev-parse", "HEAD"), other)
        self.assertFalse(any(e["kind"] == "point.completed" for e in self.journal.events()))

    def test_reject_paths_and_staged_content(self):
        for path in ("../outside", ".git/config", "C:/outside", ".", "/outside", "nested/../sum.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.complete(files=[path])
        _git(self.path, "add", "sum.py")
        with self.assertRaisesRegex(ValueError, "staged"):
            self.complete()
        self.assertEqual(_text(self.path, "rev-parse", "HEAD"), self.run_info["start_sha"])
        self.assertFalse(any(e["kind"] == "point.commit.requested" for e in self.journal.events()))
