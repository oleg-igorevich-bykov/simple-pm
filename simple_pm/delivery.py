"""Durable outbox. Git is the queue, SQLite provides only a per-task process lock."""
import argparse
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from adapters.http import ApiError
from simple_pm.journal import Journal, JournalConflict, JournalUnavailable, _git, _text
from simple_pm.transports import Transport, check_acceptance, validate


DEFAULT_TIMEOUT = 300


def message(request, now):
    service = "Plane" if request["operation"] == "plane.sync" else "Gitea"
    prefix = f"{request['request_id']} · {service}."
    if request["status"] == "confirmed":
        return f"{prefix} Доставка подтверждена."
    if request["status"] == "blocked":
        return f"{prefix} Нужна сверка. {request['reason']}."
    if any(request.get(key) for key in ("since", "reason")):
        delay = max(0, round(request["next_at"] - now))
        mode = " Локальное накопление." if request["status"] == "local" else ""
        escalation = " Требуется разбор повторных сбоев." if request.get("escalated") else ""
        return (f"{prefix} Сбой связи. {request.get('reason', 'Ответ не подтверждён')}."
                f"{mode} Повтор через {delay} с.{escalation}")
    return f"{prefix} Операция сохранена локально и ожидает доставки."


def retry_delay(attempt, retry_after, now):
    delay = min(DEFAULT_TIMEOUT, 2 ** min(attempt, 9))
    if retry_after is not None:
        try:
            delay = max(delay, int(retry_after))
        except (ValueError, TypeError):
            try:
                delay = max(delay, parsedate_to_datetime(retry_after).timestamp() - now)
            except (ValueError, TypeError, OverflowError):
                pass
    return delay


def _digest(body):
    return sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode()).hexdigest()


class Delivery:
    def __init__(self, journal, transport=None, clock=time.time, sleep=time.sleep, timeout=DEFAULT_TIMEOUT):
        self.journal = journal
        self.transport = transport or Transport(journal)
        self.clock = clock
        self.sleep = sleep
        self.worker = str(uuid4())
        self.timeout = timeout

    def _pin(self, revision):
        ref = f"refs/simple-pm/pins/{self.journal.task_id}/{revision}"
        _git(self.journal.root, "cat-file", "-e", f"{revision}^{{commit}}")
        _git(self.journal.root, "update-ref", ref, revision)

    def enqueue(self, operation, payload, request_id, depends_on=(), actor="worker"):
        validate(operation, payload)
        if operation == "plane.sync" and payload["state"] == "Done":
            check_acceptance(self.journal, payload, request_id)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
            raise ValueError("Invalid delivery request ID")
        if not isinstance(depends_on, (list, tuple)):
            raise ValueError("Expected a sequence of request IDs")
        head = self.journal.head()
        requests = self._requests()
        if request_id in depends_on or set(depends_on) - requests.keys():
            raise ValueError("Unknown or cyclic delivery dependency")
        body = dict(request_id=request_id, operation=operation, payload=payload, depends_on=list(depends_on))
        if request_id in requests:
            if requests[request_id]["checksum"] != _digest(body):
                raise JournalConflict("Delivery request ID reused")
            return requests[request_id]
        if operation == "git.push":
            self._pin(payload["revision"])
        body["checksum"] = _digest(body)
        return self.journal.append("delivery.requested", actor, body,
                                   event_id=f"delivery-{request_id}", expected=head)["data"]

    def _requests(self):
        requests = {}
        for event in self.journal.events():
            kind = event["kind"]
            if not kind.startswith("delivery."):
                continue
            data = event["data"]
            key = data["request_id"]
            if kind == "delivery.requested":
                body = {k: data[k] for k in ("request_id", "operation", "payload", "depends_on")}
                if (_digest(body) != data["checksum"] or key in requests
                        or set(body["depends_on"]) - requests.keys()):
                    raise JournalConflict("Inconsistent delivery history")
                validate(body["operation"], body["payload"])
                requests[key] = dict(data, status="pending", attempts=0, next_at=0)
            elif kind in {"delivery.attempted", "delivery.failed", "delivery.confirmed"}:
                requests[key].update(data)
        return requests

    def pending(self):
        requests = self._requests().values()
        for request in requests:
            if request["status"] == "retry" and self.clock() - request["since"] >= self.timeout:
                request["status"] = "local"
        return [r for r in requests if r["status"] != "confirmed"]

    def _record(self, action, key, **fields):
        return self.journal.append("delivery." + action, self.worker, dict(request_id=key, **fields))

    def _send(self, request):
        key = request["request_id"]
        now = self.clock()
        attempts = request["attempts"] + 1
        self._record("attempted", key, attempts=attempts, status="sending", next_at=now + 120)
        try:
            if self.journal.remote:
                try:
                    self.journal.sync()
                except JournalUnavailable:
                    # A Plane update may proceed with the Git host offline.
                    if request["operation"] != "plane.sync":
                        raise
            if isinstance(self.transport, Transport):
                result = self.transport.send(request["operation"], request["payload"], request_id=key)
            else:
                result = self.transport.send(request["operation"], request["payload"])
        except (OSError, JournalUnavailable, ValueError, KeyError, TypeError) as error:
            transient = isinstance(error, (OSError, JournalUnavailable))
            reason = type(error).__name__
            if isinstance(error, ApiError):
                transient = error.status in {408, 429, 500, 502, 503, 504}
                reason = f"HTTP {error.status}"
            if isinstance(error, JournalConflict):
                raise
            now = self.clock()
            since = request.get("since", now)
            delay = retry_delay(attempts, getattr(error, "retry_after", None), now)
            status = "blocked"
            if transient:
                status = "local" if now - since >= self.timeout else "retry"
            self._record("failed", key, reason=reason, since=since, status=status,
                         next_at=now + delay if transient else None, escalated=attempts >= 10)
            return
        self._record("confirmed", key, result=result, status="confirmed", next_at=None)

    def process(self):
        common = Path(_text(self.journal.root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        lock = common / f"simple-pm-{self.journal.task_id}.sqlite3"
        with closing(sqlite3.connect(lock, timeout=0)) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return []
                raise
            if self.journal.remote:
                try:
                    self.journal.sync()
                except JournalUnavailable:
                    pass
            requests = self._requests()
            results = []
            for key, request in requests.items():
                if request["status"] in {"blocked", "confirmed"} or request["next_at"] > self.clock():
                    continue
                if any(requests[dep]["status"] != "confirmed" for dep in request["depends_on"]):
                    continue
                self._send(request)
                requests[key] = self._requests()[key]
                results.append(requests[key])
            if results and self.journal.remote:
                try:
                    self.journal.sync()
                except JournalUnavailable:
                    pass
            return results

    def wait(self, request_id, timeout=None):
        if timeout is None:
            timeout = self.timeout
        requests = self._requests()
        request = requests[request_id]
        dependencies = {request_id}
        for key in reversed(requests):
            if key in dependencies and requests[key]["status"] != "confirmed":
                dependencies.update(requests[key]["depends_on"])
        deadline = self.clock() + timeout
        while request["status"] not in {"confirmed", "blocked"}:
            now = self.clock()
            pending = [requests[key] for key in dependencies if requests[key]["status"] != "confirmed"]
            for entry in pending:
                if entry["status"] == "blocked":
                    return {**request, "status": "blocked", "reason": entry["reason"]}
                if "since" in entry:
                    deadline = min(deadline, entry["since"] + timeout)
            if now >= deadline:
                return {**request, "status": "local"}
            ready = [entry for entry in pending if all(
                requests[dep]["status"] == "confirmed" for dep in entry["depends_on"])]
            next_request = min(ready, key=lambda entry: entry["next_at"])
            if next_request["next_at"] > now:
                print(message(next_request, now), file=sys.stderr, flush=True)
                self.sleep(min(deadline, next_request["next_at"]) - now)
            elif not self.process():
                self.sleep(min(1, max(0, deadline - self.clock())))
            requests = self._requests()
            request = requests[request_id]
        return request


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--task", required=True)
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--local-after", type=float, default=DEFAULT_TIMEOUT)
    actions = parser.add_subparsers(dest="action", required=True)
    enqueue = actions.add_parser("enqueue")
    enqueue.add_argument("operation")
    enqueue.add_argument("request_id")
    enqueue.add_argument("payload", type=json.loads)
    enqueue.add_argument("--after", action="append", default=[])
    actions.add_parser("status")
    actions.add_parser("once")
    worker = actions.add_parser("worker")
    worker.add_argument("--interval", type=float, default=30)
    wait = actions.add_parser("wait")
    wait.add_argument("request_id")
    wait.add_argument("--timeout", type=float)
    args = parser.parse_args()
    try:
        root = _text(args.root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        delivery = Delivery(Journal(root, args.task, args.remote), timeout=args.local_after)
        if args.action == "enqueue":
            result = delivery.enqueue(args.operation, args.payload, args.request_id, args.after)
        elif args.action == "status":
            result = delivery.pending()
        elif args.action == "wait":
            result = delivery.wait(args.request_id, args.timeout)
        elif args.action == "worker":
            if args.interval <= 0:
                raise ValueError("Expected a positive polling interval")
            while True:
                for update in delivery.process():
                    print(message(update, time.time()), flush=True)
                time.sleep(args.interval)
        else:
            result = delivery.process()
        for row in result if isinstance(result, list) else [result]:
            print(message({**row, "status": row.get("status", "pending")}, time.time()))
    except (ValueError, KeyError, OSError, JournalUnavailable, sqlite3.Error) as error:
        parser.exit(2, f"Delivery failed: {type(error).__name__}\n")


if __name__ == "__main__":
    main()
