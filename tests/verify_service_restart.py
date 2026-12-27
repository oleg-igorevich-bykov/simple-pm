"""Explicit local R1/R3 probe. No shared service, external network or machine restart."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Queue, Empty
import re
from secrets import token_hex
import subprocess
import sys
from threading import Barrier, Lock, Thread
import time
from unittest.mock import patch
from uuid import UUID, uuid5, NAMESPACE_DNS


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from simple_pm.journal import Journal, _git
from simple_pm.delivery import Delivery


ACCESS = {"alice": ("ALPHA", "planner"), "bob": ("BETA", "planner"),
          "author": ("SHARED", "planner"), "peer": ("SHARED", "reviewer")}
TASKS = sorted({task for task, _ in ACCESS.values()})
CREATION = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def boot():
    if os.name == "nt":
        import ctypes
        block = ctypes.create_string_buffer(64)
        query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        # SystemBootEnvironmentInformation starts with the current boot GUID.
        require(query(90, block, len(block), None) == 0, "Cannot read the Windows boot identifier")
        marker = UUID(bytes_le=block.raw[:16])
    else:
        marker = UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    require(marker.int, "Missing boot identifier")
    return str(marker)


def write(path, value):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def item(task):
    return str(uuid5(NAMESPACE_DNS, f"{task}.simple-pm.invalid"))


def profiles(worker):
    rows = {}
    for name, (task, role) in ACCESS.items():
        settings = dict(SIMPLE_PM_PLANE_URL="https://plane.invalid", SIMPLE_PM_PLANE_WORKSPACE="probe",
                        SIMPLE_PM_PLANE_USER=name, SIMPLE_PM_PLANE_PROJECT=item("PROJECT"),
                        SIMPLE_PM_PLANE_ITEM=item(task), SIMPLE_PM_GITEA_URL="https://gitea.invalid",
                        SIMPLE_PM_GITEA_REPOSITORY="fixture/restart")
        if worker:
            settings["SIMPLE_PM_PLANE_TOKEN"] = token_hex(24)
        rows[name] = dict(user=name, agent="agent-" + name, session="session-" + name, tasks=[task],
                          roles=[role, "read"], token=token_hex(24), settings=settings)
    return rows


def fixture_worker(folder, interrupt):
    """Run unmodified service.main and its worker, replacing only HTTP requests."""
    from adapters.http import JsonApi
    from simple_pm.service import main
    profiles_by_token = {row["settings"]["SIMPLE_PM_PLANE_TOKEN"]: name
                         for name, row in json.loads(os.environ["SIMPLE_PM_PROFILES_JSON"]).items()}
    path = folder / "projection.json"
    states = [dict(name=name, id=item(name), group="unstarted") for name in ("Draft / Planning", "Approved / Ready")]

    def request(api, method, endpoint, body=None):
        actor = profiles_by_token[api.headers["X-API-Key"]]
        task, _ = ACCESS[actor]
        prefix = f"/api/v1/workspaces/probe/projects/{item('PROJECT')}/"
        require(api.base == "https://plane.invalid" and endpoint.startswith(prefix), "Unexpected HTTP destination")
        if endpoint == prefix + "states/" and method == "GET":
            return states
        require(endpoint == prefix + "work-items/" + item(task) + "/", "Cross-task HTTP request")
        state = read(path)
        card = state["items"][task]
        if method == "GET":
            state["reads"][task] += 1
            write(path, state)
            return dict(card)
        require(method == "PATCH" and set(body) <= {"description_html", "state"}, "Unexpected HTTP method")
        expected = "peer" if task == "SHARED" and card["description_html"] else (
            "author" if task == "SHARED" else {"ALPHA": "alice", "BETA": "bob"}[task])
        require(actor == expected, "Unexpected delivery identity")
        card.update(body)
        state["writes"].append(dict(task=task, profile=actor, state=card["state"]))
        write(path, state)
        if interrupt:
            print("persisted-awaiting-response", flush=True)
            sys.stdin.readline()
            raise AssertionError("The isolated worker should be terminated before receiving the reply")
        return dict(card)

    with patch.object(JsonApi, "request", request):
        main()


def command(profiles, name, operation="plan", action="propose", **changes):
    task = ACCESS[name][0]
    data = dict(version="v1", criteria={"C": dict(check="Count", expected="1", evidence="file")},
                points={"P": dict(title=task, depends_on=[], criteria=["C"], code=False)})
    if action == "review":
        data = dict(version="v1", decision="approved", reason="Measurable")
    if action == "status":
        data = {}
    data.update(changes)
    return dict(token=profiles[name]["token"], task=task, action=action, operation_id=operation, data=data)


def emit(row):
    print(json.dumps(row, sort_keys=True), flush=True)


@contextmanager
def child(folder, *, worker=False, interrupt=False):
    owned = profiles(worker)
    session = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("SIMPLE_PM_", "GIT_", "PYTHON", "SSH_", "HTTP_", "HTTPS_"))}
    session.update(SIMPLE_PM_PROFILES_JSON=json.dumps(owned), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                   TEMP=str(folder), TMP=str(folder), TMPDIR=str(folder))
    if not worker:
        # Only this transient child gets the timeout hook. It records stack
        # locations, without request bodies, environment values or local variables.
        monitor = folder / ("diagnose-replay" if (folder / "prepared.json").exists() else "diagnose-first")
        monitor.mkdir(exist_ok=True)
        (monitor / "sitecustomize.py").write_text(
            "import faulthandler, pathlib\n"
            "_stream = pathlib.Path(__file__).with_name('stall.stack').open('w')\n"
            "faulthandler.dump_traceback_later(50, file=_stream)\n", encoding="utf-8")
        session["PYTHONPATH"] = str(monitor)
    cmd = [sys.executable, "-m", "simple_pm.service"]
    if worker:
        cmd = [sys.executable, str(Path(__file__).resolve()), "_worker"]
        if interrupt:
            cmd.append("_interrupt")
        cmd.append("--worker-only")
    cmd.extend(["--root", str(folder / "clone"), "--interval", "1" if worker else "300"])
    with subprocess.Popen(cmd, cwd=ROOT, env=session, creationflags=CREATION, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as proc:
        lines = Queue()

        def collect():
            for line in proc.stdout:
                lines.put(line.rstrip())
            lines.put(None)

        reader = Thread(target=collect, daemon=True)
        reader.start()
        try:
            yield proc, owned, lines
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=15)
            reader.join(timeout=5)


def batch(process, lines, requests, phase):
    """Separate simultaneous client threads feed one ordered stdin/stdout protocol."""
    lock = Lock()
    ready = Barrier(len(requests))
    order = []

    def submit(index):
        msg = json.dumps(requests[index]) + "\n"
        ready.wait(timeout=15)
        with lock:
            order.append(index)
            process.stdin.write(msg)
            process.stdin.flush()

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        list(pool.map(submit, range(len(requests))))
    results = [None] * len(requests)
    for index in order:
        try:
            response = lines.get(timeout=90)
        except Empty:
            count = sum(row is not None for row in results)
            raise ValueError(f"Stalled batch={phase} replies={count}/{len(requests)} next_index={index}") from None
        require(response is not None, "Service ended before acknowledging the batch")
        results[index] = json.loads(response)
    return results


def terminate(proc):
    require(proc.poll() is None, "Child process exited unexpectedly")
    if os.name == "nt":
        killed = subprocess.run([os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe"),
                                 "/F", "/PID", str(proc.pid)], capture_output=True,
                                timeout=15, creationflags=CREATION)
        require(killed.returncode == 0, "taskkill of owned child failed")
        method = "taskkill.exe"
    else:
        proc.kill()
        method = "SIGKILL"
    code = proc.wait(timeout=15)
    require(code != 0, "Expected a forced child exit")
    return dict(pid=proc.pid, exit_code=code, method=method, confirmed_exit=True)


def graceful(proc, folder):
    require(proc.poll() is None, "Expected a live service before stop")
    result = subprocess.run([sys.executable, "-m", "simple_pm.service", "stop", "--root", str(folder / "clone"),
                             "--timeout", "60"], cwd=ROOT, capture_output=True, creationflags=CREATION, timeout=70)
    require(result.returncode == 0, "Stop command failed")
    code = proc.wait(timeout=15)
    require(code == 0, "Service did not shut down cleanly")
    return dict(pid=proc.pid, exit_code=code, method="service stop", confirmed_exit=True)


def messages(folder, previous=None):
    with child(folder) as (proc, accounts, lines):
        proposals = [command(accounts, name) for name in ("alice", "bob", "author")]
        results = batch(proc, lines, proposals + [proposals[0]], "proposals")
        failures = [(i, row.get("error", "unknown")) for i, row in enumerate(results) if not row["ok"]]
        require(not failures, f"Proposal rejected {failures}")
        require(results[0] == results[3], "Replay returned a different event")
        ids = {e["result"]["task_id"]: e["result"]["event_id"] for e in results}
        require(len(set(ids.values())) == 3 and (previous is None or previous == ids), "Operation identity changed")
        denied = [command(accounts, "alice", actor="agent-bob"), dict(proposals[0], task="BETA"),
                  command(accounts, "author", "self", "review"),
                  command(accounts, "bob", version="v2"), dict(proposals[0], token="invalid")]
        refusals = batch(proc, lines, denied, "denied")
        require(all(not row["ok"] for row in refusals), "Unexpected access or duplicate was accepted")
        review = command(accounts, "peer", "review", "review")
        replies = batch(proc, lines, [review, review], "review")
        require(replies[0]["ok"] and replies[0] == replies[1], "Review duplicate")
        status = batch(proc, lines, [command(accounts, name, "read", "status") for name in ("alice", "bob", "peer")], "status")
        require(all(r["ok"] for r in status) and status[2]["result"]["next_point"] == "P",
                "No progress on independently approved plan")
        pending = sum(len(row["result"]["pending"]) for row in status)
        require(pending == (0 if previous else 4), "Unexpected pending operation count")
        exit_info = graceful(proc, folder) if previous else terminate(proc)
        return dict(ids=ids, review=replies[0]["result"]["event_id"], clients=4, denied=len(denied),
                    duplicates=2, pending=pending, service=exit_info)
def inspect(folder, results, *, confirmed=False):
    attempts = []
    totals = dict(proposed=0, reviewed=0, confirmed=0, pending=0)
    for task in TASKS:
        journal = Journal(folder / "clone", task)
        rows = journal.events()
        proposals = [row for row in rows if row["kind"] == "plan.proposed"]
        reviews = [row for row in rows if row["kind"] == "plan.reviewed"]
        require(len(proposals) == 1 and proposals[0]["event_id"] == results["ids"][task], "Duplicate proposal")
        require(len(reviews) == int(task == "SHARED"), "Wrong review scope")
        if reviews:
            require(reviews[0]["actor"] == "agent-peer" and reviews[0]["event_id"] == results["review"]
                    and reviews[0]["data"]["proposal"] == proposals[0]["event_id"], "Review mismatch")
        totals["proposed"] += 1
        totals["reviewed"] += len(reviews)
        requests = Delivery(journal)._requests()
        require(len(requests) == 1 + len(reviews), "Duplicate delivery")
        for key, row in requests.items():
            actor = row["binding"]["profile"]
            require(row["binding"]["task"] == ACCESS[actor][0] == task and row["payload"]["item"] == item(task),
                    "Delivery binding mismatch")
            if row["status"] == "confirmed":
                require(row["result"]["item"] == item(task), "Wrong confirmation")
                totals["confirmed"] += 1
            else:
                totals["pending"] += 1
            if row["status"] == "sending":
                attempts.append(dict(task=task, request=key, next_at=row["next_at"], attempts=row["attempts"]))
    require(totals["confirmed" if confirmed else "pending"] == 4, "Unexpected delivery count")
    return dict(**totals, sending=attempts)


def prepare(folder):
    folder.mkdir(parents=True, exist_ok=False)
    clone = folder / "clone"
    _git(folder, "init", "-b", "main", str(clone))
    projection = dict(items={task: dict(state=item("Draft / Planning"), description_html="") for task in TASKS},
                      reads={task: 0 for task in TASKS}, writes=[])
    write(folder / "projection.json", projection)
    original = messages(folder)
    require(inspect(folder, original)["pending"] == 4, "Expected durable local acceptance")
    with child(folder, worker=True, interrupt=True) as (worker, _, lines):
        require(lines.get(timeout=75) == "persisted-awaiting-response", "No interrupted PATCH")
        before = inspect(folder, original)
        require(len(before["sending"]) == 1 and before["sending"][0]["task"] == "ALPHA",
                "Expected one delivery in progress")
        require(len(read(folder / "projection.json")["writes"]) == 1, "Unexpected external effects")
        stopped = terminate(worker)
    baseline = dict(phase="prepare", boot_id=boot(), original=original, interrupted_worker=stopped,
                    queue=before, prepared_at=time.time(),
                    heads={task: Journal(clone, task).head() for task in TASKS})
    write(folder / "prepared.json", baseline)
    return baseline


def resume(folder, without_reboot):
    baseline = read(folder / "prepared.json")
    current = boot()
    changed = baseline["boot_id"] != current
    require(changed or without_reboot, "OS restart not observed, use --without-reboot only for a process restart")
    require(not (folder / "result.json").exists(), "This run is already complete")
    source = baseline["original"]
    clone = folder / "clone"
    require(baseline["heads"] == {task: Journal(clone, task).head() for task in TASKS},
            "Synthetic journal changed between phases")
    sending, = baseline["queue"]["sending"]
    require(sending["next_at"] > baseline["prepared_at"], "Missing persistent retry deadline")
    start = time.time()
    emit(dict(phase="waiting_for_durable_deadline", next_at=sending["next_at"],
              seconds=max(0, sending["next_at"] - start), reboot_observed=changed))
    with child(folder, worker=True) as (worker, _, lines):
        deadline = time.monotonic() + 90 + max(0, sending["next_at"] - start)
        while True:
            require(worker.poll() is None, "Worker exited before delivery")
            remaining = [op for task in TASKS for op in Delivery(Journal(clone, task)).pending()]
            if not remaining:
                break
            require(not any(op["status"] == "blocked" for op in remaining), "Worker delivery blocked")
            require(time.monotonic() < deadline, "Delivery deadline exceeded")
            try:
                worker.wait(timeout=min(4, max(0.5, sending["next_at"] - time.time())))
            except subprocess.TimeoutExpired:
                pass
        stopped = graceful(worker, folder)
    result = inspect(folder, source, confirmed=True)
    projection = read(folder / "projection.json")
    require(len(projection["writes"]) == 4 and sorted(w["profile"] for w in projection["writes"]) == sorted(ACCESS),
            "External mutation duplicated or missing")
    require(projection["items"]["SHARED"]["state"] == item("Approved / Ready"), "Missing shared review")
    require(projection["reads"]["ALPHA"] >= 4, "No read-back after lost response")
    journal = Journal(clone, "ALPHA")
    recorded = [e for e in journal.events() if e["kind"] == "delivery.attempted"
                and e["data"]["request_id"] == sending["request"]]
    require(len(recorded) == sending["attempts"] + 1 and
            recorded[-1]["data"]["next_at"] - 120 >= sending["next_at"], "Retry started before its deadline")
    replay = messages(folder, source["ids"])
    require(replay["review"] == source["review"] and inspect(folder, replay, confirmed=True) == result,
            "Replay changed the outcome")
    summary = dict(phase="resume", mode="os-reboot" if changed else "process-restart",
                   prepare_boot_id=baseline["boot_id"], current_boot_id=current, worker=stopped,
                   external_updates=projection["writes"], queue=result, replay=replay,
                   persisted_next_at=sending["next_at"], retry_started_at=recorded[-1]["data"]["next_at"] - 120,
                   recovered_request=sending["request"])
    write(folder / "result.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "resume"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--without-reboot", action="store_true")
    args = parser.parse_args()
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,60}", args.run_id), "Invalid run ID")
    folder = ROOT / "reports" / "service-restart" / args.run_id
    require(folder.resolve() == folder, "Unexpected fixture redirection")
    if args.phase == "prepare":
        require(not args.without_reboot, "Use --without-reboot only with resume")
        result = prepare(folder)
    else:
        result = resume(folder, args.without_reboot)
    emit(dict(run_id=args.run_id, **result))


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        sys.argv.pop(1)
        interrupted = sys.argv[1:2] == ["_interrupt"]
        if interrupted:
            sys.argv.pop(1)
        fixture_worker(Path(sys.argv[sys.argv.index("--root") + 1]).resolve().parent, interrupted)
    else:
        try:
            main()
        except (ValueError, TimeoutError, OSError, Empty, RuntimeError, KeyError, TypeError) as error:
            emit(dict(error=type(error).__name__, reason=str(error) if isinstance(error, ValueError) else "Probe failed"))
            raise SystemExit(2)
