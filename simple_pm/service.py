"""Local Simple PM service. A trusted launcher owns the repository and profiles."""

import argparse
import json
import os
from pathlib import Path
import sys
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
                                                 resolver=self.registry.resolve)
                    workers[task].process()
                except Exception as error:
                    print(f"Delivery unavailable for {task}: {type(error).__name__}",
                          file=sys.stderr, flush=True)
            stop.wait(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--remote")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--worker-only", action="store_true")
    args = parser.parse_args()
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
    stop = Event()
    if args.worker_only:
        service.deliver(stop, args.interval)
        return
    worker = Thread(target=service.deliver, args=(stop, args.interval), daemon=True)
    worker.start()
    try:
        service.serve(sys.stdin, sys.stdout)
    finally:
        stop.set()
        worker.join()


if __name__ == "__main__":
    main()
