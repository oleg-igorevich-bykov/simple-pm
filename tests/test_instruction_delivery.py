"""S8 replay a verified instruction after an already delivered acceptance."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from adapters.gitea import Gitea
from adapters.plane import Plane
from simple_pm.delivery import Delivery
from simple_pm.journal import Journal, _git
from simple_pm.materials import Materials
from simple_pm.transports import Transport


class InstructionDeliveryTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        _git(self.root, "init", "-b", "main")
        self.journal = Journal(self.root, "HOWTO")
        self.queue = Delivery(self.journal)
        self.card = str(UUID(int=4))
        self.settings = dict(SIMPLE_PM_PLANE_URL="https://plane.invalid", SIMPLE_PM_PLANE_WORKSPACE="workspace",
                             SIMPLE_PM_PLANE_PROJECT=str(UUID(int=5)), SIMPLE_PM_PLANE_TOKEN="api",
                             SIMPLE_PM_GITEA_URL="https://git.invalid", SIMPLE_PM_GITEA_REPOSITORY="demo/app")
        self.transport = Transport(self.journal, self.settings)
        self.plane = Plane("https://plane.invalid", "workspace", UUID(int=5), "", self)
        self.row = dict(state="done", labels=["user"], description_html="<p>Keep</p>")
        self.writes = []
        self.materials = Materials(self.root, self.journal.task_id)
        material = self.materials.write("v1/acceptance.json", "accepted", "acceptance")
        source = self.materials.path("v1/acceptance.json")
        self.journal.append("acceptance.decided", "owner", dict(
            version="v1", decision="accepted", automatic=False, role="owner", materials_sha=material,
            materials_path=source, plane_request="accept", plane_item=None), event_id="decision")
        self.queue.enqueue("plane.sync", dict(item=None, state="Done", expected_state="Acceptance Review",
                                              journal_revision=self.journal.head(), revision=material,
                                              materials_path=source), "accept")
        self.queue._record("confirmed", "accept", status="confirmed", next_at=None, result=dict(
            state="Done", item=self.card, projection="https://plane.invalid" + self.plane.root))
        document = b"# Verified manual"
        digest = sha256(document).hexdigest()
        relative = f"instructions/v1/{digest}.md"
        revision = self.materials.write(relative, document, "published")
        self.path = self.materials.path(relative)
        self.revision = revision
        self.journal.append("instruction.reviewed", "peer", dict(
            version="v1", draft_id="draft", sha256=digest, no_secrets=True), event_id="review")
        self.journal.append("instruction.published", "developer", dict(
            version="v1", materials_sha=revision, materials_path=self.path, sha256=digest,
            draft_id="draft", review_id="review"), event_id="published")
        self.journal.append("task.completed", "bot", dict(
            version="v1", acceptance="decision", instruction_sha=revision), event_id="closed")

    def request(self, method, path, body=None):
        if path.endswith("/states/"):
            return [{"name": "Done", "id": "done"}]
        self.assertEqual(path, self.plane.root + f"work-items/{self.card}/")
        if method == "PATCH":
            self.assertEqual(body.keys(), {"description_html"})
            self.writes.append(body)
            self.row.update(body)
        return self.row.copy()

    def test_restart_recovers_exact_link_without_replaying_acceptance(self):
        url = Gitea("https://git.invalid", "demo/app", "").commit_link(self.revision, self.path)
        with patch("simple_pm.transports.Plane", return_value=self.plane):
            queue = Delivery(self.journal, self.transport)
            sent, = queue.process()
            self.assertEqual((sent["status"], sent["operation"]), ("confirmed", "plane.instruction"))
            self.assertEqual(sent["depends_on"], ["accept"])
            self.assertEqual(sent["result"]["url"], url)
            self.assertEqual(Delivery(self.journal, self.transport).process(), [])
            self.transport.send("plane.instruction", sent["payload"], sent["request_id"])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.row["description_html"].count(url), 1)
        self.assertIn("<p>Keep</p>", self.row["description_html"])
        self.assertEqual((self.row["state"], self.row["labels"]), ("done", ["user"]))

    def test_state_conflict_blocks_link_and_forged_path_is_rejected(self):
        self.row["state"] = "opened"
        with patch("simple_pm.transports.Plane", return_value=self.plane):
            blocked, = Delivery(self.journal, self.transport).process()
            self.assertEqual(blocked["status"], "blocked")
            forged = dict(blocked["payload"], materials_path="tasks/other/doc.md")
            with self.assertRaises(ValueError):
                self.transport.send("plane.instruction", forged, blocked["request_id"])
        self.assertEqual(self.writes, [])
