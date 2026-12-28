"""Versioned plans, point results, independent QA and acceptance in one task journal."""
import argparse
import json
import os
import re
import sys
from pathlib import Path
from uuid import uuid4

from adapters.gitea import sha
from .core import fingerprint
from .context import registry_from_environment
from .delivery import Delivery
from .journal import Journal, JournalConflict, JournalUnavailable, _git, _required, _text
from .materials import Materials
from .transports import git_session, gitea_api, validate
from .transactions import commit_point
from .worktrees import check_run, _exclusive


_SECRET = re.compile(
    r"(?i)\b(?:bearer|basic)\s+\S+|(?:token|secret|password|api[_-]?key|authorization|парол\w*|"
    r"токен)\s*[\"']?\s*[:=]\s*\S+|-----BEGIN .*PRIVATE KEY|://[^/\s]+@|"
    r"\b(?:gh[pousr]_|sk-|AKIA)[\w-]{12,}"
)


def safe_text(value):
    if _SECRET.search(_required(value)):
        raise ValueError("Potential secret in publication")
    return value


def trusted_repositories(settings=None):
    settings = os.environ if settings is None else settings
    name = settings.get("SIMPLE_PM_GITEA_REPOSITORY")
    if not name or not settings.get("SIMPLE_PM_GITEA_TOKEN"):
        return {}
    return {name: gitea_api(settings)}


def _id(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", _required(value)):
        raise ValueError("Expected an identifier")
    return value


def _fields(mapping, *keys):
    if not isinstance(mapping, dict):
        raise ValueError("Expected a mapping")
    for key in keys:
        _required(mapping.get(key))


def _ids(values):
    if not isinstance(values, list) or not values or len(set(map(_id, values))) != len(values):
        raise ValueError("Expected distinct nonempty identifiers")
    return set(values)


def _validate_plan(criteria, points, pulls):
    if not isinstance(criteria, dict) or not isinstance(points, dict) or not isinstance(pulls, dict):
        raise ValueError("Expected criteria, points and pulls mappings")
    if not criteria or not points:
        raise ValueError("Missing plan points or criteria")
    for key, rule in criteria.items():
        _id(key)
        _fields(rule, "expected", "check", "evidence")
    covered, code, dependencies = set(), set(), {}
    for key, point in points.items():
        _id(key)
        _fields(point, "title")
        covered.update(_ids(point["criteria"]))
        if type(point["code"]) is not bool:
            raise ValueError("Expected Boolean code flag")
        if point["code"]:
            code.add(key)
        dependencies[key] = _ids(point["depends_on"]) if point.get("depends_on") != [] else set()
    if covered != criteria.keys():
        raise ValueError("All criteria must be covered by the plan")
    resolved = set()
    while dependencies:
        available = {key for key, needs in dependencies.items() if needs <= resolved}
        if not available:
            raise ValueError("Unknown or cyclic dependency")
        resolved.update(available)
        for key in available:
            del dependencies[key]
    included = set()
    for key, pull in pulls.items():
        _id(key)
        _fields(pull, "repository", "base")
        included.update(_ids(pull["points"]))
    if included != code:
        raise ValueError("Every code point must be covered by a required PR")


class Lifecycle:
    roles = {"propose": "planner", "review": "reviewer", "complete": "developer",
             "link": "developer", "report": "tester", "exception": "reviewer",
             "accept": "automation", "escalate": "automation", "manual": "owner",
             "close": "automation", "status": "read"}

    def __init__(self, journal, roles, policy="automatic", repositories=None, allowed_merger_ids=(),
                 plane_item=None, context=None):
        if policy not in ("automatic", "confirmed_merge", "manual_plane"):
            raise ValueError("Unknown acceptance policy")
        self.journal = journal
        self.materials = Materials(journal.root, journal.task_id, journal.remote)
        self.permissions = roles
        self.policy = policy
        self.repositories = repositories or {}
        self.allowed_merger_ids = allowed_merger_ids
        self.context = context
        self.publish_plane = bool(plane_item or context)
        self.plane_item = None if plane_item is True else plane_item

    def _last(self, kind, **match):
        return next((event for event in reversed(self.events)
                     if event["kind"] == kind and all(event["data"].get(k) == v for k, v in match.items())), None)

    def _snapshot(self):
        self.head, self.events = self.journal.snapshot()
        self.plans, self.approved, self.completed, self.blocked = {}, {}, {}, {}
        self.active = None
        for event in self.events:
            data = event["data"]
            kind = event["kind"]
            if kind == "plan.proposed":
                self.plans[data["version"]] = event
            elif kind == "plan.reviewed" and data["decision"] == "approved":
                self.approved[data["version"]] = event
                if self.active is None:
                    self.active = data["version"]
            elif kind == "replanning.activated":
                self.active = data["new_version"]
                self.completed = dict(data.get("reused", {}))
                self.blocked = dict(data.get("blocked", {}))
            elif data.get("version") == self.active:
                if kind == "point.completed":
                    self.completed[data["point"]] = data
                elif kind == "replanning.reopened":
                    self.completed.pop(data["point"], None)
                    if data.get("pending_plan"):
                        self.blocked[data["point"]] = "Pending plan revision"
                elif (kind == "dependency.delivered"
                      and self.blocked.get(data["point"]) == f"contract:{data['contract_id']}"):
                    self.blocked.pop(data["point"])

    def apply(self, action, actor, **data):
        from . import audit
        try:
            return self._apply(action, actor, **data)
        except Exception as error:
            if not audit.in_service():
                audit.internal(self.journal.root, {"action": action}, error, self.context,
                               local_task=self.journal.task_id, local_actor=actor)
            raise

    def _apply(self, action, actor, **data):
        self.binding = None
        if self.context is not None:
            self.context.authorize(action, actor, self.journal.task_id)
            self.binding = self.context.binding(action)
        role = self.roles.get(action)
        granted = self.permissions.get(_required(actor), [])
        if not role or not isinstance(granted, (list, tuple, set)) or not granted or (
                action != "status" and role not in granted):
            raise ValueError("Unauthorized lifecycle action")
        if self.journal.remote:
            try:
                self.journal.sync(publish=action != "status")
            except JournalUnavailable:
                if action in ("review", "accept", "manual", "close"):
                    raise
        self._snapshot()
        if self._restore_deliveries():
            if self.journal.remote and action in ("review", "accept", "manual", "close"):
                self.journal.sync()
            self._snapshot()
        if action == "status":
            return self._status()
        self.operation_id = self.context.operation_id if self.context else data.pop("operation_id", None)
        self.operation_digest = None
        if self.operation_id is not None:
            if not re.fullmatch(r"[\w.-]{1,128}", safe_text(self.operation_id)):
                raise ValueError("Invalid operation identifier")
            self.operation_digest = fingerprint(dict(action=action, actor=actor, binding=self.binding, data=data))
            finished = next((event for event in self.events if "materials_sha" in event["data"]
                             and event["data"].get("operation_id") == self.operation_id), None)
            if finished:
                if finished["data"]["operation_digest"] != self.operation_digest:
                    raise ValueError("Operation ID already used with different content")
                return finished
            pending = self._last("point.commit.requested", operation_id=self.operation_id)
            if pending and pending["data"]["digest"] != self.operation_digest:
                raise ValueError("Operation ID already used with different content")
        if self._last("task.completed"):
            raise ValueError("Task already completed")
        self.actor = actor
        self.version = _id(data.pop("version", self.active))
        self.event_id = str(uuid4()) if self.operation_id is None else self.operation_digest[:32]
        if action != "propose":
            if self.version not in self.plans:
                raise ValueError("Unknown plan version")
            self.plan = self.plans[self.version]["data"]
            if action != "review" and (self.version != self.active or self.version not in self.approved):
                raise ValueError("Expected an active approved plan")
            self.digest = self.plan["criteria_digest"]
        if action not in ("propose", "review", "close") and self._last(
                "acceptance.decided", version=self.version, decision="accepted"):
            raise ValueError("Already accepted")
        return getattr(self, "_" + action)(**data)

    def _status(self):
        return dict(**self._status_fields(), pending=Delivery(self.journal).pending(events=self.events))

    def _status_fields(self):
        """Build the immutable part of a status at the pinned journal head."""
        plan = self.plans[self.active]["data"] if self.active else {}
        remaining = [key for key in plan.get("points", {}) if key not in self.completed]
        available = [key for key in remaining if key not in self.blocked
                     and set(plan["points"][key]["depends_on"]) <= self.completed.keys()]
        return dict(task_id=self.journal.task_id, version=self.active, completed=self.completed,
                    remaining=remaining, blocked=self.blocked, next_point=next(iter(available), None),
                    decision=self._last("acceptance.decided", version=self.active),
                    closed=bool(self._last("task.completed")))

    def _restore_deliveries(self):
        """Finish interrupted enqueue operations from the original, immutable intent."""
        requested = {e["data"]["request_id"] for e in self.events if e["kind"] == "delivery.requested"}
        missing = [(i, event, intent) for i, event in enumerate(self.events)
                   if "materials_sha" in event["data"]
                   for intent in event["data"].get("delivery_intents", [])
                   if intent["request_id"] not in requested]
        if not missing:
            return False
        revisions = _text(self.journal.root, "rev-list", "--reverse", self.head).splitlines()
        for index, event, intent in missing:
            self._enqueue(event, intent, revisions[index])
        return True

    def _enqueue(self, event, intent, event_sha):
        payload = dict(intent["payload"])
        if event["kind"] == "acceptance.decided" and intent["operation"] == "plane.sync":
            payload["journal_revision"] = event_sha
        binding = event["data"].get("binding")
        if intent["operation"] == "git.push" and self.journal.remote and binding is None:
            exists = _git(self.journal.root, "cat-file", "-e", f"{sha(payload['revision'])}^{{commit}}",
                          allowed=(0, 1, 128))
            if exists.returncode:
                _git(self.journal.root, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--",
                     self.journal.remote, payload["ref"])
        Delivery(self.journal).enqueue(intent["operation"], payload, intent["request_id"],
                                       intent["depends_on"], event["actor"], binding=binding)

    def _delivery_head(self):
        """Allow only queue progress on top of the exact validated decision history."""
        latest = self.journal.head()
        if latest == self.head:
            return latest
        if (not latest or (self.head and not self.journal._ancestor(self.head, latest))
                or any(event["kind"] not in {"delivery.requested", "delivery.attempted", "delivery.confirmed",
                                              "delivery.failed", "delivery.resumed", "delivery.rebuild"}
                       for event in self.journal._events(latest)[len(self.events):])):
            raise JournalConflict("Task decisions changed after validation")
        return latest

    def _save(self, kind, data, *, shared=False):
        body = dict(data, version=self.version, criteria_digest=self.digest)
        if self.operation_id:
            body.update(operation_id=self.operation_id, operation_digest=self.operation_digest)
        if self.binding:
            body["binding"] = self.binding
        safe_text(json.dumps(body, ensure_ascii=False, allow_nan=False))
        safe_text(self.actor)
        path = f"{self.version}/{kind}/{self.event_id}.json"
        revision = self.materials.write(path, dict(kind=kind, actor=self.actor, data=body),
                                        f"{self.journal.task_id} {kind}")
        body.update(materials_sha=revision, materials_path=self.materials.path(path))
        if kind == "point.completed" and not body["code"]:
            body.update(revision=revision, branch="task")
        intents = []
        if self.journal.remote:
            intents.append(dict(operation="git.push", payload=dict(ref=self.materials.ref, revision=revision),
                                request_id="task-" + self.event_id, depends_on=[]))
            if kind == "point.completed" and body["code"]:
                intents.append(dict(operation="git.push", payload=dict(ref="refs/heads/" + body["branch"],
                                                                      revision=body["revision"]),
                                    request_id="code-" + self.event_id, depends_on=[]))
        if self.publish_plane and kind in ("plan.proposed", "plan.reviewed", "point.completed", "pull.linked",
                                       "qa.reported", "acceptance.decided"):
            body.update(plane_request="plane-" + self.event_id, plane_item=self.plane_item)
            intents.append(self._notification(kind, body))
        body["delivery_intents"] = intents
        for intent in intents:
            # The immutable decision's object ID only exists after the claim.
            payload = intent["payload"]
            if kind == "acceptance.decided" and intent["operation"] == "plane.sync":
                payload = {**payload, "journal_revision": self.head}
            validate(intent["operation"], payload)
        writer = self.journal.claim if shared else self.journal.append
        with self.journal.writing():
            expected = self._delivery_head()
            if expected != self.head and shared and self.journal.remote:
                self.journal.sync()
            event = writer(kind, self.actor, body, event_id=self.event_id, expected=expected)
            event_sha = self.journal.head()
            for intent in intents:
                self._enqueue(event, intent, event_sha)
            if kind == "task.completed" and body.get("instruction_sha"):
                Delivery(self.journal).restore_instruction()
            return event

    def _notification(self, kind, body):
        previous = self._last("delivery.requested", operation="plane.sync")
        expected = previous["data"]["payload"]["state"] if previous else "Draft / Planning"
        state = {"plan.proposed": "Draft / Planning", "point.completed": "In Progress",
                 "plan.reviewed": "Approved / Ready" if body.get("decision") == "approved" else "Needs Clarification",
                 "pull.linked": "Acceptance Review", "acceptance.decided": "Done",
                 "qa.reported": {"passed": "Acceptance Review", "qualified": "Acceptance Review",
                                 "failed": "In Progress", "blocked": "Needs Clarification"}.get(body.get("outcome"))}[kind]
        payload = dict(item=self.plane_item, expected_state=expected, state=state,
                       revision=body["materials_sha"], materials_path=body["materials_path"])
        after = ["task-" + self.event_id] if self.journal.remote else []
        if self.journal.remote and body.get("code"):
            after.append("code-" + self.event_id)
        if previous:
            after.append(previous["data"]["request_id"])
        return dict(operation="plane.sync", payload=payload, request_id=body["plane_request"], depends_on=after)

    def _propose(self, criteria, points, pulls=None, plane_request=None, requirements=None,
                 instruction_required=False):
        if self.version in self.plans:
            raise ValueError("Plan version is immutable")
        pulls = {} if pulls is None else pulls
        _validate_plan(criteria, points, pulls)
        if type(instruction_required) is not bool:
            raise ValueError("instruction_required must be Boolean")
        if requirements is not None:
            from .requirements import GitRequirementsProvider
            GitRequirementsProvider(self.journal.root).read(requirements)
        self.digest = fingerprint(criteria)
        return self._save("plan.proposed", dict(criteria=criteria, points=points, pulls=pulls,
                                                plane_request=plane_request, requirements=requirements,
                                                policy=self.policy, instruction_required=instruction_required))

    def _review(self, decision, reason):
        proposal = self.plans[self.version]
        if proposal["actor"] == self.actor or self._last("plan.reviewed", version=self.version):
            raise ValueError("Expected an independent review of a new plan version")
        if decision not in ("approved", "returned"):
            raise ValueError("Unknown review decision")
        return self._save("plan.reviewed", dict(decision=decision, reason=_required(reason),
                                                proposal=proposal["event_id"]), shared=True)

    def _complete(self, point, result, next_step, branch=None, revision=None, run_id=None,
                  finding=None, evidence=None, files=None):
        _id(point)
        _required(result)
        _required(next_step)
        if self.blocked.get(point) or point in self.completed:
            raise ValueError("Point blocked or already completed")
        if finding:
            report = self._last("qa.reported", version=self.version, report_id=finding)
            if not report or report["data"]["outcome"] != "failed" or point in self.plan["points"]:
                raise ValueError("Expected a new correction point for a reported defect")
            if self._last("point.completed", version=self.version, finding=finding):
                raise ValueError("Correction already recorded")
            code = bool(report["data"]["pull"])
        else:
            spec = self.plan["points"][point]
            if set(spec.get("depends_on", [])) - self.completed.keys():
                raise ValueError("Unresolved point dependency")
            code = spec["code"]
        if files is not None and (not code or revision is not None or not run_id or not self.operation_id):
            raise ValueError("Managed commit requires code, an active run and operation ID without revision")
        run = self._last("worktree.claimed", point=point)
        if run or run_id:
            claim = check_run(self.events, point, self.actor, run_id, recover_finished=True)
            if not run or run["data"]["run_id"] != run_id or run["actor"] != self.actor or claim.get("preparing"):
                raise ValueError("Expected an active claim for this executor")
            if files is not None:
                branch = claim["branch"] if branch is None else branch
            if code and branch != claim["branch"]:
                raise ValueError("Point branch differs from the active run")
            if code and "sha" in claim and revision != claim["sha"]:
                raise ValueError("Recovery requires the finished run revision")
        if code and self.context and not re.fullmatch(r"spm/[A-Za-z0-9][A-Za-z0-9._/-]{0,200}", _required(branch)):
            raise PermissionError("Expected a Simple PM execution branch")
        if files is not None:
            safe_text(json.dumps(dict(point=point, result=result, next_step=next_step, files=files,
                                      evidence=evidence), ensure_ascii=False, allow_nan=False))
            previous = self._last("point.commit.requested", operation_id=self.operation_id)
            common = Path(_text(self.journal.root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            # Acquire worktree before journal. The reverse order is forbidden.
            with _exclusive(common), self.journal.writing():
                expected = self._delivery_head()
                revision = commit_point(self.journal, dict(claim, files=files), self.operation_id,
                                        self.operation_digest, previous, expected, self.binding)
                self._snapshot()
        if code:
            _git(self.journal.root, "check-ref-format", f"refs/heads/{_required(branch)}")
            head = _text(self.journal.root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
            if sha(revision) != head or any(item["revision"] == head for item in self.completed.values()):
                raise ValueError("Expected a distinct point commit at branch head")
            if run:
                start = claim.get("start_sha") or run["data"].get("start_sha")
                if not start:
                    raise ValueError("Missing original run revision: manual reconciliation required")
                if head == sha(start) or _git(self.journal.root, "merge-base", "--is-ancestor",
                                               start, head, allowed=(0, 1)).returncode:
                    raise ValueError("Expected a new commit descended from the run start")
        else:
            _required(evidence)
        return self._save("point.completed", dict(point=point, result=_required(result), next_step=_required(next_step),
                                                  revision=revision, branch=branch, code=code, run_id=run_id,
                                                  finding=finding, evidence=evidence, verification="pending"))

    def _verify_pull(self, data):
        repo = self.repositories.get(data["repository"])
        if repo is None:
            raise PermissionError("Gitea access required to verify the PR")
        record = repo._pull_record(data["number"])
        if (record["number"] != data["number"] or record["base"]["ref"] != data["base"]
                or record["head"]["sha"] != data["revision"]
                or record["base"]["repo"]["full_name"] != data["repository"]
                or (record.get("state") != "open" and record.get("merged") is not True)):
            raise ValueError("PR repository, target, state, number or revision changed")
        return record

    def _link(self, pull, number, revision, environment, commands, constraints, evidence):
        spec = self.plan["pulls"][pull]
        if type(number) is not int or number < 1 or not isinstance(commands, list) or not commands:
            raise ValueError("Expected PR number and QA commands")
        for command in commands:
            _required(command)
        previous = self._last("pull.linked", version=self.version, pull=pull)
        if previous and (previous["data"]["number"] != number or previous["data"]["revision"] == revision):
            raise ValueError("Expected the same PR and a new revision")
        for key in self.plan["pulls"]:
            other = self._last("pull.linked", version=self.version, pull=key)
            if other and key != pull and (other["data"]["repository"], other["data"]["number"]) == (
                    spec["repository"], number):
                raise ValueError("PR already bound to another required result")
        data = dict(pull=pull, repository=spec["repository"], base=spec["base"], number=number,
                    revision=sha(revision), environment=_required(environment), commands=commands,
                    constraints=_required(constraints), evidence=_required(evidence))
        for point in spec["points"]:
            if point not in self.completed:
                raise ValueError("Incomplete PR point")
            _git(self.journal.root, "merge-base", "--is-ancestor", self.completed[point]["revision"], revision)
        self._verify_pull(data)
        return self._save("pull.linked", data)

    def _subject(self, pull):
        if pull:
            event = self._last("pull.linked", version=self.version, pull=pull)
            if not event:
                raise ValueError("Missing required PR")
            data = event["data"]
            self._verify_pull(data)
            points = self.plan["pulls"][pull]["points"]
            criteria = {key for point in points for key in self.plan["points"][point]["criteria"]}
            return data["revision"], criteria
        docs = [key for key, item in self.plan["points"].items() if not item["code"]]
        if not docs or set(docs) - self.completed.keys():
            raise ValueError("No complete documentation result")
        return next(item["revision"] for key, item in reversed(self.completed.items())
                    if key in docs or not item["code"]), {c for key in docs for c in self.plan["points"][key]["criteria"]}

    def _independent(self, *others):
        authors = {event["actor"] for event in self.events if event["kind"] in ("point.completed", "pull.linked")
                   and event["data"].get("version") == self.version}
        if self.actor in authors or self.actor in others:
            raise ValueError("Independent actor required")

    def _report(self, revision, results, pull=None):
        self._independent()
        current, keys = self._subject(pull)
        if current != revision or not isinstance(results, dict) or keys != results.keys():
            raise ValueError("Expected exact revision and all approved criteria")
        outcome = "passed"
        for row in results.values():
            _fields(row, "actual", "evidence")
            state = row["state"]
            if state == "failed":
                _fields(row, "problem", "expected", "reproduce")
                outcome = "failed"
            elif state == "blocked":
                _fields(row, "obstacle", "resume")
                if outcome != "failed":
                    outcome = "blocked"
            elif state == "unreachable":
                _fields(row, "reason", "attempts", "constraint", "impact")
                if outcome == "passed":
                    outcome = "qualified"
            elif state != "passed":
                raise ValueError("Unknown criterion state")
        previous = self._last("qa.reported", version=self.version, pull=pull)
        if previous and previous["data"]["outcome"] == "failed":
            correction = self._last("point.completed", version=self.version, finding=previous["event_id"])
            if not correction or revision == previous["data"]["revision"]:
                raise ValueError("Record a correction and hand off a new revision")
            if pull:
                _git(self.journal.root, "merge-base", "--is-ancestor", correction["data"]["revision"], revision)
        return self._save("qa.reported", dict(pull=pull, revision=revision, results=results, outcome=outcome,
                                              report_id=self.event_id, previous=previous["event_id"] if previous else None))

    def _exception(self, report_id, reason):
        report = self._last("qa.reported", version=self.version, report_id=report_id)
        if not report or report["data"]["outcome"] != "qualified":
            raise ValueError("Expected an unreachable criterion")
        self._independent(report["actor"])
        waived = [key for key, result in report["data"]["results"].items() if result["state"] == "unreachable"]
        return self._save("qa.exception", dict(report_id=report_id, reason=_required(reason), criteria=waived))

    def _evidence(self):
        if self.blocked or self.plan["points"].keys() - self.completed.keys():
            raise ValueError("Finish all points first")
        if self.policy != self.plan["policy"]:
            raise ValueError("Acceptance policy changed after review")
        subjects = list(self.plan["pulls"])
        if any(not spec["code"] for spec in self.plan["points"].values()):
            subjects.append(None)
        verified, exceptions = [], []
        for pull in subjects:
            revision, _ = self._subject(pull)
            report = self._last("qa.reported", version=self.version, pull=pull)
            if not report or report["data"]["revision"] != revision:
                raise ValueError("Request an independent report for the current revision")
            qa = report["data"]
            if qa["outcome"] == "qualified":
                exception = self._last("qa.exception", report_id=report["event_id"])
                if not exception:
                    raise ValueError("Unconfirmed QA exception")
                exceptions.extend(exception["data"]["criteria"])
            elif qa["outcome"] != "passed":
                raise ValueError("Return defects or restore the test environment before acceptance")
            evidence = dict(pull=pull, revision=revision, report=report["event_id"],
                            report_sha=qa["materials_sha"], tester=report["actor"])
            if pull:
                linked = self._last("pull.linked", version=self.version, pull=pull)["data"]
                evidence.update(repository=linked["repository"], number=linked["number"], base=linked["base"])
                if self.policy == "confirmed_merge":
                    self.repositories[linked["repository"]].confirmed_merge(
                        linked["number"], revision, self.allowed_merger_ids, self.policy)
            verified.append(evidence)
        return dict(verified=verified, exceptions=exceptions, policy=self.policy)

    def _accept(self):
        self._independent()
        evidence = self._evidence()
        if evidence["exceptions"] or self.policy == "manual_plane":
            raise ValueError("Escalation required for qualified or manual acceptance")
        return self._save("acceptance.decided", dict(**evidence, decision="accepted", automatic=True,
                                                      role="automation"), shared=True)

    def _escalate(self, attempts, reason, question):
        evidence = self._evidence()
        if not evidence["exceptions"] and self.policy != "manual_plane":
            raise ValueError("Automatic acceptance is available")
        if not isinstance(attempts, list) or not attempts:
            raise ValueError("Record exhausted automatic actions")
        for attempt in attempts:
            _fields(attempt, "action", "result")
        return self._save("acceptance.escalated", dict(**evidence, attempts=attempts,
                                                      reason=_required(reason), question=_required(question)))

    def _manual(self, escalation_id, reason):
        self._independent()
        pending = self._last("acceptance.escalated", version=self.version)
        evidence = self._evidence()
        if not pending or pending["event_id"] != escalation_id or any(
                pending["data"][field] != value for field, value in evidence.items()):
            raise ValueError("Expected a current escalation with identical evidence")
        return self._save("acceptance.decided", dict(**evidence, decision="accepted", automatic=False,
                                                     role="owner", escalation_id=escalation_id,
                                                     reason=_required(reason)), shared=True)

    def _close(self):
        accepted = self._last("acceptance.decided", version=self.version, decision="accepted")
        if not accepted:
            raise ValueError("Acceptance required")
        evidence = self._evidence()
        if any(accepted["data"][field] != value for field, value in evidence.items()):
            raise ValueError("Acceptance evidence changed")
        instruction = self._last("instruction.published", version=self.version)
        latest = next((event for event in reversed(self.events)
                       if event["kind"] in ("instruction.published", "instruction.invalidated")), None)
        if ((self.plan["instruction_required"] and not instruction)
                or (latest and latest["kind"] == "instruction.invalidated")):
            raise ValueError("Publish an up-to-date instruction before closing")
        return self._save("task.completed", dict(**evidence, acceptance=accepted["event_id"],
                                                 instruction_sha=instruction["data"]["materials_sha"]
                                                 if instruction else None), shared=True)


def restore_deliveries(journal, resolver=None):
    """A worker can reconstruct requests before the next incoming message."""
    flow = Lifecycle(journal, {})
    # Recovery only needs immutable intents at a pinned revision. Historical
    # plan events can use older schemas the current lifecycle cannot project.
    flow.head, flow.events = journal.snapshot()
    return flow._restore_deliveries()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--remote")
    parser.add_argument("--operation-id", help="Authenticate a service message with a token on stdin")
    parser.add_argument("task")
    parser.add_argument("action", choices=Lifecycle.roles)
    parser.add_argument("input", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        context = None
        settings = os.environ
        if args.operation_id:
            registry = registry_from_environment()
            context = registry.authenticate(sys.stdin.readline().rstrip("\r\n"), args.operation_id, args.task)
            context.authorize(args.action, context.actor, args.task)
            settings = registry.resolve(context.binding())
            actor = context.actor
            roles = {actor: context.roles}
        else:
            if "SIMPLE_PM_PROFILES_JSON" in os.environ:
                raise PermissionError("Profile authentication requires an operation ID")
            roles = json.loads(os.environ["SIMPLE_PM_ROLES_JSON"])
            actor = os.environ["SIMPLE_PM_ACTOR"]
        journal = Journal(args.root, args.task, args.remote)
        repositories = trusted_repositories(settings)
        policy = os.environ.get("SIMPLE_PM_ACCEPTANCE", "automatic")
        owners = json.loads(os.environ.get("SIMPLE_PM_ALLOWED_MERGER_IDS", "[]"))
        flow = Lifecycle(journal, roles, policy, repositories, owners, settings.get("SIMPLE_PM_PLANE_ITEM"), context=context)
        data = json.loads(args.input.read_text(encoding="utf-8")) if args.input else {}
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        if context and journal.remote:
            with git_session(journal, settings):
                response = flow.apply(args.action, actor, **data)
        else:
            response = flow.apply(args.action, actor, **data)
        print(json.dumps(response, ensure_ascii=False))
    except (KeyError, TypeError, ValueError, OSError, JournalUnavailable) as error:
        parser.exit(2, str(error) + "\n")


if __name__ == "__main__":
    main()
