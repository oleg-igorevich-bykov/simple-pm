"""Recoverable point commits on an exclusively leased Simple PM worktree."""
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

from adapters.gitea import sha
from .journal import JournalConflict, _git, _required, _text
from .worktrees import Worktrees


def _paths(root, files):
    if not isinstance(files, list) or not files:
        raise ValueError("Select explicit files for the point")
    for name in files:
        _required(name)
        parts = name.split("/")
        file = root / name
        if (PureWindowsPath(name).drive or "\\" in name or ":" in name or "\0" in name
                or any(p in ("", ".", "..") or p.lower() == ".git" or p.endswith((" ", "."))
                       for p in parts)
                or file.resolve() != file or file.is_symlink() or file.exists() and not file.is_file()):
            raise ValueError("Expected a file inside the owned worktree")
    if len({p.casefold() for p in files}) != len(files):
        raise ValueError("Duplicate commit paths")
    return ["--", *files]


def _snapshot(root, parent, paths):
    """Build a tree without committing another task's staged changes."""
    common = _text(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with TemporaryDirectory(dir=common) as temp:
        index = Path(temp) / "index"
        _git(root, "read-tree", parent, index_file=index)
        _git(root, "--literal-pathspecs", "add", "-A", *paths, index_file=index)
        tree = sha(_text(root, "write-tree", index_file=index))
    if tree == _text(root, "rev-parse", parent + "^{tree}"):
        raise ValueError("Selected files have no changes")
    changed = _git(root, "diff-tree", "-r", "--no-renames", "--name-only", "-z", parent, tree)
    names = changed.stdout.decode("utf-8").rstrip("\0").split("\0")
    if set(names) != set(paths[1:]):
        raise ValueError("Commit must change exactly the selected files")
    return tree


def _unchanged_index(root, parent, paths):
    return not _git(root, "--literal-pathspecs", "diff", "--cached", "--quiet", parent,
                    *paths, allowed=(0, 1)).returncode


def _advance(root, intent, paths):
    branch = "refs/heads/" + intent["branch"]
    parent, revision = sha(intent["parent"]), sha(intent["revision"])
    current = sha(_text(root, "rev-parse", "--verify", "HEAD"))
    if _text(root, "symbolic-ref", "HEAD") != branch or current not in (parent, revision):
        raise JournalConflict("Point branch moved since commit intent")
    if current == parent:
        if not _unchanged_index(root, parent, paths):
            raise JournalConflict("Selected files have staged changes")
        _git(root, "update-ref", branch, revision, parent)
    # A crash can leave the branch updated and its index at the old base.
    # Never overwrite newly staged changes or alter the working files.
    if _unchanged_index(root, parent, paths):
        _git(root, "--literal-pathspecs", "reset", "-q", revision, *paths)
    elif not _unchanged_index(root, revision, paths):
        raise JournalConflict("Index changed after commit intent")
    return revision


def commit_point(journal, run, operation_id, digest, previous, expected, binding):
    """Publish a prepared object only after its exact SHA and parent are durable."""
    trees = Worktrees(journal.root, journal.task_id, journal.remote or "origin")
    root = trees._owned(run, trees._inventory())
    paths = _paths(root, run["files"])
    if previous:
        intent = previous["data"]
        if (intent["digest"] != digest or intent["branch"] != run["branch"]
                or intent["tree_id"] != run["tree_id"] or previous["actor"] != run["actor"]):
            raise JournalConflict("Operation ID reused with different content or worktree")
    else:
        parent = sha(_text(root, "rev-parse", "--verify", "HEAD"))
        if not _unchanged_index(root, parent, paths):
            raise ValueError("Selected files have staged changes")
        tree = _snapshot(root, parent, paths)
        message = f"{journal.task_id} {run['point']}\n\nSimplePM-Transaction: {operation_id}\n"
        revision = sha(_text(root, "-c", "user.name=Simple PM", "-c", "user.email=automation@example.invalid",
                             "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", parent,
                             content=message.encode("utf-8")))
        intent = dict(operation_id=operation_id, digest=digest, point=run["point"],
                      tree_id=run["tree_id"], branch=run["branch"], parent=parent, revision=revision,
                      files=run["files"], binding=binding)
        journal.append("point.commit.requested", run["actor"], intent, expected=expected)
    return _advance(root, intent, paths)
