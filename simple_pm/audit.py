"""Private, local observations. The task history and the delivery queue are independent."""

import argparse
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import blake2b
import json
import os
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4


_service_call = ContextVar("service_call", default=False)
_UNCERTAIN = {
    "unknown_activation", "missing_identity", "ambiguous_session", "missing_repository",
    "recovery_required", "missing_assignment", "missing_plane_binding", "unauthenticated",
}
_VIOLATIONS = {
    "role_mismatch", "worktree_mismatch", "branch_mismatch", "head_mismatch", "repository_mismatch",
    "plane_unbound", "task_inactive", "stale_plan", "dependency_blocked", "point_completed",
    "run_expired", "stale_run", "control_operation", "protected_path", "access_revoked",
    "independence_required", "incomplete_criteria", "invalid_transition", "invalid_request",
}
_ACTIONS = {"propose", "review", "complete", "link", "report", "exception", "accept",
            "escalate", "manual", "close", "status", "edit", "execute"}


def in_service():
    return _service_call.get()


@contextmanager
def service_scope():
    """Let the service record failures once with its authenticated context."""
    token = _service_call.set(True)
    try:
        yield
    finally:
        _service_call.reset(token)


def _database(root):
    common = Path(root).resolve(strict=True) / ".git"
    if common.is_file():
        # Linked worktrees share the owner's private audit store.
        from .journal import _text
        common = Path(_text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if not common.is_dir() or common.is_symlink():
        raise ValueError("A local Git repository is required")
    return common / "simple-pm-observe" / "audit.sqlite3"


def _category(reason):
    if reason == "admitted":
        return "admitted"
    if reason in _UNCERTAIN:
        return "uncertainty"
    if reason in _VIOLATIONS:
        return "violation"
    return "error"


def _enum(value, choices):
    return value if isinstance(value, str) and value in choices else "unknown"


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _write(root, source, request, reason, assignment):
    request_id = str(UUID(request["request_id"]))
    path = _database(root)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Unexpected audit path")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    if reason not in _UNCERTAIN | _VIOLATIONS | {"admitted", "internal_error"}:
        reason = "internal_error"
    category = _category(reason)
    operation = _enum(request.get("operation"), _ACTIONS)
    with closing(sqlite3.connect(path, timeout=0.5)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS observations (request_id TEXT PRIMARY KEY, "
                   "utc TEXT, source TEXT, category TEXT, operation TEXT, reason TEXT, "
                   "fingerprint TEXT, context TEXT, assignment TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS local_key (id INTEGER PRIMARY KEY, salt BLOB)")
        db.execute("INSERT OR IGNORE INTO local_key VALUES (1, randomblob(32))")
        key = db.execute("SELECT salt FROM local_key WHERE id=1").fetchone()[0]

        def tag(value):
            if value is None:
                return None
            return blake2b(_json(value).encode("utf-8"), digest_size=16, key=key).hexdigest()

        # Never store raw branch names, paths, free-form error text or client credentials.
        session = request.get("session") or {}
        repo = request.get("repository") or {}
        context = {
            "activation": _enum(request.get("activation"), ("active", "unknown")),
            "classification": _enum(request.get("classification"), ("edit", "execute", "control", "protected")),
            "client": _enum(session.get("client"), ("codex", "cursor", "opencode")),
            "repository": tag([repo.get(k) for k in ("host", "id", "name")]),
            "worktree": tag(request.get("worktree")), "branch": tag(request.get("branch")),
            **{k: tag(session.get(k)) for k in ("id", "agent_id", "turn_id")},
        }
        identity = {k: tag(assignment[k]) for k in ("task", "actor", "run_id", "point", "operation_id")
                    if assignment.get(k) is not None}
        fingerprint = tag(request)
        inserted = db.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?,?,?)",
                              (request_id, datetime.now(timezone.utc).isoformat(), source, category,
                               operation, reason, fingerprint, _json(context), _json(identity)))
        if inserted.rowcount:
            return reason
        saved, previous = db.execute("SELECT fingerprint,reason FROM observations WHERE request_id=?",
                                     (request_id,)).fetchone()
        return previous if saved == fingerprint else False


def record(root, request, reason, assignment):
    """Return the original reason on identical redelivery, False on failure or UUID collision."""
    try:
        return _write(root, "admission", request, reason, assignment or {})
    except Exception:
        return False


def _failure(error):
    if isinstance(error, PermissionError):
        return "role_mismatch"
    if isinstance(error, (TypeError, ValueError, KeyError)):
        message = str(error).lower()
        if "independent" in message:
            return "independence_required"
        if "unauthorized" in message:
            return "role_mismatch"
        if "approved plan" in message or "plan version" in message:
            return "stale_plan"
        if "dependency" in message:
            return "dependency_blocked"
        if "finish all points" in message or "before acceptance" in message:
            return "incomplete_criteria"
        if "task already completed" in message:
            return "task_inactive"
        return "invalid_transition"
    return "internal_error"


def internal(root, message, error, context=None, *, local_task=None, local_actor=None):
    """Record only safe operation metadata, never the original message or exception."""
    try:
        action = message.get("action") if isinstance(message, dict) else None
        request = dict(request_id=str(uuid4()), operation=action)
        assignment = {}
        if context is not None:
            request["session"] = {"id": context.session}
            assignment = dict(task=context.task, actor=context.actor, operation_id=context.operation_id)
        elif local_task:
            assignment = dict(task=local_task, actor=local_actor)
        reason = ("unauthenticated" if not assignment and isinstance(error, PermissionError)
                  else _failure(error))
        return _write(root, "lifecycle", request, reason, assignment)
    except Exception:
        return False


def _utc(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def export(root, category=None, since=None, until=None, summary=False):
    """Read a UTC half-open interval. The default excludes ordinary admitted attempts."""
    path = _database(root)
    if not path.is_file():
        return
    filters, values = [], []
    if category != "all":
        if category is None:
            filters.append("category != 'admitted'")
        else:
            filters.append("category = ?")
            values.append(category)
    for bound, operator in ((since, ">="), (until, "<")):
        if bound:
            filters.append("utc " + operator + " ?")
            values.append(_utc(bound))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    query = ("SELECT category, operation, reason, count(*) AS count FROM observations" + where
             + " GROUP BY category, operation, reason ORDER BY count DESC, category, operation, reason"
             if summary else
             "SELECT utc, request_id, source, category, operation, reason, context, assignment FROM observations"
             + where + " ORDER BY utc, request_id")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        db.row_factory = sqlite3.Row
        for row in db.execute(query, values):
            result = dict(row)
            if not summary:
                result["allowed"] = result["category"] == "admitted"
                context = json.loads(result.pop("context"))
                result.update({k: context[k] for k in ("activation", "classification", "client")})
                result["assignment"] = json.loads(result["assignment"])
            yield result


def main():
    parser = argparse.ArgumentParser(description="Export Simple PM observations as pseudonymous JSONL")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--since", help="Inclusive ISO date or timestamp, defaults to UTC")
    parser.add_argument("--until", help="Exclusive ISO date or timestamp, defaults to UTC")
    parser.add_argument("--category", choices=("all", "violation", "uncertainty", "error", "admitted"))
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    try:
        for item in export(args.root, args.category, args.since, args.until, args.summary):
            print(_json(item))
    except (ValueError, OSError, sqlite3.Error):
        parser.exit(1, "Audit storage or time range unavailable\n")


if __name__ == "__main__":
    main()
