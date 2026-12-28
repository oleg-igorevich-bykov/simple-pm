"""Read-only evaluation of one observation against a trusted host and local Git."""
import json
from pathlib import Path
import socket
import time
from urllib.parse import urlsplit

from .journal import Journal, JournalUnavailable, _text
from .lifecycle import Lifecycle
from .worktrees import Worktrees, _alive, _runs


def _assignments(root, policy):
    if "runs_file" not in policy:
        return policy.get("runs", [])
    path = Path(policy["runs_file"])
    if not path.is_absolute() or "runs" in policy:
        raise ValueError("Expected a single absolute host assignment source")
    real = path.resolve(strict=True)
    if real != path or real.is_relative_to(root) or not real.is_file():
        raise ValueError("Expected an external host assignment file")
    with real.open(encoding="utf-8") as stream:
        return json.load(stream)


def _select(service, policy, target):
    runs = _assignments(service.root, policy)
    if not isinstance(runs, list):
        raise ValueError("Expected an assignment list")
    candidates = []
    for row in runs:
        for field in ("task", "point", "run_id", "version"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError("Incomplete assignment")
        trees = Worktrees(service.root, row["task"], service.remote or "origin")
        path, branch = trees._location(row["point"])
        if path == target:
            candidates.append((row, trees, branch))
    if not candidates:
        return ("worktree_mismatch" if runs else "missing_assignment"), None
    if len(candidates) != 1:
        return "ambiguous_session", None
    return None, candidates[0]


def _destination(settings, policy, repository):
    base = urlsplit(settings.get("SIMPLE_PM_GITEA_URL", ""))
    name = settings.get("SIMPLE_PM_GITEA_REPOSITORY")
    number = policy.get("repository_id")
    if (not base.hostname or not name or type(number) is not int or number <= 0
            or not all(repository.get(field) for field in ("host", "name", "id"))):
        return "missing_repository"
    if (type(repository["id"]) is not int or repository["id"] != number
            or repository["host"].casefold() != base.hostname.casefold() or repository["name"] != name):
        return "repository_mismatch"
    if not all(settings.get("SIMPLE_PM_PLANE_" + key) for key in ("URL", "WORKSPACE", "PROJECT")):
        return "plane_unbound"


def _check(flow, trees, row, actor, request, target, branch):
    if not flow.head:
        return "recovery_required"
    if flow._last("task.completed") or flow._last(
            "acceptance.decided", version=flow.active, decision="accepted"):
        return "task_inactive"
    if not flow.active:
        return "stale_plan"
    if flow.active != row["version"] or flow.active not in flow.approved:
        return "stale_plan"
    point = row["point"]
    if point in flow.completed:
        return "point_completed"
    plan = flow.plans[flow.active]["data"]
    if point in plan["points"]:
        if point in flow.blocked or set(plan["points"][point]["depends_on"]) - flow.completed.keys():
            return "dependency_blocked"
    else:
        finding = row.get("finding")
        report = flow._last("qa.reported", version=flow.active, report_id=finding) if finding else None
        if (not report or report["data"]["outcome"] != "failed"
                or report != flow._last("qa.reported", version=flow.active, pull=report["data"]["pull"])
                or flow._last("point.completed", version=flow.active, finding=finding)):
            return "task_inactive"
    run = _runs(flow.events).get(point)
    if not run:
        return "missing_assignment"
    if run["run_id"] != row["run_id"] or "sha" in run:
        return "stale_run"
    if run["actor"] != actor:
        return "worktree_mismatch"
    if run["expires"] <= time.time():
        return "run_expired"
    if run.get("preparing") or run["host"] != socket.gethostname() or not _alive(run["pid"]):
        return "recovery_required"
    if request["branch"] != branch or run["branch"] != branch:
        return "branch_mismatch"
    try:
        if trees._owned(run, trees._inventory()) != target:
            return "worktree_mismatch"
    except (FileNotFoundError, ValueError):
        return "worktree_mismatch"
    head = _text(target, "rev-parse", "--verify", "HEAD")
    if not run.get("start_sha"):
        return "recovery_required"
    if head != run["start_sha"]:
        return "head_mismatch"
    return "admitted"


def evaluate(service, request):
    """Return one observation without claiming a run, renewing its lease or syncing."""
    if request["activation"] != "active":
        return "unknown_activation", {}
    session = request["session"]
    if not session["id"] or not session["client"]:
        return "missing_identity", {}
    matches = list(service.registry.observers(session))
    if len(matches) != 1:
        return ("ambiguous_session" if matches else "missing_identity"), {}
    key, profile, policy = matches[0]
    if profile.get("enabled", True) is not True or not profile.get("token"):
        return "access_revoked", {}
    try:
        if not request["worktree"]:
            return "worktree_mismatch", {}
        target = Path(request["worktree"])
        # Resolve only the trusted candidate constructed from the local checkout.
        # A hook can supply an unrelated UNC path or a different clone.
        if not target.is_absolute() or ".." in target.parts:
            return "worktree_mismatch", {}
        reason, selected = _select(service, policy, target)
        if reason:
            return reason, {}
        row, trees, branch = selected
        context = service.registry._context(key, profile, request["request_id"], row["task"])
        settings = service.registry.resolve(context.binding())
        reason = _destination(settings, policy, request["repository"])
        if reason:
            return reason, {}
        flow = Lifecycle(Journal(service.root, context.task), {})
        flow._snapshot()
        run = _runs(flow.events).get(row["point"])
        assignment = {}
        if run and run["run_id"] == row["run_id"] and run["actor"] == context.actor:
            assignment = dict(task=context.task, point=row["point"], run_id=run["run_id"], actor=context.actor)
        if request["classification"] == "control":
            return "control_operation", assignment
        if request["classification"] == "protected":
            return "protected_path", assignment
        if "developer" not in context.roles:
            return "role_mismatch", assignment
        reason = _check(flow, trees, row, context.actor, request, target, branch)
        if flow.journal.head() != flow.head:
            return "recovery_required", {}
        return reason, assignment
    except PermissionError:
        return "access_revoked", {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, JournalUnavailable):
        return "recovery_required", {}
