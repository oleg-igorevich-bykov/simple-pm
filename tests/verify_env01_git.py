"""Opt-in ENV-01 G3/G4. Only an empty pair of fixed refs may be provisioned."""
import base64
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from adapters.gitea import Gitea, sha
from adapters.http import JsonApi
from simple_pm.journal import Journal, _git, _git_environment, _text, git_config
from simple_pm.transports import Transport


TASK = "ENV-01-G-20261226"
HEAD = "spm/env-01-g-20261226"
TITLE = "[ENV-01-G] 20261226"
TOPIC = "refs/heads/" + HEAD
JOURNAL = "refs/heads/simple-pm/journal/" + TASK
MAIN = "refs/heads/main"
phase = "configuration"


def require(condition):
    if not condition:
        raise ValueError("Fixture precondition or result is inconsistent")


def branches(root):
    rows = _text(root, "ls-remote", "--heads", "--", "origin")
    return {name: sha(revision) for revision, name in (row.split() for row in rows.splitlines())}


def pull_candidates(repo):
    matches = []
    for page in range(1, 101):
        rows = repo.api.request("GET", f"{repo.path}/pulls?state=all&limit=50&page={page}")
        if not rows:
            return matches
        for row in rows:
            if row["title"] == TITLE or row["head"]["ref"] == HEAD:
                matches.append(row)
    raise ValueError("Fixture pagination limit exceeded")


def verify_pull(repo, number, revision, state):
    row = repo._pull_record(number)
    require(row["number"] == number and row["title"] == TITLE and row["state"] == state
            and row["merged"] is False and row["head"]["ref"] == HEAD
            and row["head"]["sha"] == revision and row["base"]["ref"] == "main"
            and row["head"]["repo"]["full_name"] == repo.repo
            and row["base"]["repo"]["full_name"] == repo.repo)
    return row


def git_clients(directory, remote, expected):
    clients = []
    for label in ("a", "b"):
        root = Path(directory) / label
        root.mkdir()
        _git(root, "init", "--quiet")
        _git(root, "remote", "add", "origin", remote)
        _git(root, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", "origin", MAIN)
        _git(root, "cat-file", "-e", f"{expected}^{{commit}}")
        require(_text(root, "remote", "get-url", "--push", "--all", "origin") == remote)
        require(_text(root, "ls-remote", "--get-url", "--", "origin") == remote)
        clients.append(Journal(root, TASK, "origin"))
    return clients


def commit(root, parent, tree, subject):
    return sha(_text(root, "-c", "user.name=Simple PM", "-c", "user.email=fixture@example.invalid",
                     "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", parent,
                     content=subject.encode()))


def competition(first, second):
    global phase
    phase = "G3 seed"
    first.claim("fixture.seed", "fixture", {}, event_id="seed", expected=None)
    initial = first.head()
    require(second.sync(publish=False) == initial == first._remote_head())
    require(second.head() == initial)
    tree = sha(_text(second.root, "rev-parse", f"{initial}^{{tree}}"))
    stale = commit(second.root, initial, tree, "ENV-01 stale candidate")
    phase = "G3 writer A"
    first.claim("fixture.record", "A", {"sequence": 1}, event_id="a", expected=initial)
    middle = first.head()
    require(middle != initial and first._remote_head() == middle)
    phase = "G3 stale lease"
    # Journal._push also maps transport errors to a conflict when the ref moved.
    # Check Git's machine-readable rejection to distinguish a lease failure.
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(second.root), "push", "--porcelain",
         "--no-follow-tags", f"--force-with-lease={JOURNAL}:{initial}", "--", "origin", f"{stale}:{JOURNAL}"],
        capture_output=True, timeout=45, env={**_git_environment(), "LC_ALL": "C", "LANG": "C"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    rejection = [line.split(b"\t") for line in result.stdout.splitlines() if line.startswith(b"!\t")]
    require(result.returncode != 0 and len(rejection) == 1 and len(rejection[0]) == 3
            and rejection[0][1].endswith((":" + JOURNAL).encode())
            and rejection[0][2] == b"[rejected] (stale info)")
    require(second._remote_head() == middle and second.sync(publish=False) == middle)
    phase = "G3 writer B"
    second.claim("fixture.record", "B", {"sequence": 2}, event_id="b", expected=middle)
    final = second.head()
    require(first.sync(publish=False) == final == second._remote_head() and first.head() == final)
    require(first.events() == second.events() and [e["event_id"] for e in first.events()] == ["seed", "a", "b"])
    require(_text(first.root, "rev-parse", f"{final}^") == middle
            and _text(first.root, "rev-parse", f"{middle}^") == initial)
    print(f"G3 confirmed initial={initial} intermediate={middle} final={final} stale_rejected=1 order=A,B",
          flush=True)


class LostResponse:
    def __init__(self, api, path):
        self.api = api
        self.path = path
        self.number = None
        self.authorized = True

    def request(self, method, path, body=None):
        if method == "GET":
            return self.api.request(method, path)
        require(self.authorized and method == "POST" and path == self.path + "/pulls"
                and body == {"title": TITLE, "head": HEAD, "base": "main"})
        self.authorized = False
        created = self.api.request(method, path, body)
        number = created["number"]
        require(type(number) is int and number > 0)
        self.number = number
        raise TimeoutError("Synthetic loss after confirmed creation")


class TestTransport(Transport):
    def __init__(self, journal, repo):
        super().__init__(journal)
        self.repo = repo

    def _gitea(self):
        return self.repo


def pull_check(first, second, repo, observer, main):
    global phase
    phase = "G4 prepare commit"
    path = "simple-pm-env-01-g-20261226.txt"
    require(not _text(first.root, "ls-tree", main, "--", path))
    _git(first.root, "read-tree", main)
    blob = sha(_text(first.root, "hash-object", "-w", "--stdin", content=b"ENV-01 G4 synthetic result\n"))
    _git(first.root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    revision = commit(first.root, main, _text(first.root, "write-tree"), TITLE)
    require(_text(first.root, "diff-tree", "-r", "--no-commit-id", "--name-only", main, revision) == path)
    phase = "G4 publish"
    refs = branches(first.root)
    require(TOPIC not in refs and refs[MAIN] == main and not pull_candidates(repo))
    _git(first.root, "push", "--no-follow-tags", f"--force-with-lease={TOPIC}:", "--", "origin",
         f"{revision}:{TOPIC}")
    require(branches(second.root)[TOPIC] == revision)
    phase = "G4 simulate lost response"
    isolated = LostResponse(repo.api, repo.path)
    client = Gitea(repo.base, repo.repo, "", isolated)
    request = dict(head=HEAD, base="main", revision=revision, title=TITLE)
    try:
        try:
            TestTransport(first, client).send("gitea.pr", request)
        except TimeoutError:
            require(isolated.number is not None)
        else:
            raise ValueError("Missing synthetic timeout")
        phase = "G4 reconcile"
        recovered = TestTransport(first, client).send("gitea.pr", request)
        require(recovered == {"number": isolated.number, "head": revision})
        matches = pull_candidates(observer)
        require(len(matches) == 1 and matches[0]["number"] == isolated.number)
        verify_pull(observer, isolated.number, revision, "open")
        require(branches(second.root)[TOPIC] == revision)
    finally:
        if isolated.number is not None:
            previous = phase
            phase = "G4 close owned PR"
            verify_pull(repo, isolated.number, revision, "open")
            repo.close_fixture_pull(isolated.number)
            verify_pull(observer, isolated.number, revision, "closed")
            phase = previous
    phase = "G4 verify final"
    matches = pull_candidates(observer)
    require(len(matches) == 1 and matches[0]["number"] == isolated.number)
    require(branches(first.root)[MAIN] == branches(second.root)[MAIN] == main)
    print(f"G4 confirmed pr={isolated.number} head={revision} state=closed merged=false lost_response=1 "
          f"count=1 main={main}", flush=True)


def run():
    global phase
    basic = os.environ.pop("SIMPLE_PM_GITEA_BASIC", None)
    if not basic:
        credentials = os.environ["SIMPLE_PM_GITEA_USER"] + ":" + os.environ.pop("SIMPLE_PM_GITEA_TOKEN")
        basic = base64.b64encode(credentials.encode()).decode("ascii")
    user, secret = base64.b64decode(basic, validate=True).decode("utf-8").split(":", 1)
    require(bool(user and secret) and not any(c in user + secret for c in "\r\n\0"))
    base = os.environ["SIMPLE_PM_GITEA_URL"].rstrip("/")
    repository = os.environ["SIMPLE_PM_GITEA_REPOSITORY"]
    remote = os.environ["SIMPLE_PM_GITEA_REMOTE"]
    expected = sha(os.environ["SIMPLE_PM_GITEA_MAIN_SHA"])
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository))
    require(remote == f"{base}/{repository}.git")
    headers = {"Authorization": "Basic " + basic}
    repo = Gitea(base, repository, "", JsonApi(base, headers))
    observer = Gitea(base, repository, "", JsonApi(base, headers))
    phase = "API inventory"
    metadata = repo.api.request("GET", repo.path)
    require(metadata["private"] is True and metadata["archived"] is False
            and metadata["description"] == "Simple PM v16 isolated integration fixture"
            and metadata["default_branch"] == "main" and metadata["full_name"] == repository
            and metadata["owner"]["login"] == repository.split("/")[0]
            and metadata["clone_url"].casefold() == remote.casefold()
            and metadata["permissions"]["push"] is True)
    require(repo.api.request("GET", "/api/v1/user")["login"].casefold() == user.casefold())
    require(repo.api.request("GET", repo.path + "/branches/main")["commit"]["id"] == expected)
    workspace = Path(__file__).resolve().parents[1]
    options = [("credential.helper", ""), ("credential.interactive", "false"), ("http.extraHeader", ""),
               ("http.followRedirects", "false"), ("protocol.allow", "never"), ("protocol.https.allow", "always"),
               ("http.sslVerify", "true"), ("core.hooksPath", os.devnull),
               ("http." + remote + ".extraHeader", "Authorization: Basic " + basic)]
    with git_config(options), TemporaryDirectory(prefix=".env01-g-", dir=workspace) as directory:
        phase = "Git inventory"
        first, second = git_clients(directory, remote, expected)
        initial = branches(first.root)
        require(initial == branches(second.root) and initial[MAIN] == expected)
        candidates = pull_candidates(repo)
        if TOPIC in initial or JOURNAL in initial or candidates:
            phase = "existing fixture read only"
            require(TOPIC in initial and JOURNAL in initial and len(candidates) == 1)
            number = candidates[0]["number"]
            verify_pull(observer, number, initial[TOPIC], "closed")
            require(first.sync(publish=False) == second.sync(publish=False) == initial[JOURNAL])
            require([e["event_id"] for e in first.events()] == ["seed", "a", "b"])
            print(f"ENV01_G already_present=1 writes=0 pr={number} state=closed merged=false "
                  f"head={initial[TOPIC]} journal={initial[JOURNAL]} main={expected} fresh_run=0")
            return
        competition(first, second)
        pull_check(first, second, repo, observer, expected)
        phase = "final refs"
        final = branches(first.root)
        require(final[JOURNAL] == first.head() and TOPIC in final)
        require({name: val for name, val in final.items() if name not in (TOPIC, JOURNAL)} == initial)
    print("ENV01_G completed=1 fresh_run=1 previous_branches_unchanged=1")


if __name__ == "__main__":
    try:
        run()
    except Exception as error:
        status = getattr(error, "status", None)
        code = str(status) if type(status) is int else "n/a"
        raise SystemExit(f"ENV01_G stopped phase={phase} error={type(error).__name__} http={code}") from None
