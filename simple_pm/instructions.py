"""Publish verified steps and explicitly cleared illustrations.

After acceptance, an interface change requires a new reviewed plan version.
Activate the transition and run fresh QA before republishing and closing.
"""

import argparse
from base64 import b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .journal import Journal, _required
from .lifecycle import Lifecycle
from .materials import Materials


_SECRET = re.compile(
    r"(?i)\b(?:bearer|basic)\s+\S+|(?:token|secret|password|api[_-]?key|authorization|парол\w*|"
    r"токен)\s*[\"']?\s*[:=]\s*\S+|-----BEGIN .*PRIVATE KEY|://[^/\s]+@|"
    r"\b(?:gh[pousr]_|sk-|AKIA)[\w-]{12,}"
)


def _safe(value):
    if _SECRET.search(_required(value)):
        raise ValueError("Potential secret in publication")
    return value


def _image(root, name):
    relative = Path(_required(name))
    path = root / relative
    if (relative.is_absolute() or relative.drive or ".." in relative.parts or ".git" in relative.parts
            or ":" in name or path.resolve(strict=True) != path or not path.is_file()
            or path.suffix.lower() != ".png" or path.stat().st_size > 8 * 1024 * 1024):
        raise ValueError("Expected a repository-local PNG")
    content = path.read_bytes()
    if (not content.startswith(b"\x89PNG\r\n\x1a\n") or not content.endswith(b"\0\0\0\0IEND\xaeB`\x82")
            or any(tag in content for tag in (b"tEXt", b"iTXt", b"zTXt", b"eXIf"))):
        raise ValueError("Uncertain PNG content or metadata")
    return content


class Instructions:
    def __init__(self, journal, roles):
        self.journal = journal
        self.lifecycle = Lifecycle(journal, roles)
        self.roles = roles
        self.root = journal.root.resolve()
        self.materials = Materials(self.root, journal.task_id, journal.remote)

    def _open(self, actor, *allowed):
        if not set(allowed).intersection(self.roles.get(_required(actor), [])):
            raise ValueError("Insufficient role")
        self.journal.sync()
        self.lifecycle._snapshot()
        self.version = self.lifecycle.active
        if not self.version or self.lifecycle._last("task.completed"):
            raise ValueError("Expected an active plan before closure")
        self.plan = self.lifecycle.plans[self.version]["data"]

    def _save(self, kind, actor, **data):
        return self.journal.claim(kind, actor, {**data, "version": self.version},
                                  expected=self.lifecycle.head)

    def interface(self, actor, interface_version):
        self._open(actor, "planner", "developer")
        current = self.lifecycle._last("instruction.invalidated", version=self.version)
        if current and current["data"]["interface_version"] == interface_version:
            raise ValueError("Interface version unchanged")
        return self._save("instruction.invalidated", actor, interface_version=_safe(interface_version))

    def _document(self, interface_version, steps):
        change = self.lifecycle._last("instruction.invalidated", version=self.version)
        events = self.lifecycle.events
        if change:
            if change["data"]["interface_version"] != interface_version:
                raise ValueError("Obsolete interface version")
            events = events[events.index(change) + 1:]
        if not isinstance(steps, list) or not steps:
            raise ValueError("Missing verified steps")
        lines = [f"# Задание {self.journal.task_id}", f"План {self.version} · Интерфейс {_safe(interface_version)}"]
        images = {}
        for step in steps:
            if set(step) - {"report_id", "criterion", "image"}:
                raise ValueError("Use verified report content only")
            criterion = step["criterion"]
            report = next((e for e in events if e["kind"] == "qa.reported"
                           and e["event_id"] == step["report_id"] and e["data"]["version"] == self.version), None)
            if not report or criterion not in report["data"]["results"]:
                raise ValueError("Missing fresh QA result")
            data = report["data"]
            row = data["results"][criterion]
            latest = self.lifecycle._last("qa.reported", version=self.version, pull=data["pull"])
            if (report != latest or row["state"] != "passed" or data["outcome"] not in {"passed", "qualified"}
                    or data["criteria_digest"] != self.plan["criteria_digest"]
                    or data["revision"] != self.lifecycle._subject(data["pull"])[0]):
                raise ValueError("Unverified or obsolete result")
            rule = self.plan["criteria"][criterion]
            lines.extend([f"## {criterion}", rule["check"], f"Ожидается — {rule['expected']}",
                          f"Проверено — {row['actual']}", f"Доказательство — {row['evidence']}",
                          f"Ревизия {data['revision']}, протокол {report['event_id']}."])
            if "image" in step:
                name = step["image"]
                content = _image(self.root, name)
                images[name] = sha256(content).hexdigest()
                lines.append(f"![{criterion}](data:image/png;base64,{b64encode(content).decode()})")
        document = _safe("\n\n".join(lines) + "\n")
        return document, sha256(document.encode()).hexdigest(), images

    def prepare(self, actor, interface_version, steps, vanessa=False):
        self._open(actor, "developer", "planner")
        if type(vanessa) is not bool:
            raise ValueError("Expected Boolean Vanessa flag")
        _, digest, images = self._document(interface_version, steps)
        return self._save("instruction.prepared", actor, interface_version=interface_version,
                          steps=steps, sha256=digest, images=images, vanessa=vanessa)

    def _draft(self, draft_id, digest):
        draft = self.lifecycle._last("instruction.prepared", version=self.version)
        if not draft or draft["event_id"] != draft_id:
            raise ValueError("Unknown or superseded draft")
        data = draft["data"]
        document, actual, images = self._document(data["interface_version"], data["steps"])
        if digest != actual or actual != data["sha256"] or images != data["images"]:
            raise ValueError("Content changed since preparation")
        return draft, document

    def permit(self, actor, draft_id, digest, images, allowed):
        self._open(actor, "owner")
        draft, _ = self._draft(draft_id, digest)
        if not images or images != draft["data"]["images"] or type(allowed) is not bool:
            raise ValueError("Explicit permission for the exact images required")
        return self._save("instruction.permission", actor, draft_id=draft_id, sha256=digest,
                          images=images, allowed=allowed)

    def review(self, actor, draft_id, digest, images, no_secrets, evidence):
        self._open(actor, "reviewer")
        draft, _ = self._draft(draft_id, digest)
        if (draft["actor"] == actor or no_secrets is not True or images != draft["data"]["images"]
                or any(e["actor"] == actor and e["kind"] == "point.completed"
                       and e["data"]["version"] == self.version for e in self.lifecycle.events)):
            raise ValueError("Independent clearance of the exact content required")
        return self._save("instruction.reviewed", actor, draft_id=draft_id, sha256=digest,
                          images=images, no_secrets=True, evidence=_safe(evidence))

    def publish(self, actor, draft_id, digest):
        self._open(actor, "developer", "planner", "automation")
        draft, document = self._draft(draft_id, digest)
        review = self.lifecycle._last("instruction.reviewed", draft_id=draft_id)
        permission = self.lifecycle._last("instruction.permission", draft_id=draft_id)
        if not review or review["actor"] in {actor, draft["actor"]} or review["data"]["sha256"] != digest:
            raise ValueError("Independent content review required")
        if draft["data"]["images"] and (not permission or not permission["data"]["allowed"]
                                       or permission["data"]["images"] != draft["data"]["images"]):
            raise ValueError("Missing image permission")
        path = f"instructions/{self.version}/{digest}.md"
        revision = self.materials.write(path, document, "Verified instructions")
        return self._save("instruction.published", actor, draft_id=draft_id, sha256=digest,
                          review_id=review["event_id"], interface_version=draft["data"]["interface_version"],
                          materials_sha=revision, materials_path=self.materials.path(path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    parser.add_argument("--task", required=True)
    parser.add_argument("--remote")
    parser.add_argument("command", choices=("interface", "prepare", "permit", "review", "publish"))
    parser.add_argument("document", type=Path, help="JSON command arguments")
    args = parser.parse_args()
    try:
        service = Instructions(Journal(args.root, args.task, args.remote), json.loads(os.environ["SIMPLE_PM_ROLES_JSON"]))
        payload = json.loads(args.document.read_text(encoding="utf-8"))
        event = getattr(service, args.command)(os.environ["SIMPLE_PM_ACTOR"], **payload)
        print(json.dumps(event, ensure_ascii=True))
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
