"""One JSONL observation per invocation. Only the hook applies client policy."""

import json
from pathlib import Path
import re
import sys
from uuid import UUID

MAX_INPUT = 64 * 1024
MAX_OUTPUT = 16 * 1024


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def _text(value, limit=256):
    return value is None or (isinstance(value, str) and 0 < len(value) <= limit and value.isprintable())


def validate_request(data):
    fields = {"version", "action", "request_id", "mode", "activation", "repository",
              "worktree", "branch", "operation", "classification", "session"}
    if (not isinstance(data, dict) or data.keys() != fields
            or type(data["version"]) is not int or data["version"] != 1
            or data["action"] != "admission" or data["mode"] != "observe"
            or data["activation"] not in ("active", "unknown")
            or not isinstance(data["request_id"], str)
            or str(UUID(data["request_id"])) != data["request_id"].lower()
            or data["operation"] not in ("edit", "execute")
            or data["classification"] not in ("edit", "execute", "control", "protected")):
        raise ValueError("Invalid observation")
    repo, session, tree = data["repository"], data["session"], data["worktree"]
    if (not isinstance(repo, dict) or repo.keys() != {"id", "name", "host"}
            or not _text(repo["host"]) or not _text(repo["name"], 512)
            or repo["id"] is not None and (type(repo["id"]) is not int or not 0 < repo["id"] < 2**63)
            or not isinstance(session, dict) or session.keys() != {"client", "id", "agent_id", "turn_id"}
            or not all(_text(value) for value in session.values())
            or not _text(data["branch"], 2048)
            or not isinstance(tree, str) or not _text(tree, 32767) or not Path(tree).is_absolute()):
        raise ValueError("Invalid context")
    return data


def decode(payload):
    if len(payload) > MAX_INPUT:
        raise ValueError("Request too large")
    return validate_request(json.loads(payload.decode("utf-8"), object_pairs_hook=_object))


def decision(request_id, reason):
    if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", reason):
        raise ValueError("Invalid observation reason")
    return dict(version=1, action="admission", request_id=request_id,
                allowed=reason == "admitted", reason=reason)


def exchange(payload):
    from .admission_ipc import query
    request = decode(payload)
    response = query(request["worktree"], payload)
    reply = json.loads(response.decode("utf-8"), object_pairs_hook=_object)
    if (len(response) > MAX_OUTPUT or not isinstance(reply, dict)
            or type(reply.get("version")) is not int or type(reply.get("allowed")) is not bool
            or reply != decision(request["request_id"], reply.get("reason"))):
        raise ValueError("Unexpected observation response")
    return json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n"


def main():
    # pythonw has redirected standard handles when called by the Agent Rules hook.
    try:
        if len(sys.argv) != 1:
            return 2
        payload = sys.stdin.buffer.readline(MAX_INPUT + 1)
        if not payload.endswith(b"\n") or sys.stdin.buffer.read(1):
            return 2
        output = exchange(payload)
        sys.stdout.buffer.write(output)
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
