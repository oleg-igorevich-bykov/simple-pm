"""Allowlisted delivery operations. Credentials belong to the worker environment."""
import os
import re
from uuid import UUID

from adapters.gitea import Gitea, sha
from adapters.plane import Plane, STATES, LABEL_VALUES
from simple_pm.journal import _git, _text, _required


class DeliveryConflict(ValueError):
    pass


def validate(operation, payload):
    fields = {
        "git.push": {"ref", "revision"},
        "gitea.pr": {"head", "base", "revision", "title"},
        "plane.sync": {"item", "state", "expected_state"},
    }
    if operation not in fields or not isinstance(payload, dict) or not fields[operation] <= payload.keys():
        raise ValueError("Missing or unsupported delivery operation fields")
    optional = {"revision", "materials_path", "pr_number", "run_id", "journal_revision", *LABEL_VALUES}
    if payload.keys() - fields[operation] - (optional if operation == "plane.sync" else set()):
        raise ValueError("Unexpected delivery field")
    for field in ("revision", "journal_revision"):
        if field in payload:
            sha(payload[field])
    if operation == "git.push":
        if not re.fullmatch(r"refs/heads/(?:task|spm/[A-Za-z0-9][A-Za-z0-9._/-]{0,200})", payload["ref"]):
            raise ValueError("Expected a branch ref")
    if operation == "gitea.pr":
        for field in ("head", "base"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_-]{0,127}", payload[field]):
                raise ValueError("Invalid PR branch")
        if (not payload["head"].startswith("spm/") or payload["head"] == payload["base"]
                or len(_required(payload["title"])) > 255):
            raise ValueError("Invalid PR parameters")
    if operation == "plane.sync":
        UUID(payload["item"])
        if payload["state"] not in STATES or payload["expected_state"] not in STATES:
            raise ValueError("Expected a known workflow update")
        if payload["state"] == "Done" and (payload["expected_state"] != "Acceptance Review"
                or not {"revision", "materials_path", "journal_revision"} <= payload.keys()):
            raise ValueError("Done requires an accepted journal revision")
        for field, choices in LABEL_VALUES.items():
            if field in payload and payload[field] not in ("", *choices):
                raise ValueError("Invalid workflow label")
        if "materials_path" in payload and not re.fullmatch(r"[\w./-]+", payload["materials_path"]):
            raise ValueError("Expected a repository path")
        if "run_id" in payload and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", payload["run_id"]):
            raise ValueError("Invalid run ID")
        if "pr_number" in payload and (type(payload["pr_number"]) is not int or payload["pr_number"] < 1):
            raise ValueError("Invalid pull request number")
    for value in payload.values():
        if isinstance(value, str) and re.search(
                r"(?i)authorization|bearer\s|(?:password|token|api[_-]?key|secret)\s*[:=]|"
                r"-----BEGIN|://[^/\s]*@|gh[pousr]_[\w-]{20,}", value):
            raise ValueError("Sensitive delivery content")


def check_acceptance(journal, payload, request_id):
    revision = payload["journal_revision"]
    if not journal._ancestor(revision, journal.head()):
        raise DeliveryConflict("Decision is outside the current journal")
    decision = journal._events(revision)[-1]
    latest = next((event for event in reversed(journal.events()) if event["kind"] in {
        "acceptance.decided", "plan.proposed", "replanning.activated"}), None)
    data = decision["data"]
    if (decision != latest or decision["kind"] != "acceptance.decided"
            or data.get("decision") != "accepted" or type(data.get("automatic")) is not bool
            or data.get("role") != ("automation" if data["automatic"] else "owner")
            or data.get("plane_request") != request_id or data.get("plane_item") != payload["item"]
            or data.get("materials_sha") != payload["revision"]
            or data.get("materials_path") != payload["materials_path"]):
        raise DeliveryConflict("Plane completion requires the current acceptance decision")


class Transport:
    def __init__(self, journal):
        self.journal = journal

    def _gitea(self):
        return Gitea(os.environ["SIMPLE_PM_GITEA_URL"], os.environ["SIMPLE_PM_GITEA_REPOSITORY"],
                     os.environ["SIMPLE_PM_GITEA_TOKEN"])

    def _push(self, ref, revision):
        root = self.journal.root
        remote = self.journal.remote
        if not remote or ref == os.environ["SIMPLE_PM_GITEA_APPROVAL_REF"]:
            raise ValueError("Expected an authorized delivery ref")
        trusted = os.environ["SIMPLE_PM_GITEA_REMOTE"]
        if (_text(root, "ls-remote", "--get-url", "--", remote) != trusted
                or _text(root, "remote", "get-url", "--push", "--all", remote) != trusted):
            raise ValueError("Untrusted Git delivery destination")
        _git(root, "check-ref-format", ref)
        found = _text(root, "ls-remote", "--refs", "--", remote, ref)
        previous = sha(found.split()[0]) if found else ""
        if previous != revision:
            if previous:
                _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", remote, ref)
                if ref == "refs/heads/task" and not _git(
                        root, "merge-base", "--is-ancestor", revision, previous, allowed=(0, 1)).returncode:
                    return {"ref": ref, "revision": revision}
                if _git(root, "merge-base", "--is-ancestor", previous, revision, allowed=(0, 1)).returncode:
                    raise DeliveryConflict("Branch has newer or divergent work")
            _git(root, "push", "--no-follow-tags", f"--force-with-lease={ref}:{previous}",
                 "--", remote, f"{revision}:{ref}")
            if _text(root, "ls-remote", "--refs", "--", remote, ref) != f"{revision}\t{ref}":
                raise DeliveryConflict("Remote branch changed during publication")
        return {"ref": ref, "revision": revision}

    def _pr(self, head, base, revision, title):
        gitea = self._gitea()
        matches = []
        page = 1
        while True:
            rows = gitea.api.request("GET", f"{gitea.path}/pulls?state=all&limit=50&page={page}")
            if not rows:
                break
            for row in rows:
                if row["head"]["ref"] == head and row["base"]["ref"] == base:
                    if row["head"]["repo"]["full_name"] == gitea.repo:
                        matches.append(row)
            if len(matches) > 1:
                raise DeliveryConflict("Ambiguous pull request")
            page += 1
        if matches:
            row = matches[0]
            if row["state"] != "open" or row["head"]["sha"] != revision or row["title"] != title:
                raise DeliveryConflict("Pull request differs from requested result")
            return {"number": row["number"], "head": revision}
        branches = gitea.api.request("GET", f"{gitea.path}/git/refs/heads/{head}")
        if isinstance(branches, dict):
            branches = [branches]
        if len(branches) != 1 or branches[0]["object"]["sha"] != revision:
            raise DeliveryConflict("Unexpected PR head")
        number = gitea.create_pull_number(title, head, base)
        record = gitea._pull_record(number)
        if (record["head"]["sha"] != revision or record["head"]["ref"] != head
                or record["base"]["ref"] != base or record["state"] != "open"):
            raise DeliveryConflict("Unexpected PR after creation")
        return {"number": number, "head": revision}

    def _plane(self, item, state, expected_state, request_id=None, **fields):
        if state == "Done":
            check_acceptance(self.journal, dict(item=item, **fields), request_id)
            fields.pop("journal_revision")
        plane = Plane(os.environ["SIMPLE_PM_PLANE_URL"], os.environ["SIMPLE_PM_PLANE_WORKSPACE"],
                      os.environ["SIMPLE_PM_PLANE_PROJECT"], os.environ["SIMPLE_PM_PLANE_TOKEN"])
        current = plane.api.request("GET", plane.root + f"work-items/{UUID(item)}/")
        states = {row["id"]: row["name"] for row in plane.list("states")}
        if states[current["state"]] not in (expected_state, state):
            raise DeliveryConflict("Plane state changed")
        gitea = self._gitea() if {"revision", "pr_number", "journal_revision"} & fields.keys() else None
        plane.sync(item, state, gitea=gitea, expected_state=current["state"], allow_completed=state == "Done", **fields)
        return {"item": item, "state": state}

    def send(self, operation, payload, request_id=None):
        validate(operation, payload)
        if operation == "plane.sync":
            return self._plane(**payload, request_id=request_id)
        action = {"git.push": self._push, "gitea.pr": self._pr}
        return action[operation](**payload)
