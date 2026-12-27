"""Drive remote workflow with pinned Git records and Plane."""
import os
import re
from pathlib import PurePosixPath
from uuid import UUID

import yaml

from adapters.gitea import Gitea, RunRef
from adapters.plane import Plane
from adapters.plane import _Anchors
from .core import Workflow, fingerprint, validate_task, strings


def sha(value):
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise ValueError("Full commit SHA required")
    return value


def document(refs, revision, path):
    candidate = PurePosixPath(path)
    if candidate.is_absolute() or ".." in candidate.parts or not re.fullmatch(r"[\w./-]+", path):
        raise ValueError("Repository-relative document path required")
    result = yaml.safe_load(refs._git("show", f"{sha(revision)}:{candidate}"))
    if not isinstance(result, dict):
        raise ValueError("Expected Git YAML mapping")
    return result


def execute(workflow, refs, plane, gitea, args):
    if args.action == "accept" and workflow.project.get("acceptance") == "auto":
        raise ValueError("Use the verified automatic acceptance route")
    branch = workflow.project["repository"]["approval_ref"]
    if not re.fullmatch(r"refs/heads/[\w./-]+", branch):
        raise ValueError("Expected an approval branch")
    tip, actual = refs._git("ls-remote", "--refs", refs.remote, branch).split()
    if actual != branch:
        raise ValueError("Unexpected approval ref")
    refs._git("fetch", "--no-tags", refs.remote, sha(tip))
    approval = document(refs, tip, args.approval)
    pinned = sha(approval["revision"])
    refs._git("merge-base", "--is-ancestor", pinned, tip)
    plan = document(refs, pinned, approval["plan"])
    task = document(refs, pinned, args.task)
    validate_task(task)
    owners = os.environ.get("SIMPLE_PM_OWNER_ACTORS", "").split(",")
    if (approval["confirmation"] != f"{plan['id']}@{plan['version']}" or not approval["approved_by"]
            or approval["approved_by"] not in owners
            or set(strings(plan["tasks"])) != set(plan["task_digests"])
            or plan["task_digests"].get(task["id"]) != fingerprint(task)
            or approval["project_digest"] != fingerprint(workflow.project)
            or (task["plan"], task["version"]) != (plan["id"], plan["version"])):
        raise ValueError("Approval, plan, task or passport mismatch")
    mode = task.get("mode", workflow.project.get("default_mode"))
    if mode not in {"distributed", "remote"}:
        raise ValueError("Expected distributed or remote mode")
    issue = task["plane_item"]
    path = plane.root + f"work-items/{UUID(issue)}/"
    states = {row["id"]: row for row in plane.list("states")}
    item = plane.api.request("GET", path)
    state = states[item["state"]]["name"]
    previous, old = refs.read(task["id"])
    revision = sha(args.revision)
    if args.action == "publish":
        if revision != pinned or state not in {"Draft / Planning", "Needs Clarification", "Approved / Ready"}:
            raise ValueError("Publish requires an approved SHA and an item in planning or ready")
        if old.get("state") in {"active", "transferred", "review", "accepted"}:
            raise ValueError("Cannot republish a live or accepted task; use a new ID")
        plane.links(issue, gitea, pinned, approval["plan"], item["state"])
        plane.links(issue, gitea, tip, args.approval, item["state"])
        if refs.read(task["id"])[0] != previous or plane.api.request("GET", path)["state"] != item["state"]:
            raise ValueError("Task changed during publication")
        plane.sync(issue, "Approved / Ready", environment=mode, client=getattr(args, "client", None),
                   expected_state=item["state"], reason="", role="", verification="")
        return {"plan": args.approval, "version": task["version"], "revision": pinned}
    refs._git("fetch", "--no-tags", refs.remote, revision)
    refs._git("cat-file", "-e", revision + "^{commit}")
    metadata = {"plan_revision": pinned, "task_digest": fingerprint(task), "mode": mode}
    action = args.action
    replay = old.get("request_id") == args.request_id
    prior = old.get("metadata", {})
    author = prior.get("developer", args.actor)
    if action == "start" and old.get("state") in {"stopped", "returned"} and not replay:
        author = args.actor
    metadata["developer"] = author
    role = getattr(args, "role", None) or ("tester" if action == "finish" else
                                          prior.get("role", "developer") if action != "start" else "developer")
    if action == "start" and role == "developer":
        metadata["developer"] = args.actor
    client = getattr(args, "client", None) or prior.get("client")
    metadata.update(role=role, client=client)
    if action == "start" and old.get("state") == "transferred":
        metadata["handoff"] = prior["result"]
        metadata["handoff_revision"] = old["revision"]
    if replay and action == "start" and "handoff" in prior:
        metadata.update(handoff=prior["handoff"], handoff_revision=prior["handoff_revision"])
    source_states = {
        "start": {"Approved / Ready", "In Progress"},
        "transfer": {"In Progress"}, "finish": {"In Progress", "Acceptance Review"},
        "stop": {"In Progress", "Needs Clarification"}, "accept": {"Acceptance Review", "Done"},
        "return": {"In Progress"},
    }
    if replay and (state not in source_states[action] or
                   (action == "finish" and state == "In Progress" and old.get("plane_synced"))):
        raise ValueError("Later Plane decision supersedes this request")
    if (old and old.get("metadata", {}).get("plan_revision") != pinned
            and old["state"] not in {"stopped", "returned"}):
        raise ValueError("Resolve the previous plan version first")
    if action == "start" and not replay:
        transferred = old.get("state") == "transferred"
        expected = {"In Progress"} if transferred else {"Approved / Ready"}
        if old.get("state") == "returned":
            expected.add("In Progress")
        if state not in expected:
            raise ValueError("Plane state does not permit the start")
        if not transferred and revision != task.get("input_revision", pinned):
            raise ValueError("Start must use approved input revision")
        for blocker in plane.api.request("GET", path + "relations/")["blocked_by"]:
            if str(UUID(blocker["project_id"])) != plane.root.rstrip("/").rsplit("/", 1)[-1]:
                raise ValueError("Cross-project blocker must be resolved first")
            row = plane.api.request("GET", plane.root + f"work-items/{UUID(blocker['issue_id'])}/")
            if states[row["state"]]["group"] != "completed":
                raise ValueError("Open Plane dependency")
    if action in {"transfer", "finish", "stop"} and not replay and state != "In Progress":
        raise ValueError("Expected a task in progress")
    if action == "transfer":
        handoff = document(refs, revision, args.result)
        if not handoff["next_step"].strip() or not handoff["summary"].strip():
            raise ValueError("Transfer must name its result and next step")
        workflow.check_exports(task, handoff.get("exports", []))
        metadata["result"] = args.result
    if action == "stop":
        if getattr(args, "result", None):
            reason = document(refs, revision, args.result)
            if not isinstance(reason.get("reason"), str) or not reason["reason"].strip():
                raise ValueError("A stop document must explain the reason")
            workflow.check_exports(task, reason.get("exports", []))
            metadata["result"] = args.result
        else:
            metadata["reason"] = "Executor stopped without specifying a reason"
    if action == "finish":
        result = document(refs, revision, args.result)
        reviewer = result["reviewer"]
        checked = sha(args.checked_revision)
        if result["verified_revision"] != checked or result["passed"] is not True or reviewer != args.actor:
            raise ValueError("Passing verification for checked SHA required")
        refs._git("merge-base", "--is-ancestor", checked, revision)
        if reviewer == author and (mode != "remote" or workflow.project.get("remote_self_check") is not True):
            raise ValueError("Independent verification required")
        workflow.check_exports(task, result.get("exports", []))
        metadata.update(result=args.result, checked_revision=checked,
                        verification="self" if reviewer == author else "independent")
        if getattr(args, "pr", None) is not None:
            if gitea.pull(args.pr)["head"] != checked:
                raise ValueError("PR head must match the checked revision")
            metadata["pr"] = args.pr
    if action in {"accept", "return"}:
        acceptance = workflow.project.get("acceptance", "manual_plane")
        if action == "accept" and acceptance == "confirmed_merge":
            if prior.get("pr") is not None and prior["pr"] != args.pr:
                raise ValueError("Acceptance must use the reviewed PR")
            if state not in {"Acceptance Review", "Done"}:
                raise ValueError("Plane task must await acceptance")
            checked = old.get("metadata", {}).get("checked_revision") if not replay else old["metadata"]["checked_revision"]
            gitea.confirmed_merge(args.pr, checked, workflow.project.get("allowed_merger_ids", []), acceptance)
            metadata.update(checked_revision=checked, pr=args.pr)
        elif state != ("Done" if action == "accept" else "In Progress"):
            raise ValueError("Record the owner decision in Plane first")
        if not replay and old.get("revision") != revision:
            raise ValueError("Decision must match the reviewed result")
    if not replay and action == "start":
        for dependency in task.get("depends_on", []):
            _, dependency_run = refs.read(dependency)
            if dependency_run.get("state") != "accepted":
                raise ValueError(f"Unresolved dependency {dependency}")
            if (dependency in plan["task_digests"]
                    and dependency_run.get("metadata", {}).get("task_digest") != plan["task_digests"][dependency]):
                raise ValueError(f"Dependency {dependency} changed after acceptance")
    destination = {"start": "In Progress", "transfer": "In Progress", "finish": "Acceptance Review",
                   "stop": "Needs Clarification", "accept": "Done", "return": "In Progress"}[action]
    target = next((key for key, row in states.items() if row["name"] == destination), None)
    if target is None:
        raise ValueError(f"Missing Plane state {destination}")
    if replay and state not in {destination, "Approved / Ready", "In Progress", "Acceptance Review"}:
        raise ValueError("Unexpected Plane state during reconciliation")
    record = refs.transition(task["id"], action, args.request_id, args.actor, revision,
                             run=args.run, recipient=args.recipient, metadata=metadata,
                             expected_ref=previous)
    journal_revision, latest_record = refs.read(task["id"])
    if latest_record != record:
        raise ValueError("Remote workflow advanced; reconcile the latest request")
    materials_path = metadata.get("result") if action in {"finish", "transfer", "stop"} else (
        args.task if action == "start" else None)
    link_revision = metadata.get("checked_revision") if metadata.get("pr") else (
        revision if action in {"finish", "transfer", "stop"} else pinned)
    latest = plane.api.request("GET", path)
    if latest["state"] != item["state"]:
        raise ValueError("Plane changed during operation; reconcile before retrying")
    if replay and action == "finish" and state == "In Progress":
        if gitea and gitea.commit_link(journal_revision, "run.json") in _Anchors(latest.get("description_html")).hrefs:
            raise ValueError("Already synchronized result was returned by the owner")
    if replay and action == "start" and state == "Approved / Ready":
        if gitea and gitea.commit_link(journal_revision, "run.json") in _Anchors(latest.get("description_html")).hrefs:
            raise ValueError("Earlier start was superseded by a Plane decision")
    if action == "finish" and metadata.get("pr"):
        plane.links(issue, gitea, revision, materials_path, item["state"])
    plane.sync(issue, destination, gitea=gitea, revision=link_revision, expected_state=item["state"],
               materials_path=None if metadata.get("pr") else materials_path, pr_number=metadata.get("pr"),
               environment=mode, verification=metadata.get("verification", "" if action == "start" else None),
               allow_completed=action == "accept", role=role,
               reason={"transfer": "handoff", "stop": "blocked", "return": "returned"}.get(action, ""),
               client=client, journal_revision=journal_revision,
               run_id=record.get("run") or record.get("previous_run") or record["request_id"])
    if plane.api.request("GET", path)["state"] != target:
        raise ValueError("Plane state not confirmed; retry the same request ID")
    return record


def run(args):
    workflow = Workflow(args.root)
    repo, tracker = workflow.project["repository"], workflow.project["tracker"]
    fields = {
        "SIMPLE_PM_PLANE_URL": tracker["url"],
        "SIMPLE_PM_PLANE_WORKSPACE": tracker["workspace"],
        "SIMPLE_PM_PLANE_PROJECT": tracker["project"],
        "SIMPLE_PM_GITEA_URL": repo["api_url"],
        "SIMPLE_PM_GITEA_REMOTE": repo["url"],
        "SIMPLE_PM_GITEA_REPOSITORY": repo["repository"],
        "SIMPLE_PM_GITEA_APPROVAL_REF": repo["approval_ref"],
    }
    if any(os.environ.get(key) != value for key, value in fields.items()):
        raise ValueError("Project does not match trusted connection settings")
    if args.action in {"accept", "return", "publish"} and args.actor not in os.environ.get(
            "SIMPLE_PM_OWNER_ACTORS", "").split(","):
        raise ValueError("Owner decision requires a trusted reviewer identity")
    return execute(workflow, RunRef(workflow.root, repo["url"]),
                   Plane(tracker["url"], tracker["workspace"], tracker["project"],
                         os.environ["SIMPLE_PM_PLANE_TOKEN"]),
                   Gitea(repo["api_url"], repo["repository"], os.environ["SIMPLE_PM_GITEA_TOKEN"]), args)
