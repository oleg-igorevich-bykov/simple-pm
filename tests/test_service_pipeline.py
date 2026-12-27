"""Deterministic JSONL scheduling checks for the local service."""
from io import StringIO
import json
from threading import Event, Lock, Thread
import unittest

from simple_pm.service import Service


def message(task, key, action="status", **extra):
    return json.dumps(dict(task=task, action=action, key=key, **extra)) + "\n"


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.host = Service(".", None)

    def test_overlap_preserves_response_order_and_serializes_one_task(self):
        second_started, independent_finished = Event(), Event()
        trace = []
        lock = Lock()

        def handle(row):
            key = row["key"]
            if key == 0:
                if not independent_finished.wait(8):
                    raise TimeoutError("No overlap")
                self.assertFalse(second_started.is_set())
            if key == 1:
                second_started.set()
            with lock:
                trace.append(key)
            if key == 2:
                independent_finished.set()
            return key

        self.host.handle = handle
        sink = StringIO()
        self.host.serve([message("T", 0), message("t", 1), message("B", 2),
                         message("C", 3, "review"), message("D", 4)], sink)
        self.assertEqual([json.loads(line)["result"] for line in sink.getvalue().splitlines()], list(range(5)))
        self.assertEqual(trace, [2, 0, 1, 3, 4])

    def test_one_request_does_not_wait_for_the_next_or_eof(self):
        posted = Event()

        class Sink(StringIO):
            def flush(self):
                posted.set()
                super().flush()

        def incoming():
            yield message("A", 1)
            self.assertTrue(posted.wait(8))

        self.host.handle = lambda req: req["task"]
        sink = Sink()
        self.host.serve(incoming(), sink)
        self.assertEqual(json.loads(sink.getvalue())["result"], "A")

    def test_invalid_messages_and_denied_profile_keep_their_positions(self):
        from simple_pm.context import ContextRegistry

        profiles = {"p": dict(user="u", agent="agent", session="s", roles=["read"],
                              token="fixture", tasks=["A"], settings={})}
        host = Service(".", ContextRegistry(profiles))
        wrong = dict(task="B", action="status", token="fixture", operation_id="op", data={})
        lines = ["\n", "bad JSON\n", json.dumps(wrong) + "\n",
                 json.dumps(dict(wrong, task="A", token="bad")) + "\n"]
        sink = StringIO()
        host.serve(lines, sink)
        result = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual(len(result), 4)
        self.assertTrue(all(not row["ok"] for row in result))
        self.assertEqual([row["error"] for row in result[-2:]], ["PermissionError", "PermissionError"])
        self.assertNotIn("fixture", sink.getvalue())

    def test_broken_sink_drains_bounded_window(self):
        class Sink:
            def write(self, line):
                raise BrokenPipeError("synthetic disconnect")

        self.host.handle = lambda row: row["key"]
        with self.assertRaises(BrokenPipeError):
            self.host.serve((message("T", i) for i in range(40)), Sink())
