"""ENV-01 G2. Explicit one-time probe on the isolated Gitea fixture."""

from base64 import b64decode
from pathlib import Path
from tempfile import TemporaryDirectory

from adapters.gitea import sha
from adapters.http import ApiError
from simple_pm.journal import _git, _text


MATERIAL = "approvals/ENV-01-G.md"
CONTENT = "Проверка доступа, не утверждение рабочего плана\n".encode()
REF = "refs/heads/approved"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def branch(client, name):
    row = client.api.request("GET", client.path + "/branches/" + name)
    require(row["name"] == name, "Unexpected branch")
    return sha(row["commit"]["id"])


def inspect(client, main, task):
    repo = client.api.request("GET", client.path)
    require(repo["full_name"] == client.repo and repo["private"] is True
            and repo["archived"] is False and repo["default_branch"] == "main"
            and repo["description"] == "Simple PM v16 isolated integration fixture", "Unexpected Gitea fixture")
    require(branch(client, "main") == main and branch(client, "task") == task, "Fixture refs changed")
    return repo["id"]


def refs(root):
    lines = _text(root, "ls-remote", "--refs", "--", "origin",
                  "refs/heads/main", "refs/heads/task", REF).splitlines()
    return {ref: sha(revision) for revision, ref in (line.split() for line in lines)}


def run(root, gitea, second, *, expected_main, expected_task):
    """Create approved only from pinned main and check its content in two sessions."""
    root = Path(root).resolve()
    main, task = sha(expected_main), sha(expected_task)
    origin = _text(root, "remote", "get-url", "--all", "origin")
    target = f"{gitea.base}/{gitea.repo}"
    require(gitea.api is not second.api and gitea.base == second.base and gitea.repo == second.repo
            and gitea.repo == "Admin/simple-pm-test-v16" and origin in (target, target + ".git")
            and _text(root, "remote", "get-url", "--push", "--all", "origin") == origin,
            "Unexpected clients or repository destination")
    clients = (gitea, second)
    baseline = {"refs/heads/main": main, "refs/heads/task": task}
    require(refs(root) == baseline and _text(root, "rev-parse", "origin/main") == main,
            "Expected unchanged main and task and absent approved")
    require(inspect(gitea, main, task) == inspect(second, main, task), "Different repositories")
    for client in clients:
        try:
            branch(client, "approved")
        except ApiError as error:
            if error.status != 404:
                raise
        else:
            raise ValueError("Existing approved branch")
    require(not _text(root, "ls-tree", main, "--", MATERIAL), "Approval material already exists")
    common = Path(_text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    require(common.resolve() == root / ".git", "Expected an isolated clone")
    blob = sha(_text(root, "hash-object", "-w", "--stdin", content=CONTENT))
    with TemporaryDirectory(dir=common) as folder:
        index = Path(folder) / "index"
        _git(root, "read-tree", main, index_file=index)
        _git(root, "update-index", "--add", "--cacheinfo", "100644", blob, MATERIAL, index_file=index)
        tree = sha(_text(root, "write-tree", index_file=index))
    revision = sha(_text(root, "-c", "user.name=Simple PM", "-c", "user.email=qa@example.invalid",
                         "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", main,
                         content=b"ENV-01-G isolated access check\n"))
    require(_text(root, "diff-tree", "--no-commit-id", "-r", "--name-only", main, revision) == MATERIAL
            and refs(root) == baseline, "Unexpected tree change or concurrent branch update")
    _git(root, "push", "--no-follow-tags", "--force-with-lease=" + REF + ":",
         "--", "origin", revision + ":" + REF)
    require(refs(root) == {**baseline, REF: revision}, "Unexpected remote refs after publication")
    for client in clients:
        inspect(client, main, task)
        require(branch(client, "approved") == revision, "Unexpected approval revision")
        card = client.api.request("GET", client.path + "/contents/" + MATERIAL + "?ref=" + revision)
        require(card["path"] == MATERIAL and card["sha"] == blob and card["encoding"] == "base64"
                and b64decode(card["content"]) == CONTENT, "Approval content mismatch")
    return dict(approved=revision, path=MATERIAL, task=task, main=main, readers=len(clients))
