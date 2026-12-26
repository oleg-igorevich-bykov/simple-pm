"""QA-only 100 sequential authorized local reads. Uses the real Simple PM CLI."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
from threading import Thread
import time

from simple_pm.journal import Journal
from verify_service_capacity import CLIENT, CLIENTS, require, spawn, summary
from verify_service_load import setup, save, BASE, FLAGS


# Measurement only. No input messages, environment, Git arguments or responses are saved.
# All timing rows remain in process memory until normal shutdown.
MONITOR = """
import atexit, sys, json, time, threading
from pathlib import Path
clock = time.perf_counter_ns
local = threading.local()
rows = {}
counts = dict(network=0, remote_heads=0)
def trace(frame, kind, value):
    name = frame.f_code.co_name
    if kind not in ("call", "return") or name not in ("handle", "_git", "apply", "_remote_head", "request"):
        return
    module = frame.f_globals.get("__name__")
    if kind == "call" and module == "simple_pm.journal":
        if name == "_git" and set(frame.f_locals["args"]) & {"ls-remote", "fetch", "push", "pull", "clone"}:
            counts["network"] += 1
        if name == "_remote_head":
            counts["remote_heads"] += 1
    if kind == "call" and module == "adapters.http" and name == "request":
        counts["network"] += 1
    if name == "handle" and module == "__main__" and frame.f_code.co_filename.endswith("service.py"):
        if kind == "call":
            local.key = frame.f_locals["message"]["operation_id"]
            local.start = clock()
        else:
            rows[local.key] = (clock() - local.start, local.apply_ns)
            del local.key
    elif name == "apply" and module == "simple_pm.lifecycle" and hasattr(local, "key"):
        if kind == "call":
            local.apply_start = clock()
        else:
            local.apply_ns = clock() - local.apply_start

def finish():
    sys.setprofile(None)
    threading.setprofile(None)
    Path(__file__).with_name("timings.json").write_text(json.dumps(dict(counts=counts, rows=rows)), encoding="utf8")

atexit.register(finish)
sys.setprofile(trace)
threading.setprofile(trace)
"""


def local_fixture(root, tasks):
    expected = {}
    for task in tasks:
        journal = Journal(root, task)
        head = journal.head()
        require(head, "Missing local task journal")
        events = journal.events()
        point, = [row["data"] for row in events if row["kind"] == "point.completed"]
        require(point["point"] == "P" and point["version"] == "v1" and not point["code"], "Unexpected A3 point")
        keys = [row["data"]["request_id"] for row in events if row["kind"] == "delivery.requested"]
        confirmed = [row["data"]["request_id"] for row in events if row["kind"] == "delivery.confirmed"]
        require(len(keys) == 6 and sorted(keys) == sorted(confirmed), "Pending external delivery")
        expected[task] = dict(head=head, revision=point["revision"], materials=point["materials_sha"])
    return expected


def listen(stream, replies):
    for line in stream:
        try:
            reply = json.loads(line)
        except ValueError:
            reply = None
        replies.put((time.perf_counter_ns(), reply))
    replies.put((0, None))


def run(root, profiles, run_id="20261226A3", *, label="local-current"):
    require(run_id == "20261226A3" and label.isascii() and label.replace("-", "").isalnum(), "Invalid local fixture")
    root, tasks, people = setup(root, profiles, run_id)
    expected = local_fixture(root, tasks)
    # No real credentials, even on the subprocess boundary.
    for person in people.values():
        person["settings"] = {}
    folder = BASE / "reports" / "performance" / label
    folder.mkdir(exist_ok=False)
    (folder / "sitecustomize.py").write_text(MONITOR, encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("SIMPLE_PM_", "GIT_", "PYTHON", "SSH_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", TMP=str(folder), TEMP=str(folder),
               GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
    cmd = [sys.executable, "-m", "simple_pm.service"]
    rows = []
    with ExitStack() as stack:
        clients = [spawn(stack, [sys.executable, "-u", "-c", CLIENT], BASE, env) for _ in CLIENTS]
        for client, actor in zip(clients, CLIENTS):
            stack.callback(client.stdin.close)
            client.stdin.write(people[actor]["token"] + "\n")
            client.stdin.flush()
        service = spawn(stack, [*cmd, "--root", str(root), "--interval", "300"], BASE,
                        dict(env, SIMPLE_PM_PROFILES_JSON=json.dumps(people), PYTHONPATH=str(folder)))
        replies = Queue()
        reader = Thread(target=listen, args=(service.stdout, replies), daemon=True)
        reader.start()
        try:
            for index in range(100):
                slot = index % 4
                client = clients[slot]
                route = (0, 2, 1, 2) if index // 4 % 2 == 0 else (1, 2, 2, 0)
                task = tasks[route[slot]]
                key = f"local-{index}"
                client.stdin.write(json.dumps([key, task]) + "\n")
                client.stdin.flush()
                request = client.stdout.readline()
                require(request, "Client ended")
                start = time.perf_counter_ns()
                service.stdin.write(request)
                service.stdin.flush()
                finished, answer = replies.get(timeout=60)
                require(answer and answer.get("ok"), "Invalid service reply")
                status = answer["result"]
                point = status.get("completed", {}).get("P", {})
                require(status.get("task_id") == task and status.get("version") == "v1"
                        and status.get("remaining") == [] and status.get("pending") == []
                        and point.get("revision") == expected[task]["revision"]
                        and point.get("materials_sha") == expected[task]["materials"], "Incorrect local status")
                rows.append(dict(key=key, client_pid=client.pid, task=task, total_ms=(finished-start)/1e6))
        finally:
            shutdown = subprocess.run([*cmd, "stop", "--root", str(root), "--timeout", "60"], cwd=BASE, env=env,
                                      capture_output=True, creationflags=FLAGS, timeout=70)
            service.stdin.close()
            require(service.wait(timeout=65) == shutdown.returncode == 0, "Failure to stop service")
            reader.join(timeout=3)
    monitor = json.loads((folder / "timings.json").read_text(encoding="utf-8"))
    require(not any(monitor["counts"].values()) and len(monitor["rows"]) == 100, "Unexpected network or missing timings")
    require(local_fixture(root, tasks) == expected, "Workload changed the fixture")
    for row in rows:
        handle, apply = monitor["rows"][row["key"]]
        require(handle >= apply >= 0, "Invalid timing boundaries")
        row.update(handle_ms=handle/1e6, local_apply_ms=apply/1e6,
                   outside_handle_ms=row["total_ms"]-handle/1e6,
                   outside_apply_ms=row["total_ms"]-apply/1e6)
    metrics = {k: summary([r[k] for r in rows]) for k in rows[0] if k.endswith("_ms")}
    report = folder / "local-latency.json"
    result = dict(pid=service.pid, clients=4, replies=100, verified=100, remote=None,
                  inflight=1, unit="ms", counters=monitor["counts"], stop=shutdown.returncode,
                  expected=expected, measurements=metrics, report=str(report.relative_to(BASE)),
                  timer="Parent perf_counter_ns before JSONL pipe write until response decoded by reader thread",
                  outside_handle="Total minus Service.handle, per call. Includes IPC, JSONL, handoff and timing overhead",
                  outside_apply="Total minus Lifecycle.apply, per call. Includes authorization and service setup",
                  apply="Local journal, Git and pending queue. Includes profiler overhead. No concurrent requests.")
    save(report, dict(result, rows=rows))
    return result
