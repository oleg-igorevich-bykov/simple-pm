from base64 import b64decode
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from simple_pm.instructions import Instructions
from simple_pm.journal import Journal, _git, _text
from simple_pm.lifecycle import Lifecycle


class InstructionsTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        subprocess.check_output(["git", "init", "-b", "main", str(self.root)])
        journal = Journal(self.root, "DOC1")
        roles = {"planner": ["planner"], "dev": ["developer", "reviewer"],
                 "peer": ["reviewer"], "qa": ["tester"], "owner": ["owner"],
                 "bot": ["automation"]}
        self.steps = []
        self.service = Instructions(journal, roles)
        self.flow = Lifecycle(journal, roles)
        self.flow.apply("propose", "planner", version="1", instruction_required=True,
                        criteria={"C": {"check": "Open the page", "expected": "Visible", "evidence": "report"}},
                        points={"P": {"code": False, "criteria": ["C"], "title": "Document", "depends_on": []}})
        self.flow.apply("review", "peer", version="1", decision="approved", reason="covered")
        result = self.flow.apply("complete", "dev", point="P", result="ready",
                                 next_step="QA", evidence="report")
        self.revision = result["data"]["revision"]
        self.report()

    def report(self, actual="Visible"):
        event = self.flow.apply("report", "qa", revision=self.revision,
                                results={"C": {"state": "passed", "actual": actual, "evidence": "report"}})
        self.steps = [{"report_id": event["event_id"], "criterion": "C"}]

    def test_instruction_uses_the_accepted_pull_revision(self):
        journal = Journal(self.root, "DOC2")
        _git(self.root, "switch", "-c", "spm/docs")
        _git(self.root, "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Code result")
        revision = _text(self.root, "rev-parse", "HEAD")

        class Repo:
            def _pull_record(self, number):
                return {"number": number, "head": {"sha": revision}, "state": "open",
                        "base": {"ref": "main", "repo": {"full_name": "demo/app"}}}

        repos = {"demo/app": Repo()}
        flow = Lifecycle(journal, self.flow.permissions, repositories=repos)
        flow.apply("propose", "planner", version="plan-1", instruction_required=True,
                   criteria={"C": dict(check="Sum", expected="3", evidence="report")},
                   points={"P": dict(code=True, title="Sum", criteria=["C"], depends_on=[])},
                   pulls={"app": dict(repository="demo/app", base="main", points=["P"])})
        flow.apply("review", "peer", version="plan-1", decision="approved", reason="covered")
        flow.apply("complete", "dev", point="P", branch="spm/docs", revision=revision,
                   result="Ready", next_step="QA")
        flow.apply("link", "dev", pull="app", number=1, revision=revision, environment="fixture",
                   commands=["sum"], constraints="isolated", evidence="report")
        result = flow.apply("report", "qa", pull="app", revision=revision,
                            results={"C": dict(state="passed", actual="3", evidence="report")})
        flow.apply("accept", "bot")
        service = Instructions(journal, self.flow.permissions, repos)
        draft = service.prepare("dev", "v1", [{"report_id": result["event_id"], "criterion": "C"}])
        args = draft["event_id"], draft["data"]["sha256"]
        service.review("peer", *args, {}, True, "verified")
        published = service.publish("dev", *args)["data"]
        self.assertEqual(flow.apply("close", "bot")["data"]["instruction_sha"], published["materials_sha"])

    def test_publish_and_close_with_fresh_verification(self):
        draft = self.service.prepare("dev", "v1", self.steps, vanessa=True)
        args = draft["event_id"], draft["data"]["sha256"]
        with self.assertRaises(ValueError):
            self.service.review("dev", *args, {}, True, "self")
        self.service.review("peer", *args, {}, True, "checked")
        self.service.publish("dev", *args)
        self.service.interface("dev", "v2")
        with self.assertRaises(ValueError):
            self.service.publish("dev", *args)
        with self.assertRaises(ValueError):
            self.service.prepare("dev", "v2", self.steps)
        self.report()
        self.flow.apply("accept", "bot")
        with self.assertRaises(ValueError):
            self.flow.apply("close", "bot")
        draft = self.service.prepare("dev", "v2", self.steps)
        args = draft["event_id"], draft["data"]["sha256"]
        self.service.review("peer", *args, {}, True, "checked")
        published = self.service.publish("dev", *args)["data"]
        body = self.service.materials.read(published["materials_sha"], published["materials_path"].split("/", 2)[2])
        self.assertIn(b"Open the page", body)
        self.assertIn(self.revision.encode(), body)
        self.assertEqual(self.flow.apply("close", "bot")["data"]["instruction_sha"], published["materials_sha"])

    def test_reject_unverified_steps_secrets_and_escaping_paths(self):
        for extra in ({"image": "../secret.png"}, {"image": str(self.root / "shot.png")},
                      {"criterion": "missing"}, {"report_id": "stale"}, {"text": "unverified"}):
            with self.subTest(extra=extra), self.assertRaises((ValueError, OSError)):
                self.service.prepare("dev", "v1", [{**self.steps[0], **extra}])
        before = self.flow.journal.head()
        with self.assertRaisesRegex(ValueError, "secret"):
            self.report("token=private")
        self.assertEqual(self.flow.journal.head(), before)

    def test_image_requires_permission_review_and_unchanged_content(self):
        shot = self.root / "shot.png"
        shot.write_bytes(b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
        self.steps[0]["image"] = shot.name
        draft = self.service.prepare("dev", "v1", self.steps, vanessa=True)
        args = draft["event_id"], draft["data"]["sha256"]
        images = draft["data"]["images"]
        with self.assertRaises(ValueError):
            self.service.review("peer", *args, images, False, "uncertain")
        with self.assertRaises(ValueError):
            self.service.review("peer", *args, {"shot.png": "0" * 64}, True, "mismatch")
        self.service.review("peer", *args, images, True, "visual inspection")
        with self.assertRaises(ValueError):
            self.service.publish("dev", *args)
        self.service.permit("owner", *args, images, True)
        original = shot.read_bytes()
        shot.write_bytes(original[:24] + b"x" + original[25:])
        with self.assertRaises(ValueError):
            self.service.publish("dev", *args)
        shot.write_bytes(original)
        self.service.publish("dev", *args)
