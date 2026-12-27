import argparse
import json
import re
import sqlite3
import subprocess
from pathlib import Path, PurePosixPath

import yaml

from .core import Workflow, fingerprint, load, required, validate_plan, validate_network_project
from adapters.gitea import sha


def validate_network_args(args, project):
    required(vars(args), "actor")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", args.actor):
        raise ValueError("Invalid actor")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.request_id):
        raise ValueError("Invalid request_id")
    sha(args.revision)
    if args.action in ("stop", "finish", "transfer"):
        required(vars(args), "run")
    if args.action == "transfer":
        recipient = required(vars(args), "recipient")
        if recipient == args.actor or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", recipient):
            raise ValueError("Invalid recipient")
    if args.action == "finish":
        sha(required(vars(args), "checked_revision"))
    if args.pr is not None and args.pr < 1:
        raise ValueError("pr must be positive")
    if args.action == "accept" and project.get("acceptance") == "confirmed_merge" and args.pr is None:
        raise ValueError("confirmed_merge requires pr")
    paths = ["approval", "task"]
    if args.action in ("transfer", "finish"):
        paths.append("result")
    for field in paths:
        path = required(vars(args), field)
        candidate = PurePosixPath(path)
        if (candidate.is_absolute() or not candidate.parts or ".." in candidate.parts
                or not re.fullmatch(r"[\w./-]+", path)):
            raise ValueError(f"Expected repository-relative path for {field}")
    validate_network_project(project)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate")
    validate.add_argument("task", nargs="?")
    approve = commands.add_parser("approve")
    approve.add_argument("plan")
    approve.add_argument("--actor", required=True)
    approve.add_argument("--revision")
    commands.add_parser("status")
    from .auto_accept import configure as configure_auto_accept
    configure_auto_accept(commands.add_parser("auto-accept"))
    network = commands.add_parser("network")
    network.add_argument("action", choices=("publish", "start", "transfer", "finish", "stop", "accept", "return"))
    network.add_argument("task")
    network.add_argument("--approval", required=True)
    network.add_argument("--actor", required=True)
    network.add_argument("--revision", required=True)
    network.add_argument("--request-id", required=True)
    network.add_argument("--run")
    network.add_argument("--recipient")
    network.add_argument("--result")
    network.add_argument("--checked-revision")
    network.add_argument("--pr", type=int)
    network.add_argument("--client", choices=("codex", "opencode"))
    network.add_argument("--role", choices=("planner", "developer", "tester"))
    for name in ("start", "transfer", "finish", "stop", "accept"):
        action = commands.add_parser(name)
        action.add_argument("task")
        if name in ("transfer", "finish", "stop"):
            action.add_argument("result")
            action.add_argument("--run", required=True)
        if name == "start":
            action.add_argument("--role", choices=("developer", "tester", "planner"), default="developer")
            action.add_argument("--revision", required=True)
            action.add_argument("--request-id", required=True)
        if name == "accept":
            action.add_argument("--decision", choices=("accepted", "returned"), required=True)
        action.add_argument("--actor", required=True)
    for name in ("approve", "accept"):
        commands.choices[name].add_argument("--confirm", required=True)
    args = parser.parse_args()
    try:
        if args.command == "auto-accept":
            from .auto_accept import run
            print(json.dumps(run(args), ensure_ascii=False))
            return
        workflow = Workflow(args.root)
        if args.command == "network":
            from .network import run
            validate_network_args(args, workflow.project)
            print(json.dumps(run(args), ensure_ascii=False))
            return
        if args.command == "status":
            result = workflow.status()
        elif args.command == "validate":
            task = load(args.task) if args.task else None
            workflow.validate(task)
            result = {"profile": workflow.project["profile"], "valid": True}
            if args.task:
                result["task_digest"] = fingerprint(task)
        elif args.command == "approve":
            plan = load(args.plan)
            validate_plan(plan)
            required(vars(args), "actor")
            plan_path = args.plan
            if args.revision:
                revision = sha(args.revision)
                plan_path = Path(args.plan).resolve().relative_to(workflow.root).as_posix()
                snapshot = subprocess.check_output(["git", "-C", str(workflow.root), "show",
                                                    f"{revision}:{plan_path}"], encoding="utf-8")
                if yaml.safe_load(snapshot) != plan:
                    raise ValueError("Working plan differs from the approved Git revision")
            result = workflow.approve(plan, args.actor, args.confirm)
            if args.revision:
                result = {"approved_by": result["approved_by"], "confirmation": args.confirm,
                          "revision": revision, "plan": plan_path,
                          "project_digest": result["project_digest"]}
        else:
            task = load(args.task)
            if args.command == "start":
                result = workflow.start(task, args.actor, args.revision, args.request_id, args.role)
            elif args.command == "accept":
                result = workflow.accept(task, args.actor, args.decision, args.confirm)
            else:
                result = workflow.transition(task, args.run, args.actor, args.command, load(args.result))
        print(json.dumps(result, ensure_ascii=False))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.CalledProcessError,
            yaml.YAMLError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
