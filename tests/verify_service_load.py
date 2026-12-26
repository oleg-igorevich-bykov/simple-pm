"""Opt-in load probe called by QA with a dedicated clone and in-memory credentials."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
from queue import Queue
import re
from secrets import token_hex
import subprocess
import sys
from threading import Barrier, Lock, Thread
import time

from adapters.plane import Plane
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, _git, _text
from simple_pm.transports import git_session

BASE = Path(__file__).resolve().parents[1]
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ROLES = dict(planner="planner", planner2="planner", peer="reviewer", dev="developer")
STAGES = (("propose", "plan.proposed"), ("review", "plan.reviewed"), ("complete", "point.completed"))


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def save(path, data):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def sample(proc):
    class Memory(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                    ("peak", ctypes.c_size_t), ("rss", ctypes.c_size_t),
                    ("other", ctypes.c_size_t * 6)]

    require(proc.poll() is None, "Service exited")
    handle = wintypes.HANDLE(int(proc._handle))
    count, memory = wintypes.DWORD(), Memory()
    memory.size = ctypes.sizeof(memory)
    require(ctypes.windll.kernel32.GetProcessHandleCount(handle, ctypes.byref(count))
            and ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.size),
            "Service counters unavailable")
    return dict(rss=memory.rss, peak_rss=memory.peak, handles=count.value)


def setup(root, profiles, run_id):
    require(os.name == "nt" and re.fullmatch(r"[A-Za-z0-9_-]{6,24}", run_id), "Expected Windows and valid run ID")
    root = Path(root).resolve(strict=True)
    require(root.is_relative_to(BASE / "reports") and (root / ".git").is_dir(), "Expected dedicated reports clone")
    require(set(profiles) == ROLES.keys(), "Expected four profiles")
    tasks = [f"LOAD-{run_id}-{i}" for i in range(1, 4)]
    people = {}
    for actor, role in ROLES.items():
        allowed = tasks[:2] if actor == "planner" else tasks[2:] if actor == "planner2" else tasks
        settings = profiles[actor]
        require(not settings.get("SIMPLE_PM_PLANE_ITEM"), "No existing Plane card allowed")
        people[actor] = dict(token=token_hex(32), user="synthetic-" + actor, agent="agent-" + actor,
                             session=run_id + "-" + actor, tasks=allowed, roles=[role, "read"], settings=settings)
    settings = profiles["planner"]
    require(all(all(row.get("SIMPLE_PM_" + k) == settings["SIMPLE_PM_" + k]
                    for k in ("GITEA_REPOSITORY", "GITEA_URL", "GITEA_REMOTE", "PLANE_URL",
                              "PLANE_PROJECT", "PLANE_WORKSPACE")) for row in profiles.values()),
            "Fixture profiles address different services")
    with git_session(Journal(root, tasks[0], "origin"), settings):
        require(not _text(root, "status", "--porcelain"), "Expected clean clone")
    return root, tasks, people


@contextmanager
def service(root, people, record):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("SIMPLE_PM_", "GIT_", "PYTHON", "SSH_"))}
    env.update(SIMPLE_PM_PROFILES_JSON=json.dumps(people), PYTHONDONTWRITEBYTECODE="1",
               PYTHONUTF8="1", TEMP=str(root.parent), TMP=str(root.parent), TMPDIR=str(root.parent))
    prefix = [sys.executable, "-m", "simple_pm.service"]
    with subprocess.Popen([*prefix, "--root", str(root), "--remote", "origin", "--interval", "10"],
                          cwd=BASE, env=env, creationflags=FLAGS, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as proc:
        replies, errors = Queue(), Counter()
        record["pid"] = proc.pid

        def rx():
            for line in proc.stdout:
                replies.put((json.loads(line), time.monotonic()))
            replies.put((None, time.monotonic()))

        def diagnostics():
            for line in proc.stderr:
                match = re.fullmatch(r"Delivery unavailable for [A-Za-z0-9_-]+: ([A-Za-z]+)", line.strip())
                errors[match[1] if match else "other"] += 1

        readers = [Thread(target=method, daemon=True) for method in (rx, diagnostics)]
        for reader in readers:
            reader.start()
        try:
            record["initial"] = sample(proc)
            yield proc, replies
        finally:
            start = time.monotonic()
            if proc.poll() is None:
                record["final"] = sample(proc)
                stop = subprocess.run([*prefix, "stop", "--root", str(root), "--timeout", "60"], cwd=BASE,
                                      capture_output=True, creationflags=FLAGS, timeout=67)
                record["stop_code"] = stop.returncode
                proc.stdin.close()
                proc.wait(timeout=62)
            for reader in readers:
                reader.join(timeout=3)
            record.update(stop_seconds=time.monotonic() - start, exit_code=proc.returncode, diagnostics=dict(errors))
            require(record.get("stop_code") == 0 and proc.returncode == 0, "Graceful stop failed")


def batch(proc, replies, messages, start):
    gate, lock, order = Barrier(len(messages)), Lock(), []

    def submit(index):
        body = json.dumps(messages[index], ensure_ascii=True) + "\n"
        gate.wait(timeout=15)
        with lock:
            order.append((index, time.monotonic(), time.time()))
            proc.stdin.write(body)
            proc.stdin.flush()

    with ThreadPoolExecutor(max_workers=len(messages)) as threads:
        list(threads.map(submit, range(len(messages))))
    for index, sent, wall in order:
        reply, received = replies.get(timeout=90)
        require(reply is not None, "Unexpected service EOF")
        yield index, reply, dict(sent=wall, since_start=sent-start, seconds=received-sent)


def command(people, actor, task, key, action="status", **data):
    return dict(token=people[actor]["token"], task=task, action=action, operation_id=key, data=data)


def probe(root, profiles, run_id):
    """One isolated status request without a command that alters workflow data."""
    root, tasks, people = setup(root, profiles, run_id)
    record = {}
    with service(root, people, record) as (proc, replies):
        request = command(people, "planner", tasks[0], "probe")
        _, reply, elapsed = next(batch(proc, replies, [request], time.monotonic()))
        record.update(ok=reply["ok"], error=reply.get("error"), seconds=elapsed["seconds"])
        require(reply["ok"] and reply["result"]["task_id"] == tasks[0], "Status probe failed")
    return record

def changes(people, tasks):
    plan = dict(version="v1", criteria={"C": dict(expected="1", check="Count the synthetic row", evidence="QA fixture")},
                points={"P": dict(title="Count one row", code=False, depends_on=[], criteria=["C"])})
    review = dict(version="v1", decision="approved", reason="Criterion is measurable")
    for stage, (action, _) in enumerate(STAGES):
        for index, task in enumerate(tasks):
            actor = ("planner" if index < 2 else "planner2", "peer", "dev")[stage]
            done = dict(point="P", result="Count=1", next_step="QA",
                        evidence=f"Isolated example {task}, one row counted")
            yield command(people, actor, task, f"{task}-{action}", action, **(plan, review, done)[stage])


def origin_refs(root, tasks, settings):
    journals = [Journal(root, task, "origin") for task in tasks]
    with git_session(journals[0], settings):
        lines = _text(root, "ls-remote", "--refs", "--", "origin", "refs/heads/main", "refs/heads/task",
                      "refs/heads/approved", *(journal.remote_ref for journal in journals))
    return {ref: revision for revision, ref in (row.split() for row in lines.splitlines())}


def inspect(root, tasks):
    stage, lengths, failures = {}, {}, []
    for task in tasks:
        journal = Journal(root, task, "origin")
        events = journal.events()
        kinds = [event["kind"] for event in events if event["kind"] in {s[1] for s in STAGES}]
        require(kinds == [kind for _, kind in STAGES[:len(kinds)]], "Out-of-order or duplicate transition")
        stage[task] = len(kinds)
        lengths[task] = len(Delivery(journal).pending())
        failures.extend(dict(task=task, request=e["data"]["request_id"], reason=e["data"]["reason"])
                        for e in events if e["kind"] == "delivery.failed")
    return dict(stages=stage, pending=lengths, delivery_errors=failures)


def client_round(proc, replies, people, tasks, elapsed, tick, state):
    actions = [command(people, actor, tasks[index if index < 2 else 2], f"r{tick}-{index}")
               for index, actor in enumerate(("planner", "planner2", "peer", "dev"))]
    # planner2 may read only the third task.
    actions[1]["task"] = tasks[2]
    actions[3]["task"] = tasks[tick % 3]
    categories = ["status"] * 4
    options = list(changes(people, tasks))
    require(not any(k > 2 for k in state["pending"].values()), "Backlog exceeds a single step per task")
    for index, request in enumerate(options):
        task = request["task"]
        if elapsed >= 95 * index and state["stages"][task] == index // 3 and not state["pending"][task]:
            slot = list(people).index(next(name for name, row in people.items() if row["token"] == request["token"]))
            actions[slot] = request
            categories[slot] = request["action"]
            break
    if tick % 4 == 1 and categories[2] == "status":
        categories[2] = "rejected"
        actions[2]["data"] = dict(actor="spoof")
    elif tick % 4 == 2 and categories[3] == "status":
        categories[3] = "rejected"
        actions[3]["action"] = "review"
    elif tick % 4 == 3 and categories[0] == "status" and state["stages"][tasks[0]]:
        actions[0] = options[0]
        categories[0] = "replay"
    return actions, categories


def final_checks(root, tasks, settings, baseline):
    remote = origin_refs(root, tasks, settings)
    require(all(remote.get(k) == baseline.get(k) for k in ("refs/heads/main", "refs/heads/approved")),
            "Protected branch changed")
    plane = Plane(settings["SIMPLE_PM_PLANE_URL"], settings["SIMPLE_PM_PLANE_WORKSPACE"],
                  settings["SIMPLE_PM_PLANE_PROJECT"], settings["SIMPLE_PM_PLANE_TOKEN"])
    states = {row["id"]: row["name"] for row in plane.list("states")}
    rows = list(plane.list("work-items"))
    results = {}
    with git_session(Journal(root, tasks[0], "origin"), settings):
        _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", "origin", "refs/heads/task")
    task_head = remote["refs/heads/task"]
    old = baseline["refs/heads/task"]
    _git(root, "merge-base", "--is-ancestor", old, task_head)
    for task in tasks:
        journal = Journal(root, task, "origin")
        head = journal.head()
        events = journal.events()
        timestamps = [int(t) for t in _text(root, "rev-list", "--reverse", "--format=%ct", "--no-commit-header",
                                              head).splitlines()]
        require(len(timestamps) == len(events), "Event timestamps missing")
        started, delays, ids, materials = {}, [], set(), []
        for event, stamp in zip(events, timestamps):
            data, kind = event["data"], event["kind"]
            if kind == "delivery.requested":
                started[data["request_id"]] = stamp
            if kind == "delivery.confirmed":
                key = data["request_id"]
                delays.append(dict(request=key, seconds=stamp-started.pop(key)))
                if key.startswith("plane-"):
                    ids.add(data["result"]["item"])
            if kind in {label for _, label in STAGES}:
                revision = data["materials_sha"]
                _git(root, "merge-base", "--is-ancestor", revision, task_head)
                _git(root, "cat-file", "-e", revision + ":" + data["materials_path"])
                materials.append(revision)
        require(len(ids) == 1 and len(materials) == 3 and len(delays) == 6 and not started,
                "Publication evidence incomplete")
        card_id = ids.pop()
        marker = f"[simple-pm:{task}]"
        require([row["id"] for row in rows if marker in (row.get("name") or "")] == [card_id],
                "Missing or duplicate managed task")
        card = plane.api.request("GET", plane.root + f"work-items/{card_id}/")
        html = card["description_html"]
        require(marker in html and states[card["state"]] == "In Progress"
                and all(revision in html for revision in materials), "Final card differs from the journal")
        results[task] = dict(local=head, remote=remote.get(journal.remote_ref), card=card_id,
                             state=states[card["state"]], materials=materials, delivery=delays)
    return dict(tasks=results, task_sha=task_head, journal_match=all(x["local"] == x["remote"]
                                                                   for x in results.values()))

def run(root, profiles, run_id, *, resume=False):
    root, tasks, people = setup(root, profiles, run_id)
    directory = BASE / "reports" / "service-load" / run_id
    settings = profiles["planner"]
    if resume:
        state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
        require(state["tasks"] == tasks and state["clone"] == str(root.relative_to(BASE)),
                "Wrong dedicated clone or task list")
        require(not state.get("finished"), "Run already completed")
        baseline = state["baseline"]
    else:
        directory.mkdir(parents=True, exist_ok=False)
        baseline = origin_refs(root, tasks, settings)
        require(len(baseline) <= 3 and "refs/heads/task" in baseline and "refs/heads/main" in baseline,
                "Missing base or task branch")
        with git_session(Journal(root, tasks[0], "origin"), settings):
            _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", "origin", "refs/heads/task")
        for task in tasks:
            journal = Journal(root, task, "origin")
            require(not journal.head() and journal.remote_ref not in baseline
                    and not _text(root, "ls-tree", baseline["refs/heads/task"], "--", f"tasks/{task}"),
                    "Task key already used")
        plane = Plane(settings["SIMPLE_PM_PLANE_URL"], settings["SIMPLE_PM_PLANE_WORKSPACE"],
                      settings["SIMPLE_PM_PLANE_PROJECT"], settings["SIMPLE_PM_PLANE_TOKEN"])
        for row in plane.list("work-items"):
            require(not any(task in str(row.get("name", "")) for task in tasks), "Managed card already exists")
        state = dict(tasks=tasks, clone=str(root.relative_to(BASE)), baseline=baseline, attempts=[])
    run_state = dict(samples=[], replies=[], failures=[], started=time.time(), resumed=resume)
    state["attempts"].append(run_state)
    path = directory / "state.json"
    save(path, state)
    try:
        with service(root, people, run_state) as (proc, replies):
            start = time.monotonic()
            tick = 0
            due = start
            while time.monotonic() - start < 900:
                if due > time.monotonic():
                    try:
                        proc.wait(timeout=due-time.monotonic())
                        raise ValueError("Service ended unexpectedly")
                    except subprocess.TimeoutExpired:
                        pass
                now = time.monotonic()
                if now - start >= 900:
                    break
                progress = inspect(root, tasks)
                run_state["samples"].append(dict(offset=now-start, **sample(proc), **progress))
                commands, categories = client_round(proc, replies, people, tasks, now-start, tick, progress)
                for index, reply, timing in batch(proc, replies, commands, start):
                    cmd = commands[index]
                    action = categories[index]
                    actor = tuple(people)[index]
                    ok = reply["ok"]
                    passed = (not ok and reply.get("error") == "PermissionError") if action == "rejected" else ok
                    data = reply.get("result", {})
                    if ok and action == "status":
                        passed = data.get("task_id") == cmd["task"]
                    if ok and action in ("propose", "review", "complete", "replay"):
                        passed = (data.get("task_id") == cmd["task"] and
                                  data.get("data", {}).get("operation_id") == cmd["operation_id"])
                    row = dict(task=cmd["task"], actor=actor, kind=action, request=cmd["operation_id"],
                               tick=tick, ok=ok, expected=passed, error=reply.get("error"), **timing)
                    if not passed:
                        run_state["failures"].append(row)
                    run_state["replies"].append(row)
                    save(path, state)
                tick += 1
                due = max(due + 20, now + 20)
            run_state["duration"] = time.monotonic() - start
            until = time.monotonic() + 180
            while True:
                drain = inspect(root, tasks)
                if not any(drain["pending"].values()) or time.monotonic() >= until:
                    break
                try:
                    proc.wait(timeout=min(10, max(0, until-time.monotonic())))
                    raise ValueError("Unexpected service exit")
                except subprocess.TimeoutExpired:
                    pass
            run_state.update(drain=drain, drain_seconds=time.monotonic() - start - run_state["duration"])
        checks = final_checks(root, tasks, settings, baseline)
        samples = run_state["samples"]
        receipts = run_state["replies"]
        times = sorted(row["seconds"] for row in receipts if row["kind"] == "status" and row["ok"])
        moment = sorted(row["sent"] for row in receipts)
        require(times, "No successful status commands")
        stats = dict(status_seconds=dict(p50=times[math.ceil(len(times)*.5)-1], p95=times[math.ceil(len(times)*.95)-1],
                                         maximum=times[-1]),
                     peak_handles=max(row["handles"] for row in samples + [run_state["final"]]),
                     peak_rss=run_state["final"]["peak_rss"], responses=len(receipts),
                     types=dict(Counter(row["kind"] for row in receipts)),
                     peak_pending=max(sum(row["pending"].values()) for row in samples),
                     max_interval=max(b-a for a,b in zip(moment, moment[1:])),
                     errors=len(run_state["failures"]), service=run_state["pid"], iterations=tick)
        state.update(finished=True, verification=checks, summary=stats)
        state["targets_met"] = (len(receipts) >= 100 and run_state["duration"] >= 900 and
                                 stats["status_seconds"]["p95"] <= 15 and run_state["drain_seconds"] <= 180
                                 and run_state["stop_seconds"] <= 60 and not any(drain["pending"].values())
                                 and checks["journal_match"] and not run_state["failures"]
                                 and not run_state["diagnostics"] and not drain["delivery_errors"]
                                 and len(state["attempts"]) == 1)
        return dict(stats, targets_met=state["targets_met"], report=str(path.relative_to(BASE)))
    except BaseException as error:
        run_state["interrupted"] = type(error).__name__
        raise
    finally:
        save(path, state)
