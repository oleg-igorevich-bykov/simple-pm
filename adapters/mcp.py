"""Expose project-scoped adapter operations over MCP stdio."""
import json
import os
import sys

from adapters.gitea import Gitea
from adapters.plane import Plane


def config(name):
    return os.environ[f"SIMPLE_PM_{name}"]


def operations():
    plane = Plane(config("PLANE_URL"), config("PLANE_WORKSPACE"),
                  config("PLANE_PROJECT"), config("PLANE_TOKEN"))
    gitea = Gitea(config("GITEA_URL"), config("GITEA_REPOSITORY"), config("GITEA_TOKEN"))
    return {
        "simple_pm_queue": ("Read this project's Plane queue", {}, plane.queue),
        "simple_pm_pr": ("Read a Gitea pull request and exact head revision",
                         {"number": {"type": "integer", "minimum": 1}}, gitea.pull),
        "simple_pm_commit_link": ("Generate a link to a repository commit",
                                  {"revision": {"type": "string"}}, gitea.commit_link),
    }


def serve():
    tools = operations()
    for line in sys.stdin:
        request_id = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("Expected an object")
            if "id" not in message:
                continue
            request_id = message["id"]
            if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
                raise ValueError("Invalid request")
            method = message["method"]
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise ValueError("Invalid parameters")
            if method == "initialize":
                result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                          "serverInfo": {"name": "simple-pm-adapters", "version": "0.1.0"}}
            elif method == "tools/list":
                result = {"tools": [{"name": key, "description": desc,
                                     "inputSchema": {"type": "object", "properties": properties,
                                                     "required": list(properties), "additionalProperties": False}}
                                    for key, (desc, properties, _) in tools.items()]}
            elif method == "tools/call":
                try:
                    _, fields, function = tools[params["name"]]
                    args = params.get("arguments", {})
                    if not isinstance(args, dict) or args.keys() != fields.keys():
                        raise ValueError("Invalid arguments")
                    body = function(**args)
                    result = {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}]}
                except (ValueError, KeyError, TypeError, OSError):
                    result = {"content": [{"type": "text", "text": "Adapter operation failed"}], "isError": True}
            elif method == "ping":
                result = {}
            else:
                print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                                  "error": {"code": -32601, "message": "Method not found"}}), flush=True)
                continue
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
        except (ValueError, KeyError, TypeError) as error:
            code = -32700 if isinstance(error, json.JSONDecodeError) else -32600
            print(json.dumps({"jsonrpc": "2.0", "id": request_id,
                              "error": {"code": code, "message": "Invalid request"}}), flush=True)


if __name__ == "__main__":
    serve()
