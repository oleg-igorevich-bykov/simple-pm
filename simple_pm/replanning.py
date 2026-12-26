"""Reviewed changes of plan and supplier contracts stored in the originating project."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path

from .journal import Journal, _required
from .materials import Materials


DISPOSITIONS = {"carry", "revise", "split", "transfer", "reuse", "replace",
                "cancel", "defer", "block", "historical"}


def _plan(events, version):
    proposals = [e for e in events if e["kind"] == "plan.proposed" and e["data"]["version"] == version]
    if len(proposals) != 1:
        raise ValueError("Expected a unique proposed plan")
    return proposals[0]


def _approved(events, proposal):
    reviews = [e for e in events if e["kind"] == "plan.reviewed"
               and e["data"]["version"] == proposal["data"]["version"]]
    return (reviews and reviews[-1]["data"]["decision"] == "approved"
            and reviews[-1]["actor"] != proposal["actor"]
            and reviews[-1]["data"]["criteria_digest"] == proposal["data"]["criteria_digest"])


def _current(events):
    version = None
    for event in events:
        data = event["data"]
        if event["kind"] == "replanning.activated":
            version = data["new_version"]
        elif event["kind"] == "plan.reviewed" and data["decision"] == "approved" and version is None:
            version = data["version"]
    if not version or any(e["kind"] == "task.completed" for e in events):
        raise ValueError("Expected an active task and approved plan")
    return version


def _results(events, version):
    results = {}
    for event in events:
        data = event["data"]
        if event["kind"] == "replanning.activated" and data["new_version"] == version:
            results.update(data["reused"])
        if data.get("version") != version:
            continue
        if event["kind"] == "point.completed":
            results[data["point"]] = data
        elif event["kind"] == "replanning.reopened":
            results.pop(data["point"], None)
    return results


def _pending(events):
    pending = {}
    for event in events:
        data = event["data"]
        if event["kind"] == "replanning.activated":
            pending.clear()
        elif event["kind"] == "replanning.reopened" and data.get("pending_plan"):
            pending[data["point"]] = data["source_version"]
    return pending


def _acyclic(points):
    pending = set()
    visited = set()

    def visit(point):
        if point not in points or point in pending:
            raise ValueError("Unknown dependency or cycle")
        if point not in visited:
            pending.add(point)
            for dependency in points[point]["depends_on"]:
                visit(dependency)
            pending.remove(point)
            visited.add(point)
    for point in points:
        visit(point)


def _same(old, new, point):
    item = old["points"][point]
    return (item == new["points"][point] and all(
        old["criteria"][key] == new["criteria"][key] for key in item["criteria"]))


def _validate(events, old_version, new_version, mapping):
    if old_version != _current(events) or old_version == new_version:
        raise ValueError("Stale or identical baseline")
    if any(e["kind"] == "replanning.activated" and new_version in
           (e["data"]["old_version"], e["data"]["new_version"]) for e in events):
        raise ValueError("Plan version cycle")
    old = _plan(events, old_version)["data"]
    new = _plan(events, new_version)["data"]
    _acyclic(new["points"])
    pending = _pending(events)
    if not isinstance(mapping, dict) or set(mapping) != set(old["points"]) | set(pending):
        raise ValueError("Every source point must have exactly one disposition")
    completed = _results(events, old_version)
    blocked = {}
    reused = {}
    mapped = set()
    for point, row in mapping.items():
        action = row["action"]
        targets = row.get("targets", [])
        if point in pending and (action not in {"revise", "replace", "split"} or not targets):
            raise ValueError("Reopened obligation requires an active destination")
        if action not in DISPOSITIONS or not isinstance(targets, list):
            raise ValueError("Invalid disposition")
        if not set(targets) <= new["points"].keys() or mapped.intersection(targets):
            raise ValueError("Missing or ambiguous destination")
        if len(set(targets)) != len(targets):
            raise ValueError("Duplicate destination")
        mapped.update(targets)
        if action in {"cancel", "historical", "defer"}:
            if targets:
                raise ValueError("Inactive disposition cannot have active targets")
        elif action == "split":
            if len(targets) < 2:
                raise ValueError("Expected multiple split destinations")
        elif len(targets) != 1:
            raise ValueError("Expected one destination")
        if action in {"cancel", "revise", "replace", "block"}:
            _required(row.get("reason"))
        if action in {"defer", "block"}:
            _required(row.get("owner"))
            _required(row.get("return_when"))
        if action == "historical" and point not in completed:
            raise ValueError("Missing historical result")
        if action in {"reuse", "carry"}:
            if targets != [point] or not _same(old, new, point):
                raise ValueError("Changed obligation requires revision")
            if action == "reuse":
                if point not in completed:
                    raise ValueError("Missing reusable result")
                reused[point] = {**completed[point], "version": new_version,
                                 "criteria_digest": new["criteria_digest"], "source_version": old_version,
                                 "source_point": point}
        if action == "transfer":
            contract = _required(row.get("contract_id"))
            if not any(e["kind"] == "dependency.requested" and e["data"]["contract_id"] == contract
                       and e["data"]["point"] == point and e["data"]["version"] == old_version
                       for e in events):
                raise ValueError("Missing supplier contract")
            if not any(e["kind"] == "dependency.delivered" and e["data"]["contract_id"] == contract
                       for e in events):
                blocked[targets[0]] = f"contract:{contract}"
        if action == "block":
            _required(row.get("impact"))
            blocked[targets[0]] = f"Blocked: {row['reason']}. {row['impact']}. {row['owner']}: {row['return_when']}"
    for point in reused:
        if not set(new["points"][point]["depends_on"]) <= reused.keys():
            raise ValueError("A dependency of a reused result changed")
    return {"blocked": blocked, "reused": reused}


class Replanning:
    def __init__(self, journal, roles):
        self.journal = journal
        self.roles = roles
        self.materials = Materials(journal.root, journal.task_id, journal.remote)

    def _snapshot(self, actor, *allowed):
        roles = self.roles.get(_required(actor), [])
        if not isinstance(roles, list) or not set(allowed).intersection(roles):
            raise ValueError("Insufficient role")
        self.journal.sync()
        return self.journal.head(), self.journal.events()

    def propose(self, actor, old_version, new_version, mapping):
        head, events = self._snapshot(actor, "planner")
        _validate(events, old_version, new_version, mapping)
        data = dict(old_version=old_version, new_version=new_version, mapping=mapping,
                    restored_from=_pending(events))
        revision = self.materials.write(f"replanning/{new_version}.json", data, "Plan transition")
        return self.journal.claim("replanning.proposed", actor, {**data, "materials_sha": revision},
                                  expected=head)

    def review(self, actor, new_version, decision, reason):
        head, events = self._snapshot(actor, "reviewer")
        proposal = self._proposal(events, new_version)
        if decision not in ("approved", "returned") or actor in (
                proposal["actor"], _plan(events, new_version)["actor"]):
            raise ValueError("Expected independent review")
        data = dict(new_version=new_version, proposal_id=proposal["event_id"],
                    decision=decision, reason=_required(reason))
        return self.journal.claim("replanning.reviewed", actor, data, expected=head)

    @staticmethod
    def _proposal(events, version):
        for event in reversed(events):
            if event["kind"] == "replanning.proposed" and event["data"]["new_version"] == version:
                return event
        raise ValueError("Missing transition proposal")

    def activate(self, actor, new_version):
        head, events = self._snapshot(actor, "planner")
        proposal = self._proposal(events, new_version)
        reviews = [e for e in events if e["kind"] == "replanning.reviewed"
                   and e["data"]["proposal_id"] == proposal["event_id"]]
        if not _approved(events, _plan(events, new_version)) or not reviews or (
                reviews[-1]["data"]["decision"] != "approved" or reviews[-1]["actor"] == proposal["actor"]):
            raise ValueError("Missing plan or transition approval")
        data = proposal["data"]
        if data["restored_from"] != _pending(events):
            raise ValueError("Reopened obligations changed since review")
        state = _validate(events, data["old_version"], new_version, data["mapping"])
        return self.journal.claim("replanning.activated", actor, {
            **data, **state, "proposal_id": proposal["event_id"], "review_id": reviews[-1]["event_id"],
        }, expected=head)

    def reopen(self, actor, version, point, reason):
        head, events = self._snapshot(actor, "owner", "reviewer")
        current = _current(events)
        pending = version != current
        if pending:
            origin = next((e["data"] for e in events if e["kind"] == "replanning.activated"
                           and e["data"]["old_version"] == version), None)
            if not origin or origin["mapping"].get(point, {}).get("action") not in {"cancel", "defer"}:
                raise ValueError("Missing inactive original or conflicting successor")
            if point in _pending(events) or any(
                    e["kind"] == "replanning.activated" and point in e["data"].get("restored_from", {})
                    and e["data"]["restored_from"][point] == version for e in events):
                raise ValueError("Already reopened")
            if point in _plan(events, current)["data"]["points"]:
                raise ValueError("Conflicting successor")
        elif point not in _results(events, version):
            raise ValueError("Expected a completed point of the active version")
        return self.journal.claim("replanning.reopened", actor, {
            "version": current, "source_version": version, "pending_plan": pending,
            "point": point, "reason": _required(reason),
        }, expected=head)

    def extract(self, actor, version, point, proposal):
        """Describe a potential supplier. All artifacts remain in the requesting repository."""
        head, events = self._snapshot(actor, "planner")
        active = _current(events)
        points = _plan(events, active)["data"]["points"]
        if version != active or point not in points:
            raise ValueError("Expected a current source point")
        fields = {"name": "Новый проект", "reason": "Обоснование выделения", "scope": "Ответственность",
                  "excluded": "Вне границ", "owner": "Владелец", "resources": "Ресурсы",
                  "links": "Связи с исходным заданием", "supplier": "Контракт поставщика",
                  "consumer": "Контракт потребителя", "impact": "Влияние", "catalog": "Источник проверки проектов"}
        details = {key: _required(proposal.get(key)).strip() for key in fields}
        catalog = proposal.get("existing")
        if not isinstance(catalog, list):
            raise ValueError("Provide the checked project inventory")
        known = set()
        for row in catalog:
            key = _required(row.get("id")).strip().casefold()
            if key in known or key == details["name"].casefold() or (
                    _required(row.get("name")).strip().casefold() == details["name"].casefold()):
                raise ValueError("Existing project or duplicate catalog entry")
            known.add(key)
            _required(row.get("why_unsuitable"))
        affected = {point}
        while True:
            dependents = {p for p, spec in points.items() if affected.intersection(spec["depends_on"])}
            if dependents <= affected:
                break
            affected.update(dependents)
        independent = sorted(points.keys() - affected - _results(events, version).keys())
        identity = [self.journal.task_id, version, point]
        key = sha256(json.dumps(identity).encode()).hexdigest()
        data = dict(request_id=key, version=version, point=point, details=details, existing=catalog,
                    independent=independent, affected=sorted(affected))
        for prior in events:
            if prior["kind"] != "project.proposed":
                continue
            original = prior["data"]
            if original["request_id"] == key:
                if prior["actor"] == actor and all(original[k] == data[k] for k in ("details", "existing")):
                    return prior
                raise ValueError("Request already exists with different terms")
            if original["details"]["name"].casefold() == details["name"].casefold():
                raise ValueError("Project name already proposed")
        lines = [f"# Предложение о выделении проекта {details['name']}",
                 f"Задание {self.journal.task_id}, версия {version}, пункт {point}.",
                 f"Постановщик и источник ответов — {actor}. Идентификатор запроса {key}."]
        lines.extend(f"## {label}\n\n{details[field]}" for field, label in fields.items())
        lines.append("## Проверенные проекты")
        lines.extend(f"- {row['id']} ({row['name']}) — {row['why_unsuitable']}" for row in catalog)
        if not catalog:
            lines.append("Каталог пуст.")
        lines.append("Зависимые пункты — " + ", ".join(sorted(affected)))
        lines.append("Продолжаются независимо — " + (", ".join(independent) or "нет"))
        path = f"projects/{key}.md"
        revision = self.materials.write(path, "\n\n".join(lines) + "\n", "Project extraction proposal")
        return self.journal.claim("project.proposed", actor, {**data, "materials_sha": revision, "path": path},
                                  expected=head)

    def _request(self, events, request_id):
        request = next((e for e in events if e["kind"] == "project.proposed"
                        and e["data"]["request_id"] == request_id), None)
        if not request or request["data"]["version"] != _current(events):
            raise ValueError("Missing or stale extraction proposal")
        return request

    def decide(self, actor, request_id, decision, reason):
        head, events = self._snapshot(actor, "reviewer")
        request = self._request(events, request_id)
        if (actor == request["actor"] or decision not in ("approved", "returned")
                or any(e["kind"] == "project.reviewed" and e["data"]["request_id"] == request_id for e in events)):
            raise ValueError("Expected a single independent decision")
        return self.journal.claim("project.reviewed", actor, dict(
            request_id=request_id, decision=decision, reason=_required(reason)), expected=head)

    def authorize(self, actor, request_id, reason):
        head, events = self._snapshot(actor, "owner")
        request = self._request(events, request_id)
        review = next((e for e in events if e["kind"] == "project.reviewed"
                       and e["data"]["request_id"] == request_id), None)
        if (actor != request["data"]["details"]["owner"] or not review or review["actor"] == actor
                or review["data"]["decision"] != "approved" or any(e["kind"] == "project.authorized"
                    and e["data"]["request_id"] == request_id for e in events)):
            raise ValueError("Expected named owner authorization after independent approval")
        return self.journal.claim("project.authorized", actor, dict(
            request_id=request_id, review_id=review["event_id"], reason=_required(reason)), expected=head)

    def reconcile(self, actor, request_id, confirmation):
        """Match an externally provided receipt, including after a lost response. Never create a project."""
        head, events = self._snapshot(actor, "reviewer", "owner")
        request = self._request(events, request_id)
        data = request["data"]
        permission = next((e for e in events if e["kind"] == "project.authorized"
                           and e["data"]["request_id"] == request_id), None)
        if (not permission or confirmation.get("request_id") != request_id
                or confirmation.get("name") != data["details"]["name"]
                or confirmation.get("owner") != permission["actor"]
                or confirmation.get("status") != "confirmed"):
            raise ValueError("Unconfirmed project or mismatched receipt")
        external = _required(confirmation.get("external_id")).strip()
        evidence = _required(confirmation.get("evidence"))
        if any(row["id"].strip().casefold() == external.casefold() for row in data["existing"]):
            raise ValueError("Existing project ID")
        for event in events:
            if event["kind"] == "project.confirmed":
                saved = event["data"]
                if saved["request_id"] == request_id and saved["external_id"] == external:
                    return event
                if saved["request_id"] == request_id or saved["external_id"].casefold() == external.casefold():
                    raise ValueError("Conflicting project ID")
        return self.journal.claim("project.confirmed", actor, dict(
            request_id=request_id, external_id=external, evidence=evidence, authorization=permission["event_id"],
            version=data["version"], point=data["point"], name=data["details"]["name"]), expected=head)

    def handoff(self, actor, version, point, contract):
        head, events = self._snapshot(actor, "planner", "developer")
        if version != _current(events) or point not in _plan(events, version)["data"]["points"]:
            raise ValueError("Unknown active point")
        key = _required(contract.get("contract_id"))
        if any(e["kind"] == "dependency.requested" and e["data"]["contract_id"] == key for e in events):
            raise ValueError("Duplicate contract")
        fields = {"source": "Проект-потребитель", "supplier": "Проект-поставщик",
                  "recipient": "Получатель", "goal": "Ожидаемое поведение", "inputs": "Вход",
                  "outputs": "Выход", "criteria": "Критерии", "check": "Проверка",
                  "impact": "Влияние на исходную работу", "reply_to": "Куда отправить подтверждение"}
        if contract.get("source") == contract.get("supplier"):
            raise ValueError("Expected a separate supplier")
        lines = [f"# Задание {key}", f"Исходное задание {self.journal.task_id}, план {version}, пункт {point}.",
                 f"Источник ответов на вопросы — постановщик {actor}."]
        for field, label in fields.items():
            lines.append(f"## {label}\n\n{_required(contract.get(field))}")
        path = f"handoffs/{key}.md"
        revision = self.materials.write(path, "\n\n".join(lines) + "\n", "Supplier contract")
        return self.journal.claim("dependency.requested", actor, {
            "version": version, "point": point, "contract_id": key, "materials_sha": revision,
            "path": path, "supplier": contract["supplier"], "recipient": contract["recipient"],
        }, expected=head)

    def delivered(self, actor, contract_id, evidence):
        head, events = self._snapshot(actor, "reviewer", "tester")
        version = _current(events)
        requests = [e for e in events if e["kind"] == "dependency.requested"
                    and e["data"]["contract_id"] == contract_id]
        if len(requests) != 1 or requests[0]["actor"] == actor or any(
                e["kind"] == "dependency.delivered" and e["data"]["contract_id"] == contract_id
                for e in events):
            raise ValueError("Expected independent confirmation for an outstanding contract")
        point = requests[0]["data"]["point"]
        for event in events:
            if event["kind"] == "replanning.activated" and event["data"]["new_version"] == version:
                for target, reason in event["data"]["blocked"].items():
                    if reason == f"contract:{contract_id}":
                        point = target
        return self.journal.claim("dependency.delivered", actor, {
            "version": version, "point": point, "contract_id": contract_id, "evidence": _required(evidence),
        }, expected=head)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    parser.add_argument("--task", required=True)
    parser.add_argument("--remote")
    parser.add_argument("command", choices=("propose", "review", "activate", "reopen", "handoff", "delivered",
                                            "extract", "decide", "authorize", "reconcile"))
    parser.add_argument("document", type=Path, help="JSON command arguments")
    args = parser.parse_args()
    try:
        service = Replanning(Journal(args.root, args.task, args.remote), json.loads(os.environ["SIMPLE_PM_ROLES_JSON"]))
        payload = json.loads(args.document.read_text(encoding="utf-8"))
        event = getattr(service, args.command)(os.environ["SIMPLE_PM_ACTOR"], **payload)
        print(json.dumps(event, ensure_ascii=True))
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
