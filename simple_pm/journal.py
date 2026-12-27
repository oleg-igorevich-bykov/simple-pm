"""Append-only task events, shared by linked worktrees and published explicitly."""
import json
import os
import re
import subprocess
import sqlite3
from contextlib import closing
from threading import local
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from adapters.gitea import sha


class JournalConflict(ValueError):
    """Another writer changed the expected history or reused an event ID."""


class JournalUnavailable(RuntimeError):
    """Git could not confirm storage or publication."""


_git_config = ContextVar("git_config", default=None)


@contextmanager
def git_config(options):
    """Pass per-operation Git configuration by environment without mutating the process."""
    handle = _git_config.set(options)
    try:
        yield
    finally:
        _git_config.reset(handle)


def _git_environment():
    options = _git_config.get()
    if options is None:
        return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "SIMPLE_PM_", "SSH_ASKPASS"))}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT=str(len(options)))
    for index, (key, value) in enumerate(options):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def _git(root, *args, content=None, allowed=(0,), index_file=None):
    environment = _git_environment()
    if index_file is not None:
        environment["GIT_INDEX_FILE"] = str(index_file)
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(root), *args],
            input=content, stdin=subprocess.DEVNULL if content is None else None,
            capture_output=True, timeout=45,
            env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        raise JournalUnavailable(f"Git {args[0]} unavailable") from None
    if result.returncode not in allowed:
        # Git diagnostics may contain credentials from remote configuration.
        raise JournalUnavailable(f"Git {args[0]} failed")
    return result


def _text(root, *args, **kwargs):
    return _git(root, *args, **kwargs).stdout.decode("utf-8").strip()


def _required(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty string")
    return value


_writing = local()


class Journal:
    def __init__(self, root, task_id, remote=None):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", _required(task_id)):
            raise ValueError("Invalid task ID")
        self.root = Path(root)
        self.task_id = task_id
        self._common_dir = None
        self.observed_remote = None
        self.ref = f"refs/simple-pm/journal/{task_id}"
        self.remote_ref = f"refs/heads/simple-pm/journal/{task_id}"
        self.remote = None if remote is None else _required(os.fspath(remote))

    def common_dir(self):
        if self._common_dir is None:
            common = _text(self.root, "rev-parse", "--path-format=absolute", "--git-common-dir")
            self._common_dir = Path(common).resolve(strict=True)
        return self._common_dir

    @contextmanager
    def writing(self):
        """Serialize updates in this clone, including linked worktrees and other processes.

        The delivery pass uses its own independent lock. No network adapter for
        Plane runs under the writer lock. A nested call for the same task shares
        the transaction even if it comes from a different Journal instance.
        """
        lock = self.common_dir() / f"simple-pm-writer-{self.task_id}.sqlite3"
        owner = (os.getpid(), lock)
        active = getattr(_writing, "active", None)
        if active is None:
            active = _writing.active = set()
        if owner in active:
            yield
            return
        try:
            with closing(sqlite3.connect(lock, timeout=120)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                active.add(owner)
                try:
                    yield
                finally:
                    active.remove(owner)
        except sqlite3.OperationalError as error:
            raise JournalUnavailable("Task journal writer lock unavailable") from error

    def snapshot(self):
        """Read one immutable revision. A concurrent append cannot change this traversal."""
        head = self.head()
        return head, self._events(head)

    def head(self):
        result = _git(self.root, "rev-parse", "--verify", "--quiet", self.ref, allowed=(0, 1))
        return sha(result.stdout.decode().strip()) if result.returncode == 0 else None

    def _advance(self, previous, revision):
        try:
            _git(self.root, "update-ref", self.ref, revision, previous or "")
        except JournalUnavailable as error:
            if self.head() != previous:
                raise JournalConflict("Journal head changed") from error
            raise

    def _events(self, head):
        if head is None:
            return []
        # One traversal at the pinned revision, including for long histories.
        records = _text(self.root, "rev-list", "--reverse", "--no-commit-header",
                        "--format=%H%x09%P%x09%B", head)
        events = []
        seen = set()
        previous = ""
        for line in records.splitlines():
            if not line:
                continue
            revision, parents, message = line.split("\t", 2)
            if parents != previous:
                raise ValueError("Invalid journal ancestry")
            previous = sha(revision)
            event = json.loads(message)
            if (not isinstance(event, dict) or event.get("task_id") != self.task_id
                    or not isinstance(event.get("data"), dict)):
                raise ValueError("Invalid journal event")
            for key in ("event_id", "actor", "kind", "at"):
                _required(event.get(key))
            if event["event_id"] in seen:
                raise ValueError("Duplicate journal event ID")
            seen.add(event["event_id"])
            events.append(event)
        if previous != head:
            raise ValueError("Incomplete journal")
        return events

    def events(self):
        return self._events(self.head())

    def append(self, kind, actor, data, event_id=None, expected=...):
        return self._record(kind, actor, data, event_id, expected, publish=False)

    def claim(self, kind, actor, data, event_id=None, expected=...):
        """Acquire a shared right only if the remote accepts the exact parent."""
        return self._record(kind, actor, data, event_id, expected, publish=bool(self.remote))

    def _record(self, kind, actor, data, event_id, expected, publish):
        with self.writing():
            return self._record_locked(kind, actor, data, event_id, expected, publish)

    def _record_locked(self, kind, actor, data, event_id, expected, publish):
        if not isinstance(data, dict):
            raise ValueError("Expected event data mapping")
        event = dict(task_id=self.task_id, kind=_required(kind), actor=_required(actor),
                     data=data, event_id=str(uuid4()) if event_id is None else _required(event_id))
        previous = self.head()
        if event_id is not None:
            for stored in self._events(previous):
                if stored["event_id"] == event_id:
                    if any(stored[k] != value for k, value in event.items()):
                        raise JournalConflict("Event ID reused with different content")
                    if publish and not self.published():
                        raise JournalConflict("Synchronize before retrying the claim")
                    return stored
        if expected is not ... and expected != previous:
            raise JournalConflict("Journal head changed")
        event["at"] = datetime.now(timezone.utc).isoformat()
        message = json.dumps(event, sort_keys=True, allow_nan=False).encode()
        tree = sha(_text(self.root, "mktree", content=b""))
        parents = ["-p", previous] if previous else []
        revision = _text(
            self.root, "-c", "user.name=Simple PM", "-c", "user.email=automation@example.invalid",
            "-c", "commit.gpgsign=false", "commit-tree", tree, *parents, content=message,
        )
        if publish:
            self._push(previous, sha(revision))
        self._advance(previous, sha(revision))
        return event

    def _remote_head(self):
        found = _text(self.root, "ls-remote", "--refs", "--", self.remote, self.remote_ref)
        if not found:
            self.observed_remote = None
            return None
        revision, ref = found.split()
        if ref != self.remote_ref:
            raise ValueError("Unexpected journal ref")
        self.observed_remote = sha(revision)
        return self.observed_remote

    def published(self):
        head = self.head()
        return bool(head and self.remote and self._remote_head() == head)

    def _ancestor(self, older, newer):
        return _git(self.root, "merge-base", "--is-ancestor", older, newer,
                    allowed=(0, 1)).returncode == 0

    def sync(self, publish=True):
        """Fast-forward one side. A divergent history requires explicit resolution."""
        if self.remote is None:
            return self.head()
        if not publish:
            # An up-to-date read never waits behind a publisher's network I/O.
            remote = self._remote_head()
            local = self.head()
            if not remote or remote == local:
                return local
            with self.writing():
                if self.head() != local:
                    remote = self._remote_head()
                return self._sync_locked(False, remote)
        with self.writing():
            return self._sync_locked(True, self._remote_head())

    def _sync_locked(self, publish, remote):
        local = self.head()
        if remote == local:
            return local
        if remote:
            _git(self.root, "fetch", "--no-tags", "--no-write-fetch-head",
                 "--refmap=", "--", self.remote, self.remote_ref)
            if not local or self._ancestor(local, remote):
                self._events(remote)
                self._advance(local, remote)
                return remote
            if not self._ancestor(remote, local):
                raise JournalConflict("Local and remote journals diverged")
        if publish:
            self._push(remote, local)
        return local

    def _push(self, remote, local):
        lease = f"--force-with-lease={self.remote_ref}:{remote or ''}"
        try:
            _git(self.root, "push", "--no-follow-tags", lease, "--", self.remote,
                 f"{local}:{self.remote_ref}")
        except JournalUnavailable as error:
            observed = self._remote_head()
            if observed == remote:
                raise
            if observed != local:
                raise JournalConflict("Remote journal changed during push") from error
            return
        if self._remote_head() != local:
            raise JournalConflict("Remote journal changed after push")
