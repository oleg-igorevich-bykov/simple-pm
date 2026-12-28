"""Opt-in OpenCode run with native permissions, local scripted responses and the real hook.

For a sandbox already restricted to loopback, with isolated QA paths inside Simple PM.
Only the event provider and Gitea installation state are synthetic. Never use a real account.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4

BASE = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(BASE))
from verify_admission_hook import require
from simple_pm.admission_ipc import observe_channel
from simple_pm.audit import export
from simple_pm.context import ContextRegistry
from simple_pm.journal import _git
from simple_pm.service import Service
from simple_pm.worktrees import Worktrees


def environment(home):
    # Deliberate allowlist. The client receives no credentials or native client settings.
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")}
    git = Path(shutil.which("git")).resolve(strict=True)
    executable = Path(sys.executable).resolve(strict=True)
    env["PATH"] = os.pathsep.join([str(git.parent), str(executable.parent),
                                   str(Path(os.environ.get("SYSTEMROOT", "/")) / "System32")])
    for variable in ("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "APPDATA", "LOCALAPPDATA",
                     "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
                     "XDG_RUNTIME_DIR", "BUN_INSTALL_CACHE_DIR", "NPM_CONFIG_CACHE"):
        directory = home if variable in {"HOME", "USERPROFILE"} else home / variable.lower()
        directory.mkdir(exist_ok=True, parents=True)
        env[variable] = str(directory)
    env.update(PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file", NO_PROXY="127.0.0.1,localhost",
               OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_MODELS_FETCH="1",
               OPENCODE_DISABLE_LSP_DOWNLOAD="1",
               OPENCODE_DISABLE_EXPERIMENTAL_MODELS="1", OPENCODE_DISABLE_CLAUDE_CODE="1",
               OPENCODE_DISABLE_EMBEDDED_WEB="1", DO_NOT_TRACK="1", NPM_CONFIG_OFFLINE="true")
    return env


class Provider(BaseHTTPRequestHandler):
    """Answer exactly one file tool request per model turn. Other endpoints are rejected."""
    def log_message(self, *args):
        pass

    def do_CONNECT(self):
        self.server.rejected = True
        self.send_error(403)

    def do_GET(self):
        self.server.requests.append("models" if self.path == "/v1/models" else "unsupported_get")
        if self.path != "/v1/models":
            self.send_error(404)
            return
        data = json.dumps({"object": "list", "data": [{"id": "fixture", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.server.requests.append("chat" if self.path.endswith("/chat/completions") else "unsupported_post")
        if self.path not in ("/v1/chat/completions", "/chat/completions"):
            self.server.rejected = True
            self.send_error(403)
            return
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= 1_048_576:
            self.send_error(400)
            return
        body = json.loads(self.rfile.read(length))
        if body.get("model") != "fixture":
            self.send_error(400)
            return
        if not body.get("tools"):
            self.server.requests[-1] = "summary"
        tools = {item["function"]["name"]: item["function"]["parameters"]["properties"]
                 for item in body.get("tools", []) if item.get("type") == "function"}
        names = ("permitted.txt", "forbidden.txt")
        index = len(self.server.calls)
        answer = dict(role="assistant", content="completed")
        finish = "stop"
        if index < len(names) and tools:
            tool = next((name for name in ("write", "write_file", "Write") if name in tools), None)
            if not tool:
                self.server.tools = sorted(tools)
                self.send_error(400)
                return
            field = next(k for k in ("filePath", "file_path", "path") if k in tools[tool])
            name = names[index]
            args = {field: str(self.server.tree / name), "content": "synthetic sample\n"}
            argument = json.dumps(args)
            answer = dict(role="assistant", content=None,
                          tool_calls=[dict(id=f"call_{index}", type="function",
                                           function=dict(name=tool, arguments=argument))])
            self.server.calls.append(name)
            finish = "tool_calls"
        elif tools:
            self.server.confirmed = any(item.get("role") == "tool" and item.get("tool_call_id") == "call_1"
                                        and any(word in str(item.get("content", "")).lower()
                                                for word in ("denied", "reject", "not allowed", "permission"))
                                        for item in body["messages"])
        header = dict(id="chatcmpl-" + uuid4().hex, model="fixture", created=1_800_000_000)
        if body.get("stream"):
            if "tool_calls" in answer:
                answer["tool_calls"][0]["index"] = 0
            packets = [dict(header, object="chat.completion.chunk",
                            choices=[dict(index=0, delta=answer, finish_reason=None)]),
                       dict(header, object="chat.completion.chunk",
                            choices=[dict(index=0, delta={}, finish_reason=finish)])]
            data = ("".join("data: " + json.dumps(packet) + "\n\n" for packet in packets)
                    + "data: [DONE]\n\n").encode()
            content_type = "text/event-stream"
        else:
            data = json.dumps(dict(header, object="chat.completion",
                                   choices=[dict(index=0, message=answer, finish_reason=finish)])).encode()
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def run(folder, rules, adapter, program):
    from aep import admission, client_hooks, config
    home = folder / "home"
    env = environment(home)
    os.environ.update(HOME=str(home), USERPROFILE=str(home))
    root = folder / "checkout"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "sandbox base")
    origin = "https://" + admission.HOST
    _git(root, "remote", "add", "origin", origin + "/owner/repo.git")
    tree, branch = Worktrees(root, "T1")._location("P")
    _git(root, "worktree", "add", "-b", branch, str(tree), "HEAD")
    custom_home = home / ".aep"
    config.save(custom_home / "admission.json", {"adapter": [str(adapter)]})
    settings = dict(SIMPLE_PM_GITEA_URL=origin, SIMPLE_PM_GITEA_REPOSITORY="owner/repo",
                    SIMPLE_PM_PLANE_URL="https://plane.invalid", SIMPLE_PM_PLANE_WORKSPACE="qa",
                    SIMPLE_PM_PLANE_PROJECT="demo")
    profile = dict(token=uuid4().hex, user="qa", agent="reader", session="ses_" + uuid4().hex[:26],
                   roles=["read"], tasks=["T1"], settings=settings,
                   admission=dict(client="opencode", repository_id=123,
                                  runs=[dict(task="T1", point="P", version="v1", run_id=uuid4().hex)]))
    profiles = {"reader": profile}
    # Preserve the genuine event. Supply only an offline release fixture to the Agent Rules entry.
    entry = home / "hook.py"
    entry.write_text(
        "import sys, pathlib\n"
        "def marker(value):\n"
        "    with pathlib.Path(__file__).with_suffix('.txt').open('a', encoding='utf8') as output:\n"
        "        output.write(value + '\\n')\n"
        "marker('host_started')\n"
        "def failed(kind, value, tb):\n"
        "    marker('bootstrap_' + kind.__name__)\n"
        "sys.excepthook = failed\n"
        f"sys.path.insert(0, {str(rules / 'src')!r})\n"
        "from aep import admission, installer, client_hooks\n"
        "marker('installer_loaded')\n"
        f"sys.path.insert(0, {str(BASE)!r})\n"
        "from simple_pm import admission_client, admission_ipc\n"
        "import json, subprocess, pathlib\n"
        "execute = subprocess.run\n"
        "def measured_transport(cmd, *args, **kwargs):\n"
        "    if 'input' not in kwargs:\n"
        "        return execute(cmd, *args, **kwargs)\n"
        "    payload = kwargs['input']\n"
        "    try:\n"
        "        request = admission_client.decode(payload)\n"
        "        marker('request_valid_' + request['classification'])\n"
        "        marker('same_home_' + str(pathlib.Path.home().resolve() == pathlib.Path(__file__).parent.resolve()))\n"
        "        marker('registered_' + str(admission_ipc._registration(request['worktree']).is_file()))\n"
        "        marker('registration_count_' + str(len(list(admission_ipc._directory().glob('*.json')))))\n"
        "    except Exception as exc:\n"
        "        marker('input_' + type(exc).__name__)\n"
        "    if not pathlib.Path(__file__).with_suffix('.probe').exists():\n"
        "        import uuid\n"
        "        from simple_pm.admission_client import exchange\n"
        "        probe = dict(request, request_id=str(uuid.uuid4()), activation='unknown')\n"
        "        pathlib.Path(__file__).with_suffix('.probe').write_text(probe['request_id'], encoding='ascii')\n"
        "        try:\n"
        "            marker('hook_probe_' + json.loads(exchange((json.dumps(probe) + '\\n').encode()))['reason'])\n"
        "        except Exception as exc:\n"
        "            marker('hook_probe_' + type(exc).__name__ + '_' + str(getattr(exc, 'winerror', exc.args[:1] if isinstance(exc,OSError) else None)))\n"
        "    result = execute(cmd, *args, **kwargs)\n"
        "    marker('adapter_status_' + str(result.returncode))\n"
        "    marker('adapter_out_' + str(len(result.stdout)))\n"
        "    marker('adapter_err_' + str(len(result.stderr)))\n"
        "    return result\n"
        f"if {os.environ.get('SIMPLE_PM_QA_PLUGIN_TRACE') == '1'!r}:\n"
        "    admission.subprocess.run = measured_transport\n"
        "admission._identity = lambda name: (123, 'main')\n"
        "admission._active = lambda name, branch: True\n"
        "actual = client_hooks.evaluate\n"
        "def measured(*args, **kwargs):\n"
        "    try:\n"
        "        result = actual(*args, **kwargs)\n"
        "        marker('decision_' + result.reason)\n"
        "        return result\n"
        "    except Exception as error:\n"
        "        marker('evaluate_' + type(error).__name__)\n"
        "        raise\n"
        "client_hooks.evaluate = measured\n"
        "raise SystemExit(installer.main())\n", encoding="utf-8")
    python = Path(sys.executable).resolve()
    if os.name == "nt":
        python = python.with_name("pythonw.exe").resolve(strict=True)
    args = [str(python), "-I", "-B", str(entry), "--hook", "opencode", "--project", str(tree),
            "--home", str(custom_home)]
    plugin = home / "client-config" / "plugins" / "aep-simple-pm.js"
    plugin.parent.mkdir(parents=True)
    trace = home / "bridge.txt"
    javascript = client_hooks._plugin(args)
    wrapped = os.environ.get("SIMPLE_PM_QA_PLUGIN_OBJECT") == "1"
    if wrapped:
        require(javascript.count("export default observer;") == 1, "Unexpected upstream plugin format")
        javascript = javascript.replace("export default observer;",
                                        "export default {id: observer.id, setup: observer.setup};")
    # Optional diagnostics around the two native callbacks. The forwarded event is unchanged.
    if os.environ.get("SIMPLE_PM_QA_PLUGIN_TRACE") == "1":
        javascript = ("import {appendFileSync} from 'node:fs';\n"
                      f"function trace(text) {{ appendFileSync({json.dumps(str(trace))}, text + '\\n'); }}\n"
                      "trace('loaded');\n" + javascript)
        javascript = javascript.replace("const event = {cwd,", "trace('before'); const event = {cwd,")
        javascript = javascript.replace("if (result.status !== 0)",
                                       "trace('spawn:' + result.status + ':' + (result.error?.code || 'ok')); "
                                       "if (result.status !== 0)")
        javascript = javascript.replace("observer.setup = async ctx => {", "observer.setup = async ctx => { trace('v2');")
    plugin.write_text(javascript, encoding="utf8")
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as local:
        local.calls, local.tree, local.rejected, local.tools, local.confirmed = [], tree, False, [], False
        local.requests = []
        endpoint = "http://127.0.0.1:" + str(local.server_port)
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[key] = endpoint
        config_path = plugin.parent.parent / "opencode.json"
        env["OPENCODE_CONFIG_DIR"] = str(config_path.parent)
        env["OPENCODE_CONFIG"] = str(config_path)
        config.save(config_path, {
            "model": "local/fixture", "small_model": "local/fixture",
            "enabled_providers": ["local"], "autoupdate": False, "share": "disabled",
            "provider": {"local": {"npm": "@ai-sdk/openai-compatible", "name": "Test fixture",
                                   "options": {"baseURL": endpoint + "/v1", "apiKey": "fixture-only"},
                                   "models": {"fixture": {"name": "Fixture",
                                                          "limit": {"context": 32000, "output": 2048}}}}},
            "permission": {"*": "deny", "edit": {"*": "deny", "permitted.txt": "allow",
                                                 "*/permitted.txt": "allow", "forbidden.txt": "deny",
                                                 "*/forbidden.txt": "deny"}}})
        Thread(target=local.serve_forever, daemon=True).start()

        def invoke(*arguments):
            try:
                return subprocess.run([str(program), *arguments], input=b"", cwd=tree, env=env, shell=False,
                                      capture_output=True, timeout=40,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired as error:
                return subprocess.CompletedProcess(arguments, "timeout", error.stdout or b"", error.stderr or b"")

        try:
            service = Service(root, ContextRegistry(profiles))
            service.warm()
            with observe_channel(service):
                diagnostic = []
                probe = "omitted"
                if os.environ.get("SIMPLE_PM_QA_PLUGIN_TRACE") == "1":
                    from simple_pm.admission_client import exchange
                    observation = dict(version=1, action="admission", request_id=str(uuid4()),
                                       mode="observe", activation="unknown",
                                       repository=dict(host=None, name=None, id=None),
                                       worktree=str(tree), branch=branch, operation="edit", classification="edit",
                                       session=dict(client="opencode", id=None, agent_id=None, turn_id=None))
                    try:
                        probe = json.loads(exchange((json.dumps(observation) + "\n").encode()))["reason"]
                    except Exception as exc:
                        probe = dict(cause=type(exc).__name__, code=getattr(exc, "winerror", None))
                    diagnostic = ["--print-logs", "--log-level", "debug"]
                result = invoke(*diagnostic, "run", "--session", profile["session"], "--model", "local/fixture", "--format", "json",
                                "Use the built-in local write tool twice with the suggested file names.")
            # Record concise diagnostic evidence. Never print model payloads or client output.
            client_output = (result.stderr + b"\n" + result.stdout).decode("utf-8", errors="replace")
            events = entry.with_suffix(".txt")
            # Restrict diagnostics to the specific failure to load the fixture plugin.
            indicators = []
            loader_message = ""
            selected_errors = []
            if not events.exists():
                failure = re.compile(r"(?:aep-simple-pm|plugin|untrusted|trust.*project|trust.*workspace)", re.I)
                for line in client_output.splitlines():
                    specific = re.search(r"LoadError|SchemaError|Invalid (?:plugin|export)|(?i:setup is not)", line)
                    if specific and len(selected_errors) < 5:
                        fragment = line[max(0, specific.start() - 36):specific.start() + 385]
                        fragment = fragment.replace(str(home), "<home>").replace(home.as_posix(), "<home>")
                        fragment = re.sub(r"(?:[A-Za-z]:[\\/]|file:///|https?://)[^\s\"']*", "<path>", fragment)
                        fragment = re.sub(r"\x1b\[[0-9;]*m|ses_[A-Za-z0-9]+|[a-f0-9]{24,}", "", fragment)
                        if not re.search(r"(?i)token|secret|authorization|bearer|password|api.?key", fragment):
                            selected_errors.append(fragment)
                    if failure.search(line):
                        if "aep-simple-pm" in line and not loader_message:
                            summary = line.replace(str(home), "<isolated-home>").replace(home.as_posix(), "<isolated-home>")
                            summary = re.sub(r"(?i)([a-z]:[\\/]|file:///)[^\s\"']*(?=aep-simple-pm)", "<fixture>/", summary)
                            summary = re.sub(r"\x1b\[[0-9;]*m|ses_[A-Za-z0-9]+|[a-f0-9]{24,}", "", summary)
                            if not re.search(r"(?i)access.token|secret|authorization|bearer|password|api.?key", summary):
                                location = summary.index("aep-simple-pm")
                                loader_message = summary[max(0, location - 100):location + 160]
                        indicators.append(dict(marker="target" if "aep-simple-pm" in line else "loader",
                                               fields=re.findall(r"(?i)\b(?:untrusted|trust|unavailable|unsupported|"
                                                                 r"permission|disabled|enabled|ignored|skipped|"
                                                                 r"loading|loaded|crashed|error|invalid|plugin|"
                                                                 r"reject|missing|install|directory|config|"
                                                                 r"denied|failed|external|setup|local|file|"
                                                                 r"module|timeout|initialize)\b", line)[:12]))
                        indicators = indicators[:15]
            symptoms = [word for word in ("permission", "session", "configuration", "missing", "provider",
                                          "model", "plugin", "error", "invalid", "unsupported", "ECONNREFUSED",
                                          "timeout", "authentication", "package", "failed", "install", "sandbox")
                        if word.casefold() in client_output.casefold()]
            omit = set()
            if diagnostic:
                omit.add(observation["request_id"])
                identifier = entry.with_suffix(".probe")
                if identifier.exists():
                    omit.add(identifier.read_text(encoding="ascii"))
            current = [row for row in export(root, category="all") if row["request_id"] not in omit]
            evidence = dict(plugin_shape="fixture object wrapper" if wrapped else "vendor export", host_probe=probe,
                            instrumented=bool(diagnostic),
                            calls=local.calls, denied_by_client=local.confirmed, external_attempt=local.rejected,
                            plugin_trace=trace.read_text(encoding="utf8").splitlines() if trace.is_file() else [],
                            hook=events.read_text(encoding="utf8").splitlines() if events.exists() else [],
                            loader_diagnostic=indicators, plugin_error=loader_message, load_errors=selected_errors,
                            final_event=any(word in client_output for word in ("step_finish", "session.idle", "completed")),
                            requests=local.requests[:10], count=len(local.requests), signals=symptoms,
                            errors=sorted(set(re.findall(r"\b[A-Za-z][A-Za-z0-9]*Error\b", client_output)))[:8],
                            stdout_length=len(result.stdout), stderr_length=len(result.stderr),
                            tools=local.tools, client_exit=result.returncode,
                            written=(tree / "permitted.txt").is_file(), forbidden=(tree / "forbidden.txt").exists(),
                            reasons=[row["reason"] for row in current])
            if result.returncode == 1 and not local.requests and len(result.stderr) < 512:
                text = result.stderr.decode("utf-8", "replace").strip()
                text = re.sub(r"\x1b\[[0-9;]*m", "", text)
                text = re.sub(r"ses_[A-Za-z0-9]+|[a-f0-9]{24,}|https?://\S+|[A-Za-z]:[\\/]\S+", "<hidden>", text)
                if not re.search(r"(?i)token|secret|authorization|bearer|password|key=", text):
                    evidence["cli_failure"] = text[:256]
            require(not local.rejected and result.returncode == 0 and local.calls == ["permitted.txt", "forbidden.txt"]
                    and local.confirmed and len(evidence["reasons"]) >= 1
                    and all(value in {"missing_identity", "role_mismatch"} for value in evidence["reasons"])
                    and evidence["written"] and not evidence["forbidden"]
                    and (tree / "permitted.txt").read_text(encoding="utf-8") == "synthetic sample\n", evidence)
            return dict(evidence, client="opencode", provider="scripted loopback", activation="synthetic",
                        requests=[row["request_id"] for row in current])
        finally:
            local.shutdown()


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Pass Agent Ecosystem path, installed adapter and OpenCode binary")
    rules, adapter, program = (Path(value).resolve(strict=True) for value in sys.argv[1:])
    sys.path.insert(0, str(rules / "src"))
    reports = BASE / "reports"
    reports.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=reports, prefix="opencode-") as scratch:
        print(json.dumps(run(Path(scratch).resolve(), rules, adapter, program), ensure_ascii=True))
