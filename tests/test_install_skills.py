import importlib.util
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

spec = importlib.util.spec_from_file_location(
    "install_skills", Path(__file__).parents[1] / "scripts" / "install_skills.py"
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.destination = self.root / "skills"

    def test_preview_install_and_rollback(self):
        view = installer.install(installer.SOURCE, self.destination, preview=True)
        self.assertEqual(len(view["skills"]), 11)
        self.assertFalse(self.destination.exists())
        applied = installer.install(installer.SOURCE, self.destination, preview=False)
        receipt = Path(applied["rollback_receipt"])
        self.assertTrue(receipt.exists())
        self.assertEqual(len(installer.rollback(receipt, self.destination)["removed"]), 11)
        self.assertFalse(receipt.exists())

    def test_collision_keeps_original(self):
        existing = self.destination / "project-init" / "SKILL.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("Personal skill", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "project-init"):
            installer.install(installer.SOURCE, self.destination, preview=False)
        self.assertEqual(existing.read_text(encoding="utf-8"), "Personal skill")
        self.assertEqual(list(self.destination.iterdir()), [existing.parent])

    def test_edit_blocks_all_rollback_deletions(self):
        applied = installer.install(installer.SOURCE, self.destination, preview=False)
        receipt = Path(applied["rollback_receipt"])
        (self.destination / "task-executor" / "SKILL.md").write_text("Edited", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "task-executor"):
            installer.rollback(receipt, self.destination)
        self.assertTrue(receipt.exists())
        self.assertEqual(len(list(self.destination.iterdir())), 11)

    def test_identical_replacement_blocks_all_rollback_deletions(self):
        for name in ("", "task-executor"):
            with self.subTest(directory=name):
                destination = self.root / (name or "root") / "skills"
                applied = installer.install(installer.SOURCE, destination, preview=False)
                receipt = Path(applied["rollback_receipt"])
                directory = destination / name
                original = directory.rename(destination.parent / "original")
                shutil.copytree(original, directory)
                with self.assertRaisesRegex(ValueError, name or "Каталог установки"):
                    installer.rollback(receipt, destination)
                self.assertTrue(receipt.exists())
                for skill in applied["skills"]:
                    self.assertTrue((destination / skill / "SKILL.md").is_file())

    def test_legacy_receipt_requires_manual_rollback(self):
        applied = installer.install(installer.SOURCE, self.destination, preview=False)
        receipt = Path(applied["rollback_receipt"])
        record = json.loads(receipt.read_text(encoding="utf-8"))
        legacy = {key: record[key] for key in ("destination", "skills")}
        receipt.write_text(json.dumps(legacy), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "ручной откат"):
            installer.rollback(receipt, self.destination)
        self.assertTrue(receipt.exists())
        self.assertEqual(len(list(self.destination.iterdir())), 11)
