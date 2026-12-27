import json
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from simple_pm.core import fingerprint
from simple_pm.network import execute


class NetworkGuards(unittest.TestCase):
    def test_mcp_invalid_request_then_notification_then_ping(self):
        data = [{"jsonrpc": "2.0", "id": 1}, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"}]
        config = dict(PLANE_PROJECT=str(UUID(int=1)), PLANE_WORKSPACE="example", PLANE_TOKEN="mock",
                      PLANE_URL="https://plane.invalid", GITEA_REPOSITORY="example/project",
                      GITEA_URL="https://gitea.invalid", GITEA_TOKEN="mock")
        response = subprocess.run([sys.executable, "-m", "adapters.mcp"], check=True, capture_output=True,
                                  text=True, input="".join(json.dumps(row) + "\n" for row in data),
                                  env={**os.environ, **{"SIMPLE_PM_" + k: v for k, v in config.items()}})
        invalid, pong = map(json.loads, response.stdout.splitlines())
        self.assertEqual((invalid["id"], invalid["error"]["code"]), (1, -32600))
        self.assertEqual(pong, {"jsonrpc": "2.0", "id": 2, "result": {}})

    def setUp(self):
        self.revision = "a" * 40
        self.project = dict(repository={"approval_ref": "refs/heads/approved"}, default_mode="remote",
                            acceptance="confirmed_merge")
        self.task = dict(id="B", version="2", plan="P", plane_item=str(UUID(int=2)), depends_on=["A"])
        self.approval = dict(confirmation="P@2", approved_by="owner", plan="plan.json",
                             revision=self.revision, project_digest=fingerprint(self.project))
        self.plan = dict(id="P", version="2", tasks=["A", "B"],
                         task_digests={"A": "new", "B": fingerprint(self.task)})
        self.args = SimpleNamespace(action="start", approval="approval.json", task="task.json", actor="dev",
                                    request_id="start", revision=self.revision, run=None, recipient=None)
        self.refs = Mock()
        self.refs._git.return_value = f"{self.revision} refs/heads/approved"
        self.plane = Mock()
        self.plane.root = "/projects/demo/"
        self.state = "Approved / Ready"
        self.plane.list.return_value = [dict(id=name, name=name) for name in
                                        ("Approved / Ready", "In Progress", "Acceptance Review", "Done")]
        self.plane.api.request.side_effect = lambda method, path: (
            {"blocked_by": []} if path.endswith("relations/") else {"state": self.state})
        self.gitea = Mock()

    def act(self):
        with patch("simple_pm.network.os", SimpleNamespace(environ={"SIMPLE_PM_OWNER_ACTORS": "owner"})), patch(
                "simple_pm.network.document", side_effect=[self.approval, self.plan, self.task]):
            return execute(SimpleNamespace(project=self.project), self.refs, self.plane, self.gitea, self.args)

    def test_dependency_requires_exact_content(self):
        self.refs.read.side_effect = [(None, {}), ("old", dict(state="accepted", metadata={"task_digest": "old"}))]
        with self.assertRaisesRegex(ValueError, "changed after acceptance"):
            self.act()
        self.refs.transition.assert_not_called()

    def test_accepted_key_cannot_be_republished(self):
        self.args.action = "publish"
        self.refs.read.return_value = ("old", dict(state="accepted"))
        with self.assertRaisesRegex(ValueError, "accepted"):
            self.act()
        self.plane.links.assert_not_called()

    def test_different_pr_with_same_head_cannot_be_accepted(self):
        self.args.action = "accept"
        self.args.pr = 9
        self.state = "Acceptance Review"
        self.refs.read.return_value = ("old", dict(state="review", revision=self.revision,
                                                  metadata=dict(plan_revision=self.revision, pr=8,
                                                                checked_revision=self.revision)))
        with self.assertRaisesRegex(ValueError, "reviewed PR"):
            self.act()
        self.gitea.confirmed_merge.assert_not_called()
