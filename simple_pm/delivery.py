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
from secrets import token_bytes
import hmac

from adapters.http import ApiError
from simple_pm.context import validate_binding
from simple_pm.journal import Journal, JournalConflict, JournalUnavailable, _git, _text
from simple_pm.transports import Transport, check_acceptance, validate, git_session, instruction_intent


DEFAULT_TIMEOUT = 300


def message(request, now):
    service = "Plane" if request["operation"].startswith("plane.") else "Gitea"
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
    def __init__(self, journal, transport=None, clock=time.time, sleep=time.sleep, timeout=DEFAULT_TIMEOUT, resolver=None, stopping=None):
        self.journal = journal
        self.resolver = resolver
        self.stopping = stopping
        self._worker_view = None
        self._salt = token_bytes(32)
        self._denied = {}
        self._published_head = None
        self._publish_after = 0
        self._publish_attempts = 0
        self.transport = transport or Transport(journal)
        self.clock = clock
        self.sleep = sleep
        self.worker = str(uuid4())
        self.timeout = timeout

    def _pin(self, revision):
        ref = f"refs/simple-pm/pins/{self.journal.task_id}/{revision}"
        _git(self.journal.root, "cat-file", "-e", f"{revision}^{{commit}}")
        _git(self.journal.root, "update-ref", ref, revision)

    def enqueue(self, operation, payload, request_id, depends_on=(), actor="worker", binding=None):
        with self.journal.writing():
            return self._enqueue_locked(operation, payload, request_id, depends_on, actor, binding)

    def _enqueue_locked(self, operation, payload, request_id, depends_on, actor, binding):
        validate(operation, payload)
        if operation == "plane.sync" and payload["state"] == "Done":
            check_acceptance(self.journal, payload, request_id)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
            raise ValueError("Invalid delivery request ID")
        if not isinstance(depends_on, (list, tuple)):
            raise ValueError("Expected a sequence of request IDs")
        head, events = self.journal.snapshot()
        requests = self._requests(events)
        if request_id in depends_on or set(depends_on) - requests.keys():
            raise ValueError("Unknown or cyclic delivery dependency")
        body = dict(request_id=request_id, operation=operation, payload=payload, depends_on=list(depends_on))
        if binding is not None:
            validate_binding(binding, self.journal.task_id)
            body["binding"] = binding
        elif self.resolver is not None:
            raise PermissionError("Delivery requires a trusted initiator")
        if request_id in requests:
            if requests[request_id]["checksum"] != _digest(body):
                raise JournalConflict("Delivery request ID reused")
            return requests[request_id]
        if operation == "git.push":
            if binding is None or not _git(self.journal.root, "cat-file", "-e", payload["revision"] + "^{commit}", allowed=(0, 1, 128)).returncode:
                self._pin(payload["revision"])
        body["checksum"] = _digest(body)
        self._worker_view = None
        return self.journal.append("delivery.requested", actor, body,
                                   event_id=f"delivery-{request_id}", expected=head)["data"]

    def _requests(self, events=None):
        requests = {}
        for event in self.journal.events() if events is None else events:
            kind = event["kind"]
            if not kind.startswith("delivery."):
                continue
            data = event["data"]
            if kind == "delivery.rebuild":
                for entry in requests.values():
                    if ((entry["operation"] == "plane.instruction" or (entry["operation"] == "plane.sync"
                            and entry["payload"]["item"] is None))
                            and entry.get("result", {}).get("projection") == data["projection"]):
                        entry.update(status="pending", next_at=0, attempts=0, access_denied=False)
                continue
            key = data["request_id"]
            if kind == "delivery.requested":
                body = {k: data[k] for k in ("request_id", "operation", "payload", "depends_on")}
                if "binding" in data:
                    validate_binding(data["binding"], self.journal.task_id)
                    body["binding"] = data["binding"]
                if (_digest(body) != data["checksum"] or key in requests
                        or set(body["depends_on"]) - requests.keys()):
                    raise JournalConflict("Inconsistent delivery history")
                validate(body["operation"], body["payload"])
                requests[key] = dict(data, status="pending", attempts=0, next_at=0)
            elif kind in {"delivery.attempted", "delivery.failed", "delivery.confirmed", "delivery.resumed"}:
                requests[key].update(data)
        return requests

    def pending(self, events=None, requests=None):
        if requests is None:
            requests = self._requests(events)
        result = []
        now = self.clock()
        for request in requests.values():
            if request["status"] == "confirmed":
                continue
            if request["status"] == "retry" and now - request["since"] >= self.timeout:
                request = dict(request, status="local")
            result.append(request)
        return result

    def _record(self, action, key, **fields):
        self._worker_view = None
        return self.journal.append("delivery." + action, self.worker, dict(request_id=key, **fields))

    def restore_instruction(self, requests=None, events=None):
        """Recover both pre-link journals and a crash immediately after task closure."""
        if events is None:
            events = self.journal.events()
        intent = instruction_intent(self.journal, events)
        if not intent:
            return False
        if requests is None:
            requests = self._requests()
        if intent["request_id"] in requests or set(intent["depends_on"]) - requests.keys():
            return False
        self.enqueue(**intent)
        return True

    def rebuild_plane(self, missing_item):
        """Trusted operator explicitly confirms loss of the former managed projection."""
        head = self.journal.head()
        entries = [r for r in self._requests().values()
                   if r["operation"] == "plane.sync" and r["payload"]["item"] is None]
        confirmed = [r for r in entries if r["status"] == "confirmed"]
        if (not confirmed or confirmed[-1]["result"]["item"] != missing_item
                or any(r["status"] in {"sending", "blocked"} for r in entries)):
            raise JournalConflict("Expected the confirmed managed Plane item without outstanding conflicts")
        self._resolve(confirmed[-1])
        projection = confirmed[-1]["result"]["projection"]
        return self.journal.append("delivery.rebuild", self.worker,
                                   dict(previous_item=missing_item, projection=projection), expected=head)

    def resume(self, request_id):
        """Resume only an authorization failure with matching, restored credentials."""
        request = self._requests()[request_id]
        if request["status"] != "blocked" or not request.get("access_denied"):
            raise ValueError("Request is not waiting for access")
        self._resolve(request)
        self._record("resumed", request_id, status="pending", next_at=0, access_denied=False)
        return self._requests()[request_id]

    def _resolve(self, request):
        binding = request.get("binding")
        if binding is None and self.resolver is None:
            return None
        if binding is None or self.resolver is None:
            raise PermissionError("No credentials bound to this request")
        settings = self.resolver(binding)
        needed = "SIMPLE_PM_PLANE_TOKEN" if request["operation"].startswith("plane.") else "SIMPLE_PM_GITEA_TOKEN"
        if not settings.get(needed):
            raise PermissionError("Service credentials unavailable")
        return settings

    def _credential_tag(self, request, settings):
        values = [settings.get("SIMPLE_PM_" + service + "_TOKEN") for service in ("PLANE", "GITEA")]
        return hmac.digest(self._salt, json.dumps(values).encode(), "sha256")

    def _access_restored(self, request):
        if not request.get("access_denied") or "binding" not in request:
            return False
        try:
            settings = self._resolve(request)
        except PermissionError:
            return False
        return self._denied.get(request["request_id"]) != self._credential_tag(request, settings)

    def _dispatch(self, request, settings):
        operation = request["operation"]
        payload = request["payload"]
        key = request["request_id"]
        if settings is not None:
            transport = Transport(self.journal, settings)
            if operation == "git.push":
                with git_session(self.journal, settings):
                    return transport.send(operation, payload, request_id=key)
            return transport.send(operation, payload, request_id=key)
        if self.journal.remote:
            try:
                self.journal.sync()
            except JournalUnavailable:
                if not operation.startswith("plane."):
                    raise
        if isinstance(self.transport, Transport):
            return self.transport.send(operation, payload, request_id=key)
        return self.transport.send(operation, payload)

    def _send(self, request):
        key = request["request_id"]
        now = self.clock()
        attempts = request["attempts"] + 1
        self._record("attempted", key, attempts=attempts, status="sending", next_at=now + 120)
        settings = None
        try:
            settings = self._resolve(request)
            result = self._dispatch(request, settings)
        except (OSError, JournalUnavailable, ValueError, KeyError, TypeError) as error:
            access_denied = isinstance(error, PermissionError) or (isinstance(error, ApiError) and error.status in {401, 403})
            if access_denied and settings is not None:
                self._denied[key] = self._credential_tag(request, settings)
            transient = isinstance(error, (OSError, JournalUnavailable)) and not access_denied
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
            self._record("failed", key, reason=reason, since=since, status=status, access_denied=access_denied,
                         next_at=now + delay if transient else None, escalated=attempts >= 10)
            return
        self._denied.pop(key, None)
        self._record("confirmed", key, result=result, status="confirmed", next_at=None)

    def _has_bindings(self):
        return any("binding" in r for r in self._requests(self._worker_events()).values())

    def _publish_confirmations(self, requests):
        """Publish a confirmed tail under its recorded authority, including after restart."""
        if not self.resolver or not self.journal.remote or self.clock() < self._publish_after:
            return
        head = self.journal.head()
        if not head or self._published_head == head:
            return
        events = self._worker_events()
        if not events or events[-1]["kind"] != "delivery.confirmed":
            return
        request = requests.get(events[-1]["data"]["request_id"])
        if not request or "binding" not in request:
            return
        try:
            settings = self._resolve(request)
            with git_session(self.journal, settings), self.journal.writing():
                if self.journal.head() != head:
                    return
                self.journal.sync()
            self._published_head = head
            self._publish_attempts = 0
        except JournalUnavailable:
            self._publish_attempts += 1
            self._publish_after = self.clock() + retry_delay(self._publish_attempts, None, self.clock())
        except (PermissionError, KeyError, ValueError) as error:
            if isinstance(error, JournalConflict):
                raise
            self._publish_after = self.clock() + self.timeout

    def _worker_events(self):
        """Reuse the last immutable snapshot only as long as the task ref has not changed."""
        head = self.journal.head()
        if self._worker_view is None or self._worker_view[0] != head:
            self._worker_view = head, self.journal._events(head)
        return self._worker_view[1]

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
            if self.journal.remote and self.resolver is None and not self._has_bindings():
                try:
                    self.journal.sync()
                except JournalUnavailable:
                    pass
            events = self._worker_events()
            requests = self._requests(events)
            if any(intent["request_id"] not in requests for event in events
                   for intent in event["data"].get("delivery_intents", [])):
                from simple_pm.lifecycle import restore_deliveries
                restore_deliveries(self.journal, resolver=self.resolver)
                events = self.journal.events()
                requests = self._requests(events)
            if self.restore_instruction(requests, events):
                requests = self._requests()
            results = []
            for key, request in requests.items():
                if self.stopping and self.stopping():
                    break
                if request["status"] == "blocked" and self._access_restored(request):
                    request = requests[key] = self.resume(key)
                if request["status"] in {"blocked", "confirmed"} or request["next_at"] > self.clock():
                    continue
                if any(requests[dep]["status"] != "confirmed" for dep in request["depends_on"]):
                    continue
                self._send(request)
                requests[key] = self._requests()[key]
                results.append(requests[key])
            self._publish_confirmations(requests)
            if results and self.journal.remote and self.resolver is None and not self._has_bindings():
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
