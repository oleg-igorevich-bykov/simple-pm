from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from simple_pm.worktrees import Worktrees, check_run


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], encoding="utf-8").strip()


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        # Put both repositories within the isolated fixture.
        self.remote = self.root / "remote.git"
        self.root = self.root / "clone"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Fixture")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "init", "--bare", str(self.remote))
        git(self.root, "remote", "add", "origin", str(self.remote))
        self.file = self.root / "tracked"
        self.file.write_text("base", encoding="utf-8")
        (self.root / ".gitignore").write_text(".env\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "initial")
        git(self.root, "push", "origin", "main")
        self.trees = Worktrees(self.root, "T-1")
        self.journal = self.trees.journal

    def executor(self):
        child = subprocess.Popen([sys.executable, "-c", "import sys\nsys.stdin.read()"],
                                 stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        return child

    def test_main_fast_forward_and_preservation(self):
        git(self.root, "switch", "-c", "feature")
        (self.root / "upstream").write_text("remote", encoding="utf-8")
        git(self.root, "add", "upstream")
        git(self.root, "commit", "-m", "new main")
        git(self.root, "push", "origin", "HEAD:main")
        self.file.write_text("discard", encoding="utf-8")
        git(self.root, "add", "tracked")
        for name in (".env", "unknown", "added"):
            (self.root / name).write_text(name, encoding="utf-8")
        git(self.root, "add", "added")
        first = self.trees.enter(["P"], "dev")
        self.assertEqual(git(self.root, "branch", "--show-current"), "main")
        self.assertEqual(self.file.read_text(), "base")
        for name in (".env", "unknown", "added"):
            self.assertEqual((self.root / name).read_text(), name)
        path = Path(first["path"])
        self.assertEqual((path / "upstream").read_text(), "remote")
        (path / "tracked").write_text("private", encoding="utf-8")
        second = self.trees.enter(["P", "Q"], "another")
        self.assertEqual(second["point"], "Q")
        self.assertEqual((path / "tracked").read_text(), "private")
        self.assertEqual((Path(second["path"]) / "tracked").read_text(), "base")
        self.assertNotIn(".worktree", git(self.root, "status", "--porcelain"))

    def test_exactly_one_claim_for_simultaneous_entry(self):
        def claim(actor):
            try:
                return self.trees.enter(["P"], actor)
            except ValueError as error:
                if "No available point" not in str(error):
                    raise
                return None
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(claim, ["one", "two"]))
        self.assertEqual(len(list(filter(bool, results))), 1)
        self.assertTrue(self.journal.published())

    def test_two_concurrent_points(self):
        with ThreadPoolExecutor(2) as pool:
            runs = list(pool.map(lambda point: self.trees.enter([point], point), ["P", "Q"]))
        self.assertNotEqual(runs[0]["path"], runs[1]["path"])
        self.assertNotEqual(runs[0]["branch"], runs[1]["branch"])

    def test_dead_executor_recovery_fences_old_run_before_cleanup(self):
        child = self.executor()
        old = self.trees.enter(["P"], "dev", pid=child.pid)
        self.trees.renew("P", "dev", old["run_id"])
        self.file.write_text("preserve", encoding="utf-8")
        crash = Path(old["path"]) / "draft"
        crash.write_text("draft", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.trees.enter(["P"], "dev")
        child.stdin.close()
        child.wait()
        resumed = self.trees.enter(["P"], "next")
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["generation"], 2)
        self.assertEqual(resumed["path"], old["path"])
        self.assertEqual(crash.read_text(), "draft")
        self.assertEqual(self.file.read_text(), "preserve")
        with self.assertRaises(ValueError):
            self.trees.finish("P", "dev", old["run_id"])
        with self.assertRaises(ValueError):
            self.trees.renew("P", "dev", old["run_id"])
        with self.assertRaisesRegex(ValueError, "Commit pending"):
            self.trees.finish("P", "next", resumed["run_id"])
        git(crash.parent, "add", "draft")
        git(crash.parent, "commit", "-m", "Recovered draft")
        self.trees.finish("P", "next", resumed["run_id"])
        self.assertEqual(self.trees.enter(["P", "Q"], "next")["point"], "Q")

    def test_unknown_pid_and_expired_live_executor(self):
        run = self.trees.enter(["P"], "dev")
        with patch("simple_pm.worktrees.time.time", return_value=run["expires"]):
            with self.assertRaisesRegex(ValueError, "expired"):
                check_run(self.journal.events(), "P", "dev", run["run_id"])
            with self.assertRaises(ValueError):
                self.trees.enter(["P"], "next")
        with patch("simple_pm.worktrees._alive", side_effect=[True, PermissionError()]):
            with self.assertRaises(ValueError):
                self.trees.enter(["P"], "next")

    def test_unregistered_tree_and_local_commits_block_cleanup(self):
        path, branch = self.trees._location("P")
        git(self.root, "worktree", "add", "-b", branch, str(path), "main")
        self.file.write_text("preserve", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.trees.enter(["P"], "dev")
        self.assertEqual(self.file.read_text(), "preserve")
        git(self.root, "commit", "-am", "local only")
        self.file.write_text("keep also", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.trees.enter(["Q"], "dev")
        self.assertEqual(self.file.read_text(), "keep also")

    def test_removal_rechecks_publication_delivery_process_and_files(self):
        child = self.executor()
        run = self.trees.enter(["P"], "dev", pid=child.pid)
        other = Worktrees(self.root, "T-2").enter(["P"], "another")
        path = Path(run["path"])
        args = ("P", "dev", run["run_id"])
        with self.assertRaises(ValueError):
            self.trees.remove(*args)
        result = self.trees.finish(*args)
        self.journal.append("delivery.requested", "dev", {"request_id": "req"})
        self.journal.append("task.completed", "pm", {"materials_sha": result["sha"]})
        self.journal.sync()
        with self.assertRaisesRegex(ValueError, "delivery"):
            self.trees.remove(*args)
        self.journal.append("delivery.confirmed", "worker", {"request_id": "req"})
        with self.assertRaises(ValueError):
            self.trees.remove(*args)
        git(path, "push", "origin", run["branch"])
        with self.assertRaises(ValueError):
            self.trees.remove(*args)
        git(self.root, "push", "origin", "main:task")
        with self.assertRaisesRegex(ValueError, "Unpublished"):
            self.trees.remove(*args)
        self.journal.sync()
        with self.assertRaisesRegex(ValueError, "running"):
            self.trees.remove(*args)
        child.stdin.close()
        child.wait()
        with self.assertRaises(ValueError):
            self.trees.remove("P", "another", run["run_id"])
        (path / ".env").write_text("private", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unsaved"):
            self.trees.remove(*args)
        self.assertTrue(path.is_dir())
        (path / ".env").unlink()
        self.trees.remove(*args)
        self.assertFalse(path.exists())
        self.assertTrue(Path(other["path"]).is_dir())
        self.assertEqual(git(self.root, "rev-parse", run["branch"]), result["sha"])
