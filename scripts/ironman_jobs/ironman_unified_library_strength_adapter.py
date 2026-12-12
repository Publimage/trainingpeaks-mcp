"""Reviewed native Strength library instruction edits for ChangeSet V1.

The worker host supplies the existing reader and writer and independently
authorizes the LAB target. This module installs no writer or transport.
"""
from __future__ import annotations

from copy import deepcopy

from scripts.ironman_jobs.ironman_unified_changeset_engine import (
    ChangeStop, OWNER, SecurityDenied, WriteUncertain, digest, need,
)


def _matches_provider_id(value, expected: int) -> bool:
    # Native library responses can encode the same numeric ID as a string.
    return (type(value) is int and value == expected
            or type(value) is str and value == str(expected))


class ReviewedNativeStrengthInstructionsAdapter:
    def __init__(self, *, read_item, write_instructions=None, lab_targets=()):
        self.read_item = read_item
        self.write_instructions = write_instructions
        self.lab_targets = frozenset(lab_targets)

    def _ids(self, change):
        target = change.get("target", {})
        library_id = target.get("container_id")
        item_id = target.get("resource_id")
        if (
            change.get("kind") != "library.workout.patch"
            or target.get("provider") != "trainingpeaks"
            or target.get("owner_id") != OWNER
            or target.get("container_kind") != "workout_library"
            or type(library_id) is not int
            or type(item_id) is not int
            or (library_id, item_id) not in self.lab_targets
        ):
            raise SecurityDenied("NATIVE_STRENGTH_LAB_SCOPE_REQUIRED")
        return library_id, item_id

    def read(self, change):
        library_id, item_id = self._ids(change)
        observed = self.read_item(library_id, item_id)
        self._check_denial(observed)
        item = (observed.get("item") if isinstance(observed, dict)
                and observed.get("kind") == "native_strength" else None)
        need(isinstance(item, dict) and _matches_provider_id(item.get("id"), item_id)
             and _matches_provider_id(item.get("libraryId"), library_id)
             and item.get("workoutLibraryItemType") == "ActivityWorkoutTemplate",
             "NATIVE_STRENGTH_ITEM_IDENTITY")
        workout = item.get("workout")
        need(isinstance(workout, dict) and isinstance(workout.get("blocks"), list)
             and workout.get("calendarId") is None
             and workout.get("prescribedDate") is None
             and isinstance(workout.get("instructions"), str),
             "NATIVE_STRENGTH_ITEM_SHAPE")
        snapshot = deepcopy(item)
        # TrainingPeaks updates this timestamp on each successful save.
        snapshot["workout"].pop("lastUpdatedAt", None)
        return snapshot

    def validate(self, change, current):
        self._ids(change)
        payload = change.get("payload")
        need(isinstance(payload, dict) and set(payload) == {"desired"}
             and isinstance(payload["desired"], dict), "NATIVE_STRENGTH_PAYLOAD")
        desired = payload["desired"]
        desired_workout = desired.get("workout")
        need(isinstance(desired_workout, dict)
             and isinstance(desired_workout.get("instructions"), str)
             and bool(desired_workout["instructions"].strip()),
             "NATIVE_STRENGTH_INSTRUCTIONS_REQUIRED")
        expected = deepcopy(current)
        expected["workout"]["instructions"] = desired_workout["instructions"]
        need(expected == desired, "NATIVE_STRENGTH_UNREVIEWED_FIELDS_CHANGED")
        need(digest(current) == change.get("before_sha256")
             and digest(desired) == change.get("after_sha256"),
             "NATIVE_STRENGTH_REVIEW_HASH_DRIFT")

    def apply(self, change):
        if self.write_instructions is None:
            raise SecurityDenied("NATIVE_STRENGTH_WRITER_NOT_ACTIVATED")
        library_id, item_id = self._ids(change)
        current = self.read(change)
        self.validate(change, current)
        instructions = change["payload"]["desired"]["workout"]["instructions"]
        if current["workout"]["instructions"] == instructions:
            raise ChangeStop("NATIVE_STRENGTH_NO_CHANGE")
        result = self.write_instructions(library_id, item_id, instructions)
        self._check_denial(result)
        if not isinstance(result, dict) or result.get("isError"):
            # The engine reconciles against the provider snapshot before any retry.
            raise WriteUncertain("NATIVE_STRENGTH_WRITE_UNVERIFIED")

    @staticmethod
    def _check_denial(result):
        if isinstance(result, dict) and result.get("error_code") in {
            "AUTH_OR_PERMISSION_DENIED", "FORBIDDEN_OR_NOT_FOUND", "FORBIDDEN",
        }:
            raise SecurityDenied("NATIVE_STRENGTH_PROVIDER_DENIED")
