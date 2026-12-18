"""Safe, structured diagnostics for Plane HTTPS errors."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from http.client import HTTPException
import json
import math
import re


HTTP_STATUSES = frozenset(status.value for status in HTTPStatus)
OPERATIONS = frozenset({"GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"})
OBJECT_TYPES = {
    "projects": "project", "work-items": "work_item", "modules": "module",
    "states": "state", "comments": "comment", "relations": "relation",
    "module-issues": "module_membership",
}
ERROR_FIELDS = frozenset({
    "name", "identifier", "description", "description_html", "module_view", "network",
    "project_lead", "default_assignee", "external_source", "external_id", "state",
    "start_date", "target_date", "start", "target", "parent", "priority", "assignees",
    "issues", "relation_type", "comment_html", "group", "color", "non_field_errors",
})
ERROR_CODES = frozenset({
    "blank", "conflict", "does_not_exist", "duplicate", "invalid", "invalid_choice",
    "max_length", "min_length", "not_authenticated", "not_found", "null",
    "permission_denied", "required", "throttled", "unique",
})


class PlaneError(ValueError):
    def __init__(self, method, path, *, status=None, fields=(), codes=(), retry_after=None, kind="http"):
        self.status = status if status in HTTP_STATUSES else None
        self.operation = method if method in OPERATIONS else "UNKNOWN"
        self.object_type = "unknown"
        for segment in path.partition("?")[0].split("/"):
            if segment in OBJECT_TYPES:
                self.object_type = OBJECT_TYPES[segment]
        self.fields = tuple(sorted(ERROR_FIELDS.intersection(fields)))
        self.codes = tuple(sorted(ERROR_CODES.intersection(codes)))
        self.retry_after = retry_after
        self.kind = kind
        reason = f"HTTP {self.status}" if self.status is not None else "запрос не подтверждён"
        details = [f"{self.operation} {self.object_type}", self.kind]
        if self.fields:
            details.append("поля=" + ",".join(self.fields))
        if self.codes:
            details.append("коды=" + ",".join(self.codes))
        if retry_after is not None:
            details.append(f"повтор через {retry_after} с")
        super().__init__(f"Plane API: {reason} ({'; '.join(details)})")


def retry_delay(value):
    if not value or len(value) > 80:
        return None
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is not None:
            return max(0, math.ceil((until - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def http_error(method, path, error):
    fields, codes = set(), set()
    retry_after = retry_delay(error.headers.get("Retry-After")) if error.code == 429 and error.headers else None
    try:
        with error:
            body = json.loads(error.read(16_384))
        pending = [body]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                fields.update(ERROR_FIELDS.intersection(value))
                field = value.get("field")
                code = value.get("code")
                if isinstance(field, str) and field in ERROR_FIELDS:
                    fields.add(field)
                if isinstance(code, str) and code in ERROR_CODES:
                    codes.add(code)
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    return PlaneError(method, path, status=error.code, fields=fields, codes=codes,
                      retry_after=retry_after)
