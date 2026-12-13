from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
import json
import os
import subprocess

from adapters.gitea import RunRef
from simple_pm.core import Workflow, fingerprint
from simple_pm.network import execute, run


class NetworkTest(TestCase):
    def test_two_checkouts_and_passed_review(self):
        self.check_network("distributed", False)

    def test_remote_self_check_requires_explicit_permission(self):
        for permission in (False, True):
            with self.subTest(permission=permission):
                self.check_network("remote", permission)

    def check_network(self, mode, self_check):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            remote, first, second = [directory / name for name in ("remote", "first", "second")]
            fixture_env = {key: value for key, value in os.environ.items()
                           if not key.upper().startswith("GIT_CONFIG_")}
            fixture_env["SIMPLE_PM_OWNER_ACTORS"] = "owner"

            def git(root, *args):
                result = subprocess.run(["git", "-C", str(root), *args], text=True,
                                        capture_output=True, errors="replace", env=fixture_env)
                if result.returncode:
                    self.fail(f"Fixture Git {args[0]} failed ({result.returncode}): {result.stderr}")
                return result.stdout.strip()

            git(directory, "init", "--bare", str(remote))
            git(directory, "clone", str(remote), str(first))
            git(first, "switch", "-c", "approved")
            issue, project = str(uuid4()), str(uuid4())
            config = dict(id="DEMO", profile="generic", default_mode=mode, remote_self_check=self_check,
                          tracker={"project": project}, repository={"approval_ref": "refs/heads/approved"})
            task = dict(id="DEMO-1", plan="DEMO", version="1", plane_item=issue)
            plan = dict(id="DEMO", version="1", tasks=[task["id"]],
                        task_digests={task["id"]: fingerprint(task)})

            def write(path, value):
                (first / path).write_text(json.dumps(value), encoding="utf-8")

            def commit():
                git(first, "add", ".")
                git(first, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-m", "Fixture")
                return git(first, "rev-parse", "HEAD")

            (first / ".agents").mkdir()
            write(".agents/project.yaml", config)
            write("task.json", task)
            write("plan.json", plan)
            approved = commit()
            write("approval.json", dict(confirmation="DEMO@1", revision=approved,
                                         plan="plan.json", project_digest=fingerprint(config), approved_by="owner"))
            write("handoff.json", dict(summary="Ready", next_step="Verify"))
            write("failed.json", dict(reviewer="qa", verified_revision=approved, passed="false"))
            write("result.json", dict(reviewer="qa", verified_revision=approved, passed=True))
            write("self.json", dict(reviewer="dev", verified_revision=approved, passed=True))
            materials = commit()
            git(first, "push", "origin", "approved")
            git(directory, "clone", "-b", "approved", str(remote), str(second))

            class Tracker:
                root = f"/projects/{project}/"
                api = None
                current = "Draft / Planning"
                fail_next = False

                def list(self, resource):
                    return [dict(id=name, name=name) for name in
                            ("Draft / Planning", "Approved / Ready", "In Progress", "Acceptance Review",
                             "Done", "Needs Clarification")]

                def request(self, method, path):
                    return {"blocked_by": []} if path.endswith("relations/") else {"state": self.current}

                def sync(self, item, state, **kwargs):
                    if self.fail_next:
                        self.fail_next = False
                        raise ValueError("Synthetic sync failure")
                    self.current = state

                def links(self, *args):
                    pass

            tracker = Tracker()
            tracker.api = tracker

            def act(checkout, action, actor, request_id, revision, **kwargs):
                refs = RunRef(checkout, "https://git.example.invalid/demo")
                refs.remote = str(remote)
                args = dict(action=action, actor=actor, request_id=request_id, revision=revision,
                            approval="approval.json", task="task.json", run=None, recipient=None)
                args.update(kwargs)
                with patch.dict(os.environ, fixture_env, clear=True):
                    return execute(Workflow(checkout), refs, tracker, None, SimpleNamespace(**args))

            act(first, "publish", "owner", "publish1", approved)
            self.assertEqual(tracker.current, "Approved / Ready")
            tracker.fail_next = True
            with self.assertRaisesRegex(ValueError, "Synthetic sync"):
                act(first, "start", "dev", "run1", approved)
            act(first, "start", "dev", "run1", approved)
            if mode == "remote":
                options = dict(run="run1", result="self.json", checked_revision=approved)
                if self_check:
                    reviewed = act(first, "finish", "dev", "self1", materials, **options)
                    self.assertEqual(reviewed["metadata"]["verification"], "self")
                    self.assertEqual(act(first, "finish", "dev", "self1", materials, **options), reviewed)
                else:
                    with self.assertRaisesRegex(ValueError, "Independent verification"):
                        act(first, "finish", "dev", "self1", materials, **options)
                    act(first, "stop", "dev", "stop1", materials, run="run1")
                    self.assertEqual(tracker.current, "Needs Clarification")
                return
            with self.assertRaisesRegex(ValueError, "cannot|already|active|in progress|permit"):
                act(second, "start", "qa", "unexpected", materials)
            act(first, "transfer", "dev", "transfer1", materials, run="run1",
                recipient="qa", result="handoff.json")
            act(second, "start", "qa", "run2", materials, role="tester")
            with self.assertRaisesRegex(ValueError, "Passing verification"):
                act(second, "finish", "qa", "finish1", materials, run="run2",
                    result="failed.json", checked_revision=approved)
            act(second, "finish", "qa", "finish2", materials, run="run2",
                result="result.json", checked_revision=approved)
            self.assertEqual(tracker.current, "Acceptance Review")
            tracker.current = "In Progress"
            act(second, "return", "owner", "return1", materials)
            self.assertEqual(tracker.current, "In Progress")
            self.assertFalse((second / ".agents/workflow.sqlite3").exists())

    def test_untrusted_connection_rejected_before_network(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".agents").mkdir()
            (root / ".agents/project.yaml").write_text(
                """id: CSV
profile: generic
tracker: {url: 'https://tracker.example.invalid', workspace: demo, project: demo}
repository: {url: 'https://git.example.invalid/demo/demo', api_url: 'https://git.example.invalid', repository: demo/demo, approval_ref: refs/heads/approved}
""", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "trusted connection settings"):
                run(SimpleNamespace(root=root))
