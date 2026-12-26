"""Allowlisted delivery operations. Credentials belong to the worker environment."""
from base64 import b64encode
from contextlib import contextmanager
from hashlib import sha256
import os
import re
from uuid import UUID

from adapters.gitea import Gitea, sha
from adapters.http import JsonApi
from adapters.plane import Plane, STATES, LABEL_VALUES
from simple_pm.journal import _git, _text, _required, git_config


class DeliveryConflict(ValueError):
    pass


def validate(operation, payload):
    fields = {
        "git.push": {"ref", "revision"},
        "gitea.pr": {"head", "base", "revision", "title"},
        "plane.sync": {"item", "state", "expected_state"},
        "plane.instruction": {"revision", "materials_path", "acceptance_id", "publication_id", "completion_id"},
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
        if payload["item"] is not None:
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


def instruction_intent(journal, events):
    """Recover a link from the publication referenced by the closing decision."""
    def latest(*kinds):
        return next((e for e in reversed(events) if e["kind"] in kinds), None)

    closed = latest("task.completed", "plan.proposed", "replanning.activated")
    if not closed or closed["kind"] != "task.completed" or not closed["data"].get("instruction_sha"):
        return None
    accepted = latest("acceptance.decided")
    if (not accepted or accepted["event_id"] != closed["data"]["acceptance"]
            or accepted["data"].get("decision") != "accepted" or not accepted["data"].get("plane_request")):
        return None
    published = latest("instruction.published", "instruction.invalidated")
    if (not published or published["kind"] != "instruction.published"
            or events.index(published) >= events.index(closed)):
        return None
    data = published["data"]
    version = closed["data"]["version"]
    review = next((e for e in events if e["event_id"] == data.get("review_id")), None)
    if (not review or review["kind"] != "instruction.reviewed" or review["data"]["version"] != version
            or review["data"]["draft_id"] != data["draft_id"] or review["data"]["sha256"] != data["sha256"]
            or review["data"]["no_secrets"] is not True or review["actor"] == published["actor"]
            or events.index(review) >= events.index(published)):
        raise DeliveryConflict("Instruction review does not match the published content")
    revision = sha(data["materials_sha"])
    path = f"tasks/{journal.task_id}/instructions/{version}/{data['sha256']}.md"
    if (data["version"] != version or accepted["data"]["version"] != version
            or revision != closed["data"]["instruction_sha"] or data["materials_path"] != path
            or not re.fullmatch("[a-f0-9]{64}", data["sha256"])):
        raise DeliveryConflict("Published instructions differ from closing evidence")
    binding = closed["data"].get("binding") or accepted["data"].get("binding")
    acceptance_id = accepted["data"]["plane_request"]
    after = [acceptance_id]
    for intent in closed["data"].get("delivery_intents", []):
        if (intent["operation"] == "git.push" and intent["payload"]["ref"] == "refs/heads/task"
                and intent["payload"]["revision"] == closed["data"]["materials_sha"]):
            after.append(intent["request_id"])
    payload = dict(revision=revision, materials_path=path, acceptance_id=acceptance_id,
                   publication_id=published["event_id"], completion_id=closed["event_id"])
    return dict(operation="plane.instruction", payload=payload, depends_on=after,
                request_id="instruction-" + closed["event_id"], actor=closed["actor"], binding=binding)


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


def gitea_api(settings):
    """Select exactly one REST scheme for the trusted HTTPS destination."""
    base = settings["SIMPLE_PM_GITEA_URL"]
    repository = settings["SIMPLE_PM_GITEA_REPOSITORY"]
    secret = _required(settings["SIMPLE_PM_GITEA_TOKEN"])
    mode = settings.get("SIMPLE_PM_GITEA_AUTH", "token")
    if mode == "token":
        return Gitea(base, repository, secret)
    if mode != "basic":
        raise ValueError("Invalid Gitea authentication mode")
    user = _required(settings.get("SIMPLE_PM_GITEA_USER"))
    if ":" in user or any(c in user + secret for c in "\r\n\0"):
        raise ValueError("Invalid Gitea credentials")
    encoded = b64encode(f"{user}:{secret}".encode("utf-8")).decode("ascii")
    return Gitea(base, repository, "", JsonApi(base, {"Authorization": "Basic " + encoded}))


@contextmanager
def git_session(journal, settings):
    """Bind network Git calls to the authenticated request and one HTTPS repository."""
    token = settings.get("SIMPLE_PM_GITEA_TOKEN")
    user = settings.get("SIMPLE_PM_GITEA_USER")
    if not user or not token:
        raise PermissionError("Git credentials unavailable")
    remote = settings["SIMPLE_PM_GITEA_REMOTE"]
    repo = Gitea(settings["SIMPLE_PM_GITEA_URL"], settings["SIMPLE_PM_GITEA_REPOSITORY"], token)
    expected = f"{repo.base}/{repo.repo}"
    if remote not in (expected, expected + ".git") or not journal.remote:
        raise DeliveryConflict("Git destination does not match API repository")
    auth = b64encode(f"{user}:{token}".encode()).decode("ascii")
    options = [("credential.helper", ""), ("http.extraHeader", ""), ("http.followRedirects", "false"),
               ("protocol.allow", "never"), ("protocol.https.allow", "always"),
               ("core.hooksPath", os.devnull), ("http.sslVerify", "true"),
               ("http." + remote + ".extraHeader", "Authorization: Basic " + auth)]
    with git_config(options):
        if (_text(journal.root, "ls-remote", "--get-url", "--", journal.remote) != remote
                or _text(journal.root, "remote", "get-url", "--push", "--all", journal.remote) != remote):
            raise DeliveryConflict("Git profile destination changed")
        yield


class Transport:
    def __init__(self, journal, settings=None):
        self.journal = journal
        self._settings = settings

    @property
    def settings(self):
        return os.environ if self._settings is None else self._settings

    def _gitea(self):
        return gitea_api(self.settings)

    def _push(self, ref, revision):
        root = self.journal.root
        remote = self.journal.remote
        if (not remote or ref in {"refs/heads/main", "refs/heads/approved",
                                   self.settings.get("SIMPLE_PM_GITEA_APPROVAL_REF")}
                or (ref != self.journal.remote_ref and not re.fullmatch(
                    r"refs/heads/(?:task|spm/[A-Za-z0-9][A-Za-z0-9._/-]{0,200})", ref))):
            raise ValueError("Expected an authorized delivery ref")
        trusted = self.settings["SIMPLE_PM_GITEA_REMOTE"]
        if (_text(root, "ls-remote", "--get-url", "--", remote) != trusted
                or _text(root, "remote", "get-url", "--push", "--all", remote) != trusted):
            raise ValueError("Untrusted Git delivery destination")
        _git(root, "check-ref-format", ref)
        if _git(root, "cat-file", "-e", f"{revision}^{{commit}}", allowed=(0, 1, 128)).returncode:
            _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", remote, ref)
            _git(root, "cat-file", "-e", f"{revision}^{{commit}}")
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

    def _presentation(self, request_id, gitea):
        if request_id is None:
            return {}
        events = self.journal.events()
        current = next((e for e in reversed(events) if e["data"].get("plane_request") == request_id), None)
        if current is None:
            return {}
        kind, data = current["kind"], current["data"]
        labels = {}
        role = {"plan.proposed": "planner", "point.completed": "developer",
                "pull.linked": "developer", "qa.reported": "tester"}.get(kind)
        if role:
            labels["role"] = role
        if kind == "qa.reported":
            labels["verification"] = "independent"
            labels["reason"] = {"blocked": "blocked", "failed": "returned"}.get(data["outcome"], "")
        elif kind == "plan.reviewed":
            labels["reason"] = "returned" if data["decision"] == "returned" else ""
        elif kind == "pull.linked":
            labels["reason"] = "handoff"
        if data.get("environment") in LABEL_VALUES["environment"]:
            labels["environment"] = data["environment"]
        lines = []
        if kind == "plan.proposed":
            lines.append(f"План {data['version']}. Критерии приёмки")
            lines.extend(f"{key}. {value['expected']} · {value['check']}"
                         for key, value in data["criteria"].items())
            for key, value in data["points"].items():
                needs = ", ".join(value["depends_on"]) or "нет"
                lines.append(f"{key}. {value['title']} (зависит от пунктов — {needs})")
            if any(p["depends_on"] for p in data["points"].values()):
                lines.append("Зависимости отражены текстом. Связи между карточками не создаются.")
        elif kind == "point.completed":
            lines.append(f"Пункт {data['point']}. {data['result']} Далее — {data['next_step']}")
        elif kind == "pull.linked" and gitea and data["repository"] == gitea.repo:
            if not self.settings.get("SIMPLE_PM_GITEA_TOKEN"):
                raise PermissionError("PR access unavailable")
            pull = self._gitea().pull(data["number"])
            if pull["head"] == data["revision"]:
                labels["pull_url"] = pull["url"]
            else:
                subsequent = events[events.index(current) + 1:]
                if not any(e["kind"] == "pull.linked" and e["data"]["repository"] == data["repository"]
                           and e["data"]["number"] == data["number"] and e["data"]["revision"] == pull["head"]
                           for e in subsequent):
                    raise DeliveryConflict("PR changed after the event")
                lines.append(f"PR #{data['number']} · историческая ревизия {data['revision']}")
        elif kind == "qa.reported":
            lines.append(f"QA {data['outcome']} · {data['revision']}")
        if lines:
            labels["summary"] = lines
        return labels

    def _plane(self, item, state, expected_state, request_id=None, **fields):
        if state == "Done":
            check_acceptance(self.journal, dict(item=item, **fields), request_id)
            fields.pop("journal_revision")
        plane = Plane(self.settings["SIMPLE_PM_PLANE_URL"], self.settings["SIMPLE_PM_PLANE_WORKSPACE"],
                      self.settings["SIMPLE_PM_PLANE_PROJECT"], self.settings["SIMPLE_PM_PLANE_TOKEN"])
        managed = item is None
        if managed:
            previous = None
            projection = self.settings["SIMPLE_PM_PLANE_URL"].rstrip("/") + plane.root
            for event in reversed(self.journal.events()):
                if event["kind"] == "delivery.rebuild" and event["data"]["projection"] == projection:
                    break
                if event["kind"] == "delivery.confirmed":
                    result = event["data"].get("result") or {}
                    if result.get("item") and result.get("projection") == projection:
                        previous = result["item"]
                        break
            if previous is None:
                plane.initialize(apply=True, labels_only=True)
            item = plane.resolve_task(self.journal.task_id, expected_state, previous)
        current = plane.api.request("GET", plane.root + f"work-items/{UUID(item)}/")
        states = {row["id"]: row["name"] for row in plane.list("states")}
        if states[current["state"]] not in (expected_state, state):
            raise DeliveryConflict("Plane state changed")
        gitea = None
        if "pr_number" in fields:
            if not self.settings.get("SIMPLE_PM_GITEA_TOKEN"):
                raise PermissionError("PR access unavailable")
            gitea = self._gitea()
        elif {"revision", "journal_revision"} & fields.keys():
            gitea = Gitea(self.settings["SIMPLE_PM_GITEA_URL"], self.settings["SIMPLE_PM_GITEA_REPOSITORY"], "")
        if managed:
            fields.update(self._presentation(request_id, gitea))
        plane.sync(item, state, gitea=gitea, expected_state=current["state"], allow_completed=state == "Done", **fields)
        result = {"item": item, "state": state}
        if managed:
            result["projection"] = projection
        return result

    def _instruction(self, payload, request_id):
        from simple_pm.delivery import Delivery
        from simple_pm.materials import Materials

        events = self.journal.events()
        intent = instruction_intent(self.journal, events)
        if not intent or intent["payload"] != payload or intent["request_id"] != request_id:
            raise DeliveryConflict("Instructions differ from the current decision")
        requests = Delivery(self.journal)._requests()
        entry = requests[request_id]
        if (entry["depends_on"] != intent["depends_on"] or entry.get("binding") != intent["binding"]
                or any(requests[key]["status"] != "confirmed" for key in intent["depends_on"])):
            raise DeliveryConflict("Expected confirmed materials and acceptance before publication")
        decision = requests[payload["acceptance_id"]]
        check_acceptance(self.journal, decision["payload"], decision["request_id"])
        result = decision["result"]
        if result["state"] != "Done" or decision["payload"]["state"] != "Done":
            raise DeliveryConflict("Expected a confirmed Done projection")
        plane = Plane(self.settings["SIMPLE_PM_PLANE_URL"], self.settings["SIMPLE_PM_PLANE_WORKSPACE"],
                      self.settings["SIMPLE_PM_PLANE_PROJECT"], self.settings["SIMPLE_PM_PLANE_TOKEN"])
        projection = self.settings["SIMPLE_PM_PLANE_URL"].rstrip("/") + plane.root
        if result.get("projection", projection) != projection:
            raise DeliveryConflict("Plane projection destination changed")
        item = result["item"]
        publication = next(event for event in events if event["event_id"] == payload["publication_id"])
        document = publication["data"]
        digest = document["sha256"]
        relative = f"instructions/{document['version']}/{digest}.md"
        materials = Materials(self.journal.root, self.journal.task_id, self.journal.remote)
        if sha256(materials.read(payload["revision"], relative)).hexdigest() != digest:
            raise DeliveryConflict("Published content differs from its digest")
        if len(intent["depends_on"]) > 1:
            confirmed = requests[intent["depends_on"][-1]]["result"]
            if (confirmed["ref"] != materials.ref or _git(self.journal.root, "merge-base", "--is-ancestor",
                    payload["revision"], confirmed["revision"], allowed=(0, 1)).returncode):
                raise DeliveryConflict("Publication is outside confirmed task history")
        states = [s["id"] for s in plane.list("states") if s["name"] == "Done"]
        if len(states) != 1:
            raise DeliveryConflict("Expected exactly one Done state")
        gitea = Gitea(self.settings["SIMPLE_PM_GITEA_URL"], self.settings["SIMPLE_PM_GITEA_REPOSITORY"], "")
        linked = plane.links(item, gitea, payload["revision"], payload["materials_path"], expected_state=states[0])
        return dict(item=item, projection=projection, url=linked["url"])

    def send(self, operation, payload, request_id=None):
        validate(operation, payload)
        if operation == "plane.instruction":
            return self._instruction(payload, request_id)
        if operation == "plane.sync":
            return self._plane(**payload, request_id=request_id)
        action = {"git.push": self._push, "gitea.pr": self._pr}
        return action[operation](**payload)
