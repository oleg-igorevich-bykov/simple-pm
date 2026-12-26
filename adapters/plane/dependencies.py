"""Explicit ENV-01/P2 probe for the relation A blocks B on two synthetic items."""

import argparse
import json
import os
from uuid import UUID

from adapters.http import ApiError, origin
from adapters.plane import Plane


class DependencyUnavailable(ValueError):
    """The configured project cannot use the documented Plane v2 interface."""


class DependencyConflict(ValueError):
    """The pair needs reconciliation before any further write."""


def _request(plane, method, path, body=None):
    try:
        return plane.api.request(method, path, body)
    except ApiError as error:
        if error.status in (404, 405, 410, 501):
            raise DependencyUnavailable(f"Plane v2 dependencies unavailable (HTTP {error.status})") from None
        raise


def _inspect(plane, predecessor, dependent):
    # https://developers.plane.so/api-reference/v2/work-item-dependencies/list-work-item-dependencies
    root = plane.root.replace("/api/v1/", "/api/v2/", 1)
    if not root.startswith("/api/v2/workspaces/"):
        raise ValueError("Expected the configured Plane project")
    paths = [root + f"work-items/{key}/dependencies/" for key in (predecessor, dependent)]
    edges = []
    for path in paths:
        data = _request(plane, "GET", path)
        if not isinstance(data, dict):
            raise DependencyUnavailable("Expected a Plane v2 dependency mapping")
        row = {}
        for field in ("blocking", "blocked_by"):
            values = data.get(field)
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise DependencyUnavailable("Expected Plane v2 dependency UUID lists")
            ids = [str(UUID(value)) for value in values]
            if len(ids) != len(set(ids)):
                raise DependencyConflict("Duplicate dependency in Plane")
            row[field] = set(ids)
        edges.append(row)
    first, second = edges
    if dependent in first["blocked_by"] or predecessor in second["blocking"]:
        raise DependencyConflict("Reverse dependency exists")
    forward = dependent in first["blocking"]
    if forward != (predecessor in second["blocked_by"]):
        raise DependencyConflict("Only one side confirms the dependency")
    return forward, paths[1]


def ensure_blocked_by(plane, predecessor, dependent, *, apply=False):
    """Inspect A → B. Only an explicit apply can create the missing relation."""
    a, b = str(UUID(str(predecessor))), str(UUID(str(dependent)))
    if a == b or type(apply) is not bool:
        raise ValueError("Expected two distinct IDs and a Boolean apply flag")
    project = UUID(plane.root.rstrip("/").rsplit("/", 1)[1])
    for key in (a, b):
        card = plane.api.request("GET", plane.root + f"work-items/{key}/")
        if (not isinstance(card, dict) or card.get("id") != key
                or UUID(str(card.get("project"))) != project):
            raise DependencyConflict("Work item does not belong to the selected project")
    present, path = _inspect(plane, a, b)
    result = dict(predecessor=a, dependent=b, confirmed=present, created=False)
    if present or not apply:
        return result
    # https://developers.plane.so/api-reference/v2/work-item-dependencies/create-work-item-dependency
    try:
        _request(plane, "POST", path, {"relation_type": "blocked_by", "work_item_ids": [a]})
    except (ApiError, OSError, json.JSONDecodeError) as error:
        if isinstance(error, ApiError) and error.status not in (408, 409, 429, 500, 502, 503, 504):
            raise
        if not _inspect(plane, a, b)[0]:
            raise
        return dict(result, confirmed=True, reconciled=True)
    if not _inspect(plane, a, b)[0]:
        raise DependencyConflict("Write did not produce the requested dependency")
    return dict(result, created=True, confirmed=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predecessor", type=UUID, required=True)
    parser.add_argument("--dependent", type=UUID, required=True)
    parser.add_argument("--apply", action="store_true", help="Create the missing A blocks B relation")
    args = parser.parse_args()
    try:
        endpoint = origin(os.environ["SIMPLE_PM_PLANE_URL"])
        allowed = {origin(value.strip()) for value in os.environ["SIMPLE_PM_PLANE_ALLOWED_ORIGINS"].split(",")}
        if endpoint not in allowed:
            raise ValueError("Plane origin is not approved")
        plane = Plane(endpoint, os.environ["SIMPLE_PM_PLANE_WORKSPACE"],
                      os.environ["SIMPLE_PM_PLANE_PROJECT"], os.environ["SIMPLE_PM_PLANE_TOKEN"])
        print(json.dumps(ensure_blocked_by(plane, args.predecessor, args.dependent, apply=args.apply)))
    except DependencyUnavailable as error:
        parser.exit(3, f"P2 blocked: {error}\n")
    except (KeyError, ValueError, OSError) as error:
        parser.exit(2, f"Plane dependency check failed ({type(error).__name__})\n")


if __name__ == "__main__":
    main()
