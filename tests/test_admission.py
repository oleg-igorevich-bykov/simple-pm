"""Local journal, trusted host assignments and real linked worktrees for observe mode."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from simple_pm.admission import evaluate
from simple_pm.context import ContextRegistry
from simple_pm.journal import Journal, _git, _text
from simple_pm.lifecycle import Lifecycle
from simple_pm.service import Service
from simple_pm.worktrees import Worktrees


def fixture(folder):
    """Create a self-contained positive assignment and hook message under folder."""
    folder = Path(folder).resolve()
    root = folder / "checkout"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "-c", "user.name=Test", "-c", "user.email=example@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "base")
    remote = folder / "remote.git"
    _git(root, "init", "--bare", str(remote))
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "origin", "main")
    trees = Worktrees(root, "T1")
    journal = trees.journal
    flow = Lifecycle(Journal(root, "T1"), {"planner": ["planner"], "peer": ["reviewer"]})
    flow.apply("propose", "planner", version="v1",
               criteria={"C": dict(expected="3", check="1 + 2", evidence="report")},
               points={"P": dict(title="Sum", depends_on=[], criteria=["C"], code=False)})
    flow.apply("review", "peer", version="v1", decision="approved", reason="Measurable")
    journal.sync()
    run = trees.enter(["P"], "dev")
    assignments = [dict(task="T1", point="P", version="v1", run_id=run["run_id"])]
    settings = dict(SIMPLE_PM_GITEA_URL="https://git.example.org",
                    SIMPLE_PM_GITEA_REPOSITORY="owner/repo",
                    SIMPLE_PM_PLANE_URL="https://plane.example.org",
                    SIMPLE_PM_PLANE_WORKSPACE="demo", SIMPLE_PM_PLANE_PROJECT="test")
    admission = dict(client="codex", repository_id=123, runs=assignments)
    profiles = {"profile": dict(token=uuid4().hex, user="user", agent="dev", session="S1",
                                roles=["developer"], tasks=["T1"], settings=settings, admission=admission)}
    request = dict(version=1, action="admission", request_id=str(uuid4()), mode="observe",
                   activation="active", repository=dict(host="git.example.org", id=123, name="owner/repo"),
                   worktree=run["path"], branch=run["branch"], operation="edit", classification="edit",
                   session=dict(client="codex", id="S1", agent_id=None, turn_id=None))
    return root, profiles, request


class AdmissionTest(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root, self.profiles, self.request = fixture(temporary.name)
        self.service = Service(self.root, ContextRegistry(self.profiles))
        self.profile = self.profiles["profile"]
        self.policy = self.profile["admission"]
        self.journal = Journal(self.root, "T1")

    def reason(self, **changes):
        return evaluate(self.service, dict(self.request, **changes))[0]

    def test_replanning_and_concurrent_close_invalidate_a_live_assignment(self):
        self.assertEqual(self.reason(), "admitted")
        self.journal.append("replanning.activated", "peer", dict(new_version="v2"))
        self.assertEqual(self.reason(), "stale_plan")

    def test_change_after_snapshot_is_never_accepted_as_consistent(self):
        def close_after_snapshot(*args):
            self.journal.append("task.completed", "bot", {})
            return "admitted"

        with patch("simple_pm.admission._check", side_effect=close_after_snapshot):
            self.assertEqual(evaluate(self.service, self.request), ("recovery_required", {}))
        self.assertEqual(self.reason(), "task_inactive")

    def test_fix_requires_a_real_unresolved_finding(self):
        flow = Lifecycle(self.journal, {"dev": ["developer"], "qa": ["tester"]})
        row = self.policy["runs"][0]
        event = flow.apply("complete", "dev", point="P", result="2", next_step="QA",
                           evidence="1 + 2 = 2", run_id=row["run_id"])
        self.assertEqual(self.reason(), "point_completed")
        failed = dict(state="failed", problem="Incorrect sum", expected="3", actual="2",
                      evidence="report", reproduce="1 + 2")
        defect = flow.apply("report", "qa", revision=event["data"]["revision"], results={"C": failed})
        self.assertEqual(defect["event_id"], defect["data"]["report_id"])
        self.journal.sync()
        correction = Worktrees(self.root, "T1").enter(["fix"], "dev")
        self.request.update(worktree=correction["path"], branch=correction["branch"])
        row.update(point="fix", run_id=correction["run_id"], finding="absent")
        self.assertEqual(self.reason(), "task_inactive")
        row["finding"] = defect["event_id"]
        self.assertEqual(self.reason(), "admitted")
        flow.apply("complete", "dev", point="fix", result="3", next_step="QA", evidence="1 + 2 = 3",
                   finding=defect["event_id"], run_id=correction["run_id"])
        self.assertEqual(self.reason(), "point_completed")

    def test_unique_live_assignment_tracks_role_and_plane_offline_without_writes(self):
        before = self.journal.head()
        self.assertEqual(self.reason(), "admitted")
        self.assertEqual(self.reason(operation="execute", classification="execute"), "admitted")
        self.assertEqual(self.reason(operation="execute", classification="control"), "control_operation")
        self.assertEqual(self.reason(classification="protected"), "protected_path")
        self.profile["roles"] = ["tester"]
        self.assertEqual(self.reason(), "role_mismatch")
        self.profile["roles"] = ["developer"]
        del self.profile["settings"]["SIMPLE_PM_PLANE_PROJECT"]
        self.assertEqual(self.reason(), "plane_unbound")
        self.profile["enabled"] = False
        self.assertEqual(self.reason(), "access_revoked")
        self.assertEqual(before, self.journal.head())

    def test_ambiguous_observation_never_chooses_the_latest_profile(self):
        self.assertEqual(self.reason(activation="unknown"), "unknown_activation")
        self.assertEqual(self.reason(session=dict(self.request["session"], id=None)), "missing_identity")
        self.profiles["peer"] = dict(self.profile, token="other", agent="peer")
        self.assertEqual(evaluate(self.service, self.request), ("ambiguous_session", {}))
        self.assertEqual(self.reason(session=dict(self.request["session"], agent_id="dev")), "admitted")

    def test_reload_host_file_and_reject_worktree_settings(self):
        source = self.root.parent / "assignments.json"
        rows = self.policy.pop("runs")
        self.policy["runs_file"] = str(source)
        self.assertEqual(self.reason(), "recovery_required")
        source.write_text(json.dumps(rows), encoding="utf-8")
        self.assertEqual(self.reason(), "admitted")
        source.write_text(json.dumps([dict(rows[0], run_id="old")]), encoding="utf-8")
        self.assertEqual(self.reason(), "stale_run")
        source.write_text("[]", encoding="utf-8")
        self.assertEqual(self.reason(), "missing_assignment")
        self.policy["runs_file"] = str(self.root / "untrusted")
        (self.root / "untrusted").write_text(json.dumps(rows), encoding="utf-8")
        self.assertEqual(self.reason(), "recovery_required")

    def test_identity_revision_and_lease_are_rechecked(self):
        self.assertEqual(self.reason(repository=dict(self.request["repository"], id=124)), "repository_mismatch")
        self.assertEqual(self.reason(worktree=str(self.root)), "worktree_mismatch")
        self.assertEqual(self.reason(branch=None), "branch_mismatch")
        path = Path(self.request["worktree"])
        head = _text(path, "rev-parse", "HEAD")
        _git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "external")
        self.assertEqual(self.reason(), "head_mismatch")
        _git(path, "reset", "--soft", head)
        self.assertEqual(self.reason(), "admitted")
        self.journal.append("task.completed", "bot", {})
        self.assertEqual(self.reason(), "task_inactive")
