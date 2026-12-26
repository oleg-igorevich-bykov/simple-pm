"""P2 uses two existing owned synthetic cards and an isolated API double."""
from uuid import UUID
import unittest

from adapters.http import ApiError
from adapters.plane import Plane
from adapters.plane.dependencies import DependencyConflict, DependencyUnavailable, ensure_blocked_by


PROJECT, A, B, OTHER = (str(UUID(int=n)) for n in range(1, 5))


class DependenciesTest(unittest.TestCase):
    def setUp(self):
        self.client = Plane("https://plane.invalid", "demo", PROJECT, "fixture", api=self)
        self.rows = {A: dict(blocking=[], blocked_by=[]), B: dict(blocking=[], blocked_by=[])}
        self.projects = {A: PROJECT, B: PROJECT}
        self.calls = []
        self.failure = None
        self.ignore = False

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        for item in (A, B):
            if path == self.client.root + f"work-items/{item}/":
                self.assertEqual(method, "GET")
                return dict(id=item, project=self.projects[item])
            expected = f"/api/v2/workspaces/demo/projects/{PROJECT}/work-items/{item}/dependencies/"
            if path != expected:
                continue
            if method == "GET":
                return self.rows[item]
            self.assertEqual((method, item), ("POST", B))
            self.assertEqual(body, {"relation_type": "blocked_by", "work_item_ids": [A]})
            if not self.ignore:
                self.rows[A]["blocking"].append(B)
                self.rows[B]["blocked_by"].append(A)
            if self.failure:
                raise self.failure
            return {}
        self.fail("Unexpected path")

    def writes(self):
        return sum(method == "POST" for method, _, _ in self.calls)

    def test_read_only_then_create_and_repeat(self):
        self.assertFalse(ensure_blocked_by(self.client, A, B)["confirmed"])
        self.assertEqual(self.writes(), 0)
        self.calls.clear()
        self.assertTrue(ensure_blocked_by(self.client, A, B, apply=True)["created"])
        self.assertEqual([m for m, _, _ in self.calls], ["GET"] * 4 + ["POST", "GET", "GET"])
        self.assertFalse(ensure_blocked_by(self.client, A, B, apply=True)["created"])
        self.assertEqual(self.writes(), 1)

    def test_reverse_partial_and_cross_project_fail_closed(self):
        with self.assertRaises(ValueError):
            ensure_blocked_by(self.client, B, B, apply=True)
        self.projects[B] = OTHER
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True)
        self.projects[B] = PROJECT
        self.rows[A]["blocked_by"] = [B]
        self.rows[B]["blocking"] = [A]
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True)
        self.rows[A] = dict(blocking=[B], blocked_by=[])
        self.rows[B] = dict(blocking=[], blocked_by=[])
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True)
        self.assertEqual(self.writes(), 0)

    def test_unavailable_api_does_not_trigger_an_alternate_write(self):
        self.rows[A] = None
        with self.assertRaises(DependencyUnavailable):
            ensure_blocked_by(self.client, A, B, apply=True)
        self.assertEqual(self.writes(), 0)
        self.rows[A] = dict(blocking=[], blocked_by=[])
        self.ignore = True
        self.failure = ApiError(405)
        with self.assertRaisesRegex(DependencyUnavailable, "405"):
            ensure_blocked_by(self.client, A, B, apply=True)
        self.assertEqual(self.writes(), 1)

    def test_lost_response_reconciles_both_sides(self):
        self.failure = TimeoutError()
        self.assertTrue(ensure_blocked_by(self.client, A, B, apply=True)["reconciled"])
        self.assertTrue(ensure_blocked_by(self.client, A, B, apply=True)["confirmed"])
        self.assertEqual(self.writes(), 1)

    def test_success_reply_without_actual_link_is_insufficient(self):
        self.ignore = True
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True)
        self.assertEqual(self.writes(), 1)
