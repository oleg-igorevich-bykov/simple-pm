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
        self.version = "v2"

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        for item in (A, B):
            if path == self.client.root + f"work-items/{item}/":
                self.assertEqual(method, "GET")
                return dict(id=item, project=self.projects[item])
            expected = f"/api/v2/workspaces/demo/projects/{PROJECT}/work-items/{item}/dependencies/"
            if self.version == "v1":
                expected = self.client.root + f"work-items/{item}/relations/"
            if path != expected:
                continue
            if method == "GET":
                return self.rows[item]
            if self.version == "v1":
                self.assertEqual((method, item), ("POST", A))
                self.assertEqual(body, {"relation_type": "blocking", "issues": [B]})
            else:
                self.assertEqual((method, item), ("POST", B))
                self.assertEqual(body, {"relation_type": "blocked_by", "work_item_ids": [A]})
            if not self.ignore:
                for source, field, target in ((A, "blocking", B), (B, "blocked_by", A)):
                    edge = dict(issue_id=target, project_id=PROJECT) if self.version == "v1" else target
                    self.rows[source][field].append(edge)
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


    def test_explicit_v1_create_after_timeout_and_retry(self):
        self.version = "v1"
        self.assertFalse(ensure_blocked_by(self.client, A, B, api_version="v1")["confirmed"])
        self.assertEqual(self.writes(), 0)
        self.failure = TimeoutError()
        self.assertTrue(ensure_blocked_by(self.client, A, B, apply=True, api_version="v1")["reconciled"])
        self.assertTrue(ensure_blocked_by(self.client, A, B, apply=True, api_version="v1")["confirmed"])
        self.assertEqual(self.writes(), 1)
        self.assertFalse(any("/api/v2/" in path for _, path, _ in self.calls))

    def test_v1_self_reverse_conflict_and_project_checks(self):
        self.version = "v1"
        self.rows[B]["blocking"] = [dict(issue_id=A, project_id=PROJECT)]
        self.rows[A]["blocked_by"] = [dict(issue_id=B, project_id=PROJECT)]
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True, api_version="v1")
        self.rows[A] = dict(blocking=[dict(issue_id=B, project_id=OTHER)], blocked_by=[])
        self.rows[B] = dict(blocking=[], blocked_by=[dict(issue_id=A, project_id=PROJECT)])
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True, api_version="v1")
        self.rows[A]["blocking"] = []
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True, api_version="v1")
        self.projects[B] = OTHER
        with self.assertRaises(DependencyConflict):
            ensure_blocked_by(self.client, A, B, apply=True, api_version="v1")
        self.assertEqual(self.writes(), 0)

    def test_v1_unavailable_stays_on_v1(self):
        self.version = "v1"
        self.ignore = True
        self.failure = ApiError(405)
        with self.assertRaisesRegex(DependencyUnavailable, "v1"):
            ensure_blocked_by(self.client, A, B, apply=True, api_version="v1")
        self.assertEqual(self.writes(), 1)
        self.assertFalse(any("/api/v2/" in path for _, path, _ in self.calls))
