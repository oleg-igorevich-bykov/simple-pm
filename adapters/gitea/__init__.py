"""Gitea repository access and atomic updates through Git."""
import json
import re
import subprocess
from urllib.parse import urlsplit

from adapters.http import JsonApi, origin, segment

UNSET = object()


class RunConflict(ValueError):
    """The observed run is already owned or has advanced since it was read."""


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise ValueError("A full Git object ID is required")
    return value


class Gitea:
    def __init__(self, url, repository, token, api=None):
        self.base = origin(url)
        owner, name = repository.split("/")
        self.repo = f"{segment(owner)}/{segment(name)}"
        self.path = f"/api/v1/repos/{self.repo}"
        self.api = api or JsonApi(self.base, {"Authorization": f"token {token}"})

    def commit_link(self, revision, path=None):
        revision = sha(revision)
        if path is None:
            return f"{self.base}/{self.repo}/commit/{revision}"
        parts = path.split("/")
        encoded = "/".join(segment(part) for part in parts)
        return f"{self.base}/{self.repo}/src/commit/{revision}/{encoded}"

    def pull(self, number):
        pr = self._pull_record(number)
        return self._pull_summary(number, pr)

    def _pull_record(self, number):
        if type(number) is not int or number < 1:
            raise ValueError("Invalid pull request number")
        return self.api.request("GET", f"{self.path}/pulls/{number}")

    def _pull_summary(self, number, pr):
        return {"number": number, "url": f"{self.base}/{self.repo}/pulls/{number}",
                "head": sha(pr["head"]["sha"]), "merged": pr.get("merged") is True}

    def create_pull(self, title, head, base):
        return self.pull(self.create_pull_number(title, head, base))

    def create_pull_number(self, title, head, base):
        for ref in (head, base):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_-]{0,127}", ref):
                raise ValueError("Invalid branch name")
        pr = self.api.request("POST", self.path + "/pulls", {"title": title, "head": head, "base": base})
        return pr["number"]

    def close_fixture_pull(self, number):
        current = self._pull_record(number)
        if current.get("merged") is not False:
            raise ValueError("Fixture pull request is merged or missing merge state")
        self.api.request("PATCH", f"{self.path}/pulls/{number}", {"state": "closed"})
        closed = self._pull_record(number)
        if closed.get("state") != "closed" or closed.get("merged") is not False:
            raise ValueError("Fixture pull request closure was not confirmed")

    def confirmed_merge(self, number, checked_head, allowed_merger_ids, mode):
        if mode != "confirmed_merge":
            raise ValueError("This project requires explicit manual acceptance")
        if not isinstance(allowed_merger_ids, (list, set)) or not allowed_merger_ids or any(
                type(owner) is not int or owner <= 0 for owner in allowed_merger_ids):
            raise ValueError("allowed_merger_ids must contain only positive integer IDs")
        pr = self._pull_record(number)
        info = self._pull_summary(number, pr)
        if not info["merged"] or info["head"] != sha(checked_head):
            raise ValueError("The verified revision was not merged")
        merged_by = pr.get("merged_by")
        merger_id = merged_by.get("id") if isinstance(merged_by, dict) else None
        if type(merger_id) is not int or merger_id <= 0 or merger_id not in allowed_merger_ids:
            raise ValueError("Gitea has not confirmed a merge by an authorized owner")
        return info


class RunRef:
    """Append only management events and compare the previous remote ref on push."""
    def __init__(self, checkout, remote_url):
        parts = urlsplit(remote_url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("An HTTPS Git URL without credentials is required")
        self.checkout = str(checkout)
        self.remote = remote_url

    def _git(self, *args, input_text=None):
        try:
            result = subprocess.run(["git", "-c", "http.followRedirects=false", "-C", self.checkout, *args],
                                    input=None if input_text is None else input_text.encode("utf-8"),
                                    capture_output=True, timeout=45, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError(f"Git {args[0]} did not confirm the operation") from None
        if result.returncode:
            raise ValueError(f"Git {args[0]} did not confirm the operation")
        return result.stdout.decode("utf-8").strip()

    def _ref(self, task_key):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", task_key):
            raise ValueError("Invalid task key")
        return f"refs/heads/simple-pm/runs/{task_key}"

    def _request_used(self, previous, request_id):
        if previous is None:
            return False
        commits = self._git("rev-list", "--first-parent", sha(previous)).splitlines()
        objects = "".join(f"{sha(commit)}:run.json\n" for commit in commits)
        batch = self._git("cat-file", "--batch", "--buffer", input_text=objects).encode("utf-8")
        offset = 0
        for _ in commits:
            newline = batch.find(b"\n", offset)
            header = batch[offset:newline]
            if newline == -1 or not re.fullmatch(rb"[a-f0-9]+ blob [0-9]+", header):
                raise ValueError("Missing run.json in run history")
            offset += len(header) + 1
            end = offset + int(header.split()[2])
            ancestor = json.loads(batch[offset:end])
            offset = end + 1
            if ancestor.get("request_id") == request_id:
                return True
        return False

    def read(self, task_key):
        ref = self._ref(task_key)
        found = self._git("ls-remote", "--refs", self.remote, ref)
        if not found:
            return None, {}
        previous, received = found.split()
        if received != ref:
            raise ValueError("Unexpected Git ref")
        self._git("fetch", "--no-tags", self.remote, ref)
        return previous, json.loads(self._git("show", f"{previous}:run.json"))

    def transition(self, task_key, action, request_id, actor, revision, run=None, recipient=None,
                   metadata=None, expected_ref=UNSET):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
            raise ValueError("Invalid request ID")
        for identity in (actor, recipient) if recipient is not None else (actor,):
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", identity):
                raise ValueError("Invalid actor")
        previous, old = self.read(task_key)
        fields = dict(action=action, actor=actor, revision=sha(revision), recipient=recipient,
                      previous_run=run, metadata=metadata)
        if old.get("request_id") == request_id:
            if any(old.get(key) != value for key, value in fields.items()):
                raise ValueError("Request ID reused with different arguments")
            return old
        if self._request_used(previous, request_id):
            raise ValueError("Request ID is already present earlier in the run history")
        if expected_ref is not UNSET and expected_ref != previous:
            raise RunConflict("The remote run has changed")
        if action == "start":
            if old.get("state") not in {None, "transferred", "stopped", "returned"} or (old.get("state") == "transferred" and (
                    old["recipient"] != actor or old["revision"] != revision)):
                raise RunConflict("The task already has an executor or the handoff does not match")
            state, active = "active", request_id
        elif action in {"transfer", "finish", "stop"}:
            if old.get("state") != "active" or old.get("run") != run or old.get("actor") != actor:
                raise ValueError("The actor does not own the active run")
            if action == "transfer" and (not recipient or recipient == actor):
                raise ValueError("A different recipient is required")
            state, active = {"transfer": "transferred", "finish": "review", "stop": "stopped"}[action], None
        elif action in {"accept", "return"}:
            if old.get("state") != "review" or old["revision"] != revision:
                raise ValueError("The reviewed revision must match")
            state, active = ("accepted" if action == "accept" else "returned"), None
        else:
            raise ValueError("Unknown run action")
        record = dict(fields, request_id=request_id, state=state, run=active)
        blob = self._git("hash-object", "-w", "--stdin", input_text=json.dumps(record, sort_keys=True))
        tree = self._git("mktree", input_text=f"100644 blob {sha(blob)}\trun.json\n")
        parents = ["-p", previous] if previous else []
        commit = self._git("-c", "user.name=Simple PM", "-c", "user.email=automation@example.invalid",
                           "-c", "commit.gpgsign=false",
                           "commit-tree", sha(tree), *parents, "-m", "Update task run")
        ref = self._ref(task_key)
        self._git("push", f"--force-with-lease={ref}:{previous or ''}", self.remote, f"{sha(commit)}:{ref}")
        return record
