"""Local Simple PM service. A trusted launcher owns the repository and profiles."""

import argparse
import io
import json
import math
import os
from pathlib import Path
import sys
from queue import Empty, Queue
from threading import Event, Thread

from .context import ContextRegistry
from .delivery import Delivery
from .journal import Journal
from .lifecycle import Lifecycle, trusted_repositories
from .transports import git_session


class Service:
    def __init__(self, root, registry, remote=None, policy="automatic", merger_ids=()):
        self.root = Path(root).resolve(strict=True)
        self.registry = registry
        self.remote = remote
        self.policy = policy
        self.merger_ids = merger_ids

    def handle(self, message):
        fields = {"token", "task", "operation_id", "action", "data"}
        if not isinstance(message, dict) or message.keys() != fields:
            raise ValueError("Invalid message fields")
        action, data = message["action"], message["data"]
        if not isinstance(action, str) or not isinstance(data, dict):
            raise ValueError("Invalid command")
        context = self.registry.authenticate(message["token"], message["operation_id"], message["task"])
        context.authorize(action, context.actor, context.task)
        if data.keys() & {"actor", "role", "roles", "context", "profile", "token", "settings",
                         "action", "session", "user", "operation_id", "task", "binding"}:
            raise PermissionError("Identity fields are service-owned")
        settings = self.registry.resolve(context.binding())
        journal = Journal(self.root, context.task, self.remote)
        flow = Lifecycle(journal, {context.actor: context.roles}, self.policy,
                         trusted_repositories(settings), self.merger_ids,
                         settings.get("SIMPLE_PM_PLANE_ITEM"), context=context)
        if self.remote:
            with git_session(journal, settings):
                return flow.apply(action, context.actor, **data)
        return flow.apply(action, context.actor, **data)

    def serve(self, source, sink):
        """A malformed line must not reveal request data or interrupt other users."""
        for line in source:
            try:
                result = self.handle(json.loads(line))
                reply = json.dumps({"ok": True, "result": result}, ensure_ascii=False)
            except Exception as error:
                reply = json.dumps({"ok": False, "error": type(error).__name__})
            sink.write(reply + "\n")
            sink.flush()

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
        while not stop.is_set():
            for task in self.registry.tasks():
                if stop.is_set():
                    return
                try:
                    if task not in workers:
                        workers[task] = Delivery(Journal(self.root, task, self.remote),
                                                 resolver=self.registry.resolve, stopping=stop.is_set)
                    workers[task].process()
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
        worker = Thread(target=service.deliver, args=(stop, args.interval))
        worker.start()
        try:
            if os.name == "nt":
                service.serve_until_stopped(stop)
            else:
                service.serve(sys.stdin, sys.stdout)
        finally:
            stop.set()
            worker.join()
    finally:
        if os.name == "nt":
            stop.close()


if __name__ == "__main__":
    main()
