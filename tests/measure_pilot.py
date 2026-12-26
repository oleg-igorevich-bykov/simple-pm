"""Local synthetic gates from docs/pilot-checks.md. Run with python tests/measure_pilot.py."""
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from adapters.gitea import Gitea
from adapters.http import ApiError
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal
from simple_pm.transports import Transport
from simple_pm.worktrees import Worktrees, check_run


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          timeout=60, encoding="utf-8").stdout.strip()


def history(repo, clone):
    journal = Journal(repo, "History", "origin")
    owner = Worktrees(repo, "History").enter(["initial"], "pilot", ttl=3600)
    for index in range(len(journal.events()), 100):
        journal.append("pilot.progress", "pilot", {"sequence": index})
    journal.sync()
    original = journal.events()
    samples = []
    for _ in range(20):
        start = perf_counter()
        events = journal.events()
        run = check_run(events, "initial", "pilot", owner["run_id"])
        samples.append(perf_counter() - start)
        if run["actor"] != "pilot" or events != original or len(events) != 100:
            raise ValueError("Incorrect owner or event sequence")
    p95 = sorted(samples)[math.ceil(0.95 * len(samples)) - 1]
    yield "read", dict(samples=len(samples), events=len(events), p95_seconds=p95,
                       limit_seconds=2, passed=p95 <= 2)
    fresh = Journal(clone, "History", "origin")
    if fresh.head() is not None:
        raise ValueError("Restore requires a clean clone")
    start = perf_counter()
    fresh.sync()
    recovered = fresh.events()
    elapsed = perf_counter() - start
    yield "restore", dict(samples=1, events=len(recovered), seconds=elapsed, limit_seconds=15,
                          identical=original == recovered, passed=elapsed <= 15 and original == recovered)


def concurrent(repo, points):
    ready = Barrier(2, timeout=30)

    def enter(point, actor):
        service = Worktrees(repo, "Race")
        ready.wait()
        start = perf_counter()
        try:
            result = service.enter([point], actor)
            path = result["path"]
        except ValueError as error:
            if "No available point" not in str(error):
                raise
            path = None
        return path, perf_counter() - start

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(enter, points, ("one", "two")))
    paths = [path for path, _ in results if path]
    times = [elapsed for _, elapsed in results]
    expected = len(set(points))
    limit = 15 if expected == 1 else 30
    accessible = all(Path(path).is_dir() and git(path, "rev-parse", "--is-inside-work-tree") == "true"
                     for path in paths)
    return dict(samples=2, points=points, seconds=times, limit_seconds=limit, winners=len(paths),
                accessible=accessible, passed=(max(times) <= limit and accessible
                                               and len(paths) == len(set(paths)) == expected))


def payload(index):
    return dict(item=str(UUID(int=index + 1)), state="In Progress", expected_state="Approved / Ready")


def recover_queue(repo, clone):
    calls = []

    class Service:
        def send(self, operation, body):
            calls.append(body["item"])
            return {"item": body["item"]}

    journal = Journal(repo, "Queue")
    queue = Delivery(journal, Service())
    for index in range(5):
        queue.enqueue("plane.sync", payload(index), f"item-{index}")
    queue.process()
    for index in range(5, 10):
        queue.enqueue("plane.sync", payload(index), f"item-{index}")
    Journal(repo, "Queue", "origin").sync()
    restored = Journal(clone, "Queue", "origin")
    start = perf_counter()
    restored.sync()
    worker = Delivery(restored, Service())
    pending = sorted(row["request_id"] for row in worker.pending())
    elapsed = perf_counter() - start
    worker.process()
    expected = [f"item-{index}" for index in range(5, 10)]
    intact = (pending == expected and not worker.pending()
              and calls == [payload(index)["item"] for index in range(10)])
    return dict(samples=1, requests=10, confirmed_before_loss=5, pending=pending, sends=len(calls),
                seconds=elapsed, limit_seconds=30, passed=elapsed <= 30 and intact)


class Clock:
    now = 1000

    def advance(self, seconds):
        self.now += seconds


def retry(repo, status):
    clock = Clock()
    journal = Journal(repo, f"Retry-{status}")
    calls = []

    class Service:
        def send(self, operation, body):
            calls.append(clock.now)
            if len(calls) == 1:
                raise ApiError(status, "600")
            return {"item": body["item"]}

    def restart():
        return Delivery(journal, Service(), clock=lambda: clock.now, sleep=clock.advance, timeout=300)

    queue = restart()
    queue.enqueue("plane.sync", payload(0), "probe")
    initial = queue.process()[0]
    clock.advance(100)
    waiting = restart().wait("probe")
    repeated = restart().wait("probe")
    expired = clock.now
    clock.advance(300)
    result = restart().process()
    passed = (initial["status"] == "retry" and waiting["status"] == repeated["status"] == "local"
              and expired == 1300 and calls == [1000, 1600] and len(result) == 1
              and result[0]["status"] == "confirmed")
    return dict(samples=1, http=status, timeout=300, retry_after=600, calls=calls,
                elapsed_at_restart_limit=expired - 1000, passed=passed)


def reconcile(repo):
    journal = Journal(repo, "Pull")
    service = Transport(journal)
    clock = Clock()
    queue = Delivery(journal, service, clock=lambda: clock.now)
    provider = Gitea("https://example.invalid", "team/project", "")
    revision = "a" * 40
    body = dict(head="spm/topic", base="main", revision=revision, title="Pilot")
    pulls = []

    def request(method, path, body=None):
        if method == "POST":
            pulls.append(dict(number=7, title=body["title"], state="open", base={"ref": body["base"]},
                              head=dict(ref=body["head"], sha=revision, repo={"full_name": provider.repo})))
            raise ApiError(502, "600")
        if "/git/refs/" in path:
            return [{"object": {"sha": revision}}]
        return pulls if path.endswith("page=1") else []

    with patch.object(service, "_gitea", return_value=provider), patch.object(provider.api, "request", request):
        queue.enqueue("gitea.pr", body, "pull")
        first = queue.process()[0]
        clock.now = first["next_at"]
        result = queue.process()[0]
    return dict(samples=1, creations=len(pulls), passed=(len(pulls) == 1 and first["status"] == "retry"
                and result["status"] == "confirmed" and result["result"]["number"] == 7))


def measure(folder, checks):
    remote, repo, clone = folder / "pilot.git", folder / "one", folder / "two"
    git(folder, "init", "--bare", "-b", "main", str(remote))
    git(folder, "clone", str(remote), str(repo))
    (repo / "README.md").write_text("Synthetic pilot fixture\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=Pilot", "-c", "user.email=pilot@example.invalid",
        "commit", "-m", "Synthetic baseline")
    git(repo, "push", "origin", "main")
    git(folder, "clone", "--no-local", str(remote), str(clone))
    checks.update(history(repo, clone))
    checks["same_point"] = concurrent(repo, ["A", "A"])
    checks["distinct_points"] = concurrent(repo, ["B", "C"])
    checks["queue"] = recover_queue(repo, clone)
    for status in (429, 502):
        checks[f"retry_{status}"] = retry(repo, status)
    checks["lost_response"] = reconcile(repo)


def main():
    checks = {}
    summary = dict(profile="synthetic-local", system=platform.platform(), arch=platform.machine(),
                   cpu=platform.processor(), logical_cpus=os.cpu_count(), python=platform.python_version(),
                   checks=checks)
    try:
        cache = ROOT / ".cache"
        if cache.resolve() != cache:
            raise ValueError("Expected local project cache")
        cache.mkdir(exist_ok=True)
        for key in list(os.environ):
            if key.startswith("GIT_"):
                del os.environ[key]
        os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                          GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
        with TemporaryDirectory(dir=cache, prefix="pilot-") as directory:
            folder = Path(directory)
            summary["git"] = git(folder, "--version")
            measure(folder, checks)
        summary["passed"] = len(checks) == 8 and all(row["passed"] for row in checks.values())
    except Exception as error:
        summary.update(passed=False, error=f"{type(error).__name__}: {error}")
    print(json.dumps(summary, ensure_ascii=True, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
