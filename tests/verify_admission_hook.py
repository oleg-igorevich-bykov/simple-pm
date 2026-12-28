"""Opt-in Agent Ecosystem hook with installed adapter, running service and cached activation."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

BASE = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(BASE))
from test_admission import fixture
from simple_pm.audit import export
from simple_pm.journal import _git


def require(condition, cause):
    if not condition:
        raise AssertionError(cause)


def additional_cases(root, tree, rules, adapter, profiles, cache, restricted, flags, message):
    """Extend the original eight observations, keeping the initial checkpoints unchanged."""
    from aep import admission, client_hooks, config
    registration = rules / "admission.json"
    initial = list(export(root, category="all"))
    baseline = len(initial)
    require(baseline == 8, "Unexpected original coverage")
    entries = []
    event = dict(cwd=str(tree), tool_name="edit", tool_input={"file_path": "sum.py"}, session_id="S1")

    def check(name, reason, *, row, sample=event):
        before = len(list(export(root, category="all")))
        decision = client_hooks.evaluate(sample, tree, rules, client="codex")
        require(decision.allowed is True and decision.reason == reason, (name, decision))
        after = list(export(root, category="all"))
        require(len(after) == before + int(row), ("Unexpected audit count", name))
        item = dict(case=name, reason=reason, continued=decision.allowed, recorded=row)
        if row:
            require(after[-1]["reason"] == reason and after[-1]["client"] == "codex", name)
            item["request_id"] = after[-1]["request_id"]
        entries.append(item)
        return decision

    read = client_hooks.evaluate(dict(event, tool_name="read"), tree, rules, client="codex")
    require(isinstance(read, admission.Activation) and read.state == "active" and read.reason == "cached",
            ("read_only", read))
    require(list(export(root, category="all")) == initial, "Read-only operation changed audit")
    entries.append(dict(case="read_only", activation=read.state, reason=read.reason, recorded=False))
    check("observer", "role_mismatch", row=True, sample=dict(event, session_id="R1"))
    active = config.read(cache)
    try:
        config.save(cache, dict(active, state="unknown"))
        unknown = check("unknown_activation", "unknown_activation", row=True)
        require(unknown.state == "unknown", "Unknown release lost")
        config.save(cache, dict(active, state="inactive"))
        inactive = check("inactive", "inactive", row=False)
        require(inactive.state == "inactive", "Expected confirmed absence")
    finally:
        config.save(cache, active)

    for payload in (b"{broken\n", b"{}\n{}\n", (json.dumps(dict(message, request_id="invalid")) + "\n").encode()):
        reply = subprocess.run([str(adapter)], cwd=rules, env=restricted, capture_output=True, input=payload,
                               timeout=27, creationflags=flags)
        require(reply.returncode != 0 and not reply.stdout and not reply.stderr, "Malformed input was accepted")
    require(len(list(export(root, category="all"))) == baseline + 2, "Malformed input was counted")

    # These synthetic executables exercise the shipped hook validator, not the IPC transport.
    fake = rules / "stub.py"
    calls = rules / "invocations.txt"
    try:
        interpreter = Path(sys.executable).resolve()
        if os.name == "nt":
            interpreter = interpreter.with_name("pythonw.exe").resolve(strict=True)
        config.save(registration, {"adapter": [str(interpreter), "-I", "-B", str(fake)]})
        for attempt, (scenario, delay, response, expected) in enumerate((
                ("slow", 3.2, "print(json.dumps(result))", "role_mismatch"),
                ("damaged", 0, "print('{')", "adapter-unavailable"),
                ("mismatch", 0, "result['request_id']='00000000-0000-4000-a000-000000000000'\n"
                 "print(json.dumps(result))", "invalid-response"),
                ("budget_exhausted", 4, "print(json.dumps(result))", "adapter-timeout")), start=1):
            fake.write_text(
                "import sys, json, time\n"
                "req = json.loads(sys.stdin.buffer.read())\n"
                "with open('invocations.txt', 'a', encoding='ascii') as marker:\n"
                "    marker.write(req['request_id'] + '\\n')\n"
                "result = dict(version=1, action='admission', request_id=req['request_id'],"
                " allowed=False, reason='role_mismatch')\n"
                f"time.sleep({delay})\n" + response + "\n", encoding="utf-8")
            before = monotonic()
            if scenario == "budget_exhausted":
                # Agent Rules gives the adapter the remainder after activation and Git checks.
                # Move only the per-invocation deadline. The normal hook budget stays intact.
                decision = admission.decide(tree, message["branch"], "edit", home=rules,
                                            session=message["session"], deadline=before + 2)
                require(decision.allowed is True and decision.reason == expected, (scenario, decision))
                entries.append(dict(case=scenario, reason=decision.reason, continued=decision.allowed,
                                    recorded=False, remaining_budget_seconds=2))
            else:
                check(scenario, expected, row=False)
            elapsed = monotonic() - before
            ids = calls.read_text(encoding="ascii").splitlines()
            require(len(ids) == attempt and len(set(ids)) == len(ids), "Duplicate observation attempt")
            entries[-1].update(source="simulated response", elapsed_seconds=round(elapsed, 3), invocations=1,
                               request_id=ids[-1])
            if scenario == "slow":
                require(3 < elapsed <= 27, "Expected one response after the old deadline")
    finally:
        config.save(registration, {"adapter": [str(adapter)]})

    all_rows = list(export(root, category="all"))
    require(len(all_rows) == baseline + 2 and all_rows[:baseline] == initial, "Unexpected extra observations")
    require(all(p["token"] not in json.dumps(all_rows) for p in profiles.values()), "Profile token in export")
    return dict(cases=entries, original_records=baseline, additional_records=2, malformed_requests=3)


def run(folder, adapter):
    from aep import admission, client_hooks, config

    home = folder / "home"
    home.mkdir()
    rules = home / ".aep"
    config.save(rules / "admission.json", {"adapter": [str(adapter)]})
    root, profiles, message = fixture(folder)
    tree = Path(message["worktree"]).resolve(strict=True)
    base = "https://" + admission.HOST
    _git(root, "remote", "set-url", "origin", base + "/owner/repo.git")
    message["repository"]["host"] = admission.HOST
    common = os.path.normcase(str((root / ".git").resolve()))
    key = sha256(("release-v1\0" + common).encode()).hexdigest()
    clients = {"codex": "session_id", "cursor": "conversation_id", "opencode": "sessionID"}
    sessions = [sha256((client + "\0S1").encode()).hexdigest() for client in clients]
    sessions.append(sha256(b"codex\0R1").hexdigest())
    cache = rules / "admission-cache" / (key + ".json")
    config.save(cache,
                dict(host=admission.HOST, common=common, name="owner/repo", id=123, state="active",
                     identities={"owner/repo": 123}, sessions=sessions))

    def offline(*args):
        raise AssertionError("Expected synthetic cached release without network")

    admission._identity = offline
    template = profiles.pop("profile")
    for client in clients:
        profile = deepcopy(template)
        profile["settings"]["SIMPLE_PM_GITEA_URL"] = base
        profile["token"] = uuid4().hex
        profile["admission"]["client"] = client
        profiles[client] = profile
    profiles["observer"] = dict(deepcopy(profiles["codex"]), session="R1", roles=["read"], token=uuid4().hex)

    for variable in ("HOME", "USERPROFILE"):
        os.environ[variable] = str(home)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SIMPLE_PM_", "GIT_", "AEP_"))}
    env.update(SIMPLE_PM_PROFILES_JSON=json.dumps(profiles), PYTHONDONTWRITEBYTECODE="1",
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen([sys.executable, "-B", "-m", "simple_pm.service",
                                "--root", str(root), "--admission"], cwd=BASE, env=env, creationflags=flags,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    results = []
    try:
        deadline = monotonic() + 35
        directory = home / ".simple-pm" / "admission"
        while not any(directory.glob("*.json")):
            require(process.poll() is None, "Service exited before registration")
            require(monotonic() < deadline, "No registration")
            sleep(.1)
        for client, field in clients.items():
            event = dict(cwd=str(tree), tool_name="edit", tool_input={}, **{field: "S1"})
            for file, expected in (("demo.py", "admitted"), (".git/config", "protected_path")):
                event["tool_input"]["file_path"] = file
                decision = client_hooks.evaluate(event, tree, rules, client=client)
                require(decision.allowed is True and decision.reason == expected, (client, decision))
                results.append(dict(client=client, reason=decision.reason, hook_continued=decision.allowed))
        event = dict(cwd=str(tree), tool_name="shell", tool_input={"command": "git add sample"}, session_id="S1")
        result = client_hooks.evaluate(event, tree, rules, client="codex")
        require(result.allowed and result.reason == "control_operation", ("control", result))
        results.append(dict(client="codex", reason=result.reason, hook_continued=result.allowed))
        rows = list(export(root, category="all"))
        require(len(rows) == 7 and len({row["request_id"] for row in rows}) == 7, "Expected seven observations")
        for row, expected in zip(rows, results):
            require((row["client"], row["reason"]) == (expected["client"], expected["reason"]),
                    "Unexpected client observation")
            expected["request_id"] = row["request_id"]
        restricted = {k: v for k, v in env.items() if k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
                                                              "HOME", "LANG", "LC_ALL")}
        repeated = dict(message, request_id=str(uuid4()), activation="unknown")
        for request, reason in ((repeated, "unknown_activation"), (repeated, "unknown_activation"),
                                (dict(repeated, branch="other"), "internal_error")):
            reply = subprocess.run([str(adapter)], cwd=rules, env=restricted, capture_output=True,
                                   input=(json.dumps(request) + "\n").encode(), timeout=27, creationflags=flags)
            require(reply.returncode == 0 and not reply.stderr and reply.stdout.count(b"\n") == 1
                    and reply.stdout.endswith(b"\n") and json.loads(reply.stdout) == dict(
                        version=1, action="admission", allowed=False, reason=reason, request_id=request["request_id"]),
                    ("Unexpected response", reason, reply.returncode))
        rows = list(export(root, category="all"))
        require(len(rows) == 8 and rows[-1]["reason"] == "unknown_activation", "Duplicate or wrong record")
        for private in [str(tree), *(p["token"] for p in profiles.values())]:
            require(private not in json.dumps(rows, ensure_ascii=False), "Private data in export")
        registration = rules / "admission.json"
        registration.unlink()
        missing = client_hooks.evaluate(event, tree, rules, client="codex")
        require(missing.allowed and missing.reason == "adapter-unavailable", ("missing", missing))
        config.save(registration, {"adapter": [str(adapter)]})
        extra = additional_cases(root, tree, rules, adapter, profiles, cache, restricted, flags, message)
    finally:
        process.stdin.close()
        try:
            code = process.wait(timeout=45)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        process.stdout.close()
        process.stderr.close()
    require(code == 0, "Service exit failed")
    stopped = client_hooks.evaluate(event, tree, rules, client="codex")
    require(stopped.allowed and stopped.reason == "invalid-response", ("stopped", stopped))
    count = extra["original_records"] + extra["additional_records"]
    require(len(list(export(root, category="all"))) == count, "Coverage gaps counted as observations")
    return dict(observations=results, service_exit=code, unique_records=count, duplicate_uuid=repeated["request_id"],
                extended=extra,
                activation="synthetic cached release", missing_adapter=missing.reason, stopped=stopped.reason,
                native_client=False, python=sys.version.split()[0])


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Expected Agent Ecosystem checkout and installed adapter path")
    sys.path.insert(0, str(Path(sys.argv[1]).resolve(strict=True) / "src"))
    reports = BASE / "reports"
    reports.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=reports, prefix="hook-") as scratch:
        print(json.dumps(run(Path(scratch).resolve(), Path(sys.argv[2]).resolve(strict=True)), ensure_ascii=True))
