"""Durable acceptance transition for an independently authorized project."""
import hashlib
import json
import sqlite3
from contextlib import closing
from uuid import UUID

from . import handoff


def require(value, message):
    if not value:
        raise ValueError(message)


def state_of(plane, project):
    return {row["id"]: row for row in plane.listing(f"projects/{project}/states/")}


def accept(plane, database, workspace, project, item, version, authorize):
    project, item = str(UUID(project)), str(UUID(item))
    root = f"projects/{project}/"
    path = root + f"work-items/{item}/"
    key = (workspace, project, item)
    with handoff.transaction(database) as conn:
        history = handoff.load(conn, key)
        states = state_of(plane, project)
        card = plane.request("GET", path)
        require(str(UUID(card["id"])) == item and handoff.card_versions(card) == [version], "Unexpected card version")
        done = [row["id"] for row in states.values() if row["name"] == "Done" and row["group"] == "completed"]
        require(len(done) == 1, "A unique completed Done state is required")
        for relation in plane.request("GET", path + "relations/").get("blocked_by", []):
            blocker_project = str(UUID(relation.get("project_id") or project))
            require(blocker_project == project, "Cross-project blockers require explicit review")
            blocker = plane.request("GET", root + f"work-items/{UUID(relation['issue_id'])}/")
            require(states.get(blocker["state"], {}).get("group") == "completed", "A blocking task is open")
        require(card["state"] == done[0] or states.get(card["state"], {}).get("name") == "Acceptance Review",
                "Card is not awaiting acceptance")
        proof = authorize(history, card)
        digest = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
        conn.execute("""CREATE TABLE IF NOT EXISTS auto_acceptance (
            workspace TEXT, project TEXT, item TEXT, version TEXT, proof TEXT, status TEXT,
            PRIMARY KEY(workspace, project, item, version))""")
        row = conn.execute("SELECT proof,status FROM auto_acceptance WHERE workspace=? AND project=? AND item=? AND version=?",
                           (*key, version)).fetchone()
        require(row is None or row[0] == digest, "Conflicting acceptance proof")
        if row and row[1] == "confirmed":
            require(card["state"] == done[0], "Previously accepted card was changed")
            return {"state": "Done", "item": item, "replayed": True}
        if card["state"] != done[0]:
            require(states.get(card["state"], {}).get("name") == "Acceptance Review", "Card is not awaiting acceptance")
        else:
            require(row is not None, "Externally completed card has no acceptance intent")
        if row is None:
            conn.execute("INSERT INTO auto_acceptance VALUES (?,?,?,?,?,?)", (*key, version, digest, "pending"))
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        latest = plane.request("GET", path)
        require(handoff.card_versions(latest) == [version], "Card version changed")
        if latest["state"] != done[0]:
            require(latest["state"] == card["state"], "Card state changed")
            plane.request("PATCH", path, {"state": done[0]})
        confirmed = plane.request("GET", path)
        require(confirmed["state"] == done[0] and handoff.card_versions(confirmed) == [version], "Plane did not confirm Done")
        conn.execute("UPDATE auto_acceptance SET status='confirmed' WHERE workspace=? AND project=? AND item=? AND version=?",
                     (*key, version))
    return {"state": "Done", "item": item, "replayed": False}



def dispatch_next(plane, database, workspace, project, source_item, version, candidates, client, revision, resume_candidates=(), expected_external_ids=None):
    """Reserve exactly one continuation per accepted source, then use native handoff.start."""
    from uuid import NAMESPACE_URL, uuid5

    key = (workspace, str(UUID(project)), str(UUID(source_item)), version)
    with handoff.transaction(database) as conn:
        prior = conn.execute("SELECT status FROM auto_acceptance WHERE workspace=? AND project=? AND item=? AND version=?", key).fetchone()
        require(prior and prior[0] == "confirmed", "Continuation requires confirmed acceptance")
        source = plane.request("GET", f"projects/{project}/work-items/{source_item}/")
        source_states = state_of(plane, project)
        require(handoff.card_versions(source) == [version] and source_states.get(source["state"], {}).get("name") == "Done",
                "Accepted source is no longer Done")
        conn.execute("""CREATE TABLE IF NOT EXISTS auto_dispatch (
            workspace TEXT, project TEXT, item TEXT, version TEXT, target TEXT, request_id TEXT,
            revision TEXT, client TEXT, status TEXT, PRIMARY KEY(workspace,project,item,version))""")
        row = conn.execute("SELECT target,request_id,revision,client,status FROM auto_dispatch "
                           "WHERE workspace=? AND project=? AND item=? AND version=?", key).fetchone()
        if row:
            target, request_id, reserved_revision, reserved_client, status = row
            require(reserved_client == client, "Dispatch client differs from reservation")
            if status == "confirmed":
                return {"plane_item": target, "request_id": request_id, "replayed": True}
            require(target in candidates or target in resume_candidates, "Reserved continuation is no longer available")
            revision = reserved_revision
        else:
            if not candidates:
                return None
            target = str(UUID(candidates[0]))
            request_id = str(uuid5(NAMESPACE_URL, ":".join((*key, target))))
            conn.execute("INSERT INTO auto_dispatch VALUES (?,?,?,?,?,?,?,?,?)",
                         (*key, target, request_id, revision, client, "pending"))
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        card_path = f"projects/{project}/work-items/{target}/"
        card = plane.request("GET", card_path)
        require(handoff.card_versions(card) == [version] and card.get("external_source") == "my-plane-plan"
                and expected_external_ids and card.get("external_id") == expected_external_ids.get(target),
                "Continuation identity or version changed")
        states = state_of(plane, project)
        for relation in plane.request("GET", card_path + "relations/").get("blocked_by", []):
            blocker_project = str(UUID(relation.get("project_id") or project))
            require(blocker_project == project, "Cross-project continuation blocker")
            blocker = plane.request("GET", f"projects/{project}/work-items/{UUID(relation['issue_id'])}/")
            require(states.get(blocker["state"], {}).get("group") == "completed", "Continuation blocker is open")
        card_state = states.get(card["state"], {}).get("name")
        if card_state == "Backlog":
            ready = [state["id"] for state in states.values() if state["name"] == "Approved / Ready"]
            require(len(ready) == 1, "No unique Ready state")
            handoff.managed_status_change(conn, (workspace, project, target), card, "Approved / Ready")
            plane.request("PATCH", card_path, {"state": ready[0]})
            require(plane.request("GET", card_path)["state"] == ready[0], "Ready transition not confirmed")
        result = handoff.operate(conn, (workspace, project, target), plane, client, {
            "action": "start", "request_id": request_id, "revision": revision, "version": version, "role": "developer"
        })
        conn.execute("UPDATE auto_dispatch SET status='confirmed' WHERE workspace=? AND project=? AND item=? AND version=?", key)
    return {"plane_item": target, "request_id": request_id, "run_id": result["run_id"], "replayed": False}



def validate_policy(policy, passport, trusted_owners):
    """Validate a policy already read from a trusted operator-controlled location."""
    from .core import fingerprint
    require(passport.get("acceptance") == policy.get("acceptance") == "auto", "Automatic acceptance is not enabled")
    require(policy["owner"] in trusted_owners and policy["project_digest"] == fingerprint(passport), "Untrusted owner or passport")
    tracker, repository = passport["tracker"], passport["repository"]
    require(policy["repository"] == repository["url"] and policy["project"] == tracker["project"]
            and policy["plane_url"] == tracker["url"] and policy["workspace"] == tracker["workspace"]
            and policy["identifier"] == passport["id"], "Policy scope differs from project")
    require(policy["target_ref"] == "refs/heads/main", "Expected the main target")
    require(bool(policy["reviewers"]) and bool(policy["developers"]) and bool(policy["merger_ids"]), "Incomplete acceptance authority")
    require(all(type(value) is int and value > 0 for value in policy["merger_ids"]), "Invalid merger identities")
    return policy


def verify_signature(body, signature, signer, allowed, namespace):
    import subprocess
    from pathlib import Path
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as directory:
        path = Path(directory) / "detached.sig"
        path.write_bytes(signature)
        result = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", signer,
                                 "-n", namespace, "-s", str(path)], input=body, capture_output=True)
    require(result.returncode == 0, "Trusted signature required")


def verify_finished_qa(history, qa):
    starts = [entry for entry in history if entry["action"] == "start"]
    require(bool(starts) and history[-1]["action"] == "finish", "A finished QA handoff is required")
    start, finish = starts[-1], history[-1]
    require(start["run_id"] == qa["run_id"] and start["version"] == qa["run_version"]
            and finish["version"] == qa["run_version"] and finish["revision"] == qa["checked_revision"]
            and start["role"].casefold() in {"tester", "тестировщик"}
            and finish["client"] == start["client"] and "PASS" in finish.get("result", "").upper(),
            "QA run, role, result or checked SHA differs from the finished handoff")
    return starts, start


def authorize_run(history, qa, policy, signed_attestation=False):
    starts, start = verify_finished_qa(history, qa)
    developer, reviewer = qa["developer"], qa["reviewer"]
    require(developer != reviewer and developer in policy["developers"] and reviewer in policy["reviewers"],
            "Independent trusted QA identities are required")
    require(start["client"] in policy["reviewers"][reviewer], "Review identity differs from tester client")
    development = [entry for entry in starts[:-1] if entry["role"].casefold() in {"developer", "разработчик"}]
    require(bool(development) and development[-1]["client"] in policy["developers"][developer]
            and (development[-1]["client"] != start["client"] or signed_attestation),
            "Same-client QA requires an independently verified QA signature")


def verify_merge(gitea, refs, policy, pr, checked, allow_merge):
    record = gitea._pull_record(pr)
    require(record["base"]["ref"] == "main" and record["base"]["repo"]["full_name"] ==
            policy["repository"].split("/", 3)[3].removesuffix(".git"), "PR base differs from trusted main")
    require(record["head"]["sha"] == checked, "PR head changed since QA")
    if record.get("merged") is not True:
        require(record.get("state") == "open", "Unmerged PR is not open")
        require(allow_merge and policy.get("merge") is True, "PR merge is not authorized")
        actor = gitea.api.request("GET", "/api/v1/user")
        require(actor.get("id") in policy["merger_ids"], "Authenticated Gitea user cannot merge")
        gitea.api.request("POST", f"{gitea.path}/pulls/{pr}/merge", {"Do": "merge", "head_commit_id": checked})
    result = gitea.confirmed_merge(pr, checked, policy["merger_ids"], "confirmed_merge")
    require(result["merged"], "PR merge did not complete")
    refs._git("fetch", "--no-tags", refs.remote, "refs/heads/main")
    refs._git("merge-base", "--is-ancestor", checked, "FETCH_HEAD")
    return result


def external_file(root, variable):
    import os
    from pathlib import Path
    raw = Path(os.environ[variable])
    require(raw.is_absolute() and raw.is_file(), "Trust file must be absolute")
    require(not raw.is_symlink(), "Linked trust configuration")
    resolved = raw.resolve(strict=True)
    require(not resolved.is_relative_to(root), "Trust configuration must be outside the checkout")
    for part in (raw, *raw.parents):
        require(not part.is_symlink() and not getattr(part.lstat(), "st_file_attributes", 0) & 0x400,
                "Linked trust configuration")
    return resolved


def validate_receipt(task, report, qa, refs, protocol):
    from .core import fingerprint
    require(report["task"] == task["id"] and report["reviewer"] == qa["reviewer"]
            and report["task_digest"] == fingerprint(task) and fingerprint(report) == qa["report_digest"]
            and report["verified_revision"] == qa["checked_revision"] and report["passed"] is True,
            "QA report is not a passing exact task result")
    checks = task.get("checks", {})
    require(isinstance(checks, dict) and bool(checks) and set(report["checks"]) == set(checks), "QA coverage differs from plan")
    from pathlib import PurePosixPath
    for check in report["checks"].values():
        require(check["passed"] is True and check["verified_revision"] == qa["checked_revision"], "A QA criterion did not pass")
        path = PurePosixPath(check["evidence"])
        require(not path.is_absolute() and ".." not in path.parts and bool(path.parts), "Invalid committed evidence path")
        reference = f"{protocol}:{path}"
        require(refs._git("cat-file", "-t", reference) == "blob" and int(refs._git("cat-file", "-s", reference)) > 0,
                "Missing committed QA evidence")


def run(args):
    """Standalone operator route; no integration-specific package or service is needed."""
    import os
    from pathlib import Path
    from .core import Workflow, fingerprint, validate_task
    from .network import document, sha
    from .plane_client import Plane, token_for, state_directory, digest
    from adapters.gitea import Gitea, RunRef

    root = Path(args.root).resolve()
    workflow = Workflow(root)
    passport = workflow.project
    trusted_owners = {owner for owner in os.environ.get("SIMPLE_PM_OWNER_ACTORS", "").split(",") if owner}
    policy_body = external_file(root, "SIMPLE_PM_AUTO_POLICY").read_bytes()
    policy = validate_policy(json.loads(policy_body), passport, trusted_owners)
    if os.environ.get("SIMPLE_PM_AUTO_POLICY_SIGNATURE"):
        verify_signature(policy_body, external_file(root, "SIMPLE_PM_AUTO_POLICY_SIGNATURE").read_bytes(),
                         policy["owner"], external_file(root, "SIMPLE_PM_AUTO_OWNER_SIGNERS"), "simple-pm-auto-policy")
    tracker, repository = passport["tracker"], passport["repository"]
    refs = RunRef(root, repository["url"])
    require(refs._git("config", "--local", "--no-includes", "--get-all", "remote.origin.url") == repository["url"],
            "Current Git origin differs from policy")
    revision = sha(policy["plan_revision"])
    refs._git("fetch", "--no-tags", refs.remote, revision)
    plan = document(refs, revision, policy["plan_path"])
    require(f"{plan['id']}@{plan['version']}" == policy["confirmation"], "Policy plan revision changed")
    require(set(plan["tasks"]) == set(plan["task_paths"]) == set(plan["task_digests"]), "Incomplete plan registration")
    tasks = {key: document(refs, revision, plan["task_paths"][key]) for key in plan["tasks"]}
    for key, task in tasks.items():
        validate_task(task)
        require(task["id"] == key and task["plan"] == plan["id"] and task["version"] == plan["version"]
                and fingerprint(task) == plan["task_digests"][key], "Task identity or digest differs from pinned plan")
    task = tasks[args.task]
    item = str(UUID(task["plane_item"]))
    protocol, checked = sha(args.protocol), sha(args.checked_revision)
    require(protocol != checked, "QA protocol requires its own committed revision")
    for commit in (protocol, checked):
        refs._git("fetch", "--no-tags", refs.remote, commit)
    refs._git("merge-base", "--is-ancestor", checked, protocol)
    from pathlib import PurePosixPath
    def git_blob(path):
        path = PurePosixPath(path)
        require(not path.is_absolute() and ".." not in path.parts and bool(path.parts), "Expected a repository-relative QA path")
        return refs._git("show", f"{protocol}:{path}").encode()
    body = git_blob(args.qa)
    qa = json.loads(body)
    require(qa["confirmation"] == policy["confirmation"] and qa["repository"] == repository["url"]
            and qa["project"] == tracker["project"] and qa["task"] == task["id"] and qa["plane_item"] == item
            and qa["plan_revision"] == revision and qa["checked_revision"] == checked
            and qa["run_version"] == plan["version"] and qa["outcome"] == "PASS"
            and qa["pr"] == args.pr, "QA attestation scope differs from approved work")
    signed = False
    if args.signature:
        signature = git_blob(args.signature) + b"\n"
        verify_signature(body, signature, qa["reviewer"], external_file(root, "SIMPLE_PM_AUTO_QA_SIGNERS"), "simple-pm-auto-qa")
        signed = True
    report = document(refs, protocol, qa["report"])
    validate_receipt(task, report, qa, refs, protocol)
    plane = Plane(tracker["workspace"], token_for(args.client, origin=tracker["url"]), origin=tracker["url"])
    display = policy.get("display_name", repository["repository"])
    matching = [row for row in plane.listing("projects/") if row.get("id") == tracker["project"]
                or str(row.get("identifier", "")).casefold() == passport["id"].casefold()
                or str(row.get("name", "")).casefold() in {display.casefold(), repository["repository"].casefold()}]
    require(len(matching) == 1 and matching[0]["id"] == tracker["project"]
            and matching[0]["identifier"] == passport["id"] and matching[0]["name"] == display, "Live project differs from trusted policy")
    gitea = Gitea(repository["api_url"], repository["repository"], os.environ["SIMPLE_PM_GITEA_TOKEN"])
    project = tracker["project"]
    def authorize(history, card):
        require(card.get("external_source") == "my-plane-plan" and
                card.get("external_id") == digest([plan["id"], "task", task["id"]]), "Card does not belong to the pinned task")
        states = state_of(plane, project)
        for dependency in task.get("depends_on", []):
            blocker = plane.request("GET", f"projects/{project}/work-items/{UUID(tasks[dependency]['plane_item'])}/")
            require(states.get(blocker["state"], {}).get("group") == "completed", "A pinned Git dependency is open")
        authorize_run(history, qa, policy, signed_attestation=signed)
        verify_merge(gitea, refs, policy, args.pr, checked, args.merge)
        return {"policy": fingerprint(policy), "qa": fingerprint(qa), "protocol": protocol, "checked": checked, "pr": args.pr}
    database = state_directory(tracker["url"]) / "handoff.sqlite3"
    result = accept(plane, database, tracker["workspace"], project, item, plan["version"], authorize)
    if args.continue_queue:
        states = state_of(plane, project)
        cards = {row["id"]: row for row in plane.listing(f"projects/{project}/work-items/")}
        ready, resumable = [], []
        for key in plan["tasks"]:
            candidate = tasks[key]
            row = cards.get(candidate["plane_item"])
            dependencies = [cards.get(tasks[dep]["plane_item"]) for dep in candidate.get("depends_on", [])]
            if not row or not all(dep and states.get(dep["state"], {}).get("group") == "completed" for dep in dependencies):
                continue
            name = states.get(row["state"], {}).get("name")
            if name in {"Backlog", "Approved / Ready"}:
                ready.append({"task": key, "plane_item": candidate["plane_item"]})
            elif name == "In Progress":
                resumable.append(candidate["plane_item"])
        result["ready"] = ready
        dispatch = policy.get("dispatch", {})
        if dispatch.get("enabled") is True and not args.dispatch_dry_run:
            require(dispatch.get("client") == args.client, "Dispatch client is not authorized")
            head = refs._git("ls-remote", "--refs", refs.remote, "refs/heads/main").split()
            require(len(head) == 2 and head[1] == "refs/heads/main", "Cannot confirm main")
            result["dispatch"] = dispatch_next(plane, database, tracker["workspace"], project, item,
                plan["version"], [entry["plane_item"] for entry in ready], args.client, sha(head[0]),
                resumable, {entry["plane_item"]: digest([plan["id"], "task", key]) for key, entry in tasks.items()})
    return result


def configure(parser):
    parser.add_argument("--task", required=True)
    parser.add_argument("--protocol", required=True)
    parser.add_argument("--checked-revision", required=True)
    parser.add_argument("--qa", required=True)
    parser.add_argument("--signature")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--merge", action="store_true")
    parser.add_argument("--continue", dest="continue_queue", action="store_true")
    parser.add_argument("--dispatch-dry-run", action="store_true")
    parser.add_argument("--client", choices=("codex", "opencode"), default="codex")
