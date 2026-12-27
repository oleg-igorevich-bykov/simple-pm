"""Read-only capacity probe for pre-existing load-test tasks. Invoke only via QA."""
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
from queue import Queue
import re
import subprocess
import sys
from threading import Thread
import time

from simple_pm.journal import Journal
from simple_pm.transports import git_session
from verify_service_load import setup, save, BASE, FLAGS

LEVELS = ((1, 16), (4, 16), (8, 16), (16, 32), (24, 48), (32, 64))
CLIENTS = ("planner", "planner2", "peer", "dev")
CLIENT = """
import json, sys
token = sys.stdin.readline().strip()
for line in sys.stdin:
    key, task = json.loads(line)
    print(json.dumps(dict(token=token, task=task, action="status", data={}, operation_id=key)), flush=True)
"""

# Register a measurement hook in both versions. No Git arguments or settings are persisted.
MONITOR = """
import sys, threading, time, json
local = threading.local()
def observe(frame, kind, value):
    name = frame.f_code.co_name
    if kind not in ("call", "return") or name not in ("handle", "_git", "_remote_head", "sync"):
        return
    module = frame.f_globals.get("__name__")
    if name == "handle" and module == "__main__" and frame.f_code.co_filename.endswith("service.py"):
        if kind == "call":
            local.metrics = dict(key=frame.f_locals["message"]["operation_id"], start=time.perf_counter(), git_s=0., git_calls=0, sync_s=0.,
                                 remote_heads=[], remote_errors=0)
        elif hasattr(local, "metrics"):
            row = local.metrics
            row["handle_s"] = time.perf_counter() - row.pop("start")
            del local.metrics
            print(json.dumps(row), file=sys.stderr, flush=True)
    elif module == "simple_pm.journal" and hasattr(local, "metrics"):
        row = local.metrics
        if kind == "call":
            if name in ("sync", "_git"):
                row[name + "_start"] = time.perf_counter()
        elif name == "_remote_head":
            if value is None:
                row["remote_errors"] += 1
            else:
                row["remote_heads"].append(value)
        elif name in ("sync", "_git"):
            now = time.perf_counter()
            row["git_s" if name == "_git" else "sync_s"] += now - row.pop(name + "_start", now)
            if name == "_git":
                row["git_calls"] += 1
                if value is None:
                    row["remote_errors"] += 1
sys.setprofile(observe)
threading.setprofile(observe)
"""


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def fixture(root, people, tasks):
    expected = {}
    for task in tasks:
        journal = Journal(root, task, "origin")
        with git_session(journal, people["planner"]["settings"]):
            journal.sync(publish=False)
            head = journal.head()
            require(head and journal._remote_head() == head, "Fixture SHA mismatch")
        events = journal.events()
        result, = [e["data"] for e in events if e["kind"] == "point.completed"]
        require(result["point"] == "P" and result["version"] == "v1" and not result["code"], "Unexpected point")
        intents = [e["data"]["request_id"] for e in events if e["kind"] == "delivery.requested"]
        done = [e["data"]["request_id"] for e in events if e["kind"] == "delivery.confirmed"]
        require(len(intents) == 6 and sorted(intents) == sorted(done), "Fixture delivery incomplete")
        expected[task] = dict(head=head, revision=result["revision"], materials=result["materials_sha"])
    return expected


def summary(values):
    ordered = sorted(values)
    return dict(p50=ordered[math.ceil(.50*len(ordered))-1], p95=ordered[math.ceil(.95*len(ordered))-1],
                maximum=ordered[-1])


def listen(stream, queue):
    for line in stream:
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        queue.put((time.perf_counter(), row))
    queue.put((time.perf_counter(), None))


def spawn(stack, args, cwd, env):
    return stack.enter_context(subprocess.Popen(args, cwd=cwd, env=env, creationflags=FLAGS, stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                                encoding="utf-8", bufsize=1))


def wave(proc, clients, replies, diagnostics, fixture, count, sequence):
    inputs, order = [], []
    for i in range(count):
        index = (sequence+i) % 4
        mapping = (0, 2, 1, 2) if sequence // 4 % 2 == 0 else (1, 2, 2, 0)
        task = tuple(fixture)[mapping[index]]
        client = clients[index]
        key = f"status-{sequence+i}"
        client.stdin.write(json.dumps([key, task]) + "\n")
        client.stdin.flush()
        inputs.append((key, client, task))
    prepared = [(client.stdout.readline(), key, client.pid, task) for key, client, task in inputs]
    for line, key, pid, task in prepared:
        require(line, "Client exited")
        order.append((time.perf_counter(), key, pid, task))
        proc.stdin.write(line)
        proc.stdin.flush()
    answers = [replies.get(timeout=90) for _ in order]
    traces = {}
    for _ in order:
        record = diagnostics.get(timeout=20)[1]
        require(record and "handle_s" in record, "Missing service metrics or unexpected diagnostic")
        traces[record["key"]] = record
    rows = []
    for (started, key, pid, task), (finished, response) in zip(order, answers):
        require(response and key in traces, "Missing correlated response")
        trace = traces[key]
        result = response.get("result", {})
        point = result.get("completed", {}).get("P", {})
        known = fixture[task]
        valid = (response["ok"] and result.get("task_id") == task and result.get("version") == "v1"
                 and result.get("pending") == [] and result.get("remaining") == []
                 and point.get("revision") == known["revision"] and point.get("materials_sha") == known["materials"])
        checked = trace["remote_heads"] == [known["head"]] and not trace["remote_errors"]
        total = finished - started
        rows.append(dict(task=task, client_pid=pid, sent=started, received=finished, elapsed_s=total,
                         waiting_s=max(0., total-trace["handle_s"]), success=response["ok"],
                         verified=bool(valid), remote_verified=checked, error=response.get("error"), **trace))
    return rows


def run(root, profiles, run_id, *, source=None, label="baseline", profile=False):
    """One sweep. A new wave starts after the preceding group has returned."""
    root, tasks, people = setup(root, profiles, run_id)
    require(run_id == "20261226A3" and re.fullmatch(r"[A-Za-z0-9_-]{1,42}", label), "Unexpected fixture or label")
    source = Path(source or BASE).resolve(strict=True)
    require((source == BASE or source.is_relative_to(BASE / "reports" / "performance"))
            and (source / "simple_pm" / "service.py").is_file(), "Unexpected source tree")
    folder = BASE / "reports" / "performance"
    report = folder / f"capacity-{label}.json"
    require(not report.exists(), "Choose a unique label")
    expected = fixture(root, people, tasks)
    trace = dict(levels=[], revisions=expected, source=str(source.relative_to(BASE)), clients=4,
                 model="4 isolated client processes via ordered JSONL multiplexer",
                 timer="stdin send to JSON response", remote="origin", label=label)
    pin = folder / f"capacity-monitor-{label}"
    pin.mkdir(exist_ok=False)
    (pin / "sitecustomize.py").write_text(MONITOR, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("SIMPLE_PM_", "GIT_", "PYTHON", "SSH_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", TMP=str(root.parent), TEMP=str(root.parent))
    cmd = [sys.executable, "-m", "simple_pm.service"]
    with ExitStack() as stack:
        clients = [spawn(stack, [sys.executable, "-u", "-c", CLIENT], source, env) for _ in CLIENTS]
        for client, actor in zip(clients, CLIENTS):
            stack.callback(client.stdin.close)
            client.stdin.write(people[actor]["token"] + "\n")
            client.stdin.flush()
        trace["client_pids"] = [client.pid for client in clients]
        proc = spawn(stack, [*cmd, "--root", str(root), "--remote", "origin", "--interval", "300"], source,
                     dict(env, SIMPLE_PM_PROFILES_JSON=json.dumps(people), PYTHONPATH=str(pin)))
        trace["pid"] = proc.pid
        replies, diagnostics = Queue(), Queue()
        for stream, queue in ((proc.stdout, replies), (proc.stderr, diagnostics)):
            Thread(target=listen, args=(stream, queue), daemon=True).start()
        try:
            sequence = 0
            for concurrency, total in ((4, 4),) + (() if profile else LEVELS):
                level = dict(inflight=concurrency, warmup=sequence == 0, rows=[])
                trace["levels"].append(level)
                rows = level["rows"]
                for _ in range(total // concurrency):
                    group = wave(proc, clients, replies, diagnostics, expected, concurrency, sequence)
                    rows.extend(group)
                    sequence += concurrency
                    save(report, trace)
                    require(all(r["remote_verified"] and r["verified"] for r in group), "Remote or response mismatch")
                seconds = rows[-1]["received"] - rows[0]["sent"]
                level.update(responses=len(rows), wall_s=seconds, responses_per_second=len(rows)/seconds,
                             ok=sum(row["success"] for row in rows), correct=sum(row["verified"] for row in rows),
                             **{field: summary([row[field] for row in rows])
                                for field in ("elapsed_s", "waiting_s", "handle_s", "sync_s", "git_s")})
                level["within_budget"] = level["elapsed_s"]["p95"] <= 15
                save(report, trace)
                if not level["within_budget"]:
                    break
            trace["responses"] = sequence
        except BaseException as exc:
            trace["failure"] = type(exc).__name__
            raise
        finally:
            shutdown = time.perf_counter()
            result = subprocess.run([*cmd, "stop", "--root", str(root), "--timeout", "60"], cwd=source, env=env,
                                    capture_output=True, creationflags=FLAGS, timeout=67)
            proc.stdin.close()
            trace.update(stop_code=result.returncode, exit_code=proc.wait(timeout=65),
                         stop_s=time.perf_counter()-shutdown)
            save(report, trace)
            require(trace["exit_code"] == result.returncode == 0, "Service stop failed")
    require(fixture(root, people, tasks) == expected, "Workload changed the task evidence")
    trace["unchanged"] = True
    save(report, trace)
    return dict(report=str(report.relative_to(BASE)), pid=trace["pid"], responses=trace["responses"],
                levels=[{k: v for k, v in row.items() if k != "rows"} for row in trace["levels"]])
