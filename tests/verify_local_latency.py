"""QA-only 100 sequential authorized local reads. Uses the real Simple PM CLI."""
from contextlib import ExitStack
import json
import mmap
import struct
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
from threading import Thread
import time

from simple_pm.journal import Journal
from simple_pm.lifecycle import Lifecycle
from verify_service_capacity import CLIENT, CLIENTS, require, spawn, summary
from verify_service_load import setup, save, BASE, FLAGS


# Measurement only. No input messages, environment, Git arguments or responses are saved.
# All timing rows remain in process memory until normal shutdown.
MONITOR = """
import sys, time, threading, struct, mmap, os
clock = time.perf_counter_ns
local = threading.local()
data = mmap.mmap(-1, 65536, tagname=os.environ.pop("SERVICE_MEASUREMENT_NAME"))
def observe(frame, kind, value):
    name = frame.f_code.co_name
    if kind not in ("call", "return") or name not in ("handle", "_git", "read", "_remote_head", "request"):
        return
    module = frame.f_globals.get("__name__")
    if kind == "call" and module == "simple_pm.journal" and name == "_git":
        if hasattr(local, "key"):
            local.git += 1
        if set(frame.f_locals["args"]) & {"ls-remote", "fetch", "push", "pull", "clone"}:
            data[0] = 1
    if kind == "call" and ((module == "simple_pm.journal" and name == "_remote_head") or
                           (module == "adapters.http" and name == "request")):
        data[0] = 1
    if module != "__main__" or not frame.f_code.co_filename.endswith("service.py"):
        return
    if name == "handle":
        if kind == "call":
            local.key = int(frame.f_locals["message"]["operation_id"].split("-")[-1])
            local.git, local.count = 0, 0
            local.start = clock()
        else:
            elapsed = clock() - local.start
            struct.pack_into("<QQQQ", data, 80*(local.key+1), elapsed, local.read_ns, local.git, local.count)
            data[80*(local.key+1)+32:80*(local.key+1)+72] = local.head
            del local.key
    elif name == "read" and hasattr(local, "key") and type(frame.f_locals.get("self")).__name__ == "_LocalStatus":
        if kind == "call":
            local.count += 1
            local.head = frame.f_locals["self"].current[0].encode("ascii")
            local.read_start = clock()
        else:
            local.read_ns = clock() - local.read_start

sys.setprofile(observe)
threading.setprofile(observe)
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
        workflow = Lifecycle(journal, {})
        workflow._snapshot()
        require(workflow.head == head, "Fixture changed before measurement")
        expected[task] = dict(head=head, status=workflow._status())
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
        tag = "simple-pm-local-" + os.urandom(16).hex()
        memory = stack.enter_context(mmap.mmap(-1, 65536, tagname=tag))
        child_env = dict(env, SIMPLE_PM_PROFILES_JSON=json.dumps(people), PYTHONPATH=str(folder),
                         SERVICE_MEASUREMENT_NAME=tag)

        def launch():
            proc = spawn(stack, [*cmd, "--root", str(root), "--interval", "300"], BASE, child_env)
            answers = Queue()
            listener = Thread(target=listen, args=(proc.stdout, answers), daemon=True)
            listener.start()
            return proc, answers

        def status(index):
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
            finished, answer = answers.get(timeout=60)
            require(answer and answer.get("ok"), "Invalid service reply")
            require(answer["result"] == expected[task]["status"], "Local status mismatch")
            offset = 80*(index+1)
            handle, read_ns, git, calls = struct.unpack_from("<QQQQ", memory, offset)
            head = memory[offset+32:offset+72].decode("ascii")
            require(head == expected[task]["head"] and handle >= read_ns > 0 and calls == 1,
                    "Unexpected status projection or head")
            require(not memory[0] and not git, "Unexpected network or foreground Git")
            elapsed = (finished-start)/1e6
            return dict(key=key, client_pid=client.pid, task=task, total_ms=elapsed,
                        handle_ms=handle/1e6, local_read_ms=read_ns/1e6, head=head, git_calls=git,
                        outside_handle_ms=elapsed-handle/1e6, outside_read_ms=elapsed-read_ns/1e6)

        service, answers = launch()
        try:
            first = status(0)
            for index in range(1, 101):
                rows.append(status(index))
            require(service.poll() is None and os.name == "nt", "Expected the active owned Windows process")
            killed = subprocess.run([os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe"),
                                     "/F", "/PID", str(service.pid)], capture_output=True,
                                    creationflags=FLAGS, timeout=15)
            require(killed.returncode == 0 and service.wait(timeout=15) != 0, "Forced shutdown failed")
            crashed = dict(pid=service.pid, exit_code=service.returncode, taskkill=killed.returncode)
        finally:
            service.stdin.close()
            if service.poll() is None:
                service.wait(timeout=65)
        service, answers = launch()
        try:
            recovered = status(104)  # Same client and task as #0. First command after the restart.
        finally:
            stop = subprocess.run([*cmd, "stop", "--root", str(root), "--timeout", "60"], cwd=BASE, env=env,
                                  capture_output=True, creationflags=FLAGS, timeout=70)
            service.stdin.close()
            require(service.wait(timeout=65) == stop.returncode == 0, "Service stop failed")
        require(not memory[0], "Unexpected network call")
    require(local_fixture(root, tasks) == expected, "Workload changed the fixture")
    metrics = {k: summary([row[k] for row in rows]) for k in rows[0] if k.endswith("_ms")}
    report = folder / "local-latency.json"
    result = dict(pid=crashed["pid"], restart_pid=service.pid, clients=4, replies=100, verified=100, remote=None,
                  inflight=1, unit="ms", counters=dict(git_during_status=0, network=0), stop=stop.returncode,
                  expected=expected, measurements=metrics, report=str(report.relative_to(BASE)), crash=crashed,
                  warmup=first, first_after_restart=recovered, target_met=metrics["total_ms"]["p95"] <= 5,
                  timer="Parent perf_counter_ns from JSONL write through decoded reply on reader thread",
                  outside_handle="Total minus Service.handle. Includes JSONL, pipes, scheduling and profiler overhead",
                  outside_read="Total minus in-memory projection read. Includes authorization and dispatch",
                  local_read="Projection read with current pending deadlines. No concurrent agent requests.",
                  sample_scope="100 sequential commands. Initial startup and first post-restart reply separately.")
    save(report, dict(result, rows=rows))
    return result
