"""Read shared task history without impersonating a request or publishing local work."""
from time import time

from .delivery import retry_delay
from .journal import Journal, JournalConflict, JournalUnavailable
from .transports import git_session


class BackgroundReader:
    """One worker selects a fixed authorized destination for each task during its lifetime."""

    def __init__(self, root, registry, remote, clock=time):
        self.root = root
        self.registry = registry
        self.remote = remote
        self.clock = clock
        self._bindings = {}
        self._results = {}
        self._attempts = {}

    def refresh(self, task):
        """Read origin once per pass and preserve the last confirmed SHA across failures."""
        previous = self._results.get(task) or dict(head=None, checked_at=None)
        if previous.get("retry_at", 0) > self.clock():
            return dict(previous)
        try:
            journal = Journal(self.root, task, self.remote)
            if not self.remote:
                raise PermissionError("Background reading requires a configured origin")
            if task not in self._bindings:
                self._bindings[task] = self.registry.reader_binding(task)
            settings = self.registry.resolve(self._bindings[task])
            with git_session(journal, settings):
                local = journal.sync(publish=False)
            remote = journal.observed_remote
            status = "absent" if remote is None else "current" if remote == local else "ahead"
            self._attempts.pop(task, None)
            result = dict(status=status, checked_at=self.clock(), head=remote)
            self._results[task] = result
            return dict(result)
        except JournalUnavailable:
            status = "offline"
        except JournalConflict:
            status = "conflict"
        except (OSError, KeyError, TypeError, ValueError):
            status = "unavailable"
        attempt = self._attempts[task] = self._attempts.get(task, 0) + 1
        now = self.clock()
        result = dict(previous, status=status, retry_at=now + retry_delay(attempt, None, now))
        self._results[task] = result
        return dict(result)
