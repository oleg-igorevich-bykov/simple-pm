"""Project workflow state for a single shared checkout."""
import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID, uuid4

import yaml

from adapters.gitea import Gitea, RunRef, sha
from adapters.http import origin, segment

MODES = ("local", "distributed", "remote")
KINDS = ("development", "experiment", "documentation", "screenshots")


def load(path):
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a mapping in {path}")
    return data


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

def required(data, field):
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Expected nonempty string for {field}")
    return value


def strings(value, field="exports"):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"Expected a list of nonempty strings for {field}")
    return value


def validate_task(task, default_mode="local"):
    for key in ("id", "plan", "version"):
        required(task, key)
    mode = task.get("mode", default_mode)
    if mode not in MODES:
        raise ValueError("Unknown task mode")
    if "kind" in task and task["kind"] not in KINDS:
        raise ValueError("Unknown task kind")
    for field in ("allowed_exports", "denied_exports", "depends_on"):
        strings(task.get(field, []), field)
    if task["id"] in task.get("depends_on", []):
        raise ValueError("depends_on cannot include the task itself")
    if "input_revision" in task:
        sha(required(task, "input_revision"))
    if mode != "local" or "plane_item" in task:
        issue = required(task, "plane_item")
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", issue):
            raise ValueError("plane_item must be a UUID")
    if mode != "local":
        for key in [task["id"], *task.get("depends_on", [])]:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", key):
                raise ValueError("Invalid network task id or depends_on")
    return mode


def validate_network_project(project):
    tracker = project["tracker"]
    repo = project["repository"]
    for settings, fields in ((tracker, ("url", "workspace", "project")),
                             (repo, ("url", "api_url", "repository", "approval_ref"))):
        for field in fields:
            required(settings, field)
    try:
        UUID(tracker["project"])
    except ValueError:
        raise ValueError("tracker.project must be a UUID") from None
    origin(tracker["url"])
    segment(tracker["workspace"])
    RunRef(".", repo["url"])
    Gitea(repo["api_url"], repo["repository"], "", api=True)
    branch = repo["approval_ref"]
    if (not re.fullmatch(r"refs/heads/[\w./-]+", branch) or ".." in branch
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
            or branch.endswith(".")):
        raise ValueError("Invalid repository.approval_ref")


def validate_plan(plan):
    required(plan, "id")
    required(plan, "version")
    tasks = strings(plan.get("tasks"), "tasks")
    if not tasks or len(tasks) != len(set(tasks)):
        raise ValueError("Plan requires distinct task identifiers")
    digests = plan.get("task_digests")
    if not isinstance(digests, dict) or set(digests) != set(tasks) or not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in digests.values()):
        raise ValueError("task_digests must contain an exact task digest for every task")


class Workflow:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.project = load(self.root / ".agents/project.yaml")
        if self.project.get("profile") not in ("generic", "1c"):
            raise ValueError("Unknown project profile")
        if not isinstance(self.project.get("id"), str) or not self.project["id"].strip():
            raise ValueError("Project requires a nonempty id")
        if not all(isinstance(self.project.get(field), dict) and self.project[field]
                   for field in ("tracker", "repository")):
            raise ValueError("Project requires id, tracker and repository")
        if self.project.get("default_mode", "local") not in MODES:
            raise ValueError("Unknown default_mode")
        if self.project.get("acceptance", "manual_plane") not in ("manual_plane", "confirmed_merge", "auto"):
            raise ValueError("Unknown acceptance mode")
        if self.project.get("acceptance") == "confirmed_merge" or "allowed_merger_ids" in self.project:
            owners = self.project.get("allowed_merger_ids")
            if not isinstance(owners, list) or not owners or any(
                    type(owner) is not int or owner <= 0 for owner in owners):
                raise ValueError("allowed_merger_ids must be a nonempty list of positive integers")
        if type(self.project.get("remote_self_check", False)) is not bool:
            raise ValueError("remote_self_check must be Boolean")
        for field in ("allowed_exports", "denied_exports"):
            strings(self.project.get(field, []), field)
        self.path = self.root / ".agents/workflow.sqlite3"

    def validate(self, task=None):
        mode = self.project.get("default_mode", "local")
        if task is not None:
            mode = validate_task(task, mode)
        if mode == "local":
            if self.project.get("acceptance") == "confirmed_merge":
                raise ValueError("local mode is incompatible with confirmed_merge")
        else:
            validate_network_project(self.project)
        return mode

    def status(self):
        if not self.path.exists():
            return {}
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow'").fetchone():
                return {}
            return {key: json.loads(value) for key, value in db.execute("SELECT id, value FROM workflow")}

    @contextmanager
    def state(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS workflow (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
            state = {key: json.loads(value) for key, value in db.execute("SELECT id, value FROM workflow")}
            yield state
            db.executemany("INSERT OR REPLACE INTO workflow VALUES (?, ?)",
                           ((key, json.dumps(value)) for key, value in state.items()))

    def approve(self, plan, actor, confirmation):
        validate_plan(plan)
        required({"actor": actor}, "actor")
        version = plan["version"]
        key = plan["id"]
        if confirmation != f"{key}@{version}":
            raise ValueError("Explicit approval must name the exact plan and version")
        record = {"plan": plan, "digest": fingerprint(plan), "approved_by": actor,
                  "project_digest": fingerprint(self.project)}
        with self.state() as entries:
            name = f"plan:{confirmation}"
            if name in entries and any(entries[name][field] != record[field]
                                       for field in ("digest", "project_digest")):
                raise ValueError("The approved version is immutable")
            return entries.setdefault(name, record)

    def start(self, task, actor, revision, request_id, role="developer"):
        mode = self.validate(task)
        required({"actor": actor}, "actor")
        required({"request_id": request_id}, "request_id")
        if role not in ("developer", "tester", "planner"):
            raise ValueError("Unknown role")
        sha(revision)
        if mode != "local":
            raise ValueError("Distributed and remote starts require the network workflow")
        key = task["id"]
        with self.state() as entries:
            plan = entries.get(f"plan:{task['plan']}@{task['version']}")
            if (not plan or plan["project_digest"] != fingerprint(self.project)
                    or plan["plan"]["task_digests"].get(key) != fingerprint(task)):
                raise ValueError("Task or project differs from the approved plan version")
            for dependency in task.get("depends_on", []):
                predecessor = entries.get("task:"+dependency, {})
                expected = plan["plan"]["task_digests"].get(dependency)
                if (predecessor.get("state") != "accepted"
                        or expected and self._reviewed_run(predecessor)["task_digest"] != expected):
                    raise ValueError(f"Unresolved dependency: {dependency}")
            item = entries.setdefault("task:"+key, {"state": "ready", "events": []})
            if item["state"] == "active":
                previous = item["events"][-1]
                if (previous["actor"], previous["revision"], previous["request_id"], previous["task_digest"],
                        previous["role"]) == (actor, revision, request_id, fingerprint(task), role):
                    return previous
                raise ValueError("A run is already active")
            if any(event.get("request_id") == request_id for event in item["events"]):
                raise ValueError("Request ID was already used")
            if item["state"] == "transferred":
                transfer = item["events"][-1]
                if (transfer["recipient"], transfer["revision"], transfer["task_digest"]) != (
                        actor, revision, fingerprint(task)):
                    raise ValueError("The transfer does not match actor, revision, or task")
            elif item["state"] not in {"ready", "stopped", "returned"}:
                raise ValueError("Task state does not permit a start")
            run = {"event": "start", "run": str(uuid4()), "actor": actor, "mode": mode,
                   "revision": revision, "request_id": request_id, "task_digest": fingerprint(task),
                   "project_digest": fingerprint(self.project), "role": role,
                   "developer": transfer["developer"] if item["state"] == "transferred" and role == "tester"
                   else actor}
            item["state"] = "active"
            item["events"].append(run)
            return run

    def transition(self, task, run_id, actor, action, payload):
        if action not in {"transfer", "finish", "stop"}:
            raise ValueError("Unknown transition")
        validate_task(task)
        required(payload, "summary")
        if action == "transfer":
            recipient = required(payload, "recipient")
        if action in {"finish", "transfer"}:
            revision = sha(required(payload, "revision"))
        if action == "finish":
            reviewer = required(payload, "reviewer")
            required(payload, "verified_revision")
        with self.state() as entries:
            item = entries.get("task:"+task["id"])
            if not item or item["state"] != "active":
                raise ValueError("No active run")
            run = item["events"][-1]
            if run["project_digest"] != fingerprint(self.project):
                raise ValueError("Passport differs from the approved run")
            if (run["run"], run["actor"], run["task_digest"]) != (run_id, actor, fingerprint(task)):
                raise ValueError("Current run, actor and task version must match")
            details = {}
            if action == "transfer":
                self.check_exports(task, payload.get("exports", []))
                if recipient == actor:
                    raise ValueError("Expected another recipient")
                details["recipient"] = recipient
                details["developer"] = run["developer"]
            if action in {"finish", "transfer"}:
                details["revision"] = revision
            if action == "finish":
                if revision != payload["verified_revision"]:
                    raise ValueError("Verification must match the result revision")
                if payload.get("passed") is not True:
                    raise ValueError("Passing verification is required")
                if run["role"] == "tester" and reviewer != actor:
                    raise ValueError("Result must be verified by the active tester")
                if reviewer == run["developer"] and run["mode"] != "remote":
                    raise ValueError("Independent verification is required")
                self.check_exports(task, payload.get("exports", []))
                details["verification"] = "self" if reviewer == run["developer"] else "independent"
                details["reviewer"] = reviewer
            event = {**details, "event": action, "run": run_id, "actor": actor,
                     "task_digest": run["task_digest"], "project_digest": run["project_digest"],
                     "summary": payload["summary"]}
            item["events"].append(event)
            item["state"] = {"transfer": "transferred", "finish": "review", "stop": "stopped"}[action]
            return event

    def check_exports(self, task, exports):
        allowed = set(self.project.get("allowed_exports", []))
        validate_task(task)
        if "allowed_exports" in task:
            allowed &= set(strings(task["allowed_exports"]))
        denied = set(self.project.get("denied_exports", [])) | set(task.get("denied_exports", []))
        if set(strings(exports)) - (allowed - denied):
            raise ValueError("Export category is not permitted")

    @staticmethod
    def _reviewed_run(item):
        events = reversed(item["events"])
        finish = next((event for event in events if event["event"] == "finish"), None)
        if finish:
            for event in events:
                if (event["event"] == "start" and event["run"] == finish["run"]
                        and event["task_digest"] == finish["task_digest"]):
                    return event
        raise ValueError("Missing original review run")

    def accept(self, task, actor, decision, confirmation):
        validate_task(task)
        required({"actor": actor}, "actor")
        if self.project.get("acceptance", "manual_plane") != "manual_plane":
            raise ValueError("Project acceptance must be verified by the network workflow")
        if decision not in {"accepted", "returned"}:
            raise ValueError("Explicit human decision required")
        with self.state() as entries:
            item = entries.get("task:"+task["id"])
            if not item or item["state"] != "review":
                raise ValueError("Task is not awaiting a decision")
            current = item["events"][-1]
            run = self._reviewed_run(item)
            if run.get("project_digest") != fingerprint(self.project):
                raise ValueError("Passport differs from the approved run")
            if confirmation != current["revision"] or current["task_digest"] != fingerprint(task):
                raise ValueError("Decision must confirm the exact reviewed revision and task")
            event = {"event": decision, "actor": actor, "revision": confirmation, "run": run["run"],
                     "task_digest": run["task_digest"], "project_digest": run["project_digest"]}
            item["events"].append(event)
            item["state"] = decision
            return event
