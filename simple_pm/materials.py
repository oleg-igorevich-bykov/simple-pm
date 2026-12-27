"""Append immutable task artifacts to the shared task branch without checking it out."""
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from adapters.gitea import sha
from .journal import Journal, JournalConflict, JournalUnavailable, _git, _required, _text


class Materials:
    ref = "refs/heads/task"

    def __init__(self, root, task_id, remote=None):
        self.root = Path(root)
        self.task_id = Journal(root, task_id).task_id
        self.remote = remote

    def path(self, path):
        for part in _required(path).split("/"):
            if not re.fullmatch(r"[\w-][\w.-]*", part) or part.endswith("."):
                raise ValueError("Expected a relative material path")
        return f"tasks/{self.task_id}/{path}"

    def read(self, revision, path):
        return _git(self.root, "cat-file", "blob", f"{sha(revision)}:{self.path(path)}").stdout

    def _local_head(self):
        result = _git(self.root, "rev-parse", "--verify", "--quiet", self.ref, allowed=(0, 1))
        return sha(result.stdout.decode().strip()) if result.returncode == 0 else None

    def _remote_head(self):
        output = _text(self.root, "ls-remote", "--refs", "--", self.remote, self.ref)
        if not output:
            return None
        revision, ref = output.split()
        if ref != self.ref:
            raise ValueError("Unexpected task branch")
        _git(self.root, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", self.remote, sha(revision))
        return revision

    def _tree(self, previous, path, blob):
        # Use a private index so linked worktrees retain both staged and unstaged edits.
        common = _text(self.root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        with TemporaryDirectory(dir=common) as folder:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(folder) / "index")}
            for args in (("read-tree", previous or "--empty"),
                         ("update-index", "--add", "--cacheinfo", "100644", blob, path),
                         ("write-tree",)):
                result = subprocess.run(["git", "--no-replace-objects", "-C", str(self.root), *args],
                                        env=env, timeout=45, capture_output=True, stdin=subprocess.DEVNULL,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if result.returncode:
                    raise JournalUnavailable(f"Cannot prepare material: {args[0]}")
            return sha(result.stdout.decode().strip())

    def write(self, path, content, message):
        path = self.path(path)
        _required(message)
        if not isinstance(content, (bytes, str)):
            content = json.dumps(content, sort_keys=True, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        if isinstance(content, str):
            content = content.encode("utf-8")
        blob = sha(_text(self.root, "hash-object", "-w", "--stdin", content=content))
        for _ in range(5):
            local = self._local_head()
            parent = local
            remote = None
            if self.remote:
                try:
                    remote = self._remote_head()
                except JournalUnavailable:
                    remote = None
                if remote and (not local or not _git(self.root, "merge-base", "--is-ancestor",
                                                     local, remote, allowed=(0, 1)).returncode):
                    parent = remote
                elif remote and _git(self.root, "merge-base", "--is-ancestor",
                                     remote, local, allowed=(0, 1)).returncode:
                    # Preserve both writers, including independently created orphan branches.
                    merged = _git(self.root, "merge-tree", "--write-tree", "--allow-unrelated-histories",
                                  remote, local, allowed=(0, 1))
                    if merged.returncode:
                        raise JournalConflict("Divergent task materials require reconciliation")
                    parent = self._commit(sha(merged.stdout.decode().splitlines()[0]),
                                          [remote, local], "Combine concurrent task materials")
            existing = _text(self.root, "ls-tree", parent, "--", path) if parent else ""
            if existing:
                if existing.split("\t", 1)[0] != f"100644 blob {blob}":
                    raise JournalConflict("Material already exists with different content")
                commit = parent
            else:
                tree = self._tree(parent, path, blob)
                commit = self._commit(tree, [parent] if parent else [], message)
            try:
                _git(self.root, "update-ref", self.ref, commit, local or "")
            except JournalUnavailable:
                if local == self._local_head():
                    raise
                continue
            if self.remote:
                try:
                    _git(self.root, "push", "--no-follow-tags", f"--force-with-lease={self.ref}:{remote or ''}",
                         "--", self.remote, f"{commit}:{self.ref}")
                except JournalUnavailable:
                    try:
                        observed = self._remote_head()
                    except JournalUnavailable:
                        return commit
                    if observed not in (remote, commit):
                        continue
            return commit
        raise JournalConflict("Concurrent updates to task materials")

    def _commit(self, tree, parents, message):
        args = [arg for parent in parents for arg in ("-p", parent)]
        return sha(_text(self.root, "-c", "user.name=Simple PM",
                         "-c", "user.email=automation@example.invalid", "-c", "commit.gpgsign=false",
                         "commit-tree", tree, *args, content=message.encode("utf-8")))
