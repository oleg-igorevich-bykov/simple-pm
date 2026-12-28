"""Local Simple PM service. A trusted launcher owns the repository and profiles."""

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import io
import json
import math
import os
from pathlib import Path
import sys
from queue import Empty, Queue
from threading import Event, Lock, Thread

from . import audit
from .context import ContextRegistry
from .delivery import Delivery
from .journal import Journal
from .lifecycle import Lifecycle, trusted_repositories
from .transports import git_session


class _LocalStatus:
    """One immutable projection per task. Only local writers and the worker refresh it."""

    def __init__(self, journal):
        self.journal = journal
        self.delivery = Delivery(journal)
        self.writer = Lock()
        self.current = None
        self.refresh()

    def refresh(self):
        # Serialize refreshes, not reads. Pin under the same lock so that a
        # slower worker cannot replace a more recent command result.
        with self.writer:
            if self.current and self.current[0] == self.journal.head():
                return
            projection = Lifecycle(self.journal, {})
            projection._snapshot()
            fields = projection._status_fields()
            requests = self.delivery._requests(projection.events)
            self.current = projection.head, fields, requests

    def read(self, context):
        if context.task != self.journal.task_id:
            raise PermissionError("Status request belongs to another task")
        _, fields, requests = self.current
        return deepcopy(dict(fields, pending=self.delivery.pending(requests=requests)))


class Service:
    def __init__(self, root, registry, remote=None, policy="automatic", merger_ids=()):
        self.root = Path(root).resolve(strict=True)
        self.registry = registry
        self.remote = remote
        self.policy = policy
        self.merger_ids = merger_ids
        self.views = {}

    def warm(self):
        """Pin each authorized local task before announcing readiness."""
        self.views = {task: _LocalStatus(Journal(self.root, task)) for task in self.registry.tasks()}

    def handle(self, message):
        if isinstance(message, dict) and message.get("action") == "admission":
            from .admission_client import validate_request
            validate_request(message)
            return self.observe(message)
        context = None
        with audit.service_scope():
            try:
                fields = {"token", "task", "operation_id", "action", "data"}
                if not isinstance(message, dict) or message.keys() != fields:
                    raise ValueError("Invalid message fields")
                context = self.registry.authenticate(message["token"], message["operation_id"], message["task"])
                return self._command(message, context)
            except Exception as error:
                try:
                    audit.internal(self.root, message, error, context)
                except Exception:
                    pass  # Audit failure cannot replace the command's own error.
                raise

    def observe(self, request):
        """The hook observes intentions. Its result never authorizes a mutation."""
        from .admission import evaluate
        from .admission_client import decision
        try:
            reason, assignment = evaluate(self, request)
        except Exception:
            reason, assignment = "internal_error", {}
        try:
            reason = audit.record(self.root, request, reason, assignment) or "internal_error"
        except Exception:
            reason = "internal_error"
        return decision(request["request_id"], reason)

    def _command(self, message, context):
        action, data = message["action"], message["data"]
        if not isinstance(action, str) or not isinstance(data, dict):
            raise ValueError("Invalid command")
        context.authorize(action, context.actor, context.task)
        if data.keys() & {"actor", "role", "roles", "context", "profile", "token", "settings",
                         "action", "session", "user", "operation_id", "task", "binding"}:
            raise PermissionError("Identity fields are service-owned")
        settings = self.registry.resolve(context.binding())
        view = self.views.get(context.task)
        if view is None:
            view = self.views.setdefault(context.task, _LocalStatus(Journal(self.root, context.task)))
        if action == "status":
            return view.read(context)
        journal = Journal(self.root, context.task, self.remote)
        flow = Lifecycle(journal, {context.actor: context.roles}, self.policy,
                         trusted_repositories(settings), self.merger_ids,
                         settings.get("SIMPLE_PM_PLANE_ITEM"), context=context)
        try:
            if self.remote:
                with git_session(journal, settings):
                    return flow.apply(action, context.actor, **data)
            return flow.apply(action, context.actor, **data)
        finally:
            view.refresh()

    def _reply(self, message):
        try:
            result = self.handle(message)
            return json.dumps(dict(ok=True, result=result), ensure_ascii=False)
        except Exception as error:
            return json.dumps(dict(ok=False, error=type(error).__name__))

    def serve(self, source, sink):
        """Read independent tasks concurrently, retaining one ordered JSONL channel."""
        replies = Queue(maxsize=8)
        failures = []

        def publish():
            while True:
                future = replies.get()
                try:
                    if future is None:
                        return
                    if not failures:
                        sink.write(future.result() + "\n")
                        sink.flush()
                except Exception as error:
                    # Keep draining the bounded queue so a broken pipe cannot
                    # strand the accepting thread inside join() during shutdown.
                    if not failures:
                        failures.append(error)
                finally:
                    replies.task_done()

        writer = Thread(target=publish, name="simple-pm-replies")
        writer.start()
        try:
            with ExitStack() as resources:
                lanes = [resources.enter_context(ThreadPoolExecutor(max_workers=1,
                         thread_name_prefix=f"simple-pm-status-{i}")) for i in range(3)]
                active = [[] for _ in lanes]
                for line in source:
                    if failures:
                        break
                    try:
                        message = json.loads(line)
                    except (TypeError, ValueError, RecursionError):
                        message = None
                    if (isinstance(message, dict) and message.get("action") == "status"
                            and isinstance(message.get("task"), str)):
                        # Git refs can alias by case on Windows. An occupied task
                        # always stays on its existing serial lane.
                        key = message["task"].casefold()
                        for queue in active:
                            queue[:] = [(k, f) for k, f in queue if not f.done()]
                        lane = next((i for i, queue in enumerate(active) if any(k == key for k, _ in queue)),
                                    min(range(len(active)), key=lambda i: len(active[i])))
                        future = lanes[lane].submit(self._reply, message)
                        active[lane].append((key, future))
                    else:
                        # A command can mutate the journal. Drain all earlier
                        # reads before handling it, then admit the next request.
                        replies.join()
                        if failures:
                            break
                        future = Future()
                        future.set_result(self._reply(message))
                    replies.put(future)
        finally:
            replies.put(None)
            writer.join()
        if failures:
            raise failures[0]

    def serve_until_stopped(self, stop):
        """Only this private reader may block. It never locks the interpreter's stdin buffer."""
        incoming = Queue(maxsize=1)
        if sys.stdin is None:
            stop.wait()
            return
        descriptor = sys.stdin.fileno()
        encoding, errors = sys.stdin.encoding, sys.stdin.errors

        def read_lines():
            try:
                # The OS releases the borrowed descriptor at process exit.
                with io.TextIOWrapper(io.BufferedReader(io.FileIO(descriptor, "rb", closefd=False)),
                                      encoding=encoding, errors=errors) as source:
                    for line in source:
                        if stop.is_set():
                            return
                        incoming.put(line)
            finally:
                incoming.put(None)

        def accepted():
            while not stop.is_set():
                try:
                    line = incoming.get(timeout=0.1)
                except Empty:
                    continue
                if line is None or stop.is_set():
                    return
                yield line

        Thread(target=read_lines, daemon=True, name="simple-pm-stdin").start()
        self.serve(accepted(), sys.stdout)

    def deliver(self, stop, interval):
        """Run one pass at startup and poll the persistent journal without an agent."""
        workers = {}
        if self.remote:
            from .background import BackgroundReader
            reader = BackgroundReader(self.root, self.registry, self.remote)
        while not stop.is_set():
            for task in self.registry.tasks():
                if stop.is_set():
                    return
                try:
                    if task not in workers:
                        workers[task] = Delivery(Journal(self.root, task, self.remote),
                                                 resolver=self.registry.resolve, stopping=stop.is_set)
                    if self.remote:
                        try:
                            reader.refresh(task)
                        finally:
                            if task in self.views:
                                self.views[task].refresh()
                    if stop.is_set():
                        return
                    try:
                        workers[task].process()
                    finally:
                        if task in self.views:
                            self.views[task].refresh()
                except Exception as error:
                    print(f"Delivery unavailable for {task}: {type(error).__name__}",
                          file=sys.stderr, flush=True)
            stop.wait(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=("start", "stop"), default="start")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=60, help="Wait for service exit in seconds (default 60)")
    parser.add_argument("--remote")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--worker-only", action="store_true")
    parser.add_argument("--admission", action="store_true",
                        help="Observe local Agent Rules events over a private user channel")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 4294967:
        parser.error("Expected a positive finite timeout up to 4294967 seconds")
    if args.command == "stop":
        if os.name != "nt":
            parser.error("The local stop command requires Windows")
        from .service_control import request_stop
        for key in ("SIMPLE_PM_PROFILES_JSON", "SIMPLE_PM_GITEA_TOKEN", "SIMPLE_PM_PLANE_TOKEN"):
            os.environ.pop(key, None)
        try:
            status = request_stop(args.root, args.timeout)
        except OSError as error:
            parser.exit(2, f"Cannot access local service: {type(error).__name__}\n")
        if status == "absent":
            parser.exit(0, "Simple PM is not running for this root.\n")
        if status == "stopped":
            parser.exit(0, "Simple PM has exited.\n")
        if status == "starting":
            parser.exit(3, "Simple PM is starting. Retry the stop command.\n")
        parser.exit(3, "Timed out waiting for Simple PM to exit. Shutdown is still requested.\n")
    if args.interval < 1:
        parser.error("Expected a positive interval")
    if args.worker_only and args.admission:
        parser.error("Admission requires a serving process")
    try:
        # Consume bootstrap credentials before starting Git or any worker.
        registry = ContextRegistry(json.loads(os.environ.pop("SIMPLE_PM_PROFILES_JSON")))
        for key in ("SIMPLE_PM_PLANE_TOKEN", "SIMPLE_PM_GITEA_TOKEN"):
            os.environ.pop(key, None)
        service = Service(args.root, registry, args.remote,
                          os.environ.get("SIMPLE_PM_ACCEPTANCE", "automatic"),
                          json.loads(os.environ.get("SIMPLE_PM_ALLOWED_MERGER_IDS", "[]")))
    except (KeyError, TypeError, ValueError, OSError):
        parser.exit(2, "Invalid service configuration\n")
    if not args.worker_only:
        try:
            service.warm()
        except Exception as error:
            parser.exit(2, f"Cannot load service journal: {type(error).__name__}\n")
    if os.name == "nt":
        from .service_control import ServiceControl
        try:
            stop = ServiceControl(service.root)
        except FileExistsError:
            parser.exit(2, "Simple PM is already running for this root.\n")
        except OSError as error:
            parser.exit(2, f"Cannot register Simple PM: {type(error).__name__}\n")
    else:
        stop = Event()
    try:
        if args.worker_only:
            service.deliver(stop, args.interval)
            return
        with ExitStack() as resources:
            if args.admission:
                from .admission_ipc import observe_channel
                resources.enter_context(observe_channel(service))
            worker = Thread(target=service.deliver, args=(stop, args.interval))
            worker.start()
            resources.callback(worker.join)
            resources.callback(stop.set)
            if os.name == "nt":
                service.serve_until_stopped(stop)
            else:
                service.serve(sys.stdin, sys.stdout)
    finally:
        if os.name == "nt":
            stop.close()


if __name__ == "__main__":
    main()
