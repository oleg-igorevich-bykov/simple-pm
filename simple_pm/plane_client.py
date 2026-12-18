"""Local Plane MCP server, using the CE v1 REST API."""
import argparse
from copy import deepcopy
import hashlib
import html
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from . import handoff
from .plane_diagnostics import PlaneError, http_error, retry_delay
from adapters.http import origin as validate_origin
from urllib.parse import unquote, urlsplit

# Legacy integrations may set this explicitly. The library has no default service.
ORIGIN = os.environ.get("SIMPLE_PM_PLANE_URL")
SOURCE = "my-plane-plan"
UUID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Plane:
    def __init__(self, workspace, token, origin=None):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", workspace) or not isinstance(token, str) or not token or any(ord(char) < 32 for char in token):
            raise ValueError("Некорректный slug пространства")
        self.origin = configured_origin(origin)
        self.workspace = workspace
        self.base = f"{self.origin}/api/v1/workspaces/{workspace}/"
        self.token = token
        self.opener = build_opener(NoRedirect())
        self.direct_opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, method, path, value=None):
        if not isinstance(path, str) or path.startswith("/") or "\\" in path or any(piece in {".", ".."} for piece in unquote(path.partition("?")[0]).split("/")):
            raise ValueError("Expected a workspace-relative API path")
        if urlsplit(path).scheme or "#" in path or method not in {"GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"}:
            raise ValueError("Invalid API request")
        data = None if value is None else json.dumps(value).encode()
        has_proxy = any(os.environ.get(name) for name in (
            "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"))
        openers = (self.direct_opener, self.opener) if has_proxy and method in {"GET", "HEAD"} else (self.opener,)
        kind = "network"
        for opener in openers:
            request = Request(self.base + path, data=data, method=method, headers={
                "X-API-Key": self.token, "Content-Type": "application/json",
                "Accept": "application/json",
            })
            try:
                with opener.open(request, timeout=40) as response:
                    body = response.read()
                    return json.loads(body) if body else {}
            except HTTPError as exc:
                raise http_error(method, path, exc) from None
            except (OSError, HTTPException, ValueError) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                if isinstance(cause, ssl.SSLError):
                    raise PlaneError(method, path, kind="tls") from None
                kind = "timeout" if isinstance(cause, TimeoutError) else "network"
                continue
        raise PlaneError(method, path, kind=kind) from None

    def listing(self, path):
        cursor = None
        seen = set()
        while True:
            suffix = "?" + urlencode({"cursor": cursor}) if cursor else ""
            result = self.request("GET", path + suffix)
            if isinstance(result, list):
                yield from result
                return
            yield from result["results"]
            if not result.get("next_page_results"):
                return
            cursor = result["next_cursor"]
            if not cursor or cursor in seen:
                raise ValueError("Некорректная пагинация Plane")
            seen.add(cursor)


def lookup(items, **match):
    matches = [item for item in items if all(item.get(key) == value for key, value in match.items())]
    if len(matches) > 1:
        raise ValueError("Найдено несколько объектов с одним ключом")
    return matches[0] if matches else None


def text_html(value):
    return "<p>" + html.escape(value).replace("\n", "<br>") + "</p>"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def ordered_items(items):
    by_key = {item["key"]: item for item in items}
    if len(by_key) != len(items):
        raise ValueError("Ключи задач должны быть уникальными")
    pending = set(by_key)
    while pending:
        ready = sorted(key for key in pending if by_key[key].get("parent") not in pending)
        if not ready:
            raise ValueError("Цикл в иерархии")
        for key in ready:
            item = by_key[key]
            if item.get("parent") and item["parent"] not in by_key:
                raise ValueError("Родительская задача отсутствует")
            pending.remove(key)
            yield item


def publish(plane, client, plan, *, binding=None):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", plan["version"]):
        raise ValueError("Некорректная версия плана")
    approval = plan["approval"]
    if approval["decision"] != "approved" or not all(
        isinstance(approval.get(k), str) and approval[k].strip() for k in ("by", "role", "run")
    ):
        raise ValueError("Требуется явное утверждение версии с автором, ролью и номером запуска")
    project = plan["project"]
    identifier = project["identifier"]
    name = project['name']
    if not re.fullmatch(r"[A-Z0-9]{1,12}", identifier):
        raise ValueError("Некорректный идентификатор проекта")
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', name):
        raise ValueError('Имя проекта Plane должно совпадать с owner/repo Git origin')
    items = list(ordered_items(plan["items"]))
    if not items:
        raise ValueError("План должен содержать задачи")
    modules = plan.get("modules", [])
    if len(set(modules)) != len(modules):
        raise ValueError("Имена модулей должны быть уникальными")
    keys = {item["key"] for item in items}
    for item in items:
        if item.get("module") and item["module"] not in modules:
            raise ValueError("Модуль задачи отсутствует в плане")
        if set(item.get("blocks", [])) - (keys - {item["key"]}):
            raise ValueError("Некорректная зависимость")
    dependencies = {item["key"]: set(item.get("blocks", [])) for item in items}
    remaining = set(dependencies)
    while remaining:
        leaves = {key for key in remaining if not dependencies[key].intersection(remaining)}
        if not leaves:
            raise ValueError("Cyclic plan dependencies")
        remaining.difference_update(leaves)
    projects = list(plane.listing('projects/'))
    if approval.get("confirmation", f"{plan['key']}@{plan['version']}") != f"{plan['key']}@{plan['version']}":
        raise ValueError("Approval confirmation differs from publication version")
    if binding is not None:
        if (binding.get("publication_name") != name or binding.get("identifier") != identifier
                or binding.get("plane_url") != plane.origin or binding.get("workspace") != plane.workspace):
            raise ValueError("Trusted binding differs from publication")
        target_uuid = str(UUID(binding["uuid"]))
        names = {name.casefold(), binding["display_name"].casefold()}
        matches = [row for row in projects if row.get("id") == target_uuid
                   or str(row.get("identifier", "")).casefold() == identifier.casefold()
                   or str(row.get("name", "")).casefold() in names]
        if (len(matches) != 1 or matches[0]["id"] != target_uuid
                or matches[0]["name"] != binding["display_name"] or matches[0]["identifier"] != identifier):
            raise ValueError("Live Plane project differs from trusted binding")
        project_row = matches[0]
    else:
        project_row = lookup(projects, name=name)
    if project_row and (project_row['identifier'] != identifier or
                        (project.get('uuid') and UUID(project['uuid']) != UUID(project_row['id']))):
        raise ValueError('UUID или идентификатор найденного проекта не совпадает с утверждённым')
    if not project_row:
        aliases = {name.casefold(), name.split('/')[-1].casefold()}
        if project.get('uuid') or any(row['name'].casefold() in aliases or row['identifier'].casefold() == identifier.casefold()
                                     for row in projects):
            raise ValueError('Сверьте существующий проект по UUID и согласуйте переименование перед публикацией')
        project_row = plane.request('POST', 'projects/', {'name': name, 'identifier': identifier, 'module_view': bool(modules)})
    root = f"projects/{UUID(project_row['id'])}/"
    if modules and project_row.get("module_view") is False:
        plane.request("PATCH", root, {"module_view": True})
    work_path = root + "work-items/"
    current = list(plane.listing(work_path))
    plan_key = plan["key"]
    marker = "Plane-MCP-" + digest([plan_key, plan["version"]])
    snapshot = digest({k: v for k, v in plan.items() if k != "approval"})
    record_id = digest([plan_key, "approval", plan["version"]])
    record = lookup(current, external_source=SOURCE, external_id=record_id)
    if record and f"{marker} {snapshot}" not in (record.get("description_html") or ""):
        raise ValueError("Содержание этой версии плана уже зафиксировано и отличается")
    # Reserve the version before any task writes, so interrupted runs can only resume identical content.
    if not record:
        record = plane.request("POST", work_path, {
            "name": f"План {plan_key} · {plan['version']}",
            "external_source": SOURCE, "external_id": record_id,
            "description_html": text_html(
                f"{marker} {snapshot}\nУтверждено: {approval['by']}\n"
                f"Клиент: {client}\nРоль: {approval['role']}\nЗапуск: {approval['run']}"
                f"\n\n{json.dumps({k: v for k, v in plan.items() if k != 'approval'}, ensure_ascii=False, indent=2)}"
            ),
        })
    module_path = root + "modules/"
    current_modules = list(plane.listing(module_path)) if modules else []
    module_rows = {}
    for name in modules:
        module_rows[name] = lookup(current_modules, name=name) or plane.request("POST", module_path, {"name": name})

    rows = {}
    for item in items:
        ext_id = digest([plan_key, "task", item["key"]])
        existing = lookup(current, external_source=SOURCE, external_id=ext_id)
        parent = rows[item["parent"]]["id"] if item.get("parent") else None
        payload = {"name": item["name"], "parent": parent}
        for key in ("start_date", "target_date"):
            if key in item:
                payload[key] = item[key]
        if "description" in item or not existing:
            body = text_html(item["description"]) if item.get("description") else ""
            payload["description_html"] = f"<div>{body}<p>Plan-Version: {plan['version']}</p></div>"
        elif handoff.card_versions(existing) != [plan["version"]]:
            previous = re.sub(r"<p>\s*Plan-Version:[^<]*</p>", "", existing.get("description_html") or "")
            if handoff.card_versions({"description_html": previous}):
                raise ValueError("Укажите описание задачи для переноса на новую версию")
            payload["description_html"] = f"<div>{previous}<p>Plan-Version: {plan['version']}</p></div>"
        if existing:
            path = f"{work_path}{UUID(existing['id'])}/"
            row = plane.request("PATCH", path, payload) if any(existing.get(k) != v for k, v in payload.items()) else existing
        else:
            row = plane.request("POST", work_path, dict(payload, external_source=SOURCE, external_id=ext_id))
        rows[item["key"]] = row
        if item.get("module"):
            module = module_rows[item["module"]]
            membership_path = f"{module_path}{UUID(module['id'])}/module-issues/"
            member_ids = {member.get("id") for member in plane.listing(membership_path)}
            if row["id"] not in member_ids:
                plane.request("POST", membership_path, {"issues": [row["id"]]})

    for item in items:
        if not item.get("blocks"):
            continue
        row = rows[item["key"]]
        path = f"{work_path}{UUID(row['id'])}/relations/"
        relations = plane.request("GET", path).get("blocking", [])
        related = {relation.get("issue_id") for relation in relations}
        add = [rows[key]["id"] for key in dict.fromkeys(item["blocks"]) if rows[key]["id"] not in related]
        if add:
            plane.request("POST", path, {"relation_type": "blocking", "issues": add})
    return {"project": project_row["id"], "approved_version": record["id"],
            "items": {key: row["id"] for key, row in rows.items()}}


def configured_origin(value=None):
    selected = value or ORIGIN
    if not selected:
        raise ValueError("Configure the Plane HTTPS origin explicitly")
    return validate_origin(selected)


def credential_directory():
    return Path(os.environ.get("SIMPLE_PM_PLANE_CREDENTIAL_DIR", str(Path.home() / ".simple-pm" / "credentials")))


def token_for(client, credential_dir=None, origin=None):
    if client not in {"codex", "opencode"}:
        raise ValueError("Unsupported Plane client")
    selected_origin = configured_origin(origin)
    configured = os.environ.get("SIMPLE_PM_PLANE_URL")
    if configured and validate_origin(configured) != selected_origin:
        raise ValueError("Plane token origin differs from configuration")
    if credential_dir is None:
        from_environment = os.environ.get("SIMPLE_PM_PLANE_TOKEN")
        if from_environment:
            if not configured:
                raise ValueError("Environment token requires an explicit configured origin")
            return from_environment
    if os.name != "nt":
        raise ValueError("Windows DPAPI credential or configured environment token required")

    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    path = Path(credential_dir or credential_directory()) / f"{client}.dpapi"
    try:
        encrypted = bytes.fromhex(path.read_text(encoding="ascii"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Ключ Plane для {client} недоступен ({type(exc).__name__})") from None

    source_buffer = (ctypes.c_ubyte * len(encrypted)).from_buffer_copy(encrypted)
    source = DataBlob(len(encrypted), source_buffer)
    target = DataBlob()
    unprotect = ctypes.WinDLL("Crypt32", use_last_error=True).CryptUnprotectData
    unprotect.argtypes = (
        ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    )
    unprotect.restype = wintypes.BOOL
    if not unprotect(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ValueError(f"Windows DPAPI CurrentUser отказал для {client} (код {ctypes.get_last_error()})")

    local_free = ctypes.WinDLL("Kernel32").LocalFree
    local_free.argtypes = (ctypes.c_void_p,)
    local_free.restype = ctypes.c_void_p
    try:
        secret = ctypes.string_at(target.data, target.size).decode("utf-16-le").rstrip("\x00")
        if not re.fullmatch(r"plane_api_[0-9a-f]{32}", secret):
            raise ValueError("Неверный формат ключа Plane")
        return secret
    finally:
        ctypes.memset(target.data, 0, target.size)
        local_free(target.data)

TOOLS = [
    {"name": "plane_work_handoff", "description": "Открыть запуск, передать работу другому клиенту или прочитать историю",
     "inputSchema": {"type": "object", "required": ["action", "project_id", "work_item_id"], "properties": {
         "action": {"enum": ["start", "transfer", "finish", "stop", "wait", "pause", "resume", "history"]},
         **{field: {"type": "string"} for field in ("project_id", "work_item_id", "role", "version", "revision",
                                                   "request_id", "run_id", "recipient", "result", "next_step", "result_path",
                                                   "approval_path", "task_key", "owner", "owner_confirmation", "reason")}}}},
    {"name": "plane_list_projects", "description": "Список проектов Plane",
     "inputSchema": {"type": "object", "additionalProperties": False}},
    {"name": "plane_project_queue", "description": "Задачи, модули и состояния проекта",
     "inputSchema": {"type": "object", "required": ["project_id"], "properties": {
         "project_id": {"type": "string", "pattern": f"^{UUID_PATTERN}$"}}}},
    {"name": "plane_set_work_item_state", "description": "Сменить рабочий статус карточки без подтверждения приёмки этапа",
     "inputSchema": {"type": "object", "required": ["project_id", "work_item_id", "state_id"],
                     "properties": {name: {"type": "string", "pattern": f"^{UUID_PATTERN}$"}
                                    for name in ("project_id", "work_item_id", "state_id", "request_id", "expected_state_id")}}},
    {"name": "plane_publish_approved_plan", "description": "Запись явно утверждённой человеком версии плана. Черновик не публикуется.",
     "inputSchema": {"type": "object", "required": ["key", "version", "project", "items", "approval"],
                     "properties": {
        "key": {"type": "string"}, "version": {"type": "string"},
        "publication_path": {"type": "string", "description": "Путь к утверждённому файлу публикации в проекте для сверки после сбоя"},
        "project": {"type": "object", "required": ["name", "identifier"], "properties": {
            "name": {"type": "string"}, "identifier": {"type": "string"}}},
        "modules": {"type": "array", "items": {"type": "string"}},
        "items": {"type": "array", "items": {"type": "object", "required": ["key", "name"], "properties": {
            "key": {"type": "string"}, "name": {"type": "string"}, "parent": {"type": "string"},
            "module": {"type": "string"}, "description": {"type": "string"},
            "start_date": {"type": "string"}, "target_date": {"type": "string"},
            "blocks": {"type": "array", "items": {"type": "string"}}}}},
        "approval": {"type": "object", "required": ["decision", "by", "role", "run"], "properties": {
            "decision": {"const": "approved"}, "by": {"type": "string"},
            "role": {"type": "string"}, "run": {"type": "string"}}}}}},
]


def state_directory(origin=None):
    key = hashlib.sha256(configured_origin(origin).encode()).hexdigest()[:20]
    directory = Path(os.environ.get("SIMPLE_PM_STATE_DIR", str(Path.home() / ".simple-pm"))) / "plane" / key
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def publish_locked(plane, client, plan, journal_path=None):
    directory = Path(journal_path).parent if journal_path else state_directory(getattr(plane, "origin", None))
    lock = directory / "publication-lock.sqlite3"
    from contextlib import closing
    with closing(sqlite3.connect(lock, timeout=0)) as connection, connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise ValueError("Another publication is in progress") from None
        return publish(plane, client, plan)


def serve(client, workspace, *, plane=None, journal_path=None, managed=None, read_only=False, managed_tools=(), origin=None, credential_dir=None, managed_read_only=()):
    executor = os.environ.get("SIMPLE_PM_EXECUTOR") == "1" or os.environ.get("CC_RULES_EXECUTOR") == "1"
    if journal_path is None and not executor:
        journal_path = state_directory(origin or getattr(plane, "origin", None)) / "handoff.sqlite3"
    tools = TOOLS
    if managed:
        tools = [deepcopy(tool) for tool in TOOLS if tool["name"] != "plane_set_work_item_state"]
        for tool in tools:
            if tool['name'] == 'plane_publish_approved_plan':
                tool['inputSchema']['required'].append('publication_path')
            if tool['name'] == 'plane_work_handoff':
                tool['inputSchema']['allOf'] = [{
                    'if': {'properties': {'action': {'enum': ['transfer', 'finish']}}},
                    'then': {'required': ['result_path']},
                }]
        if {tool["name"] for tool in tools}.intersection(tool["name"] for tool in managed_tools):
            raise ValueError("Managed tools must have unique names")
        tools.extend(managed_tools)
    read_tools = {"plane_list_projects", "plane_project_queue"}
    if managed:
        declared = {tool["name"] for tool in managed_tools}
        if not set(managed_read_only) <= declared:
            raise ValueError("Unknown managed read-only tool")
        read_tools.update(managed_read_only)
    if read_only:
        tools = [tool for tool in tools if tool["name"] in read_tools]
    if executor:
        tools = []
    for line in sys.stdin:
        try:
            message = json.loads(line)
            method = message["method"]
        except (KeyError, TypeError, ValueError):
            continue
        if "id" not in message:
            continue
        params = message.get("params", {})
        response = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            requested = params.get("protocolVersion")
            response["result"] = {
                "protocolVersion": requested if requested in {"2024-11-05", "2025-03-26", "2025-06-18"} else "2025-06-18",
                "capabilities": {"tools": {}}, "serverInfo": {"name": "simple-pm-plane", "version": "1.0.0"},
            }
        elif method == "tools/list":
            response["result"] = {"tools": tools}
        elif method == "ping":
            response["result"] = {}
        elif method == "tools/call":
            try:
                name = params["name"]
                args = params.get("arguments", {})
                if name not in {tool["name"] for tool in tools}:
                    raise ValueError("This tool is unavailable in the current session")
                if read_only and name not in read_tools:
                    raise ValueError('This session has read-only Plane access')
                if plane is None:
                    plane = Plane(workspace, token_for(client, credential_dir, origin), origin=origin)
                if name == "plane_list_projects":
                    value = list(plane.listing("projects/"))
                elif name == "plane_project_queue":
                    root = f"projects/{UUID(args['project_id'])}/"
                    value = {resource: list(plane.listing(root + resource + "/"))
                             for resource in ("work-items", "modules", "states")}
                elif managed:
                    value = managed(name, args, plane, journal_path)
                elif name in {"plane_work_handoff", "plane_set_work_item_state"}:
                    root = f"projects/{UUID(args['project_id'])}/"
                    key = (workspace, str(UUID(args["project_id"])), str(UUID(args["work_item_id"])))
                    with handoff.transaction(journal_path) as conn:
                        if name == "plane_work_handoff":
                            value = handoff.operate(conn, key, plane, client, args)
                        else:
                            state = str(UUID(args["state_id"]))
                            allowed = next((row for row in plane.listing(root + "states/") if row["id"] == state), None)
                            if not allowed or allowed["group"] in {"completed", "cancelled"}:
                                raise ValueError("Для закрытия или отмены карточки требуется действие человека в Plane")
                            path = root + f"work-items/{key[2]}/"
                            handoff.managed_status_change(conn, key, plane.request("GET", path), allowed["name"])
                            value = plane.request("PATCH", path, {"state": state})
                elif name == "plane_publish_approved_plan":
                    owners = {entry for entry in os.environ.get("SIMPLE_PM_OWNER_ACTORS", "").split(",") if entry}
                    if args["approval"]["by"] not in owners:
                        raise ValueError("Publication requires a configured trusted owner")
                    value = publish_locked(plane, client, args, journal_path)
                else:
                    raise ValueError("Неизвестная операция")
                response["result"] = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
            except (ValueError, KeyError, OSError, TypeError, AttributeError, sqlite3.Error) as exc:
                response["result"] = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
        print(json.dumps(response), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", choices=("codex", "opencode"), required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--origin")
    parser.add_argument("--credential-dir", type=Path)
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--read-only", action="store_true")
    args = parser.parse_args()
    serve(args.client, args.workspace, origin=args.origin, credential_dir=args.credential_dir,
          journal_path=args.journal, read_only=args.read_only)


if __name__ == "__main__":
    main()