"""Deterministic handoff between independent processes editing one task journal."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from queue import Queue
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread, get_ident
from unittest import TestCase
from unittest.mock import Mock, patch

from simple_pm.delivery import Delivery
from simple_pm.lifecycle import Lifecycle
from simple_pm.journal import Journal, JournalConflict, _git, _text
from simple_pm.transports import git_session

PROJECT = Path(__file__).resolve().parents[1]


def enqueue(journal, actor):
    return Delivery(journal).enqueue("plane.sync", dict(item=None, state="In Progress",
                                                      expected_state="Approved / Ready"),
                                     "proposal", actor=actor)


def contender(path, task, operation):
    """A second interpreter owns its own journal, Git handles and transaction."""
    journal = Journal(path, task)
    print("ready", flush=True)
    if sys.stdin.readline().strip() != "go":
        raise ValueError("Missing test handoff")
    print("attempt", flush=True)
    if operation == "enqueue":
        enqueue(journal, "worker")
    else:
        journal.append("delivery.attempted", "worker",
                       dict(request_id="proposal", attempts=1, status="sending", next_at=120),
                       event_id="in-flight")
    print("complete", flush=True)


def race(journal, operation):
    """Pause after publication or after reading the pending set and release the second writer."""
    args = [sys.executable, "-B", "-c",
            "import runpy, sys; runpy.run_path(sys.argv[1])['contender'](*sys.argv[2:])",
            str(Path(__file__).resolve()), str(journal.root), journal.task_id, operation]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SIMPLE_PM_", "GIT_", "PYTHON"))}
    env.update(PYTHONPATH=str(PROJECT), GIT_TERMINAL_PROMPT="0")
    with subprocess.Popen(args, cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        messages = Queue()

        def listen():
            for line in child.stdout:
                messages.put(line.strip())
            messages.put(b"exit")

        listener = Thread(target=listen)
        listener.start()
        finished_early = False

        def handoff():
            nonlocal finished_early
            child.stdin.write(b"go\n")
            child.stdin.flush()
            if messages.get(timeout=20) != b"attempt":
                raise AssertionError("Contender unavailable")
            # Before the fix the child completes while the first writer is paused.
            # With the write lock it can finish only after the parent advances the ref.
            from queue import Empty
            try:
                message = messages.get(timeout=2)
            except Empty:
                return
            if message != b"complete":
                raise AssertionError("Competing append failed")
            finished_early = True

        try:
            if messages.get(timeout=20) != b"ready":
                raise AssertionError("Competing process failed to start")
            if operation == "claim":
                advance = journal._advance

                def during_publish(previous, revision):
                    handoff()
                    advance(previous, revision)

                with patch.object(journal, "_advance", side_effect=during_publish):
                    journal.claim("plan.reviewed", "reviewer", {"decision": "approved"},
                                  event_id="decision", expected=journal.head())
            else:
                append = journal.append

                def before_append(*args, **kwargs):
                    handoff()
                    return append(*args, **kwargs)

                with patch.object(journal, "append", side_effect=before_append):
                    enqueue(journal, "planner")
            if not finished_early and messages.get(timeout=45) != b"complete":
                raise AssertionError("Competing operation failed")
            if child.wait(timeout=20) or finished_early:
                raise AssertionError("Competing operation crossed the critical section")
        finally:
            if child.poll() is None:
                child.kill()  # Only a fixture subprocess created by this function.
            child.wait(timeout=15)
            listener.join(timeout=10)


def verify_history(journal):
    events = journal.events()
    expected = ["seed", "delivery-proposal", "decision", "in-flight"]
    if [e["event_id"] for e in events] != expected:
        raise AssertionError("Lost, reordered or repeated task events")
    requests = Delivery(journal).pending()
    if len(requests) != 1 or requests[0]["attempts"] != 1 or requests[0]["request_id"] != "proposal":
        raise AssertionError("Expected a single durable request and attempt")
    return dict(events=4, unique_events=4, requests=1, attempts=1, head=journal.head())


def exercise(journal):
    if journal.head() or journal._remote_head():
        raise ValueError("Expected a new and empty task journal")
    journal.claim("fixture.started", "planner", {}, "seed", expected=None)
    race(journal, "enqueue")
    journal.sync()
    race(journal, "claim")
    journal.sync()
    if not journal.published():
        raise AssertionError("Journal has not been published")
    return verify_history(journal)


def verify_remote(root, remote, task, settings):
    """Opt-in only, using a fresh disposable clone and an explicitly authorized task ID."""
    root = Path(root).resolve(strict=True)
    if not root.is_relative_to(PROJECT) or root == PROJECT or remote != "origin":
        raise ValueError("Use an isolated checkout inside Simple PM")
    if not re.fullmatch(r"ENV01-RACE-[A-Za-z0-9_-]{1,48}", task):
        raise ValueError("Use a unique ENV01-RACE task key")
    journal = Journal(root, task, remote)
    with git_session(journal, settings):
        if _text(root, "status", "--porcelain"):
            raise ValueError("Expected a clean clone")
        return exercise(journal)


class JournalConcurrencyTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=PROJECT)
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        _git(self.folder, "init", "--bare", "origin.git")
        _git(self.folder, "clone", "--quiet", "origin.git", "first")
        self.journal = Journal(self.folder / "first", "RACE", "origin")

    def test_shared_claim_and_worker_append_are_serialized(self):
        journal = self.journal
        journal.claim("fixture.started", "planner", {}, "seed", expected=None)
        enqueue(journal, "planner")
        journal.sync()
        race(journal, "claim")
        journal.sync()
        self.assertTrue(journal.published())
        summary = verify_history(journal)
        _git(self.folder, "clone", "--quiet", "origin.git", "other")
        other = Journal(self.folder / "other", "RACE", "origin")
        self.assertEqual(other.sync(publish=False), summary["head"])
        self.assertEqual(other.events(), journal.events())

    def test_concurrent_enqueue_is_idempotent_for_both_actors(self):
        race(self.journal, "enqueue")
        self.assertEqual([e["event_id"] for e in self.journal.events()], ["delivery-proposal"])
        self.assertEqual(len(Delivery(self.journal).pending()), 1)
        with self.assertRaises(JournalConflict):
            Delivery(self.journal).enqueue("plane.sync", dict(item=None, state="Acceptance Review",
                                           expected_state="Approved / Ready"), "proposal")

    def test_service_and_background_worker_recover_one_intent_in_the_same_process(self):
        """Foreground saves the decision. Recovery reaches enqueue before the foreground resumes."""
        primary = Journal(self.journal.root, "SERVICE")
        worker = Journal(self.journal.root, "SERVICE")
        flow = Lifecycle(primary, {"plan": ["planner"]}, plane_item=True)
        transport = Mock()
        transport.send.return_value = {"item": "fixture", "state": "Draft / Planning"}
        queue = Delivery(worker, transport)
        intent_saved = Event()
        ready_to_enqueue = Barrier(2, timeout=30)
        foreground = get_ident()
        original_save = flow._enqueue
        original_enqueue = Delivery.enqueue
        restored = []

        def pause_before_enqueue(event, intent, event_revision):
            self.assertEqual(event["kind"], "plan.proposed")
            self.assertEqual(primary.head(), event_revision)
            self.assertEqual([row["kind"] for row in worker.events()], ["plan.proposed"])
            intent_saved.set()
            ready_to_enqueue.wait()
            return original_save(event, intent, event_revision)

        def observe_enqueue(delivery, operation, payload, request_id, *args, **kwargs):
            if get_ident() != foreground:
                restored.append(request_id)
                ready_to_enqueue.wait()
            return original_enqueue(delivery, operation, payload, request_id, *args, **kwargs)

        def recover():
            if not intent_saved.wait(timeout=30):
                raise AssertionError("Missing local lifecycle decision")
            return queue.process()

        with (patch.object(flow, "_enqueue", side_effect=pause_before_enqueue),
              patch.object(Delivery, "enqueue", new=observe_enqueue),
              ThreadPoolExecutor(max_workers=1) as pool):
            future = pool.submit(recover)
            event = flow.apply("propose", "plan", version="1",
                               criteria={"c": {"expected": "3", "check": "sum(1,2)", "evidence": "test output"}},
                               points={"p": {"title": "Sum", "criteria": ["c"], "depends_on": [], "code": False}})
            sent, = future.result(timeout=45)

        intent, = event["data"]["delivery_intents"]
        self.assertEqual(restored, [intent["request_id"]])
        self.assertEqual((sent["request_id"], sent["status"]), (intent["request_id"], "confirmed"))
        self.assertEqual(Delivery(worker, transport).process(), [])
        transport.send.assert_called_once_with("plane.sync", intent["payload"])
        self.assertEqual(Delivery(primary).pending(), [])
        self.assertEqual([row["kind"] for row in primary.events()],
                         ["plan.proposed", "delivery.requested", "delivery.attempted", "delivery.confirmed"])

    def fixture_plan(self):
        journal = Journal(self.journal.root, "REVIEWS")
        flow = Lifecycle(journal, {"plan": ["planner"], "qa": ["reviewer"]})
        flow.apply("propose", "plan", version="1",
                   criteria={"c": {"expected": "3", "check": "sum(1,2)", "evidence": "test output"}},
                   points={"p": {"title": "Sum", "criteria": ["c"], "depends_on": [], "code": False}})
        return flow

    def test_review_accepts_only_a_delivery_suffix(self):
        flow = self.fixture_plan()
        write = flow.materials.write

        def interleave(*args):
            revision = write(*args)
            enqueue(Journal(flow.journal.root, flow.journal.task_id), "worker")
            return revision

        with patch.object(flow.materials, "write", side_effect=interleave):
            flow.apply("review", "qa", version="1", decision="approved", reason="Measurable")
        self.assertEqual([e["kind"] for e in flow.journal.events()],
                         ["plan.proposed", "delivery.requested", "plan.reviewed"])

    def test_another_decision_still_invalidates_review(self):
        flow = self.fixture_plan()
        write = flow.materials.write

        def compete(*args):
            revision = write(*args)
            flow.journal.append("plan.reviewed", "other", dict(version="1", decision="returned"))
            return revision

        with patch.object(flow.materials, "write", side_effect=compete):
            with self.assertRaises(JournalConflict):
                flow.apply("review", "qa", version="1", decision="approved", reason="Measurable")
        self.assertEqual([e["actor"] for e in flow.journal.events()], ["plan", "other"])

    def test_snapshot_uses_one_revision_and_nested_objects_share_the_lock(self):
        writer = Journal(self.journal.root, self.journal.task_id)
        with self.journal.writing():
            with writer.writing():
                writer.append("fixture.started", "planner", {}, "seed")
        pinned, events = writer.snapshot()
        self.journal.append("fixture.changed", "other", {}, "change")
        self.assertEqual(writer._events(pinned), events)
        self.assertEqual([e["event_id"] for e in events], ["seed"])
        self.assertEqual(len(writer.events()), 2)
