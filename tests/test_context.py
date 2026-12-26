"""Request identity and delayed credential selection."""

from base64 import b64encode
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from simple_pm.context import ContextRegistry, CredentialsUnavailable, validate_binding
from simple_pm.lifecycle import trusted_repositories
from simple_pm.service import Service
from simple_pm.transports import Transport


def profile(name):
    return dict(token="request-" + name, user=name, agent="agent-" + name,
                session="session-" + name, tasks=["T1"], roles=["planner", "read"],
                settings={"SIMPLE_PM_PLANE_USER": name, "SIMPLE_PM_PLANE_TOKEN": "plane-" + name,
                          "SIMPLE_PM_PLANE_URL": "https://plane.invalid",
                          "SIMPLE_PM_PLANE_PROJECT": "test", "SIMPLE_PM_PLANE_WORKSPACE": "workspace",
                          "SIMPLE_PM_GITEA_USER": name, "SIMPLE_PM_GITEA_TOKEN": "git-" + name,
                          "SIMPLE_PM_GITEA_URL": "https://git.invalid",
                          "SIMPLE_PM_GITEA_REPOSITORY": "test/project",
                          "SIMPLE_PM_GITEA_REMOTE": "https://git.invalid/test/project.git"})


class MessageContextTests(unittest.TestCase):
    def setUp(self):
        self.profiles = {name: profile(name) for name in ("alice", "bob")}
        self.registry = ContextRegistry(self.profiles)
        self.context = self.registry.authenticate("request-alice", "operation1", "T1")

    def test_gitea_rest_selects_one_explicit_scheme_for_checks_and_delivery(self):
        settings = self.profiles["alice"]["settings"]
        existing = self.context.binding("propose")
        expected = "Basic " + b64encode(b"alice:git-alice").decode("ascii")
        for mode, header in ((None, "token git-alice"), ("basic", expected)):
            if mode:
                settings["SIMPLE_PM_GITEA_AUTH"] = mode
            for repo in (trusted_repositories(settings)["test/project"], Transport(None, settings)._gitea()):
                self.assertEqual(repo.api.base, "https://git.invalid")
                self.assertEqual(repo.api.headers, {"Authorization": header})
        with self.assertRaises(CredentialsUnavailable):
            self.registry.resolve(existing)
        authorized = self.registry.authenticate("request-alice", "operation2", "T1").binding("propose")
        validate_binding(authorized, "T1")
        self.assertEqual(authorized["destination"]["SIMPLE_PM_GITEA_AUTH"], "basic")
        self.assertNotIn(expected.split()[1], json.dumps(authorized))
        self.assertNotIn("git-alice", json.dumps(authorized))

    def test_gitea_rest_rejects_unsafe_or_unknown_auth(self):
        for changes in ({"AUTH": "auto"}, {"AUTH": "basic", "URL": "http://git.invalid"},
                        {"AUTH": "basic", "USER": "a:b"}, {"AUTH": "basic", "USER": ""}):
            settings = dict(self.profiles["alice"]["settings"])
            settings.update({"SIMPLE_PM_GITEA_" + k: v for k, v in changes.items()})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                trusted_repositories(settings)

    def test_interleaved_profiles_and_restart(self):
        binding = self.context.binding("propose")
        validate_binding(binding, "T1")
        recorded = json.dumps(binding)
        for secret in ("request-alice", "plane-alice", "git-alice"):
            self.assertNotIn(secret, recorded)
            self.assertNotIn(secret, repr(self.context))
        other = self.registry.authenticate("request-bob", "operation2", "T1")
        self.assertEqual("git-bob", self.registry.resolve(other.binding())["SIMPLE_PM_GITEA_TOKEN"])
        self.profiles["alice"]["settings"]["SIMPLE_PM_GITEA_TOKEN"] = "rotated"
        restarted = ContextRegistry(deepcopy(self.profiles))
        self.assertEqual("rotated", restarted.resolve(json.loads(recorded))["SIMPLE_PM_GITEA_TOKEN"])

    def test_access_and_destination_change_block_original_only(self):
        binding = self.context.binding("propose")
        for changes in ({"enabled": False}, {"roles": ["read"]}, {"tasks": ["T2"]},
                        {"user": "bob"}, {"agent": "agent-bob"}, {"session": "other"}):
            with self.subTest(changes=changes):
                changed = deepcopy(self.profiles)
                changed["alice"].update(changes)
                registry = ContextRegistry(changed)
                with self.assertRaises(CredentialsUnavailable):
                    registry.resolve(binding)
                bob = registry.authenticate("request-bob", "another", "T1")
                self.assertEqual("plane-bob", registry.resolve(bob.binding())["SIMPLE_PM_PLANE_TOKEN"])
        self.profiles["alice"]["settings"]["SIMPLE_PM_PLANE_PROJECT"] = "elsewhere"
        with self.assertRaises(CredentialsUnavailable):
            self.registry.resolve(binding)

    def test_no_extra_fields_in_envelope(self):
        binding = self.context.binding("propose")
        with self.assertRaises(ValueError):
            validate_binding(binding, "T2")
        binding["destination"]["SIMPLE_PM_PLANE_TOKEN"] = "secret"
        with self.assertRaises(ValueError):
            validate_binding(binding, "T1")
        with self.assertRaises(PermissionError):
            self.context.authorize("review", self.context.actor, "T1")
        with self.assertRaises(PermissionError):
            self.context.authorize("propose", "agent-bob", "T1")
        with self.assertRaises(PermissionError):
            self.registry.authenticate("request-alice", "op", "T2")
        with self.assertRaises(PermissionError):
            self.registry.authenticate("wrong", "op", "T1")

    @patch("simple_pm.service._LocalStatus")
    def test_each_line_selects_its_own_context(self, flow):
        service = Service(Path.cwd(), self.registry)
        flow.return_value.read.side_effect = lambda context: {"agent": context.actor}
        message = dict(action="status", task="T1", token="request-alice", data={}, operation_id="A")
        inputs = [message, dict(message, token="bad-secret"),
                  dict(message, data={"actor": "agent-bob"}),
                  dict(message, action="review"),
                  dict(message, token="request-bob", operation_id="B")]
        sink = StringIO()
        service.serve(StringIO("".join(json.dumps(item) + "\n" for item in inputs)), sink)
        responses = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual([True, False, False, False, True], [row["ok"] for row in responses])
        self.assertEqual("agent-alice", responses[0]["result"]["agent"])
        self.assertEqual("agent-bob", responses[-1]["result"]["agent"])
        self.assertNotIn("bad-secret", sink.getvalue())
        self.assertEqual(1, flow.call_count)
        self.assertEqual(2, flow.return_value.read.call_count)
