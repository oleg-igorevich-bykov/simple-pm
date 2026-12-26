"""Explicit ENV-01 S7/S8 fixture. QA supplies its isolated clone and authenticated adapters."""

from pathlib import Path
import time
from unittest.mock import patch

from simple_pm.delivery import Delivery
from simple_pm.instructions import Instructions
from simple_pm.journal import Journal, _git, _text
from simple_pm.lifecycle import Lifecycle
from simple_pm.materials import Materials
from simple_pm.transports import Transport

TASK = "ENV01-S7-20261226"
BRANCH = "spm/env01-s7-20261226"
TITLE = f"[{TASK}] Synthetic addition"
ROLES = {"planner": ["planner"], "peer": ["reviewer"], "dev": ["developer"],
         "qa": ["tester"], "bot": ["automation", "read"]}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def fixture_settings(origin, gitea, plane):
    return {"SIMPLE_PM_GITEA_REMOTE": origin, "SIMPLE_PM_GITEA_URL": gitea.base,
                "SIMPLE_PM_GITEA_REPOSITORY": gitea.repo, "SIMPLE_PM_GITEA_TOKEN": "provided-adapter",
                "SIMPLE_PM_PLANE_URL": plane.api.base, "SIMPLE_PM_PLANE_WORKSPACE": "provided",
                "SIMPLE_PM_PLANE_PROJECT": plane.root.rstrip("/").split("/")[-1],
                "SIMPLE_PM_PLANE_TOKEN": "provided-adapter"}

def run(root, gitea, plane):
    """Use a dedicated disposable clone under the caller's trusted Git session."""
    root = Path(root).resolve()
    origin = _text(root, "remote", "get-url", "origin")
    require(origin in (f"{gitea.base}/{gitea.repo}", f"{gitea.base}/{gitea.repo}.git"),
            "Clone does not match the authorized Gitea repository")
    require(_text(root, "remote", "get-url", "--push", "--all", "origin") == origin,
            "Unexpected push destination")
    require(not _text(root, "status", "--porcelain"), "Expected a clean isolated clone")
    journal = Journal(root, TASK, "origin")
    require(not journal.head() and not _text(root, "ls-remote", "--refs", "origin",
            "refs/heads/" + BRANCH, journal.remote_ref), "Synthetic run already exists")
    main = _text(root, "rev-parse", "origin/main")
    require(_text(root, "ls-remote", "--refs", "origin", "refs/heads/main").split()[0] == main,
            "Base changed")
    task_ref = "refs/heads/task"
    if not _text(root, "ls-remote", "--refs", "origin", task_ref):
        require(not _text(root, "show-ref", "--verify", "--hash", task_ref, allowed=(0, 1, 128)),
                "Unexpected local task history")
        seed = Materials(root, "ENV-01-G").write(
            "README.md", "# ENV-01-G\n\nSynthetic task materials.\n", "ENV-01-G seed")
        _git(root, "push", "--no-follow-tags", "--force-with-lease=refs/heads/task:",
             "--", "origin", seed + ":" + task_ref)
        require(_text(root, "ls-remote", "--refs", "origin", task_ref).split()[0] == seed,
                "Unexpected task branch after initialization")
    _git(root, "switch", "-c", BRANCH, main)
    file = root / "env01_s7_example.py"
    require(not file.exists() and not file.is_symlink(), "Synthetic filename occupied")
    settings = fixture_settings(origin, gitea, plane)
    repositories = {gitea.repo: gitea}

    def workflow():
        return Lifecycle(journal, ROLES, repositories=repositories, plane_item=True)

    def commit(code):
        file.write_text(code, encoding="utf-8")
        _git(root, "add", "--", file.name)
        _git(root, "-c", "user.name=Simple PM", "-c", "user.email=automation@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "--only", "-m", TASK + " synthetic sum", "--", file.name)
        return _text(root, "rev-parse", "HEAD")

    def inspect(revision, expected):
        source = _text(root, "show", revision + ":" + file.name)
        require(source in ("def total(a, b): return b", "def total(a, b): return a + b"),
                "Unexpected synthetic source")
        scope = {"__builtins__": {}}
        exec(source, scope)
        actual = scope["total"](1, 2)
        require(actual == expected, "Unexpected sum")
        return str(actual)

    def link(revision):
        flow.apply("link", "dev", pull="app", number=number, revision=revision,
                   environment="fixture", commands=["total(1, 2)"], constraints="Synthetic isolated repository",
                   evidence=gitea.commit_link(revision, file.name))

    flow = workflow()
    transport = Transport(journal, settings)
    transport._gitea = lambda: gitea
    with patch.object(Transport, "_plane", side_effect=TimeoutError("Synthetic Plane outage")):
        flow.apply("propose", "planner", version="v1", instruction_required=True,
                   criteria={"C": dict(expected="3", check="Вызвать total(1, 2)", evidence="Результат вычисления")},
                   points={"P": dict(title="Сложение двух чисел", criteria=["C"], depends_on=[], code=True)},
                   pulls={"app": dict(repository=gitea.repo, base="main", points=["P"])})
        flow.apply("review", "peer", version="v1", decision="approved", reason="Проверяемый результат")
        initial = commit("def total(a, b): return b\n")
        flow.apply("complete", "dev", point="P", revision=initial, branch=BRANCH,
                   result="Первая версия", next_step="Проверить сумму")
        offline = Delivery(journal, transport)
        offline.process()
        require(all(entry["operation"] == "plane.sync" for entry in offline.pending()), "Initial Git delivery failed")
        number = transport.send("gitea.pr", dict(head=BRANCH, base="main", revision=initial, title=TITLE))["number"]
        link(initial)
        failed = dict(state="failed", problem="Первое слагаемое пропущено", expected="3",
                      actual=inspect(initial, 2), reproduce="total(1, 2)", evidence=gitea.commit_link(initial))
        report = flow.apply("report", "qa", pull="app", revision=initial, results={"C": failed})
        flow = workflow()
        fixed = commit("def total(a, b): return a + b\n")
        flow.apply("complete", "dev", point="fix", finding=report["event_id"], revision=fixed,
                   branch=BRANCH, result="Исправлена сумма", next_step="Повторная проверка")
        offline.process()
        require(all(entry["operation"] == "plane.sync" for entry in offline.pending()), "Correction publication failed")
        link(fixed)
        passed = dict(state="passed", actual=inspect(fixed, 3), evidence=gitea.commit_link(fixed, file.name))
        final = flow.apply("report", "qa", pull="app", revision=fixed, results={"C": passed})
        decision = flow.apply("accept", "bot")
        require(decision["data"]["decision"] == "accepted", "Expected an automatic decision")
    return resume(root, gitea, plane)


def resume(root, gitea, plane):
    """Continue S7/S8 from its accepted synthetic report, including after a worker restart."""
    root = Path(root).resolve()
    origin = _text(root, "remote", "get-url", "origin")
    require(origin in (f"{gitea.base}/{gitea.repo}", f"{gitea.base}/{gitea.repo}.git")
            and _text(root, "remote", "get-url", "--push", "--all", "origin") == origin,
            "Unexpected clone destination")
    require(_text(root, "branch", "--show-current") == BRANCH and not _text(root, "status", "--porcelain"),
            "Expected a clean synthetic branch")
    journal = Journal(root, TASK, "origin")
    require(journal.head(), "No local cycle to resume")
    journal.sync(publish=False)
    events = journal.events()

    def single(kind):
        records = [e for e in events if e["kind"] == kind]
        require(len(records) <= 1, "Conflicting cycle events for " + kind)
        return records[0] if records else None

    accepted = single("acceptance.decided")
    require(accepted and accepted["data"]["decision"] == "accepted", "No accepted revision")
    evidence, = accepted["data"]["verified"]
    fixed, number = evidence["revision"], evidence["number"]
    require(evidence["repository"] == gitea.repo and evidence["base"] == "main" and evidence["pull"] == "app",
            "Unexpected PR target")
    reports = [e for e in events if e["kind"] == "qa.reported"]
    require(len(reports) == 2 and reports[0]["data"]["outcome"] == "failed"
            and reports[-1]["event_id"] == evidence["report"] and reports[-1]["data"]["outcome"] == "passed"
            and reports[-1]["data"]["revision"] == fixed and _text(root, "rev-parse", "HEAD") == fixed,
            "Expected the accepted QA revision in the clone")
    initial = reports[0]["data"]["revision"]
    main = _text(root, "rev-parse", "origin/main")
    record = gitea._pull_record(number)
    require(record["title"] == TITLE and record["head"]["ref"] == BRANCH and record["head"]["sha"] == fixed
            and record["head"]["repo"]["full_name"] == gitea.repo and record["base"]["ref"] == "main"
            and record["state"] == "open" and record["merged"] is False
            and _text(root, "ls-remote", "--refs", "origin", "refs/heads/main").split()[0] == main,
            "Fixture PR or main has changed")
    instructions = Instructions(journal, ROLES, {gitea.repo: gitea})
    steps = [{"criterion": "C", "report_id": evidence["report"]}]
    published = single("instruction.published")
    closed = single("task.completed")
    if not published:
        require(not closed, "Closed without an instruction")
        draft = single("instruction.prepared") or instructions.prepare("dev", "v1", steps)
        require(draft["data"]["steps"] == steps, "Unexpected draft")
        args = draft["event_id"], draft["data"]["sha256"]
        if not single("instruction.reviewed"):
            instructions.review("peer", *args, {}, True, "Пример проверен")
        published = instructions.publish("dev", *args)
    document = published["data"]
    flow = Lifecycle(journal, ROLES, repositories={gitea.repo: gitea}, plane_item=True)
    closed = closed or flow.apply("close", "bot")
    require(closed["data"]["instruction_sha"] == document["materials_sha"], "Unexpected published instruction")
    settings = fixture_settings(origin, gitea, plane)
    Transport(journal, settings).send("git.push", dict(ref="refs/heads/task", revision=document["materials_sha"]))
    operations = [row for row in Delivery(journal)._requests().values() if row["operation"] == "plane.sync"]
    require(len(operations) == 9 and all(row["payload"]["item"] is None for row in operations),
            "Expected nine managed Plane operations")
    return deliver(journal, settings, gitea, plane, dict(task=TASK, branch=BRANCH, number=number, base=main,
                   first=initial, corrected=fixed, instruction=document["materials_path"], queued=len(operations)))


def deliver(journal, settings, gitea, plane, summary):
    """Restart from durable intents. Lose one successful Plane response, then reconcile."""
    transport = Transport(journal, settings)
    transport._gitea = lambda: gitea
    original = transport._plane
    attempts = []
    requests = [op for op in Delivery(journal)._requests().values() if op["operation"] == "plane.sync"]
    first = requests[0]
    history = journal.events()
    closed_at = next(i for i, event in enumerate(history) if event["kind"] == "task.completed")
    lost = any(event["kind"] == "delivery.failed" and event["data"].get("request_id") == first["request_id"]
               and event["data"].get("reason") == "TimeoutError" and event["data"].get("attempts", 0) > 1
               for event in history[closed_at + 1:])
    instant = max(time.time(), *(op.get("next_at") or 0 for op in requests)) + 7200

    def receipt(*args, **kwargs):
        result = original(*args, **kwargs)
        attempts.append(result)
        if not lost and first["status"] != "confirmed" and len(attempts) == 1:
            raise TimeoutError("Synthetic response loss")
        return result

    transport._plane = receipt
    with patch("simple_pm.transports.Plane", return_value=plane):
        queue = Delivery(journal, transport, clock=lambda: instant)
        if not lost and first["status"] != "confirmed":
            queue.process()
            require(len(attempts) == 1, "Expected one lost response")
        queue = Delivery(journal, transport, clock=lambda: instant + 7200)
        queue.process()
        require(not queue.pending(), "Delivery still pending after retry")
        require(not queue.process(), "Duplicate send after drain")
    confirmed = [op["result"] for op in queue._requests().values() if op["operation"] == "plane.sync"]
    ids = {row["item"] for row in confirmed + attempts}
    require(len(ids) == 1 and len(confirmed) == summary["queued"], "Projection mismatch")
    item = ids.pop()
    card = plane.api.request("GET", plane.root + f"work-items/{item}/")
    states = {entry["id"]: entry["name"] for entry in plane.list("states")}
    require(states[card["state"]] == "Done", "Unexpected final state")
    links = [r for r in queue._requests().values() if r["operation"] == "plane.instruction"]
    require(len(links) == 1 and links[0]["status"] == "confirmed"
            and links[0]["result"]["item"] == item, "Missing instruction publication")
    require(gitea.pull(summary["number"])["merged"] is False, "Fixture pull request was merged")
    require(_text(journal.root, "ls-remote", "--refs", "origin", "refs/heads/main").split()[0] == summary["base"],
            "main changed")
    return dict(summary, item=item, states=[r["state"] for r in confirmed],
                journal_revision=journal.head(), pending=0)


def recover_instruction(root, gitea, plane, expected_item):
    """Replay the missing instruction only on an otherwise drained S7/S8 cycle."""
    root = Path(root).resolve()
    origin = _text(root, "remote", "get-url", "origin")
    require(origin in (f"{gitea.base}/{gitea.repo}", f"{gitea.base}/{gitea.repo}.git")
            and _text(root, "remote", "get-url", "--push", "--all", "origin") == origin,
            "Unexpected clone destination")
    require(_text(root, "branch", "--show-current") == BRANCH and not _text(root, "status", "--porcelain"),
            "Expected a clean synthetic branch")
    journal = Journal(root, TASK, "origin")
    require(journal.head() and journal.published(), "Journal must already be synchronized")
    settings = fixture_settings(origin, gitea, plane)
    queue = Delivery(journal, Transport(journal, settings))
    requests = queue._requests()
    require(not queue.pending(), "Expected a drained fixture")
    projected = [r for r in requests.values() if r["operation"] == "plane.sync"]
    projection = plane.api.base.rstrip("/") + plane.root
    require(projected and all(r["result"]["item"] == expected_item and r["result"]["projection"] == projection
                              for r in projected), "Unexpected destination or managed card")
    events = journal.events()
    require(all(intent["request_id"] in requests for event in events
                for intent in event["data"].get("delivery_intents", [])), "Unexpected unfinished work")
    document = next(e["data"] for e in reversed(events) if e["kind"] == "instruction.published")
    url = gitea.commit_link(document["materials_sha"], document["materials_path"])
    target = plane.root + f"work-items/{expected_item}/"
    before = plane.api.request("GET", target)
    with patch("simple_pm.transports.Plane", return_value=plane):
        results = queue.process()
        require(all(r["operation"] == "plane.instruction" for r in results) and len(results) <= 1,
                "Unexpected operation during fixture recovery")
        require(not queue.pending() and not Delivery(journal, queue.transport).process(), "Unexpected retry")
    links = [r for r in queue._requests().values() if r["operation"] == "plane.instruction"]
    require(len(links) == 1 and links[0]["result"]["url"] == url
            and links[0]["result"]["item"] == expected_item, "Instruction destination differs")
    after = plane.api.request("GET", target)
    require(before["state"] == after["state"] and before.get("labels") == after.get("labels")
            and (after["description_html"] or "").count(url) == 1, "Unexpected projection after recovery")
    require(journal.published(), "Journal confirmation not synchronized")
    return dict(instruction_links=1, pending=0, state_preserved=True, journal_revision=journal.head())
