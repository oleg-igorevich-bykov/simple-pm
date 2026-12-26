"""Plane CE work item operations."""
import html
import re
from html.parser import HTMLParser
from urllib.parse import urlencode
from uuid import UUID

from adapters.http import JsonApi, segment

STATES = {
    "Draft / Planning": ("unstarted", "#64748b"),
    "Approved / Ready": ("unstarted", "#2563eb"),
    "In Progress": ("started", "#7c3aed"),
    "Needs Clarification": ("unstarted", "#d97706"),
    "Acceptance Review": ("started", "#0891b2"),
    "Done": ("completed", "#16a34a"),
}
LABEL_VALUES = {
    "role": ("developer", "tester", "planner"),
    "environment": ("local", "distributed", "remote"),
    "reason": ("handoff", "blocked", "returned"),
    "verification": ("self", "independent"),
    "client": ("codex", "opencode"),
}


class _Anchors(HTMLParser):
    def __init__(self, description):
        super().__init__()
        self.hrefs = set()
        self.feed(description or "")
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.hrefs.add(dict(attrs).get("href"))


class Plane:
    def __init__(self, url, workspace, project, token, api=None):
        self.api = api or JsonApi(url, {"X-API-Key": token})
        self.root = f"/api/v1/workspaces/{segment(workspace)}/projects/{UUID(str(project))}/"

    def list(self, resource):
        path = self.root + segment(resource) + "/"
        cursor = None
        seen = set()
        while True:
            page = self.api.request("GET", path + ("?" + urlencode({"cursor": cursor}) if cursor else ""))
            if isinstance(page, list):
                yield from page
                return
            yield from page["results"]
            if not page.get("next_page_results"):
                return
            cursor = page.get("next_cursor")
            if not cursor or cursor in seen:
                raise ValueError("Invalid API cursor")
            seen.add(cursor)

    def resolve_task(self, task_id, initial_state, known_item=None):
        """Recover a managed item after a lost response, including renamed items."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", task_id):
            raise ValueError("Invalid task key")
        marker = f"[simple-pm:{task_id}]"

        def detail(item):
            return self.api.request("GET", self.root + f"work-items/{UUID(str(item))}/")

        if known_item:
            current = detail(known_item)
            if marker not in (current.get("description_html") or ""):
                raise ValueError("Plane item ownership changed")
            return str(UUID(str(known_item)))

        matches = []
        for row in self.list("work-items"):
            if "description_html" not in row:
                row = detail(row["id"])
            marked = marker in (row.get("description_html") or "")
            if (row.get("name") or "").startswith(marker) and not marked:
                raise ValueError("Plane task key is already in use")
            if marked:
                matches.append(row["id"])
        if len(matches) > 1:
            raise ValueError("Multiple Plane items have the same task key")
        if matches:
            item = matches[0]
        else:
            states = [s["id"] for s in self.list("states") if s["name"] == initial_state]
            if len(states) != 1:
                raise ValueError("Ambiguous initial Plane state")
            created = self.api.request("POST", self.root + "work-items/", {
                "name": f"{marker} {task_id}", "description_html": f"<p>{marker}</p>",
                "state": states[0],
            })
            item = created["id"]
        item = str(UUID(str(item)))
        if marker not in (detail(item).get("description_html") or ""):
            raise ValueError("Plane item ownership marker differs")
        return item

    def queue(self):
        states = {row["id"]: row["name"] for row in self.list("states")}
        return [{"id": row["id"], "name": row["name"], "number": row["sequence_id"],
                 "state": states.get(row["state"]), "labels": row.get("labels", [])}
                for row in self.list("work-items")]

    def _patch(self, target, current, changes):
        latest = self.api.request("GET", target)
        if any(current.get(key) != latest.get(key) for key in ("state", "labels", "description_html")):
            raise ValueError("Plane item changed during synchronization")
        self.api.request("PATCH", target, changes)
        return self.api.request("GET", target)

    def links(self, item, gitea, revision, path, expected_state=None):
        url = gitea.commit_link(revision, path)
        target = self.root + f"work-items/{UUID(str(item))}/"
        current = self.api.request("GET", target)
        if expected_state is not None and current["state"] != expected_state:
            raise ValueError("Plane decision changed")
        marker = f'<a href="{html.escape(url, quote=True)}">Gitea</a>'
        previous = current.get("description_html") or ""
        if url not in _Anchors(previous).hrefs:
            checked = self._patch(target, current, {"description_html": previous + f"<p>{marker}</p>"})
            if url not in _Anchors(checked.get("description_html")).hrefs:
                raise ValueError("Plane did not confirm the link")
        return {"url": url}

    def sync(self, item, state, gitea=None, revision=None, materials_path=None, pr_number=None,
             role=None, environment=None, reason=None, verification=None, allow_completed=False,
             client=None, run_id=None, journal_revision=None, expected_state=None, summary=None, pull_url=None):
        """Mirror management fields from an already confirmed workflow event."""
        selected = [row for row in self.list("states") if row["name"] == state]
        if len(selected) != 1 or (selected[0]["group"] == "completed" and not allow_completed):
            raise ValueError("The target state is unavailable or requires a confirmed acceptance")
        target = self.root + f"work-items/{UUID(str(item))}/"
        current = self.api.request("GET", target)
        if expected_state is not None and current["state"] != expected_state:
            raise ValueError("Plane decision changed")
        new_state = selected[0]["id"]
        updates = {"state": new_state} if current["state"] != new_state else {}
        fields = {"role": role, "environment": environment, "reason": reason, "verification": verification,
                  "client": client}
        if client not in {None, "", *LABEL_VALUES["client"]}:
            raise ValueError("Unsupported client")
        known_labels = list(self.list("labels")) if any(value is not None for value in fields.values()) else []
        label_ids = set(current.get("labels") or [])
        for field, value in fields.items():
            if value is None:
                continue
            prefix = f"simple-pm:{field}:"
            ids = {label["id"] for label in known_labels if label["name"].startswith(prefix)}
            label_ids -= ids
            if value:
                matches = [label["id"] for label in known_labels if label["name"] == prefix + value]
                if len(matches) != 1:
                    raise ValueError(f"Configure the Plane {field} label before synchronization")
                label_ids.add(matches[0])
        if label_ids != set(current.get("labels") or []):
            updates["labels"] = sorted(label_ids)
        links = {}
        if revision:
            links[gitea.commit_link(revision, materials_path)] = "Gitea"
        if pr_number is not None:
            pr = gitea.pull(pr_number)
            if revision and pr["head"] != revision:
                raise ValueError("The pull request head does not match the result")
            links[pr["url"]] = "Pull request"
        if pull_url:
            if gitea is None or not re.fullmatch(re.escape(f"{gitea.base}/{gitea.repo}/pulls/") + r"[1-9][0-9]*", pull_url):
                raise ValueError("Expected a verified pull request URL")
            links[pull_url] = "Pull request"
        if run_id is not None or journal_revision is not None:
            if (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id)
                    or journal_revision is None or gitea is None):
                raise ValueError("A run identifier and journal commit are required")
            links[gitea.commit_link(journal_revision, "run.json")] = f"Журнал запуска {run_id}"
        description = current.get("description_html") or ""
        if summary:
            if not revision or not isinstance(summary, list) or not all(isinstance(row, str) for row in summary):
                raise ValueError("Expected confirmed task materials for the summary")
            stamp = f"[simple-pm:event:{revision}]"
            if stamp not in description:
                description += f"<p>{stamp}</p>" + "".join(f"<p>{html.escape(line)}</p>" for line in summary)
        existing = _Anchors(description).hrefs
        for link, title in links.items():
            safe = html.escape(link, quote=True)
            if link not in existing:
                description += f'<p><a href="{safe}">{html.escape(title)}</a></p>'
        if description != (current.get("description_html") or ""):
            updates["description_html"] = description
        if updates:
            checked = self._patch(target, current, updates)
            if (checked["state"] != new_state or ("labels" in updates and label_ids != set(checked.get("labels") or []))
                    or (summary and stamp not in (checked.get("description_html") or ""))
                    or not links.keys() <= _Anchors(checked.get("description_html")).hrefs):
                raise ValueError("Plane did not confirm the update")
        return {"state": state, "links": list(links), "changed": bool(updates)}

    def relations(self, item):
        path = self.root + f"work-items/{UUID(str(item))}/relations/"
        response = self.api.request("GET", path)
        if not isinstance(response.get("blocked_by"), list):
            raise ValueError("Plane did not confirm the blockers")
        return [dict(project_id=str(UUID(row["project_id"])), issue_id=str(UUID(row["issue_id"])))
                for row in response["blocked_by"]]

    def initialize(self, apply=False, *, labels_only=False):
        def missing(resource, wanted):
            existing = {}
            for row in self.list(resource):
                existing.setdefault(row["name"].casefold(), []).append(row)
            pending = []
            for fields in wanted:
                matches = existing.get(fields["name"].casefold(), [])
                if not matches:
                    pending.append(fields)
                elif len(matches) != 1 or matches[0]["name"] != fields["name"] or (
                        resource == "states" and matches[0]["group"] != fields["group"]):
                    raise ValueError(f"Existing {resource} conflict: {fields['name']}")
            return pending

        plan = {"states": [{"name": name, "group": group, "color": color}
                           for name, (group, color) in STATES.items()],
                "labels": [{"name": f"simple-pm:{key}:{value}", "color": "#64748b"}
                           for key, values in LABEL_VALUES.items() for value in values]}
        pending = {resource: missing(resource, fields) for resource, fields in plan.items()}
        if labels_only and pending["states"]:
            raise ValueError("Required Plane workflow states are missing")
        if apply:
            for resource, rows in pending.items():
                for row in rows:
                    self.api.request("POST", self.root + resource + "/", row)
            if any(missing(resource, fields) for resource, fields in plan.items()):
                raise ValueError("Plane did not confirm initialization")
        return {"applied": apply, **pending}
