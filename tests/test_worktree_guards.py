"""Regression cases at the boundary between a leased worktree and a plan point."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from simple_pm.journal import _git, _text
from simple_pm.lifecycle import Lifecycle
from simple_pm.worktrees import Worktrees


class WorktreeGuardsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "clone"
        self.root.mkdir()
        remote = base / "origin.git"
        _git(self.root, "init", "--bare", str(remote))
        _git(self.root, "init", "-b", "main")
        _git(self.root, "remote", "add", "origin", str(remote))
        _git(self.root, "config", "user.name", "Fixture")
        _git(self.root, "config", "user.email", "fixture@example.invalid")
        _git(self.root, "config", "commit.gpgsign", "false")
        self.env_file = self.root / ".env"
        self.env_file.write_text("fixture", encoding="utf-8")
        _git(self.root, "add", "-f", ".env")
        _git(self.root, "commit", "-m", "Base")
        _git(self.root, "push", "origin", "main")
        self.trees = Worktrees(self.root, "DOC")
        self.journal = self.trees.journal
        roles = {"author": ["planner"], "peer": ["reviewer"], "dev": ["developer"], "other": ["developer"]}
        self.flow = Lifecycle(self.journal, roles)

    def plan(self):
        self.flow.apply("propose", "author", version="1",
                        criteria={"C": dict(expected="3", check="sum", evidence="report")},
                        points={"P": dict(title="Sum", code=True, criteria=["C"], depends_on=[])},
                        pulls={"sum": dict(repository="example/app", base="main", points=["P"])})
        self.flow.apply("review", "peer", version="1", decision="approved", reason="Complete")

    def register(self, run, revision, actor="dev"):
        return self.flow.apply("complete", actor, point="P", run_id=run["run_id"],
                               branch=run["branch"], revision=revision, result="Sum", next_step="QA")

    def test_staged_protected_version_survives_even_when_worktree_matches_head(self):
        self.env_file.write_text("staged fixture", encoding="utf-8")
        _git(self.root, "add", ".env")
        self.env_file.write_text("fixture", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Protected"):
            self.trees.enter(["P"], "dev")
        self.assertEqual(_text(self.root, "show", ":.env"), "staged fixture")
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), "fixture")
        self.assertIsNone(self.journal.head())

    def test_finish_requires_registered_result_and_descendant_by_claim_owner(self):
        self.plan()
        run = self.trees.enter(["P"], "dev")
        path = Path(run["path"])
        args = ("P", "dev", run["run_id"])
        with self.assertRaisesRegex(ValueError, "Register"):
            self.trees.finish(*args)
        with self.assertRaisesRegex(ValueError, "descended"):
            self.register(run, run["start_sha"])
        _git(path, "commit", "--allow-empty", "-m", "Result")
        revision = _text(path, "rev-parse", "HEAD")
        with self.assertRaises(ValueError):
            self.register(run, revision, "other")
        with self.assertRaises(ValueError):
            self.register({**run, "run_id": "wrong"}, revision)
        self.register(run, revision)
        with self.assertRaises(ValueError):
            self.trees.finish("P", "other", run["run_id"])
        _git(path, "commit", "--allow-empty", "-m", "Changed after submission")
        with self.assertRaisesRegex(ValueError, "registered result"):
            self.trees.finish(*args)

    def test_registered_point_after_crash_finishes_without_second_claim(self):
        self.plan()
        run = self.trees.enter(["P"], "dev")
        _git(run["path"], "commit", "--allow-empty", "-m", "Result")
        revision = _text(run["path"], "rev-parse", "HEAD")
        self.register(run, revision)
        with patch("simple_pm.worktrees._alive", side_effect=lambda pid: pid != run["pid"]):
            with self.assertRaisesRegex(ValueError, "No available"):
                self.trees.enter(["P"], "other", pid=run["pid"] + 1)
            with patch("simple_pm.worktrees.time.time", return_value=run["expires"] + 1):
                finished = self.trees.finish("P", "dev", run["run_id"])
        self.assertEqual(finished["sha"], revision)
        kinds = [event["kind"] for event in self.journal.events()]
        self.assertEqual(kinds.count("worktree.claimed"), 1)
        self.assertEqual(kinds.count("point.completed"), 1)

    def test_legacy_early_finish_can_be_registered_by_original_owner_only(self):
        self.plan()
        run = self.trees.enter(["P"], "dev")
        _git(run["path"], "commit", "--allow-empty", "-m", "Legacy result")
        revision = _text(run["path"], "rev-parse", "HEAD")
        legacy = {**run, "sha": revision}
        legacy.pop("start_sha")
        self.journal.append("worktree.finished", "dev", legacy)
        with self.assertRaises(ValueError):
            self.register(run, revision, "other")
        with self.assertRaises(ValueError):
            self.register(run, run["start_sha"])
        recorded = self.register(run, revision)
        self.assertEqual(recorded["data"]["revision"], revision)

    def test_standalone_empty_main_finish(self):
        _git(self.root, "rm", ".env")
        _git(self.root, "commit", "-m", "Empty tree")
        _git(self.root, "push", "origin", "main")
        run = self.trees.enter(["P"], "dev")
        result = self.trees.finish("P", "dev", run["run_id"])
        self.assertEqual(result["sha"], run["start_sha"])
