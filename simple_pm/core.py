"""Project workflow state for a single shared checkout."""
import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import yaml


def load(path):
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a mapping in {path}")
    return data


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

def strings(value):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("Expected a list of nonempty strings")
    return value


def validate_task(task):
    for key in ("id", "plan", "version"):
        if not isinstance(task.get(key), str) or not task[key].strip():
            raise ValueError(f"Invalid task field {key}")
    if "mode" in task and task["mode"] not in {"local", "distributed", "remote"}:
        raise ValueError("Unknown execution mode")
    for field in ("allowed_exports", "denied_exports", "depends_on"):
        strings(task.get(field, []))


class Workflow:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.project = load(self.root / ".agents/project.yaml")
        if self.project.get("profile") not in {"generic", "1c"}:
            raise ValueError("Unknown project profile")
        if not isinstance(self.project.get("id"), str) or not self.project["id"].strip():
            raise ValueError("Project requires a nonempty id")
        if not all(isinstance(self.project.get(field), dict) and self.project[field]
                   for field in ("tracker", "repository")):
            raise ValueError("Project requires id, tracker and repository")
        if self.project.get("default_mode", "local") not in {"local", "distributed", "remote"}:
            raise ValueError("Unknown execution mode")
        if self.project.get("acceptance", "manual_plane") not in {"manual_plane", "confirmed_merge"}:
            raise ValueError("Unknown acceptance mode")
        if self.project.get("acceptance") == "confirmed_merge":
            owners = self.project.get("allowed_merger_ids")
            if not isinstance(owners, list) or not owners or any(
                    type(owner) is not int or owner <= 0 for owner in owners):
                raise ValueError("allowed_merger_ids must be a nonempty list of positive integers")
        if type(self.project.get("remote_self_check", False)) is not bool:
            raise ValueError("remote_self_check must be Boolean")
        for field in ("allowed_exports", "denied_exports"):
            strings(self.project.get(field, []))
        self.path = self.root / ".agents/workflow.sqlite3"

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
        version = plan["version"]
        key = plan["id"]
        if confirmation != f"{key}@{version}" or not actor.strip():
            raise ValueError("Explicit approval must name the exact plan and version")
        tasks = plan["tasks"]
        if not isinstance(tasks, list) or not tasks or len(tasks) != len(set(tasks)):
            raise ValueError("Plan requires distinct task identifiers")
        task_digests = plan["task_digests"]
        if set(task_digests) != set(tasks) or not all(re.fullmatch(r"[0-9a-f]{64}", value)
                                                     for value in task_digests.values()):
            raise ValueError("An exact task digest is required for every task")
        record = {"plan": plan, "digest": fingerprint(plan), "approved_by": actor,
                  "project_digest": fingerprint(self.project)}
        with self.state() as entries:
            name = f"plan:{confirmation}"
            if name in entries and any(entries[name][field] != record[field]
                                       for field in ("digest", "project_digest")):
                raise ValueError("The approved version is immutable")
            return entries.setdefault(name, record)

    def start(self, task, actor, revision, request_id, role="developer"):
        validate_task(task)
        if not actor.strip() or not request_id.strip():
            raise ValueError("Actor and request ID are required")
        if role not in {"developer", "tester", "planner"}:
            raise ValueError("Unknown role")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
            raise ValueError("Expected a full commit SHA")
        mode = task.get("mode", self.project.get("default_mode", "local"))
        if mode != "local":
            raise ValueError("Distributed and remote starts require the network workflow")
        key = task["id"]
        with self.state() as entries:
            plan = entries.get(f"plan:{task['plan']}@{task['version']}")
            if (not plan or plan["project_digest"] != fingerprint(self.project)
                    or plan["plan"]["task_digests"].get(key) != fingerprint(task)):
                raise ValueError("Task or project differs from the approved plan version")
            for dependency in task.get("depends_on", []):
                if entries.get("task:"+dependency, {}).get("state") != "accepted":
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
                recipient = payload["recipient"]
                if not recipient.strip() or recipient == actor:
                    raise ValueError("Expected another recipient")
                details["recipient"] = recipient
                details["developer"] = run["developer"]
            if action in {"finish", "transfer"}:
                revision = payload["revision"]
                if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
                    raise ValueError("Expected a full commit SHA")
                details["revision"] = revision
            if action == "finish":
                reviewer = payload["reviewer"]
                if revision != payload["verified_revision"]:
                    raise ValueError("Verification must match the result revision")
                if not reviewer.strip() or payload.get("passed") is not True:
                    raise ValueError("Passing verification is required")
                if run["role"] == "tester" and reviewer != actor:
                    raise ValueError("Result must be verified by the active tester")
                if reviewer == run["developer"] and run["mode"] != "remote":
                    raise ValueError("Independent verification is required")
                self.check_exports(task, payload.get("exports", []))
                details["verification"] = "self" if reviewer == run["developer"] else "independent"
                details["reviewer"] = reviewer
            event = {**details, "event": action, "run": run_id, "actor": actor,
                     "task_digest": run["task_digest"], "summary": payload["summary"]}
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

    def accept(self, task, actor, decision, confirmation):
        if self.project.get("acceptance", "manual_plane") != "manual_plane":
            raise ValueError("Project acceptance must be verified by the network workflow")
        if decision not in {"accepted", "returned"} or not actor.strip():
            raise ValueError("Explicit human decision required")
        with self.state() as entries:
            item = entries.get("task:"+task["id"])
            if not item or item["state"] != "review":
                raise ValueError("Task is not awaiting a decision")
            current = item["events"][-1]
            if confirmation != current["revision"] or current["task_digest"] != fingerprint(task):
                raise ValueError("Decision must confirm the exact reviewed revision and task")
            event = {"event": decision, "actor": actor, "revision": confirmation}
            item["events"].append(event)
            item["state"] = decision
            return event
