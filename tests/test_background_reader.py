"""Read-only polling with a stable profile and a real isolated Git origin."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from simple_pm.background import BackgroundReader
from simple_pm.context import ContextRegistry
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, JournalUnavailable, _git


def profile(name):
    return dict(token="request-" + name, user=name, agent=name, session="session",
                tasks=["IDLE"], roles=["read"], settings=dict(
                    SIMPLE_PM_GITEA_USER=name, SIMPLE_PM_GITEA_TOKEN="git-" + name,
                    SIMPLE_PM_GITEA_URL="https://fixture.invalid",
                    SIMPLE_PM_GITEA_REPOSITORY="demo/app",
                    SIMPLE_PM_GITEA_REMOTE="https://fixture.invalid/demo/app.git"))


class BackgroundReaderTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        _git(self.root, "init", "--bare", "fixture.git")
        for name in ("publisher", "service"):
            _git(self.root, "clone", "--quiet", "fixture.git", name)
        self.publisher = Journal(self.root / "publisher", "IDLE", "origin")
        self.local = Journal(self.root / "service", "IDLE", "origin")
        self.profiles = {"b": profile("b"), "a": profile("a")}
        self.registry = ContextRegistry(self.profiles)
        self.now = 10
        self.reader = BackgroundReader(self.local.root, self.registry, "origin", clock=lambda: self.now)
        # Only substitute HTTPS binding for the local filesystem origin.
        session = patch("simple_pm.background.git_session", return_value=nullcontext())
        self.session = session.start()
        self.addCleanup(session.stop)

    def test_idle_reader_fetches_and_never_publishes_local_progress(self):
        self.assertEqual(Delivery(self.local).pending(), [])
        self.assertEqual(self.reader.refresh("IDLE")["status"], "absent")
        self.publisher.claim("fixture.created", "planner", {}, "first", expected=None)
        result = self.reader.refresh("IDLE")
        self.assertEqual(result, dict(status="current", checked_at=self.now, head=self.publisher.head()))
        self.assertEqual(self.local.events(), self.publisher.events())
        self.local.append("fixture.local", "worker", {}, "local")
        ahead = self.reader.refresh("IDLE")
        self.assertEqual((ahead["status"], ahead["head"]), ("ahead", self.publisher.head()))
        self.assertEqual(self.local._remote_head(), self.publisher.head())
        self.assertNotEqual(self.local.head(), self.publisher.head())
        self.publisher.claim("fixture.external", "member", {}, "other")
        conflict = self.reader.refresh("IDLE")
        self.assertEqual((conflict["status"], conflict["head"]), ("conflict", ahead["head"]))
        self.assertEqual([e["event_id"] for e in self.local.events()], ["first", "local"])

    def test_failure_backoff_preserves_last_verified_head_and_task_identity(self):
        self.publisher.claim("fixture.created", "author", {}, "first", expected=None)
        initial = self.reader.refresh("IDLE")
        self.assertEqual(self.session.call_args.args[1], self.profiles["a"]["settings"])
        self.now += 1
        with patch.object(Journal, "_remote_head", side_effect=JournalUnavailable("offline")) as probe:
            offline = self.reader.refresh("IDLE")
            self.assertEqual((offline["status"], offline["head"], offline["checked_at"]),
                             ("offline", initial["head"], initial["checked_at"]))
            self.assertEqual(self.reader.refresh("IDLE"), offline)
            probe.assert_called_once()
        self.profiles["a"]["enabled"] = False
        self.now = offline["retry_at"]
        self.session.reset_mock()
        denied = self.reader.refresh("IDLE")
        self.assertEqual(denied["status"], "unavailable")
        self.session.assert_not_called()
        self.profiles["a"]["enabled"] = True
        self.profiles["a"]["settings"]["SIMPLE_PM_GITEA_TOKEN"] = "rotated"
        self.now = denied["retry_at"]
        self.assertEqual(self.reader.refresh("IDLE")["status"], "current")
        self.assertEqual(self.session.call_args.args[1]["SIMPLE_PM_GITEA_TOKEN"], "rotated")

    def test_conflicting_destinations_and_missing_roles_skip_network(self):
        self.profiles["a"]["settings"]["SIMPLE_PM_GITEA_REPOSITORY"] = "another/place"
        self.assertEqual(self.reader.refresh("IDLE")["status"], "unavailable")
        for row in self.profiles.values():
            row["roles"] = ["developer"]
        self.now += 300
        self.assertEqual(self.reader.refresh("IDLE")["status"], "unavailable")
        self.session.assert_not_called()

    def test_pending_computes_timeout_without_mutation_or_git_read(self):
        pending = dict(status="retry", since=10)
        prepared = dict(first=pending, second=dict(status="confirmed"))
        delivery = Delivery(self.local, clock=lambda: self.now, timeout=30)
        with patch.object(self.local, "events", side_effect=AssertionError("Unexpected reread")):
            self.assertEqual(delivery.pending(requests=prepared), [pending])
            self.now = 40
            self.assertEqual(delivery.pending(requests=prepared), [dict(status="local", since=10)])
            self.assertEqual(pending["status"], "retry")
