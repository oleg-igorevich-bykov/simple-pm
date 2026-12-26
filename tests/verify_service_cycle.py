"""Opt-in ENV-01 service cycle on a dedicated clone, with in-memory QA credentials."""
from collections import Counter
from pathlib import Path
import re
from secrets import token_hex
import subprocess
import sys
import time

from adapters.plane import Plane
from simple_pm.delivery import Delivery
from simple_pm.instructions import Instructions
from simple_pm.journal import Journal, _git, _text
from simple_pm.lifecycle import trusted_repositories
from simple_pm.transports import Transport, git_session
from simple_pm.worktrees import Worktrees
from verify_service_load import BASE, FLAGS, batch, command, require, save, service

ROLES = dict(planner="planner", peer="reviewer", dev="developer", qa="tester", bot="automation")
SOURCES = ("def total(a, b): return b", "def total(a, b): return a + b")
FILE = "cycle_total.py"


def verify_sum(root, revision, expected):
    """Run only the two exact programs generated for this experiment."""
    source = _text(root, "show", revision + ":" + FILE)
    require(source in SOURCES, "Unexpected source in the test branch")
    scope = {"__builtins__": {}}
    exec(source, scope)
    actual = scope["total"](1, 2)
    require(actual == expected, "Unexpected QA result")
    return str(actual)


def run(root, settings, run_id):
    root = Path(root).resolve(strict=True)
    require(re.fullmatch(r"[a-zA-Z0-9_-]{6,24}", run_id), "Use a unique run ID")
    require(root.is_relative_to(BASE / "reports") and (root / ".git").is_dir(), "Expected dedicated reports clone")
    require(not settings.get("SIMPLE_PM_PLANE_ITEM"), "Expected a new managed card")
    task = "CYCLE-" + run_id
    branch = "spm/" + task
    title = f"[{task}] Synthetic sum"
    folder = BASE / "reports" / "service-cycle" / run_id
    folder.mkdir(parents=True, exist_ok=False)
    people = {key: dict(token=token_hex(32), user="synthetic-" + key, agent="agent-" + key,
                        session=run_id + "-" + key, tasks=[task], roles=[role, "read"], settings=settings)
              for key, role in ROLES.items()}
    roles = {p["agent"]: p["roles"] for p in people.values()}
    journal = Journal(root, task, "origin")
    transport = Transport(journal, settings)
    repositories = trusted_repositories(settings)
    repository = settings["SIMPLE_PM_GITEA_REPOSITORY"]
    gitea = repositories[repository]
    trees = Worktrees(root, task)
    actor = people["dev"]["agent"]
    report = dict(task=task, branch=branch, roles=ROLES, commands=[], service={},
                  auxiliary=["Worktrees", "Transport.git.push (PR branch)", "Transport.gitea.pr",
                             "Instructions", "Gitea and Plane readback"])
    state = folder / "state.json"

    def stage(name):
        report["stage"] = name
        save(state, report)

    stage("preflight")
    with git_session(journal, settings):
        require(not journal.head(), "Task journal already exists")
        require(not _text(root, "status", "--porcelain"), "Expected a clean clone")
        require(_text(root, "branch", "--show-current") == "main", "Expected the main branch")
        require(not _text(root, "ls-remote", "--refs", "origin", journal.remote_ref, "refs/heads/" + branch),
                "Task or pull branch exists")
        main = _text(root, "rev-parse", "HEAD")
        require(_text(root, "ls-remote", "--refs", "origin", "refs/heads/main").split()[0] == main,
                "Expected current main")
        report["main"] = main
        with service(root, people, report["service"]) as (proc, replies):
            def ask(key, action, operation, **data):
                request = command(people, key, task, task + "-" + operation, action, **data)
                _, reply, elapsed = next(batch(proc, replies, [request], time.monotonic()))
                if action != "status":
                    report["commands"].append(dict(actor=key, action=action, operation=operation,
                                                   elapsed=elapsed["seconds"], ok=reply["ok"]))
                require(reply["ok"], f"{operation}: {reply.get('error')}")
                result = reply["result"]
                if action != "status":
                    report["commands"][-1].update(kind=result["kind"], event=result["event_id"])
                    save(state, report)
                return result

            def drain(label):
                stage("delivery-" + label)
                deadline = time.monotonic() + 240
                while True:
                    status = ask("bot", "status", "read-" + label)
                    pending = status["pending"]
                    if not pending:
                        return status
                    require(all(p["status"] not in ("blocked", "local") for p in pending),
                            f"Delivery blocked during {label}")
                    remaining = deadline - time.monotonic()
                    require(remaining > 0, f"Delivery timeout during {label}")
                    time.sleep(min(3, remaining))

            def develop(point, source, result, previous=None, finding=None):
                stage("worktree-" + point)
                # A short-lived owned executor releases its lease by exiting.
                with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read()"],
                                      cwd=root, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, creationflags=FLAGS) as owner:
                    try:
                        run = trees.enter([point], actor, pid=owner.pid)
                        path = Path(run["path"])
                        require(path.resolve().parent == root / ".worktree", "Unexpected owner directory")
                        if previous:
                            _git(path, "merge", "--ff-only", previous)
                            require(_text(path, "show", "HEAD:" + FILE) == SOURCES[0], "Unexpected correction base")
                        else:
                            require(not (path / FILE).exists() and not (path / FILE).is_symlink(), "File exists")
                        (path / FILE).write_text(source + "\n", encoding="utf-8")
                        event = ask("dev", "complete", "complete-" + point, point=point, run_id=run["run_id"],
                                    files=[FILE], result=result, next_step="Independent check of total(1, 2)",
                                    finding=finding)
                        revision = event["data"]["revision"]
                        require(_text(path, "rev-parse", "HEAD") == revision and
                                _text(path, "rev-parse", "HEAD^") == (previous or main), "Wrong managed commit")
                        require(trees.finish(point, actor, run["run_id"])["sha"] == revision, "Unregistered commit")
                    finally:
                        owner.stdin.close()
                        owner.wait(timeout=10)
                require(owner.returncode == 0, "Executor failed")
                report[point] = dict(revision=revision, branch=run["branch"], run_id=run["run_id"])
                status = drain(point)
                require(status["completed"][point]["revision"] == revision, "Stale committed revision")
                # A separate PR branch advances through both point revisions without moving leased heads.
                transport.send("git.push", dict(ref="refs/heads/" + branch, revision=revision))
                return revision

            def handoff(revision, key):
                ask("dev", "link", "link-" + key, pull="app", number=number, revision=revision,
                    environment="Isolated Python fixture", commands=["total(1, 2)"],
                    constraints="Synthetic addition", evidence=gitea.commit_link(revision, FILE))

            stage("proposal")
            ask("planner", "propose", "plan", version="v1", instruction_required=True,
                criteria={"C": dict(expected="3", check="Call total(1, 2)", evidence="Computed sum")},
                points={"P": dict(title="Add two numbers", criteria=["C"], depends_on=[], code=True)},
                pulls={"app": dict(repository=repository, base="main", points=["P"])})
            ask("peer", "review", "approve", version="v1", decision="approved", reason="Measurable sum")
            drain("review")
            initial = develop("P", SOURCES[0], "Initial addition")
            stage("open-pr")
            number = transport.send("gitea.pr", dict(head=branch, base="main", revision=initial, title=title))["number"]
            report["pr"] = number
            handoff(initial, "first")
            failed = dict(state="failed", problem="First argument missing", expected="3",
                          actual=verify_sum(root, initial, 2), reproduce="total(1, 2)",
                          evidence=gitea.commit_link(initial, FILE))
            finding = ask("qa", "report", "reject", pull="app", revision=initial, results={"C": failed})
            require(finding["data"]["outcome"] == "failed", "Defect missed")
            drain("rejection")
            fixed = develop("fix", SOURCES[1], "Add the first operand", initial, finding["event_id"])
            handoff(fixed, "fixed")
            passed = dict(state="passed", actual=verify_sum(root, fixed, 3), evidence=gitea.commit_link(fixed, FILE))
            final = ask("qa", "report", "pass", pull="app", revision=fixed, results={"C": passed})
            require(final["data"]["outcome"] == "passed" and final["data"]["previous"] == finding["event_id"],
                    "Missing recheck")
            accepted = ask("bot", "accept", "accept")
            require(accepted["data"]["decision"] == "accepted" and accepted["data"]["automatic"]
                    and accepted["data"]["verified"][0]["revision"] == fixed, "Invalid acceptance")
            drain("acceptance")
            stage("instruction")
            instructions = Instructions(journal, roles, repositories)
            draft = instructions.prepare(actor, "v1", [{"criterion": "C", "report_id": final["event_id"]}])
            args = draft["event_id"], draft["data"]["sha256"]
            instructions.review(people["peer"]["agent"], *args, {}, True, "Checked the synthetic example")
            document = instructions.publish(actor, *args)["data"]
            report["instruction"] = document["materials_path"]
            closed = ask("bot", "close", "close")
            require(closed["data"]["instruction_sha"] == document["materials_sha"], "Instruction mismatch")
            result = drain("closed")
            require(result["closed"] and result["decision"]["event_id"] == accepted["event_id"],
                    "Incorrect final service status")
        stage("readback")
        verify_external(journal, settings, report, gitea, main, document)
        stage("cleanup")
        for point in ("P", "fix"):
            removed = trees.remove(point, actor, report[point]["run_id"])["removed"]
            require(not Path(removed).exists(), "Worktree still present")
            report[point]["removed"] = True
            save(state, report)
        require(_text(root, "rev-parse", "HEAD") == main and not _text(root, "status", "--porcelain"),
                "Main checkout changed")
        stage("close-fixture-pr")
        pull = gitea._pull_record(number)
        require(pull["title"] == title and pull["head"]["sha"] == fixed and pull["head"]["ref"] == branch
                and pull["head"]["repo"]["full_name"] == repository and pull["base"]["ref"] == "main"
                and pull["state"] == "open" and pull["merged"] is False, "Fixture PR changed before cleanup")
        gitea.close_fixture_pull(number)
        report["pull_closed"] = True
    stage("verified")
    return report


def verify_external(journal, settings, report, gitea, main, document):
    root = journal.root
    events = journal.events()
    deliveries = Delivery(journal)._requests(events)
    require(not Delivery(journal).pending(requests=deliveries), "Delivery remains queued")
    require(journal.published(), "Final remote journal differs")
    require(all(e["actor"] == "agent-" + entry["actor"] for entry in report["commands"]
                for e in [next(e for e in events if e["event_id"] == entry["event"])]),
            "Wrong identity in persisted decision")
    require(len([e for e in events if e["kind"] == "plan.reviewed"]) == 1, "Unexpected plan approval")
    commits = [e["data"] for e in events if e["kind"] == "point.commit.requested"]
    require([e["revision"] for e in commits] == [report[p]["revision"] for p in ("P", "fix")],
            "Expected two managed commits")
    remote = {ref: rev for rev, ref in (line.split() for line in _text(
        root, "ls-remote", "--refs", "origin", journal.remote_ref,
        *["refs/heads/" + name for name in ("main", "task", report["branch"], report["P"]["branch"],
                                             report["fix"]["branch"])]).splitlines())}
    require(remote["refs/heads/main"] == main and remote[journal.remote_ref] == journal.head(), "Remote changed")
    for point in ("P", "fix"):
        data = report[point]
        require(remote["refs/heads/" + data["branch"]] == data["revision"], "Remote revision mismatch")
    head = report["fix"]["revision"]
    pull = gitea._pull_record(report["pr"])
    require(pull["head"]["ref"] == report["branch"] and pull["head"]["sha"] == head
            and pull["base"]["ref"] == "main" and pull["state"] == "open" and pull["merged"] is False
            and remote["refs/heads/" + report["branch"]] == head, "Unexpected PR state")
    task_head = remote["refs/heads/task"]
    _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", "origin", "refs/heads/task")
    for event in events:
        if "materials_sha" in event["data"]:
            _git(root, "merge-base", "--is-ancestor", event["data"]["materials_sha"], task_head)
    requests = [row for row in deliveries.values() if row["operation"] == "plane.sync"]
    instructions = [row for row in deliveries.values() if row["operation"] == "plane.instruction"]
    items = {row["result"]["item"] for row in requests + instructions}
    require(len(requests) == 9 and len(instructions) == len(items) == 1, "Incorrect delivery count")
    plane = Plane(settings["SIMPLE_PM_PLANE_URL"], settings["SIMPLE_PM_PLANE_WORKSPACE"],
                  settings["SIMPLE_PM_PLANE_PROJECT"], settings["SIMPLE_PM_PLANE_TOKEN"])
    item = items.pop()
    marker = f"[simple-pm:{journal.task_id}]"
    require([r["id"] for r in plane.list("work-items") if marker in r.get("name", "")] == [item],
            "Missing or duplicate card")
    card = plane.api.request("GET", plane.root + f"work-items/{item}/")
    states = {r["id"]: r["name"] for r in plane.list("states")}
    require(states[card["state"]] == "Done" and marker in card["description_html"], "Incorrect final card")
    require(instructions[0]["result"]["url"] in card["description_html"]
            and document["materials_sha"] in card["description_html"], "Instruction link missing")
    report.update(item=item, deliveries=dict(Counter(row["operation"] for row in deliveries.values())),
                  plane_states=[row["result"]["state"] for row in requests], pending=0,
                  main_unchanged=True, merged=False, journal=journal.head(), task_head=task_head)
