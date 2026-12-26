import json
from tempfile import TemporaryDirectory
from contextlib import nullcontext
from simple_pm.service import Service
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from adapters.http import ApiError
from adapters.plane import Plane
from simple_pm.context import ContextRegistry
from simple_pm.delivery import Delivery
from simple_pm.transports import Transport


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.item = str(UUID(int=2))
        self.items = []
        self.api = Mock()
        self.api.request.side_effect = self.request
        self.plane = Plane("https://plane.example", "w", UUID(int=1), "key", self.api)

    def request(self, method, path, body=None):
        if path.endswith("/states/"):
            return [{"name": "Draft / Planning", "id": "draft"}]
        if method == "POST":
            self.items.append(dict(body, id=self.item))
            raise TimeoutError("POST response lost")
        if path.endswith("/work-items/"):
            return [{"id": row["id"], "name": row["name"]} for row in self.items]
        return next(row for row in self.items if row["id"] in path)

    def test_lost_post_and_renamed_card_without_list_description(self):
        with self.assertRaises(TimeoutError):
            self.plane.resolve_task("T", "Draft / Planning")
        self.items[0]["name"] = "renamed"
        self.assertEqual(self.plane.resolve_task("T", "Draft / Planning"), self.item)
        self.assertEqual(len(self.items), 1)
        self.items[0]["description_html"] = "<p>Unrelated</p>"
        with self.assertRaises(ValueError):
            self.plane.resolve_task("T", "Draft / Planning", self.item)
        self.assertEqual(len(self.items), 1)

    def test_projection_preserves_user_data_and_escapes_plan(self):
        gitea = Mock()
        gitea.commit_link.return_value = "https://git.example/a"
        self.items = [dict(id=self.item, state="draft", description_html="<p>User</p>")]
        with (patch.object(self.plane, "list", return_value=[dict(id="draft", name="Draft / Planning",
                                                                  group="unstarted")]),
              patch.object(self.plane, "_patch", side_effect=lambda url, old, changes: old.update(changes) or old)
              as update):
            for _ in range(2):
                self.plane.sync(self.item, "Draft / Planning", gitea=gitea, revision="a" * 40,
                                summary=["<script>run()</script>"])
            update.assert_called_once()
        description = self.items[0]["description_html"]
        self.assertIn("<p>User</p>", description)
        self.assertIn("&lt;script&gt;", description)

    def test_managed_setup_does_not_create_missing_states(self):
        with patch.object(self.plane, "list", return_value=[]):
            with self.assertRaises(ValueError):
                self.plane.initialize(apply=True, labels_only=True)
        self.api.request.assert_not_called()

    def test_duplicate_marker_blocks_a_write(self):
        self.items = [{"name": "renamed", "description_html": "<p>[simple-pm:T]</p>",
                       "id": str(UUID(int=n))} for n in (1, 2)]
        with self.assertRaises(ValueError):
            self.plane.resolve_task("T", "Draft / Planning")
        self.assertTrue(all(call.args[0] == "GET" for call in self.api.request.call_args_list))


class ProfileDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.profiles = {p: dict(token="in-" + p, agent=p, user=p, session="run",
                                 tasks=["T"], roles=["developer"],
                                 settings={"SIMPLE_PM_PLANE_USER": p, "SIMPLE_PM_PLANE_TOKEN": "out-" + p})
                         for p in ("one", "two")}
        self.registry = ContextRegistry(self.profiles)
        self.events = []
        self.journal = Mock(task_id="T", remote=None)
        self.journal.events.side_effect = lambda: list(self.events)
        self.journal.head.return_value = "a" * 40

        def snapshot(head):
            self.assertEqual(head, self.journal.head.return_value)
            return list(self.events)

        self.journal._events.side_effect = snapshot
        self.journal.snapshot.side_effect = lambda: (self.journal.head(), list(self.events))
        self.journal.writing.side_effect = nullcontext
        self.journal.append.side_effect = self.append
        self.queue = Delivery(self.journal, resolver=self.registry.resolve)

    def append(self, kind, actor, data, **kwargs):
        event = dict(kind=kind, data=data)
        self.events.append(event)
        return event

    def enqueue(self, profile):
        context = self.registry.authenticate("in-" + profile, profile, "T")
        payload = dict(item=None, state="In Progress", expected_state="Approved / Ready")
        self.queue.enqueue("plane.sync", payload, profile, binding=context.binding())

    def test_bound_credentials_restart_revocation_and_recovery(self):
        self.enqueue("one")
        self.enqueue("two")
        self.profiles["one"]["enabled"] = False
        queue = Delivery(self.journal, resolver=self.registry.resolve)
        observed = []

        def send(transport, *args, **kwargs):
            observed.append(transport.settings["SIMPLE_PM_PLANE_TOKEN"])
            return {"item": "confirmed"}

        with patch.object(Transport, "send", send):
            for request in queue.pending():
                queue._send(request)
            self.assertEqual(observed, ["out-two"])
            denied, = queue.pending()
            self.assertEqual(denied["status"], "blocked")
            self.profiles["one"]["enabled"] = True
            self.assertTrue(queue._access_restored(denied))
            queue._send(queue.resume("one"))
        self.assertEqual(observed, ["out-two", "out-one"])
        self.assertNotIn("out-one", json.dumps(self.events))
        self.assertEqual(queue.pending(), [])

    def test_protected_git_destination_rejected_before_network(self):
        self.journal.remote = "origin"
        transport = Transport(self.journal, {"SIMPLE_PM_GITEA_APPROVAL_REF": "refs/heads/spm/locked"})
        with patch("simple_pm.transports._text") as network:
            for ref in ("refs/heads/main", "refs/heads/approved", "refs/heads/spm/locked"):
                with self.assertRaises(ValueError):
                    transport._push(ref, "a" * 40)
            network.assert_not_called()

    def test_managed_labels_and_plan_dependencies(self):
        self.events.append(dict(kind="plan.proposed", data={
            "plane_request": "new", "version": "v1", "criteria": {"c": {"expected": "yes", "check": "read"}},
            "points": {"a": {"title": "start", "depends_on": []}, "b": {"title": "end", "depends_on": ["a"]}}
        }))
        presentation = Transport(self.journal)._presentation("new", None)
        self.assertEqual(presentation["role"], "planner")
        self.assertIn("b. end (зависит от пунктов — a)", presentation["summary"])

    def test_old_pr_requires_a_later_verified_head_before_projection(self):
        gitea = Mock(repo="example/repo")
        gitea.pull.return_value = dict(head="c" * 40, url="https://git.example/example/repo/pulls/7")
        transport = Transport(self.journal, {"SIMPLE_PM_GITEA_TOKEN": "credential"})
        old = dict(plane_request="old", repository="example/repo", number=7, revision="a" * 40)
        self.events.append(dict(kind="pull.linked", data=old))
        with patch.object(transport, "_gitea", return_value=gitea):
            with self.assertRaises(ValueError):
                transport._presentation("old", gitea)
            self.events.append(dict(kind="pull.linked", data=dict(old, plane_request="new", revision="c" * 40)))
            previous = transport._presentation("old", gitea)
            self.assertNotIn("pull_url", previous)
            self.assertIn(old["revision"], previous["summary"][0])
            current = transport._presentation("new", gitea)
            self.assertEqual(current["pull_url"], gitea.pull.return_value["url"])

    def test_worker_publishes_confirmed_tail_once_under_original_profile(self):
        self.enqueue("one")
        self.queue._record("confirmed", "one", result={"item": "x"}, status="confirmed", next_at=None)
        self.journal.remote = "origin"
        with patch("simple_pm.delivery.git_session") as scope:
            self.queue._publish_confirmations(self.queue._requests())
            self.queue._publish_confirmations(self.queue._requests())
        scope.assert_called_once_with(self.journal, self.profiles["one"]["settings"])
        self.journal.sync.assert_called_once()

    def test_worker_recovers_intent_and_keeps_denial_across_two_passes(self):
        binding = self.registry.authenticate("in-one", "msg", "T").binding()
        intent = dict(operation="plane.sync", request_id="plane-msg", depends_on=[],
                      payload=dict(item=None, state="In Progress", expected_state="Approved / Ready"))
        self.events.append(dict(kind="point.completed", actor="one",
                                data=dict(materials_sha="a" * 40, binding=binding,
                                          delivery_intents=[intent], point="step", version=1)))
        stop = Mock()
        stop.is_set.side_effect = [False, False, False, False, True]
        with TemporaryDirectory() as root:
            self.journal.root = root
            with (patch("simple_pm.service.Journal", return_value=self.journal),
                  patch("simple_pm.delivery._text", return_value=root),
                  patch("simple_pm.lifecycle._text", return_value="a" * 40),
                  patch.object(Transport, "send", side_effect=ApiError(401)) as send):
                Service(root, self.registry).deliver(stop, 1)
        send.assert_called_once()
        blocked, = self.queue.pending()
        self.assertEqual((blocked["status"], blocked["binding"]), ("blocked", binding))

    def test_explicit_rebuild_replays_only_the_managed_projection(self):
        self.enqueue("one")
        result = dict(item=str(UUID(int=5)), projection="https://plane.example/project")
        self.queue._record("confirmed", "one", result=result, status="confirmed", next_at=None)
        self.assertEqual(self.queue.pending(), [])
        with self.assertRaises(ValueError):
            self.queue.rebuild_plane(str(UUID(int=6)))
        self.queue.rebuild_plane(result["item"])
        self.assertEqual([r["request_id"] for r in self.queue.pending()], ["one"])

    def test_403_waits_for_replacement_and_rejects_changed_destination(self):
        self.enqueue("one")
        with patch.object(Transport, "send", side_effect=ApiError(403)):
            self.queue._send(self.queue.pending()[0])
        blocked, = self.queue.pending()
        self.assertEqual(blocked["status"], "blocked")
        self.assertFalse(self.queue._access_restored(blocked))
        settings = self.profiles["one"]["settings"]
        settings["SIMPLE_PM_PLANE_TOKEN"] = "replacement"
        self.assertTrue(self.queue._access_restored(blocked))
        settings["SIMPLE_PM_PLANE_USER"] = "two"
        with self.assertRaises(PermissionError):
            self.queue.resume("one")
