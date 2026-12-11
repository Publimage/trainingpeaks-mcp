import unittest
from copy import deepcopy

from scripts.ironman_jobs.ironman_unified_changeset_engine import (
    OWNER, ChangeStop, SecurityDenied, WriteUncertain, digest,
)
from scripts.ironman_jobs.ironman_unified_library_strength_adapter import (
    ReviewedNativeStrengthInstructionsAdapter,
)


class NativeStrengthInstructionsTests(unittest.TestCase):
    def setUp(self):
        self.live = {
            "kind": "native_strength",
            "item": {
                "id": 20, "libraryId": 10, "title": "Fixture",
                "workoutLibraryItemType": "ActivityWorkoutTemplate",
                "workout": {"id": 30, "blocks": [], "instructions": "Original",
                            "lastUpdatedAt": "original timestamp"},
            },
        }
        self.writes = []
        self.adapter = ReviewedNativeStrengthInstructionsAdapter(
            read_item=lambda *_: self.live, write_instructions=self.write,
            lab_targets={(10, 20)},
        )
        self.change = {
            "kind": "library.workout.patch",
            "target": {"provider": "trainingpeaks", "owner_id": OWNER,
                       "container_kind": "workout_library", "container_id": 10,
                       "resource_id": 20},
        }

    def write(self, library_id, item_id, instructions):
        self.writes.append((library_id, item_id, instructions))
        self.live["item"]["workout"]["instructions"] = instructions
        self.live["item"]["workout"]["lastUpdatedAt"] = "new timestamp"
        return {"readback_verified": True}

    def prepare(self, instructions):
        before = self.adapter.read(self.change)
        desired = deepcopy(before)
        desired["workout"]["instructions"] = instructions
        return {**self.change, "before_sha256": digest(before),
                "after_sha256": digest(desired), "payload": {"desired": desired}}

    def test_apply_stale_replay_and_restore(self):
        original = self.adapter.read(self.change)
        apply = self.prepare("Temporary")
        self.adapter.apply(apply)
        self.assertEqual(digest(self.adapter.read(apply)), apply["after_sha256"])
        with self.assertRaisesRegex(ChangeStop, "REVIEW_HASH_DRIFT"):
            self.adapter.apply(apply)
        self.assertEqual(self.writes, [(10, 20, "Temporary")])
        self.adapter.apply(self.prepare("Original"))
        self.assertEqual(self.adapter.read(self.change), original)

    def test_scope_denied_before_reader(self):
        self.adapter.read_item = lambda *_: self.fail("Out-of-scope read")
        self.change["target"]["resource_id"] = 21
        with self.assertRaises(SecurityDenied):
            self.adapter.read(self.change)

    def test_unreviewed_fields_are_rejected(self):
        change = self.prepare("Temporary")
        change["payload"]["desired"]["title"] = "Unreviewed"
        change["after_sha256"] = digest(change["payload"]["desired"])
        with self.assertRaisesRegex(ChangeStop, "UNREVIEWED_FIELDS_CHANGED"):
            self.adapter.apply(change)
        self.assertEqual(self.writes, [])

    def test_concurrent_template_edit_stops_write(self):
        change = self.prepare("Temporary")
        self.live["item"]["workout"]["blocks"].append({"title": "Concurrent edit"})
        with self.assertRaisesRegex(ChangeStop, "UNREVIEWED_FIELDS_CHANGED"):
            self.adapter.apply(change)
        self.assertEqual(self.writes, [])

    def test_explicit_denial_is_distinct_from_uncertain_write(self):
        change = self.prepare("Temporary")
        for code, error in [("AUTH_OR_PERMISSION_DENIED", SecurityDenied),
                            ("AMBIGUOUS_WRITE", WriteUncertain)]:
            with self.subTest(code=code):
                self.adapter.write_instructions = lambda *_: {
                    "isError": True, "error_code": code,
                }
                with self.assertRaises(error):
                    self.adapter.apply(change)
