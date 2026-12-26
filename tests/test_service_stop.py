"""Exercise Windows stop using hidden child processes and isolated Git roots."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, _git

if os.name == "nt":
    from multiprocessing.shared_memory import SharedMemory
    from simple_pm.service_control import _IDENTITY, _key


@unittest.skipUnless(os.name == "nt", "Windows service control")
class ServiceStopTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(__file__).resolve().parents[1]
        scratch = TemporaryDirectory(dir=self.workspace)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        _git(self.root, "init", "-b", "main")
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.startswith(("GIT_", "SIMPLE_PM_"))}
        self.environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONPATH=str(self.workspace))
        self.profile = {"worker": dict(tasks=["STOP"], token="local", user="qa", agent="test",
                                       session="local", roles=["read"], settings={})}

    def launch(self, *args, script=None, configured=True):
        env = self.environment.copy()
        if configured:
            env["SIMPLE_PM_PROFILES_JSON"] = json.dumps(self.profile)
        entry = ["-c", script] if script else ["-m", "simple_pm.service"]
        child = subprocess.Popen([sys.executable, *entry, *args, "--root", str(self.root)],
                                 cwd=self.workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(self.release, child)
        return child

    @staticmethod
    def release(child):
        if child.poll() is None:
            child.kill()  # emergency test cleanup only for our own fixture child
        child.communicate(timeout=15)

    def ready(self, child):
        deadline = monotonic() + 15
        while child.poll() is None and monotonic() < deadline:
            try:
                memory = SharedMemory(name=_key(self.root))
            except FileNotFoundError:
                sleep(0.05)
                continue
            try:
                pid, birth = _IDENTITY.unpack_from(memory.buf)
            finally:
                memory.close()
            if pid == child.pid and birth:
                return
            sleep(0.05)
        self.fail("Expected a registered service process")

    def command(self, *args, code=0):
        child = self.launch("stop", *args, configured=False)
        stdout, stderr = child.communicate(timeout=20)
        self.assertEqual(child.returncode, code, (stdout, stderr))
        return stdout + stderr

    def test_idle_open_stdin_duplicate_and_restart_after_forced_exit(self):
        self.assertIn(b"not running", self.command())
        service = self.launch("--interval", "3600")
        self.ready(service)
        duplicate = self.launch("--worker-only")
        self.assertEqual(duplicate.wait(timeout=15), 2)
        self.assertIsNone(service.poll())
        self.assertIn(b"exited", self.command())
        self.assertEqual(service.poll(), 0)
        self.assertFalse(service.stdin.closed)
        self.assertNotIn(b"Fatal Python", service.stderr.read())
        replacement = self.launch("--worker-only", "--interval", "3600")
        self.ready(replacement)
        replacement.kill()
        replacement.wait(timeout=15)
        self.assertIn(b"not running", self.command())
        worker = self.launch("--worker-only", "--interval", "3600")
        self.ready(worker)
        self.command()
        self.assertEqual(worker.poll(), 0)
        self.assertEqual(_git(self.root, "status", "--porcelain").stdout, b"")

    def test_eof_preserves_normal_shutdown(self):
        child = self.launch()
        self.ready(child)
        output, errors = child.communicate(input=b"{}\n", timeout=15)
        self.assertEqual(child.returncode, 0, errors)
        self.assertFalse(json.loads(output)["ok"])
        self.assertIn(b"not running", self.command())

    def test_timeout_does_not_interrupt_active_worker_or_target_another_root(self):
        script = """
from simple_pm.service import Service, main
import sys
def slow(self, stop, interval):
    print("active", flush=True)
    if not stop.wait(20):
        raise RuntimeError("Stop missing")
    print("draining", flush=True)
    sys.stdin.readline()
Service.deliver = slow
main()
"""
        child = self.launch("--worker-only", script=script)
        self.ready(child)
        self.assertEqual(child.stdout.readline().strip(), b"active")
        other = self.root / "different"
        other.mkdir()
        initial = self.root
        try:
            self.root = other
            self.assertIn(b"not running", self.command())
        finally:
            self.root = initial
        self.assertIn(b"Timed out", self.command("--timeout", "0.1", code=3))
        self.assertEqual(child.stdout.readline().strip(), b"draining")
        self.assertIsNone(child.poll())
        child.stdin.write(b"finish\n")
        child.stdin.flush()
        self.assertEqual(child.wait(timeout=15), 0)

    def test_stop_keeps_deferred_request_in_the_journal(self):
        journal = Journal(self.root, "STOP")
        queue = Delivery(journal)
        queue.enqueue("plane.sync", dict(item=None, state="In Progress", expected_state="Approved / Ready"),
                      "offline")
        queue._record("failed", "offline", status="retry", next_at=10**12, since=1, reason="HTTP 429")
        head = journal.head()
        worker = self.launch("--worker-only", "--interval", "3600")
        self.ready(worker)
        self.command()
        self.assertEqual(worker.poll(), 0)
        self.assertEqual(journal.head(), head)
        self.assertEqual([r["request_id"] for r in Delivery(journal).pending()], ["offline"])
