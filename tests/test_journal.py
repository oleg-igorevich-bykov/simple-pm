import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from simple_pm.journal import Journal, JournalConflict, JournalUnavailable
from simple_pm.requirements import GitRequirementsProvider


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout.decode().strip()


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / "origin.git"
        git("init", "--bare", self.remote)
        self.checkout = self.root / "first"
        git("clone", self.remote, self.checkout)
        self.journal = Journal(self.checkout, "T-1", "origin")

    def clone(self):
        path = self.root / "second"
        git("clone", self.remote, path)
        return Journal(path, "T-1", "origin")

    def test_local_replay_and_stale_writer(self):
        journal = self.journal
        self.assertEqual(journal.events(), [])
        first = journal.append("start", "agent", {"point": "A"}, "one", expected=None)
        old = journal.head()
        journal.append("pause", "agent", {"reason": "нет связи\nсо стендом"}, expected=old)
        reopened = Journal(self.checkout, "T-1")
        self.assertEqual(reopened.append("start", "agent", {"point": "A"}, "one", expected=None), first)
        with self.assertRaises(JournalConflict):
            reopened.append("start", "other", {"point": "A"}, "one")
        with self.assertRaises(JournalConflict):
            reopened.append("finish", "agent", {}, expected=old)
        self.assertEqual([event["kind"] for event in reopened.events()], ["start", "pause"])
        self.assertFalse(reopened.published())
        self.assertEqual(Journal(self.checkout, "T-2").events(), [])

    def test_offline_then_recover_in_new_clone(self):
        offline = Journal(self.checkout, "T-1", self.root / "missing.git")
        event = offline.append("intent", "agent", {"destination": "Plane"})
        with self.assertRaises(JournalUnavailable):
            offline.sync()
        self.assertFalse(self.journal.published())
        self.assertEqual(self.journal.sync(), offline.head())
        self.assertTrue(self.journal.published())
        other = self.clone()
        self.assertIsNone(other.head())
        other.sync()
        self.assertEqual(other.events(), [event])
        result = other.append("delivered", "worker", {"external_id": "42"})
        other.sync()
        self.journal.sync()
        self.assertEqual(self.journal.events(), [event, result])

    def test_divergent_histories_retain_both_heads(self):
        other = self.clone()
        self.journal.append("start", "first", {})
        other.append("start", "second", {})
        local = other.head()
        self.journal.sync()
        with self.assertRaises(JournalConflict):
            other.sync()
        self.assertEqual(other.head(), local)
        self.assertTrue(self.journal.published())

    def test_failed_claim_does_not_record_a_local_right(self):
        other = self.clone()
        accepted = self.journal.claim("acquire", "first", {}, expected=None)
        with self.assertRaises(JournalConflict):
            other.claim("acquire", "second", {}, expected=None)
        self.assertEqual(other.events(), [])
        other.sync()
        self.assertEqual(other.events(), [accepted])

    def test_pinned_requirements_use_committed_bytes(self):
        path = self.checkout / "spec.md"
        path.write_bytes(b"approved\n")
        git("-C", self.checkout, "add", "spec.md")
        git("-C", self.checkout, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Approve requirements")
        path.write_bytes(b"draft")
        provider = GitRequirementsProvider(self.checkout)
        pin = provider.pin("project", "spec.md", baseline_id="v1")
        self.assertEqual(pin["baseline_id"], "v1")
        self.assertEqual(pin["version"], git("-C", self.checkout, "rev-parse", "HEAD"))
        self.assertEqual(provider.read(pin), b"approved\n")
        with self.assertRaises(ValueError):
            provider.read({**pin, "checksum": "0" * 64})
        with self.assertRaises(ValueError):
            provider.pin("project", "../spec.md")
