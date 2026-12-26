"""One branch and one renewable execution right per task point."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from uuid import uuid4

from .journal import Journal


def _git(root, *args):
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        errors="surrogateescape", env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode:
        raise ValueError(f"Git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.rstrip("\n")


@contextmanager
def _exclusive(common):
    # The operating system releases this lock even if the command crashes.
    with (common / "simple-pm-worktrees.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("Unknown process")
    if os.name == "nt":
        # os.kill(pid, 0) can terminate a process on Windows.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:
                return False
            raise ValueError("Unknown process status")
        try:
            status = kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0)
            if status not in (0, 258):
                raise ValueError("Unknown process status")
            return status == 258
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _runs(events):
    return {event["data"]["point"]: event["data"] for event in events
            if event["kind"] in ("worktree.claimed", "worktree.ready", "worktree.renewed",
                                 "worktree.finished")}


def _registered(events, run):
    return next((event["data"] for event in reversed(events)
                 if event["kind"] == "point.completed" and event["actor"] == run["actor"]
                 and event["data"]["point"] == run["point"]
                 and event["data"].get("run_id") == run["run_id"]), None)


def check_run(events, point, actor, run_id, *, recover_finished=False):
    """Validate against the same journal snapshot used for a conditional append."""
    run = _runs(events).get(point)
    if not run or run["actor"] != actor or run["run_id"] != run_id:
        raise ValueError("Stale run or wrong owner")
    if recover_finished and "sha" in run and "start_sha" not in run:
        return run
    if "sha" in run or run["expires"] <= time.time():
        raise ValueError("Run finished or expired")
    return run


def _expiry(ttl):
    if type(ttl) is not int or ttl <= 0:
        raise ValueError("Expected a positive lease duration")
    return time.time() + ttl


class Worktrees:
    def __init__(self, root, task_id, remote="origin"):
        self.root = Path(root).resolve()
        self.task_id = task_id
        self.remote = remote
        if Path(_git(self.root, "rev-parse", "--show-toplevel")).resolve() != self.root:
            raise ValueError("Expected repository root")
        self.common = Path(_git(self.root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        if self.common.resolve() != (self.root / ".git").resolve() or not self.common.is_dir():
            raise ValueError("Use the main checkout")
        if remote not in _git(self.root, "remote").splitlines() or remote.startswith("-"):
            raise ValueError("Unknown remote")
        self.journal = Journal(self.root, task_id, remote)

    def _location(self, point):
        if not isinstance(point, str) or not point.strip():
            raise ValueError("Missing point")
        key = sha256(f"{self.task_id}\0{point}".encode()).hexdigest()[:24]
        path = self.root / ".worktree" / key
        if path.resolve() != path:
            raise ValueError("Unexpected worktree redirection")
        return path, f"spm/{key}"

    def _inventory(self):
        trees = {}
        for record in _git(self.root, "worktree", "list", "--porcelain", "-z").split("\0\0"):
            if not record:
                continue
            fields = dict(field.partition(" ")[::2] for field in record.split("\0"))
            trees[Path(fields["worktree"]).resolve()] = fields
        if next(iter(trees)) != self.root:
            raise ValueError("Expected main checkout")
        return trees

    def _owned(self, run, trees):
        path, branch = self._location(run["point"])
        tree = trees.get(path, {})
        if (tree.get("branch") != f"refs/heads/{branch}" or "locked" in tree
                or "prunable" in tree or not path.is_dir()
                or _git(path, "symbolic-ref", "HEAD") != f"refs/heads/{branch}"
                or Path(_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
                != self.common.resolve()):
            raise ValueError("Uncertain worktree ownership")
        marker = Path(_git(path, "rev-parse", "--absolute-git-dir")) / "simple-pm-owner"
        if marker.read_text(encoding="ascii") != run["tree_id"]:
            raise ValueError("Wrong tree identity")
        return path

    def _preflight(self):
        git = self.common
        for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply",
                          "rebase-merge", "sequencer", "BISECT_START", "index.lock"):
            if (git / operation).exists():
                raise ValueError("Unfinished Git operation in main checkout")
        if _git(self.root, "ls-files", "-u") or _git(self.root, "ls-files", "--", ".worktree"):
            raise ValueError("Conflicting index or tracked .worktree")
        changes = set(_git(self.root, "diff", "--name-only", "--no-renames", "-z").split("\0"))
        changes.update(_git(self.root, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD").split("\0"))
        others = set(_git(self.root, "ls-files", "--others", "-z").split("\0"))
        for name in filter(None, changes):
            path = self.root / name
            if (name in others or path.is_symlink() or path.resolve() != path or path.is_dir()
                    or re.search(r"(^|/)(\.env|\.agents/|\.codex/|\.vscode/|\.idea/|"
                                 r"secrets?|credentials?|settings|config|\.npmrc|\.gitconfig)"
                                 r"|\.(pem|key|pfx|p12|ppk|dpapi|local)$", name, re.I)):
                raise ValueError(f"Protected local change: {name}")
        target = self._fetch("main")
        _git(self.root, "merge-base", "--is-ancestor", "main", target)
        if _git(self.root, "ls-tree", "--name-only", target, "--", ".worktree"):
            raise ValueError("Remote tracks the worktree directory")
        return target

    def _prepare(self, target):
        # Unstage additions first so new files survive the tracked-file restore.
        if _git(self.root, "ls-files", "-z") or _git(self.root, "ls-tree", "--name-only", "HEAD"):
            _git(self.root, "restore", "--source=HEAD", "--staged", "--", ".")
            if _git(self.root, "ls-files", "-z"):
                _git(self.root, "restore", "--worktree", "--", ".")
        _git(self.root, "switch", "--no-overwrite-ignore", "main")
        _git(self.root, "merge", "--no-overwrite-ignore", "--ff-only", target)
        exclude = self.common / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a+b") as stream:
            stream.seek(0)
            if b"/.worktree/" not in stream.read().splitlines():
                stream.write(b"\n/.worktree/\n")

    def enter(self, points, actor, ttl=900, pid=None):
        if not actor or not points or isinstance(points, str):
            raise ValueError("Expected owner and ordered points")
        pid = os.getpid() if pid is None else pid
        if not _alive(pid):
            raise ValueError("Executor has already exited")
        with _exclusive(self.common):
            self.journal.sync()
            head = self.journal.head()
            events = self.journal.events()
            if any(event["kind"] == "task.completed" for event in events):
                raise ValueError("Task completed")
            runs = _runs(events)
            trees = self._inventory()
            branches = _git(self.root, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
            for point in points:
                path, branch = self._location(point)
                previous = runs.get(point)
                create = not previous
                if previous:
                    if ("sha" in previous or previous["host"] != socket.gethostname()
                            or _registered(events, previous)):
                        continue
                    try:
                        if _alive(previous["pid"]):
                            continue
                        create = (previous.get("preparing") and path not in trees
                                  and not path.exists() and branch not in branches)
                        if not create:
                            self._owned(previous, trees)
                    except (ValueError, OSError):
                        continue
                elif path in trees or path.exists() or branch in branches:
                    continue
                break
            else:
                raise ValueError("No available point: finished, busy or uncertain")
            run = {
                "point": point, "actor": actor, "run_id": uuid4().hex,
                "host": socket.gethostname(), "pid": pid, "expires": _expiry(ttl),
                "generation": previous["generation"] + 1 if previous else 1,
                "tree_id": previous["tree_id"] if previous else uuid4().hex,
                "branch": branch, "resumed": bool(previous), "preparing": bool(create),
            }
            if create:
                target = self._preflight()
                run["start_sha"] = target
            elif previous.get("start_sha"):
                run["start_sha"] = previous["start_sha"]
            self.journal.claim("worktree.claimed", actor, run, expected=head)
            if create:
                self._prepare(target)
                _git(self.root, "worktree", "add", "-b", branch, str(path), target)
                marker = Path(_git(path, "rev-parse", "--absolute-git-dir")) / "simple-pm-owner"
                marker.write_text(run["tree_id"], encoding="ascii")
                run = {**run, "preparing": False}
                self.journal.claim("worktree.ready", actor, run, expected=self.journal.head())
            check_run(self.journal.events(), point, actor, run["run_id"])
            return {**run, "path": str(path)}

    def renew(self, point, actor, run_id, ttl=900):
        with _exclusive(self.common):
            head = self.journal.head()
            run = check_run(self.journal.events(), point, actor, run_id)
            self._owned(run, self._inventory())
            if run["host"] != socket.gethostname() or not _alive(run["pid"]):
                raise ValueError("Executor has exited")
            updated = {**run, "expires": _expiry(ttl)}
            self.journal.claim("worktree.renewed", actor, updated, expected=head)
            return updated

    def finish(self, point, actor, run_id):
        with _exclusive(self.common):
            head = self.journal.head()
            events = self.journal.events()
            run = _runs(events).get(point)
            if not run or run["actor"] != actor or run["run_id"] != run_id or "sha" in run:
                raise ValueError("Stale run or wrong owner")
            registered = _registered(events, run)
            recovering = bool(registered and run["host"] == socket.gethostname() and not _alive(run["pid"]))
            if not recovering:
                check_run(events, point, actor, run_id)
            path = self._owned(run, self._inventory())
            result_sha = _git(path, "rev-parse", "HEAD")
            if any(event["kind"] == "plan.proposed" for event in events):
                if not registered:
                    raise ValueError("Register the point result for this run before finishing")
                expected = registered["revision"] if registered["code"] else run.get("start_sha")
                if expected and expected != result_sha:
                    raise ValueError("Run head differs from the registered result")
            if _git(path, "status", "--porcelain", "--untracked-files=all"):
                raise ValueError("Commit pending changes before finishing")
            result = {**run, "sha": result_sha}
            if not recovering:
                check_run(events, point, actor, run_id)
            self.journal.append("worktree.finished", actor, result, expected=head)
            return result

    def _fetch(self, branch):
        ref = f"refs/heads/{branch}"
        advertised = _git(self.root, "ls-remote", "--exit-code", "--refs", self.remote, ref)
        revision, name = advertised.split()
        if name != ref:
            raise ValueError("Unexpected remote branch")
        _git(self.root, "fetch", "--no-tags", "--no-write-fetch-head", self.remote, ref)
        return revision

    def _remote_result(self, branch, sha):
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            raise ValueError("Missing result SHA")
        _git(self.root, "merge-base", "--is-ancestor", sha, self._fetch(branch))

    def remove(self, point, actor, run_id):
        with _exclusive(self.common):
            head = self.journal.head()
            events = self.journal.events()
            run = _runs(events).get(point)
            if not run or run["actor"] != actor or run["run_id"] != run_id or "sha" not in run:
                raise ValueError("Expected own finished run")
            completed = [event for event in events if event["kind"] == "task.completed"]
            requested = {e["data"]["request_id"] for e in events if e["kind"] == "delivery.requested"}
            confirmed = {e["data"]["request_id"] for e in events if e["kind"] == "delivery.confirmed"}
            if not completed or requested - confirmed:
                raise ValueError("Incomplete task or delivery")
            path = self._owned(run, self._inventory())
            self._remote_result(run["branch"], run["sha"])
            self._remote_result("task", completed[-1]["data"].get("materials_sha"))
            if not self.journal.published() or self.journal.head() != head:
                raise ValueError("Unpublished or changed journal")
            if run["host"] != socket.gethostname() or _alive(run["pid"]):
                raise ValueError("Executor may still be running")
            if (_git(path, "rev-parse", "HEAD") != run["sha"]
                    or _git(path, "status", "--porcelain", "--ignored", "--untracked-files=all")):
                raise ValueError("Unsaved worktree data")
            _git(self.root, "worktree", "remove", str(path))
            return {"removed": str(path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    parser.add_argument("--task", required=True)
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--actor", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("enter", "renew", "finish", "remove"):
        command = commands.add_parser(name)
        if name == "enter":
            command.add_argument("--point", dest="points", action="append", required=True)
            command.add_argument("--pid", type=int, default=os.getppid())
        else:
            command.add_argument("--point", required=True)
            command.add_argument("--run", dest="run_id", required=True)
        if name in ("enter", "renew"):
            command.add_argument("--ttl", type=int, default=900)
    args = vars(parser.parse_args())
    try:
        trees = Worktrees(args.pop("root"), args.pop("task"), args.pop("remote"))
        print(json.dumps(getattr(trees, args.pop("command"))(**args), ensure_ascii=True))
    except (ValueError, OSError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
