"""MCP Server implementation for TrainingPeaks."""

import asyncio
import json
import logging
import os
import sys
from typing import Any

from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListResourcesResult,
    ListToolsResult,
    PaginatedRequestParams,
    ReadResourceRequestParams,
    ReadResourceResult,
    Resource,
    TextContent,
    TextResourceContents,
    Tool,
    ToolAnnotations,
)

from tp_mcp import __version__, apps
from tp_mcp.auth import get_credential, validate_auth
from tp_mcp.client.context import athlete_override
from tp_mcp.private_bridge import maybe_start_private_bridge
from tp_mcp.tools import (
    tp_add_athletes_to_group,
    tp_add_note_comment,
    tp_add_workout_comment,
    tp_analyze_workout,
    tp_add_training_plan_library_workout,
    tp_batch_add_training_plan_library_workouts,
    tp_add_training_plan_note,
    tp_attach_native_note_pdf,
    tp_apply_training_plan,
    tp_copy_training_plan_to_athlete,
    tp_auth_status,
    tp_create_training_plan,
    tp_delete_training_plan_other,
    tp_copy_workout,
    tp_create_availability,
    tp_create_equipment,
    tp_create_event,
    tp_create_group,
    tp_create_library,
    tp_create_library_item,
    tp_create_note,
    tp_batch_add_intermediate_strength,
    tp_batch_add_beginner_strength,
    tp_batch_delete_beginner_classic_strength,
    tp_create_strength_plan_lab_probe,
    tp_create_strength_workout,
    tp_create_workout,
    tp_create_zones,
    tp_delete_availability,
    tp_delete_equipment,
    tp_delete_event,
    tp_delete_group,
    tp_delete_library,
    tp_delete_note,
    tp_delete_strength_workout,
    tp_delete_workout,
    tp_delete_workout_file,
    tp_download_workout_file,
    tp_get_athlete_settings,
    tp_get_atp,
    tp_get_availability,
    tp_get_coaching_radar,
    tp_publish_public_asset,
    tp_get_equipment,
    tp_get_events,
    tp_get_fitness,
    tp_get_focus_event,
    tp_get_libraries,
    tp_get_library_item,
    tp_get_library_items,
    tp_ironman_operator,
    tp_get_ironman_publisher_status,
    tp_list_plan_folders,
    tp_copy_training_plan,
    tp_create_plan_folder,
    tp_delete_training_plan,
    tp_copy_library_items,
    tp_delete_library_items,
    tp_rename_library,
    tp_rename_plan_folder,
    tp_move_training_plans,
    tp_rename_training_plan,
    tp_move_athletes_between_groups,
    tp_move_library_items,
    tp_sync_intermediate_native_notes,
    tp_get_metrics,
    tp_get_next_event,
    tp_get_note,
    tp_get_note_comments,
    tp_get_nutrition,
    tp_get_peaks,
    tp_get_pool_length_settings,
    tp_get_profile,
    tp_get_strength_summary,
    tp_get_strength_workout,
    tp_get_strength_workouts,
    tp_get_training_plan,
    tp_get_training_plan_notes,
    tp_get_training_plan_workouts,
    tp_get_weekly_summary,
    tp_get_workout,
    tp_get_workout_comments,
    tp_get_workout_fit_data,
    tp_get_workout_note,
    tp_get_workout_prs,
    tp_get_workout_types,
    tp_get_workouts,
    tp_get_zone_methods,
    tp_list_athletes,
    tp_list_athletes_in_group,
    tp_list_groups,
    tp_list_notes,
    tp_list_training_plans,
    tp_log_metrics,
    tp_pair_workout,
    tp_refresh_auth,
    tp_remove_athletes_from_group,
    tp_rename_group,
    tp_reorder_workouts,
    tp_schedule_library_workout,
    tp_save_custom_exercise,
    tp_search_exercises,
    tp_set_workout_note,
    tp_unpair_workout,
    tp_update_equipment,
    tp_update_event,
    tp_update_ftp,
    tp_update_hr_zones,
    tp_update_library_item,
    tp_update_note,
    tp_update_nutrition,
    tp_update_speed_zones,
    tp_update_strength_workout,
    tp_update_workout,
    tp_upload_workout_file,
    tp_validate_structure,
)
from tp_mcp.tools.classic_visibility import set_classic_visibility
from tp_mcp.tools.zone_restore import tp_restore_zone_set
from tp_mcp.tools.zone_lifecycle import tp_get_zone_snapshot, tp_manage_zone_set
from tp_mcp.tools.test_threshold import tp_find_threshold_tests, tp_propose_test_threshold
from tp_mcp.tools.events import EVENT_TYPES
from tp_mcp.tools.plan_athlete_revision import tp_revise_transferred_classic_workouts
from tp_mcp.tools.plan_library_revision import tp_revise_training_plan_library_workouts
from tp_mcp.tools.workouts import SPORT_TYPE_MAP

# Configure logging to stderr (stdout is used for MCP protocol)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("tp-mcp")

# The Server instance is constructed at the bottom of this module - SDK v2
# takes handlers as constructor parameters, so they must exist first.

STRUCTURE_DESCRIPTION = (
    "Interval structure as a JSON object or string."
    ' Format: {"steps": [...], "primaryIntensityMetric":'
    ' "percentOfFtp"|"percentOfThresholdHr"|"percentOfThresholdPace"}.'
    " Each step is either a single interval or a repetition block."
    ' SINGLE STEP: {"name": "Endurance", "duration_seconds": 1200,'
    ' "intensity_min": 65, "intensity_max": 75,'
    ' "intensityClass": "active"}.'
    ' REPETITION BLOCK: {"type": "repetition", "reps": 5, "steps": ['
    '{"name": "VO2max", "duration_seconds": 180,'
    ' "intensity_min": 106, "intensity_max": 120,'
    ' "intensityClass": "active"},'
    ' {"name": "Spin", "duration_seconds": 180,'
    ' "intensity_min": 40, "intensity_max": 50,'
    ' "intensityClass": "rest"}]}.'
    " FOR MULTIPLE SETS separated by longer recovery, alternate"
    " repetition blocks with single rest steps:"
    ' [{"type": "repetition", "reps": 4, "steps": [...]},'
    ' {"name": "Block Recovery", "duration_seconds": 600,'
    ' "intensity_min": 45, "intensity_max": 55,'
    ' "intensityClass": "rest"},'
    ' {"type": "repetition", "reps": 4, "steps": [...]}].'
    " intensityClass values: warmUp, active (work intervals),"
    " rest (all recovery), coolDown, other."
    " Intensity values are % of threshold (FTP/HR/pace)."
    " Optional per-step: cadence_min, cadence_max (rpm)."
)
RAW_STRUCTURE_DESCRIPTION = (
    "Native TrainingPeaks structured workout payload in builder format. "
    "Use this only when you already have a TP structure object with keys like "
    "structure, polyline, primaryLengthMetric, primaryIntensityMetric, and "
    "primaryIntensityTargetOrRange."
)
WORKOUT_FEELING_DESCRIPTION = "TrainingPeaks feeling value (0-10)."
WORKOUT_RPE_DESCRIPTION = "Rating of perceived exertion (RPE), 0-10."


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------
TOOLS = [
    # --- Auth & Profile ---
    Tool(
        name="tp_auth_status",
        description="Check auth status. Use only when other tools return auth errors.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_profile",
        description="Get athlete profile. Rarely needed - other tools work without it.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_refresh_auth",
        description="Refresh auth by extracting cookie from user's browser. Use when other tools return auth errors.",
        input_schema={
            "type": "object",
            "properties": {
                "browser": {
                    "type": "string",
                    "enum": ["auto", "chrome", "firefox", "safari", "edge"],
                    "description": "Browser to extract from. Use 'auto' to try all.",
                    "default": "auto",
                },
            },
            "required": [],
        },
    ),
    # --- Workouts ---
    Tool(
        name="tp_get_workouts",
        description=(
            "List workouts in date range. Query only days needed. Max 90 days. "
            "Does NOT include strength-builder gym workouts — use "
            "tp_get_strength_workouts for those."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "type": {
                    "type": "string",
                    "enum": ["all", "planned", "completed"],
                    "description": "Filter: all, planned, or completed",
                    "default": "all",
                },
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_workout",
        description="Get workout details by ID. Use after tp_get_workouts.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_create_workout",
        description=(
            "Create a planned workout with optional simplified interval structure "
            "or native TrainingPeaks structured_workout payload. Duration is "
            "auto-computed only from simplified structure when not provided."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS"},
                "sport": {"type": "string", "enum": list(SPORT_TYPE_MAP.keys())},
                "title": {"type": "string", "description": "Workout title"},
                "duration_minutes": {
                    "type": "integer",
                    "description": "Planned duration in minutes (optional if structure provided)",
                },
                "description": {"type": "string", "description": "Optional description"},
                "distance_km": {"type": "number", "description": "Optional distance in km"},
                "tss_planned": {"type": "number", "description": "Optional planned TSS"},
                "structure": {
                    "type": ["object", "string"],
                    "description": STRUCTURE_DESCRIPTION,
                },
                "structured_workout": {
                    "type": "object",
                    "description": RAW_STRUCTURE_DESCRIPTION,
                },
                "subtype_id": {
                    "type": "integer",
                    "description": "Workout subtype ID from tp_get_workout_types",
                },
                "tags": {"type": "string", "description": "Optional comma-separated tags"},
                "feeling": {"type": "integer", "description": WORKOUT_FEELING_DESCRIPTION},
                "rpe": {"type": "integer", "description": WORKOUT_RPE_DESCRIPTION},
                "is_hidden": {
                    "type": "boolean",
                    "description": "Whether to hide the workout",
                    "default": False,
                },
            },
            "required": ["date", "sport", "title"],
        },
    ),
    Tool(
        name="tp_update_workout",
        description=(
            "Update fields of an existing workout. Supports the same simplified "
            "interval structure format as tp_create_workout plus an optional native "
            "structured_workout payload, then fetches existing, merges, and saves. "
            "For classic calendar batch visibility, supply athlete, is_hidden and either workout_ids "
            "or start_date and end_date. Preview by default, then execute with its exact digest."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "workout_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                                "description": "Explicit classic IDs for batch visibility only."},
                "start_date": {"type": "string", "format": "date", "description": "Inclusive batch start date."},
                "end_date": {"type": "string", "format": "date", "description": "Inclusive batch end date."},
                "dry_run": {"type": "boolean", "default": True, "description": "Preview batch visibility."},
                "expected_preview_digest": {"type": "string", "description": "Digest from the batch preview."},
                "sport": {"type": "string", "enum": list(SPORT_TYPE_MAP.keys())},
                "subtype_id": {"type": "integer"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS"},
                "duration_minutes": {"type": "number"},
                "distance_km": {"type": "number"},
                "tss_planned": {"type": "number"},
                "tags": {"type": "string"},
                "athlete_comment": {"type": "string"},
                "coach_comment": {"type": "string"},
                "feeling": {"type": "integer", "description": WORKOUT_FEELING_DESCRIPTION},
                "rpe": {"type": "integer", "description": WORKOUT_RPE_DESCRIPTION},
                "is_hidden": {
                    "type": "boolean",
                    "description": "Whether to hide the workout"
                },
                "structure": {
                    "type": ["object", "string"],
                    "description": STRUCTURE_DESCRIPTION,
                },
                "structured_workout": {
                    "type": "object",
                    "description": RAW_STRUCTURE_DESCRIPTION,
                },
            },
            "anyOf": [
                {"required": ["workout_id"]},
                {"required": ["workout_ids", "is_hidden"]},
                {"required": ["start_date", "end_date", "is_hidden"]},
            ],
        },
    ),
    Tool(
        name="tp_delete_workout",
        description=(
            "Permanently delete a workout from the calendar - irreversible, applies to planned and completed "
            "workouts alike. Workout ID from tp_get_workouts."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_copy_workout",
        description="Copy a workout to a calendar date or save native Strength to an undated library.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Source workout ID"},
                "target_date": {
                    "type": "string", "description": "YYYY-MM-DD for calendar copies. Omit for library copies.",
                },
                "library_id": {"type": "integer", "description": "Native Strength destination library."},
                "source_plan_id": {"type": "integer", "description": "Source plan for native library copy."},
                "dry_run": {"type": "boolean", "description": "Preview native library copy."},
                "title": {"type": "string", "description": "Optional title override"},
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_reorder_workouts",
        description=(
            "Reorder the workouts displayed on a single day. Pass every workout ID for that day (from "
            "tp_get_workouts) in the desired order. Changes display order only - dates and content untouched."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Workout IDs in desired display order",
                },
            },
            "required": ["workout_ids"],
        },
    ),
    Tool(
        name="tp_unpair_workout",
        description=(
            "Unpair a workout. Detaches the completed workout file from the "
            "planned workout, creating two separate workouts. No data is lost."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {
                    "type": "string",
                    "description": "The ID of the paired workout to unpair.",
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_pair_workout",
        description=(
            "Pair a completed workout with a planned workout. Attaches the "
            "completed data to the planned workout, merging them into one."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "completed_workout_id": {
                    "type": "string",
                    "description": "The ID of the completed (actual) workout.",
                },
                "planned_workout_id": {
                    "type": "string",
                    "description": "The ID of the planned workout to pair with.",
                },
            },
            "required": ["completed_workout_id", "planned_workout_id"],
        },
    ),
    Tool(
        name="tp_get_workout_comments",
        description=(
            "List the comment thread on a workout (athlete and coach comments with author and timestamp). Workout "
            "ID from tp_get_workouts. For the private workout note use tp_get_workout_note."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_add_workout_comment",
        description=(
            "Append a comment to a workout's thread - visible to both athlete and coach. Repeating the call posts "
            "a duplicate. For a private note use tp_set_workout_note instead."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string"},
                "comment": {"type": "string"},
            },
            "required": ["workout_id", "comment"],
        },
    ),
    Tool(
        name="tp_get_workout_note",
        description="Get the private workout note for a workout.",
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_set_workout_note",
        description="Set or update the private workout note for a workout.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string"},
                "note": {"type": "string", "description": "Private note text. Use empty string to clear."},
            },
            "required": ["workout_id", "note"],
        },
    ),
    # --- Workout Files ---
    Tool(
        name="tp_upload_workout_file",
        description="Upload a workout file (.fit, .tcx, .gpx) to an existing workout.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "file_path": {"type": "string", "description": "Path to file on disk"},
                "file_data_base64": {"type": "string", "description": "Base64-encoded file bytes"},
                "workout_day": {
                    "type": "string",
                    "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS. Auto-fetched if omitted.",
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_download_workout_file",
        description=(
            "Download a workout file by file_id."
            " Get file_id from tp_get_workout device_files/attachment_files."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "file_id": {"type": "string", "description": "File ID from tp_get_workout"},
                "output_path": {"type": "string", "description": "Directory or full path to save file"},
            },
            "required": ["workout_id", "file_id"],
        },
    ),
    Tool(
        name="tp_get_workout_fit_data",
        description=(
            "Read and decode the original .FIT/.FIT.gz file attached to a completed workout. "
            "Read-only fallback when TrainingPeaks chart analysis is unavailable. "
            "Returns session/lap/length/event messages plus sampled record time-series."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "file_id": {
                    "type": "string",
                    "description": (
                        "Optional FIT file ID from tp_get_workout. If omitted, the tool auto-selects "
                        "when exactly one FIT file exists."
                    ),
                },
                "sample_seconds": {
                    "type": "integer",
                    "enum": [1, 5, 10, 30, 60],
                    "default": 10,
                    "description": "Downsample record messages by elapsed-time bucket.",
                },
                "start_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Start of returned time window in elapsed seconds.",
                },
                "end_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Optional end of returned time window in elapsed seconds.",
                },
                "max_records": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5000,
                    "default": 1800,
                    "description": "Maximum sampled record messages returned to the caller.",
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_delete_workout_file",
        description="Delete a workout file by file_id. Get file_id from tp_get_workout device_files/attachment_files.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "file_id": {"type": "string", "description": "File ID from tp_get_workout"},
            },
            "required": ["workout_id", "file_id"],
        },
    ),
    Tool(
        name="tp_validate_structure",
        description=(
            "Validate workout interval structure without creating a workout."
            " Returns block count, duration, estimated IF/TSS."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "structure": {
                    "type": "string",
                    "description": (
                        "Structure JSON string to validate - same format"
                        " as the structure field in tp_create_workout."
                    ),
                },
            },
            "required": ["structure"],
        },
    ),
    # --- Analysis & Peaks ---
    Tool(
        name="tp_get_workout_prs",
        description=(
            "List personal records set during one completed workout. Returns an empty list when none. For an "
            "athlete's bests across a period use tp_get_peaks."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_get_peaks",
        description=(
            "Get an athlete's top performances for one sport and PR type over a period (days, default 90). Bike "
            "pr_type: power1min/5min/20min; Run: speed5K/10K/Half. For PRs from a single workout use "
            "tp_get_workout_prs."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "sport": {"type": "string", "enum": ["Bike", "Run"]},
                "pr_type": {"type": "string", "description": "Bike: power1min/5min/20min. Run: speed5K/10K/Half"},
                "days": {"type": "integer", "default": 3650},
            },
            "required": ["sport", "pr_type"],
        },
    ),
    Tool(
        name="tp_analyze_workout",
        description=(
            "Get workout analysis: metrics, zones, laps and sampled time-series. "
            "Full chart data is also saved to a JSON file."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string"},
                "sample_seconds": {
                    "type": "integer",
                    "enum": [1, 5, 10, 30, 60],
                    "default": 30,
                    "description": "Inline time-series sampling interval in elapsed seconds.",
                },
                "max_time_series_points": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5000,
                    "default": 2000,
                    "description": "Safety cap for inline sampled chart points.",
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_get_coaching_radar",
        description=(
            "Read the latest persisted IRONMAN Coaching Radar report for an athlete. "
            "The report is produced by the private Prefect staging pipeline; this tool performs no TrainingPeaks write."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "athlete_id": {"type": "string", "description": "TrainingPeaks athlete ID"}
            },
            "required": ["athlete_id"],
        },
    ),
    Tool(
        name="tp_publish_public_asset",
        description=(
            "Publish one approved IRONMAN image asset to the configured DigitalOcean Space. "
            "Accepts only allowlisted temporary HTTPS source hosts and safe versioned object prefixes. "
            "Never overwrites different existing bytes; performs public hash readback after upload."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source_url": {
                    "type": "string",
                    "description": "Temporary HTTPS URL for the approved image bytes.",
                },
                "object_key": {
                    "type": "string",
                    "description": "Versioned object path under brand/, trainingpeaks/, shared/, or web/.",
                },
                "content_type": {
                    "type": "string",
                    "enum": ["image/png", "image/jpeg", "image/webp"],
                    "default": "image/png",
                },
            },
            "required": ["source_url", "object_key"],
        },
    ),
    # --- Fitness & Summary ---
    Tool(
        name="tp_get_fitness",
        description="Get fitness/fatigue trend (CTL/ATL/TSB). Supports historical date ranges.",
        input_schema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer", "default": 90,
                    "description": "Days from today. Ignored if dates provided.",
                },
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_get_weekly_summary",
        description="Combined view of workouts + fitness for a week. Totals TSS, duration, end-of-week CTL/ATL/TSB.",
        input_schema={
            "type": "object",
            "properties": {
                "week_of": {
                    "type": "string",
                    "description": "Date in the target week (YYYY-MM-DD). Defaults to current.",
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_get_atp",
        description="Get Annual Training Plan - weekly TSS targets, training periods, races. Max 90 days.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    # --- Training Plans (multi-week Plan Store / "My Plans" — distinct from
    #     workout libraries and the ATP) ---
    Tool(
        name="tp_list_plan_folders",
        description="List native Training Plan folders plus virtual My Plans, with provider plan membership.",
        input_schema={
            "type": "object",
            "properties": {"include_plans": {"type": "boolean", "default": True}},
            "required": [],
        },
    ),
    Tool(
        name="tp_copy_training_plan",
        description=("Copy one Training Plan using TrainingPeaks' native asynchronous whole-plan copy command. "
                     "The new plan is verified by provider readback and copy status; ambiguous POSTs are reconciled, never blindly retried."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer"},
                "title": {"type": "string", "maxLength": 100},
            },
            "required": ["plan_id", "title"],
        },
    ),
    Tool(
        name="tp_delete_training_plan",
        description=("Delete one private, unpriced Training Plan only after exact ID+title preflight. "
                     "Public or priced plans are blocked. Provider inventory absence is the authoritative immediate readback; no blind retry."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer"},
                "expected_title": {"type": "string"},
            },
            "required": ["plan_id", "expected_title"],
        },
    ),
    Tool(
        name="tp_create_plan_folder",
        description="Create a native Training Plan folder. Idempotent by exact name and provider-readback verified.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    ),
    Tool(
        name="tp_rename_plan_folder",
        description="Rename a native Training Plan folder; provider readback is mandatory before success.",
        input_schema={
            "type": "object",
            "properties": {
                "folder_id": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["folder_id", "name"],
        },
    ),
    Tool(
        name="tp_move_training_plans",
        description=("Move one or more Training Plans using native provider folder membership. "
                     "Use a custom folder UUID or 'my_plans' as destination. "
                     "Does not recreate or modify plan content; every mutation is read back."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                "to_folder_id": {"type": "string"},
            },
            "required": ["plan_ids", "to_folder_id"],
        },
    ),
    Tool(
        name="tp_rename_training_plan",
        description=("Rename one Training Plan using a title-only provider update. "
                     "Verifies the title and that all other plan metadata remain unchanged."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer"},
                "title": {"type": "string"},
            },
            "required": ["plan_id", "title"],
        },
    ),
    Tool(
        name="tp_create_training_plan",
        description=("EXPERIMENTAL: create one private, unpriced [MCP TEST] Training Plan. "
                     "Ordinary lab plans are 1-2 weeks; the exact named Intermediate "
                     "archive pilot may be 24 weeks starting 2027-01-04. "
                     "No athlete calendar writes; never retry ambiguous POST."),
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Any nonempty native note title"},
                "start_date": {"type": "string", "description": "Monday YYYY-MM-DD"},
                "week_count": {"type": "integer", "minimum": 1, "maximum": 24,
                               "description": "1-2 for ordinary private lab plans; 24 only for the locked [MCP TEST] IRONMAN Intermediate 24W - Archive Pilot, anchored 2027-01-04"},
                "description": {"type": "string"},
            },
            "required": ["title", "start_date"],
        },
    ),
    Tool(
        name="tp_add_training_plan_library_workout",
        description=("Insert one [MCP TEST] Workout Library template in a private "
                     "[MCP TEST] Training Plan at an in-range plan date. "
                     "Does NOT apply to any athlete."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer"},
                "library_id": {"type": "string"},
                "item_id": {"type": "string"},
                "workout_date": {"type": "string", "description": "YYYY-MM-DD inside plan"},
            },
            "required": ["plan_id", "library_id", "item_id", "workout_date"],
        },
    ),
    Tool(
        name="tp_batch_add_training_plan_library_workouts",
        description=("Insert 1-25 existing structured library items into a selected owned private Training Plan. "
                     "Pass expected_plan_title and preview first, then execute with expected_preview_digest. "
                     "Week and weekday are relative (0=Monday). No athlete calendar writes."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "minimum": 1},
                "expected_plan_title": {"type": "string", "description": "Exact title of the selected plan."},
                "expected_preview_digest": {"type": "string", "description": "Digest returned by preview."},
                "dry_run": {"type": "boolean", "default": True},
                "items": {"type": "array", "minItems": 1, "maxItems": 25,
                          "items": {"type": "object",
                                    "properties": {
                                        "library_id": {"type": "string"},
                                        "item_id": {"type": "string"},
                                        "week": {"type": "integer", "minimum": 1},
                                        "day": {"type": "integer", "minimum": 0, "maximum": 6},
                                        "expected_title": {"type": "string"},
                                    },
                                    "required": ["library_id", "item_id", "week", "day",
                                                 "expected_title"]}},
            },
            "required": ["plan_id", "items"],
        },
    ),
    Tool(
        name="tp_revise_training_plan_library_workouts",
        description=("Review and apply current Workout Library values to explicitly selected classic structured "
                     "workouts in an owned private Training Plan, preserving IDs and local edits. Supply verified "
                     "values from the prior template revision in baseline. Only fields in baseline are eligible; "
                     "unverifiable prior values must be omitted. Preview first, then use its exact digest. "
                     "No calendar athlete or library writes."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "minimum": 1},
                "expected_plan_title": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "expected_preview_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                "items": {"type": "array", "minItems": 1, "maxItems": 25, "items": {
                    "type": "object",
                    "properties": {
                        "workout_id": {"type": "integer", "minimum": 1},
                        "workout_date": {"type": "string", "format": "date",
                                         "description": "Exact provider date from the plan workout reader."},
                        "expected_workout_title": {"type": "string"},
                        "library_id": {"type": "integer", "minimum": 1},
                        "item_id": {"type": "integer", "minimum": 1},
                        "expected_source_title": {"type": "string"},
                        "baseline": {"type": "object", "additionalProperties": False, "properties": {
                            "title": {"type": "string"},
                            "description": {"type": ["string", "null"]},
                            "structure": {"type": "object"},
                            "totalTimePlanned": {"type": "number", "description": "Planned duration in hours."},
                            "distancePlanned": {"type": ["number", "null"], "description": "Planned meters."},
                            "tssPlanned": {"type": ["number", "null"]},
                            "ifPlanned": {"type": ["number", "null"]},
                        }, "description": "For Builder changes provide all five planned structure and metric fields."},
                    },
                    "required": ["workout_id", "workout_date", "expected_workout_title", "library_id", "item_id",
                                 "expected_source_title", "baseline"],
                    "additionalProperties": False,
                }},
            },
            "required": ["plan_id", "expected_plan_title", "items"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="tp_add_training_plan_note",
        description=("Create a native calendar note on any coach-owned Training Plan "
                     "with an arbitrary nonempty title; checks identity, date range and duplicates."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer"},
                "note_date": {"type": "string", "description": "YYYY-MM-DD inside plan"},
                "title": {"type": "string", "description": "Must begin with [MCP TEST]"},
                "description": {"type": "string"},
            },
            "required": ["plan_id", "note_date", "title", "description"],
        },
    ),
    Tool(
        name="tp_attach_native_note_pdf",
        description=("Attach one verified binary PDF to an existing native Calendar Note, "
                     "either on a coach-owned Training Plan or on a roster-verified athlete. "
                     "Uses a short-lived trusted HTTPS source, checks SHA256/size, note identity, "
                     "duplicate filename, and independent post-write provider readback. "
                     "No overwrite; do not retry an uncertain upload."),
        input_schema={
            "type": "object",
            "properties": {
                "target_type": {"type": "string", "enum": ["plan", "athlete"]},
                "target_id": {"type": "integer", "description": "Exact Training Plan or athlete ID"},
                "note_id": {"type": "integer", "description": "Exact existing native note ID"},
                "expected_note_title": {"type": "string", "description": "Existing note title; mandatory for athlete"},
                "expected_note_date": {"type": "string", "description": "YYYY-MM-DD; mandatory for athlete"},
                "file_name": {"type": "string", "description": "PDF attachment filename"},
                "source_url": {"type": "string", "description": "Trusted short-lived OpenAI signed file URL"},
                "expected_sha256": {"type": "string", "description": "Lowercase SHA256 of the PDF"},
                "expected_size_bytes": {"type": "integer", "description": "Exact file size in bytes"},
            },
            "required": ["target_type", "target_id", "note_id", "file_name",
                         "source_url", "expected_sha256", "expected_size_bytes"],
        },
    ),
    Tool(
        name="tp_delete_training_plan_other",
        description=("EXPERIMENTAL AND FAIL-CLOSED. Dry-run one exact obsolete "
                     "one-minute Other card in private Intermediate plan 684463. "
                     "Read native-note twin and verify all 13 real workouts + 8 "
                     "native notes. dry_run=false remains DISABLED until a "
                     "browser-confirmed plan-specific DELETE endpoint is installed. "
                     "Never deletes an athlete calendar workout."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Must be 684463"},
                "expected_title": {"type": "string", "description": "Exact [MCP TEST] Other title from plan reader"},
                "dry_run": {"type": "boolean", "default": True,
                            "description": "True is read-only; false is blocked until plan-specific DELETE route is verified"},
            },
            "required": ["plan_id", "expected_title"],
        },
    ),
    Tool(
        name="tp_list_training_plans",
        description="List the coach's authored multi-week training plans (id, title, "
                    "weeks, workout count, total hours, category, price).",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_training_plan",
        description="Summary of one training plan: weeks, per-week duration/distance, "
                    "sport breakdown, description.",
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Plan id (from tp_list_training_plans)"},
            },
            "required": ["plan_id"],
        },
    ),
    Tool(
        name="tp_get_training_plan_notes",
        description=("Read native calendar notes from one Training Plan (date, title, "
                     "description, and relative week/day); does not touch athlete calendars."),
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Plan id"},
            },
            "required": ["plan_id"],
        },
    ),
    Tool(
        name="tp_get_training_plan_workouts",
        description="Read a Training Plan calendar: all workouts by week/day "
                    "(sport, title, description, duration, TSS, has_structure), "
                    "plus native plan calendar notes with separate notes-readback status. "
                    "Optionally include native Strength IDs and reconcile the provider count. Read-only.",
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Plan id"},
                "include_native_strength": {"type": "boolean", "default": False},
            },
            "required": ["plan_id"],
        },
    ),
    Tool(
        name="tp_apply_training_plan",
        description="LAB ONLY: synthetically COPY three [MCP TEST] Training Plan workouts "
                    "from plan 684206 to athlete 941614 (Piattaforma TEST), starting "
                    "2027-06-21. Requires an empty sandbox; never applies a native "
                    "linked TrainingPeaks plan or copies its calendar notes. "
                    "Rejects all other plans, athletes and dates.",
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Plan id"},
                "start_date": {"type": "string", "description": "Calendar date for plan day 1 (YYYY-MM-DD)"},
                "athlete": {"type": "string", "description": "Target athlete name or ID (coach accounts)"},
            },
            "required": ["plan_id", "start_date"],
        },
    ),
    # --- Athlete Settings ---
    Tool(
        name="tp_get_athlete_settings",
        description=(
            "Get athlete account settings and profile fields (athlete type, linked coach, preferences, units). To "
            "change training values use tp_update_ftp / tp_update_hr_zones / tp_update_speed_zones."
        ),
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_update_ftp",
        description="Update FTP (power threshold) and rescale the matching power-zone "
                    "set, preserving its calculation method.",
        input_schema={
            "type": "object",
            "properties": {
                "ftp": {"type": "integer", "description": "FTP in watts"},
                "workout_type": {
                    "type": "string",
                    "enum": ["bike", "run", "xcski", "mtnbike", "rowing", "default"],
                    "default": "bike",
                    "description": "Which power set (FTP is cycling -> 'bike' default; "
                                   "falls back to default if absent)."},
            },
            "required": ["ftp"],
        },
    ),
    Tool(
        name="tp_update_hr_zones",
        description="Update heart rate zones.",
        input_schema={
            "type": "object",
            "properties": {
                "threshold_hr": {"type": "integer"},
                "max_hr": {"type": "integer"},
                "resting_hr": {"type": "integer"},
                "workout_type": {
                    "type": "string",
                    "enum": ["general", "bike", "run", "swim", "xcski", "mtnbike", "rowing"],
                    "default": "general"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_update_speed_zones",
        description="Update run/swim pace zones.",
        input_schema={
            "type": "object",
            "properties": {
                "run_threshold_pace": {"type": "string", "description": "e.g. '4:30/km'"},
                "swim_threshold_pace": {"type": "string", "description": "e.g. '1:45/100m'"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_manage_zone_set",
        description=(
            "Guarded lifecycle of one exact athlete zone group. Calculate/create/change method and threshold, "
            "delete a non-default group, or restore a full saved group including method and anchors. "
            "Native units W, bpm or m/s. Supply complete current metric array; preview first, "
            "then execute with exact digest. Returns full rollback snapshots and verifies all zone arrays."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "metric": {"type": "string", "enum": ["power", "heartrate", "speed"]},
                "workout_type_id": {"type": "integer", "minimum": 0},
                "expected_athlete_id": {"type": "integer", "minimum": 1},
                "expected_groups": {"type": "array", "items": {"type": "object"}},
                "action": {"type": "string", "enum": ["calculate", "delete", "restore"]},
                "calculation_method": {"type": "integer"},
                "threshold": {"type": "number"},
                "maximum_heart_rate": {"type": "integer"},
                "resting_heart_rate": {"type": "integer"},
                "distance": {"type": "integer"},
                "restore_snapshot": {"type": "object"},
                "restore_index": {"type": "integer"},
                "dry_run": {"type": "boolean", "default": True},
                "expected_preview_digest": {"type": "string"},
            },
            "required": ["metric", "workout_type_id", "expected_athlete_id", "expected_groups", "action"],
        },
    ),
    Tool(
        name="tp_get_zone_snapshot",
        description="Read a private rollback snapshot by its digest for the explicitly targeted athlete.",
        input_schema={
            "type": "object",
            "properties": {
                "expected_athlete_id": {"type": "integer", "minimum": 1},
                "snapshot_id": {"type": "string"},
            },
            "required": ["expected_athlete_id", "snapshot_id"],
        },
    ),
    Tool(
        name="tp_find_threshold_tests",
        description="Read completed test candidates for the explicit athlete/date range. Title hints only; no writes.",
        input_schema={
            "type": "object",
            "properties": {
                "expected_athlete_id": {"type": "integer"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
            },
            "required": ["expected_athlete_id", "start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_propose_test_threshold",
        description=(
            "Read actual FIT lap evidence for a completed test and calculate a field threshold proposal. "
            "Explicit zero-based contiguous lap index groups required; review before any settings write. "
            "No planned averages, unrelated peaks or automatic method selection. Read-only."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "expected_athlete_id": {"type": "integer"},
                "workout_id": {"type": "string"},
                "protocol": {"type": "string", "enum": [
                    "bike_2x8", "bike_20", "run_5k", "swim_css", "swim_t1000", "swim_t1500", "swim_t2000"
                ]},
                "lap_groups": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
                "file_id": {"type": "string"},
            },
            "required": ["expected_athlete_id", "workout_id", "protocol", "lap_groups"],
        },
    ),
    Tool(
        name="tp_restore_zone_set",
        description=(
            "Restore one existing athlete zone set from an exact prior snapshot, without "
            "recalculating bands. Requires the explicit numeric athlete ID, current and "
            "original snapshots. Preview by default; execute only with its exact digest. "
            "Restores numerical threshold and bands only; other groups and method unchanged."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "metric": {"type": "string", "enum": ["power", "heartrate", "speed"]},
                "workout_type_id": {"type": "integer", "minimum": 0},
                "expected_athlete_id": {"type": "integer", "minimum": 1},
                "expected_current": {"type": "object", "description": "Exact current group from settings"},
                "restore_snapshot": {"type": "object", "description": "Exact saved prior group"},
                "dry_run": {"type": "boolean", "default": True},
                "expected_preview_digest": {"type": "string", "description": "Required for execution"},
            },
            "required": ["metric", "workout_type_id", "expected_athlete_id",
                         "expected_current", "restore_snapshot"],
        },
    ),
    Tool(
        name="tp_create_zones",
        description=(
            "Create a NEW per-sport zone set for an athlete that has none for that "
            "sport (use tp_update_ftp/hr_zones/speed_zones to change an EXISTING "
            "set). Bands are computed by TrainingPeaks' calculator for the chosen "
            "method (see tp_get_zone_methods). Returns ZONES_EXIST if the set is "
            "already present, or TEST_BASED_METHOD for test-derived methods "
            "(Distance/Time) — those are set up via a test in the TP UI."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "metric": {"type": "string", "enum": ["power", "heartrate", "speed"]},
                "workout_type": {"type": "string",
                                 "description": "Sport for the set, e.g. bike/run/swim/xcski"},
                "calculation_method": {"type": "integer",
                                       "description": "Method int (see tp_get_zone_methods)"},
                "threshold": {"type": "number",
                              "description": "FTP watts (power) or LTHR bpm (heartrate)"},
                "pace": {"type": "string",
                         "description": "Threshold pace for speed, e.g. '4:30/km' / '1:45/100m'"},
                "max_hr": {"type": "integer"},
                "resting_hr": {"type": "integer"},
                "distance": {"type": "integer"},
            },
            "required": ["metric", "workout_type", "calculation_method"],
        },
    ),
    Tool(
        name="tp_update_nutrition",
        description="Update daily planned calories.",
        input_schema={
            "type": "object",
            "properties": {"planned_calories": {"type": "integer"}},
            "required": ["planned_calories"],
        },
    ),
    Tool(
        name="tp_get_pool_length_settings",
        description="Get pool length settings.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    # --- Health Metrics ---
    Tool(
        name="tp_log_metrics",
        description="Log health metrics (weight, HRV, sleep, steps, etc.) for a date.",
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "weight_kg": {"type": "number"},
                "pulse": {"type": "integer"},
                "hrv": {"type": "number"},
                "sleep_hours": {"type": "number"},
                "spo2": {"type": "number"},
                "steps": {"type": "integer"},
                "rmr": {"type": "integer"},
                "injury": {"type": "integer", "description": "1-10"},
            },
            "required": ["date"],
        },
    ),
    Tool(
        name="tp_get_metrics",
        description="Get health metrics for a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_nutrition",
        description="Get nutrition data for a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    # --- Equipment ---
    Tool(
        name="tp_get_equipment",
        description="List equipment (bikes, shoes).",
        input_schema={
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["bike", "shoe", "all"], "default": "all"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_create_equipment",
        description=(
            "Add a bike or shoes to the athlete's equipment list. type is 'bike' or 'shoe'; bike-only fields are "
            "rejected on shoes. The API returns no ID on create - verify with tp_get_equipment afterwards."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "type": {"type": "string", "enum": ["bike", "shoe"]},
                "brand": {"type": "string"},
                "model": {"type": "string"},
                "notes": {"type": "string"},
                "date_of_purchase": {"type": "string", "description": "YYYY-MM-DD"},
                "starting_distance_km": {"type": "number"},
                "max_distance_km": {"type": "number"},
                "is_default": {"type": "boolean", "default": False},
                "wheels": {"type": "string", "description": "Bike only"},
                "crank_length_mm": {"type": "number", "description": "Bike only"},
            },
            "required": ["name", "type"],
        },
    ),
    Tool(
        name="tp_update_equipment",
        description="Update equipment details.",
        input_schema={
            "type": "object",
            "properties": {
                "equipment_id": {"type": "string"},
                "name": {"type": "string"},
                "brand": {"type": "string"},
                "model": {"type": "string"},
                "notes": {"type": "string"},
                "retired": {"type": "boolean"},
                "is_default": {"type": "boolean"},
                "max_distance_km": {"type": "number"},
                "wheels": {"type": "string"},
                "crank_length_mm": {"type": "number"},
            },
            "required": ["equipment_id"],
        },
    ),
    Tool(
        name="tp_delete_equipment",
        description="Delete equipment.",
        input_schema={
            "type": "object",
            "properties": {"equipment_id": {"type": "string"}},
            "required": ["equipment_id"],
        },
    ),
    # --- Events & Calendar ---
    Tool(
        name="tp_get_focus_event",
        description="Get the A-priority focus event with goals and results.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_next_event",
        description="Get the nearest future planned event.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_events",
        description="List events in a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_create_event",
        description="Create a race/event with priority (A/B/C) and CTL target.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "event_type": {"type": "string", "enum": EVENT_TYPES},
                "priority": {"type": "string", "enum": ["A", "B", "C"]},
                "distance_km": {"type": "number"},
                "ctl_target": {"type": "number"},
                "description": {"type": "string"},
            },
            "required": ["name", "date"],
        },
    ),
    Tool(
        name="tp_update_event",
        description=(
            "Update fields on an existing race/event (name, date, priority, distance, description, attached "
            "workout legs). Only the provided fields change. Event ID from tp_get_events; events more than ~2 "
            "years from today cannot be resolved for update."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "name": {"type": "string"},
                "date": {"type": "string"},
                "event_type": {"type": "string", "enum": EVENT_TYPES},
                "priority": {"type": "string", "enum": ["A", "B", "C"]},
                "distance_km": {"type": "number"},
                "ctl_target": {"type": "number"},
                "description": {"type": "string"},
                "workout_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": (
                        "Workout IDs to attach to the event as its legs, in order "
                        "(e.g. swim, T1, bike, T2, run). Replaces the existing list."
                    ),
                },
            },
            "required": ["event_id"],
        },
    ),
    Tool(
        name="tp_delete_event",
        description=(
            "Permanently delete a race/event from the calendar - irreversible. Event ID from tp_get_events. "
            "Calendar workouts are separate: delete those with tp_delete_workout."
        ),
        input_schema={
            "type": "object",
            "properties": {"event_id": {"type": "string"}},
            "required": ["event_id"],
        },
    ),
    Tool(
        name="tp_create_note",
        description="Create a calendar note.",
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "title": {"type": "string"},
                "description": {"type": "string"},
            },
            "required": ["date", "title"],
        },
    ),
    Tool(
        name="tp_delete_note",
        description=(
            "Permanently delete a calendar note and its comment thread - irreversible. Note ID from "
            "tp_list_notes."
        ),
        input_schema={
            "type": "object",
            "properties": {"note_id": {"type": "string"}},
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_get_note",
        description="Get a calendar note by ID.",
        input_schema={
            "type": "object",
            "properties": {"note_id": {"type": "string", "description": "Note ID"}},
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_update_note",
        description="Update a calendar note. Provide at least one of: title, description, date, is_hidden.",
        input_schema={
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "Note ID"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "is_hidden": {"type": "boolean"},
            },
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_get_note_comments",
        description="Get all comments on a calendar note.",
        input_schema={
            "type": "object",
            "properties": {"note_id": {"type": "string", "description": "Note ID"}},
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_add_note_comment",
        description=(
            "Append a comment to a calendar note's thread. Repeating the call posts a duplicate. Note ID from "
            "tp_list_notes or tp_create_note."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "Note ID"},
                "comment": {"type": "string", "description": "Comment text"},
            },
            "required": ["note_id", "comment"],
        },
    ),
    Tool(
        name="tp_list_notes",
        description="List calendar notes for a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Start date (YYYY-MM-DD)"},
                "end_date": {"type": "string", "description": "End date (YYYY-MM-DD)"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_availability",
        description="Get availability entries for a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_create_availability",
        description=(
            "Mark a date range as unavailable for training (or limited to certain sports). limited=false means "
            "fully unavailable; with limited=true, sport_types lists the sports that REMAIN available. Returns "
            "availability_id, needed for tp_delete_availability."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "limited": {"type": "boolean", "default": False},
                "sport_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "If limited, sports that REMAIN available — names (e.g. 'Run') or TP sport-type ids",
                },
                "description": {
                    "type": "string",
                    "description": "Optional short label shown on the calendar entry",
                },
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_delete_availability",
        description=(
            "Remove an availability entry so those dates become plannable again. availability_id from "
            "tp_get_availability or the create response."
        ),
        input_schema={
            "type": "object",
            "properties": {"availability_id": {"type": "string"}},
            "required": ["availability_id"],
        },
    ),
    # --- Workout Types ---
    Tool(
        name="tp_get_workout_types",
        description="List all sport types and subtypes with IDs. Use to find subtype_id for create/update.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    # --- Zone Calculation Methods ---
    Tool(
        name="tp_get_zone_methods",
        description=(
            "List available zone-calculation methods per metric (power / heartrate "
            "/ speed), each with its zone count and zone labels. TP has no method-"
            "names endpoint and settings store only an opaque method int; this "
            "probes the zone calculator (read-only) to fingerprint each method by "
            "its zone labels. `derives_threshold` marks methods that derive the "
            "threshold from a (field-)test, so a direct threshold can't be set. "
            "Coach-scoped (uses your own user), not athlete-specific."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "enum": ["power", "heartrate", "speed"],
                    "description": "Limit to one metric. Omit to list all three.",
                }
            },
            "required": [],
        },
    ),
    # --- Truly read-only IRONMAN publisher state (separate from operator) ---
    Tool(
        name="tp_get_ironman_publisher_status",
        description=(
            "Read the local IRONMAN Training Plan publisher readiness state, "
            "its two registered jobs and whether a reviewed manifest is active. "
            "Never executes jobs or shell commands, checks out code, changes "
            "local files or writes to TrainingPeaks. A healthy status does NOT "
            "mean a plan write has been verified."
        ),
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    # --- IRONMAN Cloud Operator ---
    Tool(
        name="tp_ironman_operator",
        description=(
            "Execute a revision-pinned, GitHub-reviewed IRONMAN job using the existing "
            "DigitalOcean TrainingPeaks cloud runtime. Does not accept arbitrary "
            "commands or paths. Defaults to read-only preview; execute verifies "
            "authenticated coach owner 2116886, trusted repo and exact commit, "
            "runs approved tests then executes registered task. Native Strength "
            "Library audit job: native_strength_library_audit. A guarded-write "
            "job requires explicit exact scope acknowledgement. The job may "
            "alter the repo checkout, but does not restart the MCP tunnel."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "job": {"type": "string", "minLength": 3,
                        "description": "Approved named job in data/ironman_operator_jobs.json."},
                "revision": {"type": "string", "minLength": 40, "maxLength": 40,
                             "description": "Pinned full SHA of trusted GitHub branch tip."},
                "operation": {"type": "string", "enum": ["preview", "execute"],
                              "default": "preview"},
                "ack_scope": {"type": "string",
                              "description": "Required only for explicitly approved guarded-write jobs."},
                "target_plan_id": {"type": "integer", "minimum": 1,
                                   "description": "For reviewed_plan_patch_preview/publish execution: independently confirmed live Training Plan ID, required and matched to the reviewed payload before provider access."},
            },
            "required": ["job", "revision"],
        },
    ),
    # --- Workout Library ---
    Tool(
        name="tp_sync_intermediate_native_notes",
        description=(
            "Guarded native TrainingPeaks NoteTemplate library publisher for the "
            "private [MCP TEST] Intermediate plan 684602. Default preview is "
            "READ-ONLY. mode=probe creates ONE disposable LAB NoteTemplate in "
            "library 3890637; mode=publish writes approved notes exclusively "
            "to IRONMAN MASTER | Note (3892900), after LAB type-canary and "
            "live plan/content readback. Does NOT touch athlete calendars "
            "or edit source notes. Never retries ambiguous POST."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["preview", "probe", "publish"],
                         "default": "preview"},
                "ack_library_id": {"type": "integer",
                                   "description": "3890637 for probe; 3892900 for publish."},
                "max_items": {"type": "integer", "minimum": 1, "maximum": 35,
                              "default": 35},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_get_libraries",
        description="List workout library folders.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_library_items",
        description=(
            "List workout templates in one library. library_id from tp_get_libraries. "
            "Set native_strength for native Strength Builder. Set full_details=true for full raw templates "
            "with description and Builder, paginated by offset and limit (default page 25). "
            "The response supplies total_count and next_offset when paginated."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "native_strength": {"type": "boolean"},
                "full_details": {"type": "boolean"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1},
            },
            "required": ["library_id"],
        },
    ),
    Tool(
        name="tp_get_library_item",
        description=(
            "Get one workout template in full, including its interval structure - use before "
            "tp_schedule_library_workout or when reusing structure. IDs from tp_get_library_items."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "item_id": {"type": "string"},
            },
            "required": ["library_id", "item_id"],
        },
    ),
    Tool(
        name="tp_create_library",
        description=(
            "Create an empty workout library (a folder for reusable templates). Returns library_id; add templates "
            "with tp_create_library_item."
        ),
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    ),
    Tool(
        name="tp_rename_library",
        description="Rename one coach-owned Workout Library and verify the provider result.",
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["library_id", "name"],
        },
    ),
    Tool(
        name="tp_copy_library_items",
        description=(
            "Copy reusable templates between coach-owned Workout Libraries. "
            "Automatically preserves classic structured workouts and native StructuredStrength "
            "using the correct provider backend; provider readback is mandatory."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source_library_id": {"type": "string"},
                "to_library_id": {"type": "string"},
                "item_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            },
            "required": ["source_library_id", "to_library_id", "item_ids"],
        },
    ),
    Tool(
        name="tp_move_library_items",
        description=(
            "Move reusable templates between coach-owned Workout Libraries without recreating them. "
            "Supports classic/structured workouts and native StructuredStrength, selecting the native route "
            "from provider type and verifying source/destination after every move."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source_library_id": {"type": "string"},
                "to_library_id": {"type": "string"},
                "item_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            },
            "required": ["source_library_id", "to_library_id", "item_ids"],
        },
    ),
    Tool(
        name="tp_delete_library_items",
        description=(
            "Permanently delete exact reusable templates from one coach-owned Workout Library. "
            "Supports classic items and native StructuredStrength. This does NOT delete athlete calendar workouts. "
            "Every deletion is provider-readback verified."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "item_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            },
            "required": ["library_id", "item_ids"],
        },
    ),
    Tool(
        name="tp_delete_library",
        description=(
            "Permanently delete a library AND every template inside it - irreversible, and there is no per- "
            "template delete. Schedule anything you want to keep first."
        ),
        input_schema={
            "type": "object",
            "properties": {"library_id": {"type": "string"}},
            "required": ["library_id"],
        },
    ),
    Tool(
        name="tp_create_library_item",
        description=(
            "Create a classic template or undated native Strength Builder template in a coach-owned library. "
            "For native Strength use strength_blocks, strength_duration_seconds, seed_library_id and seed_item_id. "
            "The seed is a native template identified with tp_get_library_items(native_strength=true). "
            "Native calls default to read-only preview; use dry_run=false only when creation is approved."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "name": {"type": "string"},
                "sport_family_id": {
                    "type": "integer",
                    "description": "Sport ID (e.g. 2=Bike; see tp_get_workout_types)",
                },
                "sport_type_id": {
                    "type": "integer",
                    "description": "Sport subtype ID (e.g. 3=Road Bike)",
                },
                "duration_hours": {"type": "number"},
                "distance_meters": {"type": "number", "minimum": 0, "description": "Planned distance in meters; stored as distancePlanned."},
                "tss": {"type": "number"},
                "description": {"type": "string"},
                "structure": {"type": "object", "description": "Interval structure (nested object)"},
                "strength_blocks": {
                    "type": "array", "minItems": 1, "items": {"type": "object"},
                    "description": "Same ordered blocks, exercise IDs, notes and sets as tp_create_strength_workout.",
                },
                "strength_duration_seconds": {"type": "integer", "minimum": 1},
                "seed_library_id": {"type": "string"},
                "seed_item_id": {"type": "string"},
                "dry_run": {"type": "boolean", "description": "Native Strength only. Defaults to true."},
            },
            "required": ["library_id", "name"],
            "oneOf": [
                {"required": ["sport_family_id", "sport_type_id"], "not": {"required": ["strength_blocks"]}},
                {"required": ["strength_blocks", "strength_duration_seconds", "seed_library_id", "seed_item_id"]},
            ],
        },
    ),
    Tool(
        name="tp_update_library_item",
        description="Edit a classic or native Strength workout template in place.",
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "item_id": {"type": "string"},
                "name": {"type": "string"},
                "duration_hours": {"type": "number"},
                "distance_meters": {"type": "number", "minimum": 0, "description": "Planned distance in meters; stored as distancePlanned."},
                "tss": {"type": "number"},
                "description": {"type": "string"},
                "structure": {"type": "object"},
                "workout_type_id": {
                    "type": "integer",
                    "description": (
                        "Sport/workout type: 1=swim, 2=bike, 3=run, etc. "
                        "Sets the sport on templates saved without one."
                    ),
                },
                "workout_sub_type_id": {"type": "integer"},
                "strength_duration_seconds": {"type": "integer", "minimum": 1},
                "strength_blocks": {"type": "array", "minItems": 1, "items": {"type": "object"},
                                    "description": "Replacement native blocks. Requires recalculated duration."},
                "prescription_edits": {"type": "array", "minItems": 1, "items": {"type": "object"},
                                       "description": "Edit block_id, prescription_id, set_id, parameter and value."},
                "clear_planned_duration": {
                    "type": "boolean",
                    "description": (
                        "Explicit isolated edit: clear planned time of an owned classic measured-distance "
                        "template; preserve its Builder and distance."
                    ),
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Preview a native Strength update or a planned-duration clear.",
                },
            },
            "required": ["library_id", "item_id"],
        },
    ),
    Tool(
        name="tp_schedule_library_workout",
        description=(
            "Schedule a library template to a calendar date, for yourself or "
            "(coach accounts) for one or many athletes."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "item_id": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD for athlete calendar only."},
                "week": {"type": "integer", "minimum": 1, "description": "Relative plan week."},
                "weekday": {"type": "integer", "minimum": 0, "maximum": 6, "description": "Monday=0."},
                "plan_id": {"type": "integer", "description": "Target plan for a native Strength copy."},
                "native_strength": {"type": "boolean", "description": "Use the native Strength template."},
                "dry_run": {"type": "boolean", "description": "Preview a native Strength copy without saving."},
                "athletes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Bulk mode (coach accounts): athlete names or IDs to "
                        "schedule the same template to, one workout each. "
                        "Returns per-athlete results. Mutually exclusive with "
                        "'athlete'."
                    ),
                },
            },
            "required": ["library_id", "item_id"],
        },
    ),
    Tool(
        name="tp_list_athletes",
        description="List athletes available to this account (coach accounts).",
        input_schema={
            "type": "object",
            "properties": {},
        },
    ),
    # --- Structured strength / gym workouts ---
    Tool(
        name="tp_search_exercises",
        description=(
            "Search standard and coach-created Strength Builder exercises with scope=all, or read by ID. "
            "Returns exercise IDs for tp_create_strength_workout. "
            "Lookup by exercise_id returns native parameters, instructions and video when available."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["snapshot", "all", "standard", "custom"],
                    "description": "Live catalogue scopes or the offline standard snapshot (default).",
                },
                "exercise_id": {"type": "string", "description": "Read the live exercise detail by exact ID."},
                "query": {"type": "string", "description": "Exercise name substring (case-insensitive)."},
                "limit": {"type": "integer", "description": "Max results, 1-100 (default 20)."},
                "muscle_group": {
                    "type": "string",
                    "description": "Optional muscle-group filter, e.g. 'glute', 'hamstring', 'chest'.",
                },
            },
        },
    ),
    Tool(
        name="tp_save_custom_exercise",
        description=(
            "Preview, create or update a coach-created Strength Builder exercise. "
            "Check live standard and custom titles and aliases first. Readback is mandatory. "
            "Supply equivalent_names from the coaching prescription to check alternate names."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "exercise_id": {"type": "string", "description": "Omit to create. Supply exact ID to update."},
                "equivalent_names": {"type": "array", "items": {"type": "string"}},
                "dry_run": {"type": "boolean", "default": True},
                "fields": {
                    "type": "object",
                    "description": "Native title, instructions, videoUrl, primaryMuscleGroups and parameters.",
                },
            },
            "required": ["fields"],
        },
    ),
    Tool(
        name="tp_batch_add_intermediate_strength",
        description=(
            "Add 1-8 native StructuredStrength Builder workouts (not text) "
            "to private Intermediate 24-week TEST Training Plan 684602, "
            "from approved canonical exercise blocks. Requires exact "
            "expected plan count. Defaults to dry-run; POST once per "
            "workout, with native readback; stops on provider drift."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Each {uid,week,day,title,instructions,blocks} "
                        "with week 1-22 and day TUE/WED/THU/FRI; "
                        "blocks use native Strength Builder exercise ids, "
                        "sets, and parameters."
                    ),
                },
                "expected_plan_count": {"type": "integer"},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["items", "expected_plan_count"],
        },
    ),
    Tool(
        name="tp_batch_add_beginner_strength",
        description=(
            "Add 1-8 native StructuredStrength Builder twins to the public "
            "First Ironman Beginner Training Plan 679801 only. Each item is "
            "anchored to one exact approved classic Strength source workout ID. "
            "The source classic workout is not deleted by this tool. Requires "
            "exact expected plan count; defaults to dry-run; POST once per "
            "workout with native membership/detail/video readback."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Each {source_workout_id,title,instructions,blocks}; "
                        "source_workout_id must be one of the 36 approved "
                        "Beginner classic Strength IDs."
                    ),
                },
                "expected_plan_count": {"type": "integer"},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["items", "expected_plan_count"],
        },
    ),
    Tool(
        name="tp_batch_delete_beginner_classic_strength",
        description=(
            "Delete 1-8 exact classic text Strength sources from public "
            "First Ironman Beginner plan 679801 only, but only after an exact "
            "native StructuredStrength twin exists at the same date/title. "
            "Defaults to dry-run; provider readback after every delete."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Each {source_workout_id,native_title,date}; source ID "
                        "must be one of the 36 approved Beginner Strength sources."
                    ),
                },
                "expected_plan_count": {"type": "integer"},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["items", "expected_plan_count"],
        },
    ),
    Tool(
        name="tp_create_strength_plan_lab_probe",
        description=(
            "LAB ONLY. Dry-run checks a known native Strength Builder in "
            "private sacrificial Training Plan 684543. When dry_run=false, "
            "attempts one plan-scoped Goblet 1x7 create on an observed provider "
            "route, with strict preflight and independent readback. Not for "
            "athletes or plan 684602. Never retry an ambiguous POST."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True},
            },
        },
    ),
    Tool(
        name="tp_create_strength_workout",
        description=(
            "Create a structured strength/gym workout on the athlete's calendar. "
            "Blocks of exercises (from tp_search_exercises) with sets and "
            "parameters (Reps, WeightKg, Duration, …)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Planned date YYYY-MM-DD."},
                "title": {"type": "string", "description": "Workout title, e.g. 'Upper Body'."},
                "instructions": {"type": "string", "description": "Optional session instructions."},
                "strength_duration_seconds": {"type": "integer", "minimum": 1},
                "is_hidden": {"type": "boolean"},
                "blocks": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Ordered blocks. Each block: {type: WarmUp|SingleExercise|"
                        "Superset|Circuit|CoolDown, title?, notes?, exercises: "
                        "[{id: '<library id>', notes?, sets: [{<param>: <value>}, ...]}]}. "
                        "Parameters: Reps, RepsPerSide, WeightKg, WeightLb, "
                        "WeightPerSideKg, WeightPerSideLb, WeightPercentage, Duration "
                        "(seconds), DistanceMeters/Km/Ft/Yd/Miles, HeightCm/M/In/Ft, "
                        "RPE, Watts, VelocityMetersPerSec, Cals. Superset/Circuit blocks "
                        "require the same number of sets for every exercise."
                    ),
                },
            },
            "required": ["date", "title", "blocks"],
        },
    ),
    Tool(
        name="tp_get_strength_summary",
        description="Get a strength workout's compliance summary (blocks/prescriptions/sets completed).",
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string", "description": "Strength workout ID."}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_get_strength_workouts",
        description=(
            "List structured strength/gym workouts in a date range. Strength "
            "workouts live on a separate API and do NOT appear in tp_get_workouts; "
            "use this to find them and their IDs, then tp_get_strength_workout for "
            "full detail. Returns date, title, duration, compliance, set totals, "
            "and an exercise preview."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Range start YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Range end YYYY-MM-DD (inclusive)."},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_strength_workout",
        description=(
            "Get a strength workout's full detail by ID: blocks, exercises, and "
            "sets with prescribed vs executed values (Reps, WeightKg, …), plus "
            "RPE, feel and compliance. Get IDs from tp_get_strength_workouts."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string", "description": "Strength workout ID."}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_update_strength_workout",
        description=(
            "Update an existing strength workout in place: replace or append blocks, "
            "retitle, change planned duration, set calendar visibility, or mark it complete. "
            "Move a future calendar workout in place with move_to_date (YYYY-MM-DD). "
            "Use plan_id with move_to_week and move_to_weekday for relative moves in a private Training Plan. "
            "Use dry_run=true to preview a move. Use IDs or a date range for a visibility batch. "
            "Preserves other data, including "
            "Garmin-derived TSS and the attached FIT file — so this is the correct "
            "way to fill in a device-synced workout that arrived with no structure. "
            "Never delete-and-recreate for that: exercise detail is rebuildable, "
            "HR-derived training load is not."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Strength workout ID."},
                "strength_duration_seconds": {"type": "integer", "minimum": 1,
                                             "description": "Recalculated planned duration in seconds."},
                "is_hidden": {"type": "boolean", "description": "Hide or show native athlete workouts."},
                "workout_ids": {"type": "array", "minItems": 1, "uniqueItems": True,
                                "items": {"type": "string"}, "description": "Native IDs for a visibility batch."},
                "start_date": {"type": "string", "description": "Inclusive start for calendar visibility."},
                "end_date": {"type": "string", "description": "Inclusive end for calendar visibility."},
                "plan_id": {"type": "integer", "minimum": 1, "description": "Owned private Training Plan."},
                "move_to_date": {"type": "string", "description": "New athlete date in YYYY-MM-DD."},
                "move_to_week": {"type": "integer", "minimum": 1, "description": "New relative plan week."},
                "move_to_weekday": {"type": "integer", "minimum": 0, "maximum": 6, "description": "Monday=0."},
                "blocks": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Blocks in the same shape as tp_create_strength_workout. "
                        "Omit to leave the existing structure untouched."
                    ),
                },
                "prescription_edits": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "block_id": {"type": "string"},
                            "prescription_id": {"type": "string"},
                            "set_id": {"type": "string"},
                            "parameter": {"type": "string"},
                            "value": {"type": ["string", "number"]},
                        },
                        "required": ["block_id", "prescription_id", "set_id", "parameter", "value"],
                    },
                    "description": "Edit existing prescribed set values in place, using native IDs.",
                },
                "title": {"type": "string", "description": "Optional new title."},
                "instructions": {"type": "string", "description": "Optional new instructions."},
                "mode": {
                    "type": "string",
                    "enum": ["replace", "append"],
                    "description": "replace (default) swaps the blocks; append adds after them.",
                },
                "mark_complete": {
                    "type": "boolean",
                    "description": (
                        "Mark every set complete and copy prescribed values into executed "
                        "ones, so the workout reports real volume. Use when logging a "
                        "session already performed."
                    ),
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Report what would change without writing.",
                },
            },
            "anyOf": [
                {"required": ["workout_id"]},
                {"required": ["workout_ids", "is_hidden"]},
                {"required": ["start_date", "end_date", "is_hidden"]},
            ],
        },
    ),
    Tool(
        name="tp_delete_strength_workout",
        description="Delete a strength workout by ID.",
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string", "description": "Strength workout ID."}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_list_groups",
        description="List the coach's athlete groups (TP exposes these as tags). "
                    "Returns id, name, athlete_count, is_default.",
        input_schema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="tp_list_athletes_in_group",
        description="List the athletes in one athlete group, with names resolved "
                    "from the coach's roster. Use tp_list_groups to get group_id.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {
                    "type": "string",
                    "description": "Group (tag) ID from tp_list_groups.",
                },
            },
            "required": ["group_id"],
        },
    ),
    Tool(
        name="tp_create_group",
        description="Create a new athlete group.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The group name."},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="tp_rename_group",
        description="Rename an athlete group. The default group cannot be renamed.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
                "name": {"type": "string", "description": "The new group name."},
            },
            "required": ["group_id", "name"],
        },
    ),
    Tool(
        name="tp_delete_group",
        description="Delete an athlete group (the grouping only — athletes are not "
                    "deleted). The default group cannot be deleted.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
            },
            "required": ["group_id"],
        },
    ),
    Tool(
        name="tp_add_athletes_to_group",
        description="Add one or more athletes to a group. Moving an athlete = add "
                    "to the new group + remove from the old one.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
                "athlete_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Athlete IDs to add.",
                },
            },
            "required": ["group_id", "athlete_ids"],
        },
    ),
    Tool(
        name="tp_remove_athletes_from_group",
        description="Remove one or more athletes from a group.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
                "athlete_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Athlete IDs to remove.",
                },
            },
            "required": ["group_id", "athlete_ids"],
        },
    ),
    Tool(
        name="tp_move_athletes_between_groups",
        description=("Move athletes between native coach groups/tags using add -> readback -> remove -> readback. "
                     "Default group is protected."),
        input_schema={
            "type": "object",
            "properties": {
                "from_group_id": {"type": "string"},
                "to_group_id": {"type": "string"},
                "athlete_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            },
            "required": ["from_group_id", "to_group_id", "athlete_ids"],
        },
    ),
]

# A complete copy uses an explicit independently verified target ID, not the
# process's last selected athlete. Preview and execution share one receipt.
TOOLS.append(Tool(
    name="tp_copy_training_plan_to_athlete",
    description=(
        "Copy a complete coach-owned plan into an empty athlete calendar interval, "
        "including classic workouts, native strength, native notes and binary PDFs. "
        "Preserves relative dates, prescribed content, order and chosen visibility. "
        "Default execute=false previews without writes; pass its source_digest as "
        "expected_source_digest for execution. Keep request_id unchanged for retries/resume. "
        "Creates independent copies, never a native linked-plan application or an Unapply. "
        "Unsupported or incomplete source data stops before copying; uncertain writes "
        "are reconciled and never blindly repeated."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "plan_id": {"type": "integer", "minimum": 1},
            "athlete_id": {"type": "integer", "minimum": 1,
                           "description": "Explicit target athlete ID verified in the current coach roster."},
            "start_date": {"type": "string", "description": "Target date for source plan day one, YYYY-MM-DD."},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 200,
                           "description": "Persistent operation ID; retain it across retries and resumed sessions."},
            "visible_through": {
                "type": ["string", "null"],
                "description": "Last visible date, inclusive; later copies are hidden. Omit for all visible.",
            },
            "expected_source_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$",
                                       "description": "Source digest from the preview; required when execute=true."},
            "execute": {"type": "boolean", "default": False},
        },
        "required": ["plan_id", "athlete_id", "start_date", "request_id"],
        "additionalProperties": False,
    },
))

TOOLS.append(Tool(
    name="tp_revise_transferred_classic_workouts",
    description=(
        "Preview or apply revised plan prescriptions to selected classic structured workouts already copied "
        "into an athlete calendar. Requires the original verified transfer receipt and exact source workout IDs. "
        "Keeps calendar IDs, local edits, date, visibility and attachments. Completed, locked or untraceable "
        "copies are skipped. Execute only with the preview digest. No copies, moves or deletions."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "plan_id": {"type": "integer", "minimum": 1},
            "expected_plan_title": {"type": "string", "minLength": 1},
            "athlete_id": {"type": "integer", "minimum": 1},
            "transfer_request_id": {"type": "string", "minLength": 1, "maxLength": 200,
                                    "description": "Original completed plan transfer's request_id."},
            "source_workout_ids": {"type": "array", "minItems": 1, "maxItems": 25, "uniqueItems": True,
                                   "items": {"type": "integer", "minimum": 1}},
            "execute": {"type": "boolean", "default": False},
            "expected_preview_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
        },
        "required": ["plan_id", "expected_plan_title", "athlete_id", "transfer_request_id", "source_workout_ids"],
        "additionalProperties": False,
    },
))

# ---------------------------------------------------------------------------
# Coach account support: inject 'athlete' parameter into all applicable tools
# ---------------------------------------------------------------------------
_ATHLETE_EXEMPT_TOOLS = {
    "tp_auth_status", "tp_refresh_auth", "tp_validate_structure",
    "tp_get_ironman_publisher_status",
    "tp_list_athletes", "tp_get_workout_types",
    "tp_publish_public_asset",
    "tp_attach_native_note_pdf",
    "tp_copy_training_plan_to_athlete",
    "tp_revise_training_plan_library_workouts",
    "tp_revise_transferred_classic_workouts",
    # Coach-scoped — enumerates methods under the caller's own user, not an athlete.
    "tp_get_zone_methods",
    # Strength exercise catalogue is scoped to the authenticated account.
    "tp_search_exercises", "tp_save_custom_exercise",
    # Hard-locked pilot, not athlete-scoped and never accepts override.
    "tp_create_strength_plan_lab_probe",
    "tp_batch_add_intermediate_strength",
    "tp_batch_add_beginner_strength",
    "tp_batch_delete_beginner_classic_strength",
    "tp_sync_intermediate_native_notes",
    # Coach-scoped (groups belong to the coach, not a targeted athlete).
    "tp_list_groups", "tp_list_athletes_in_group",
    "tp_create_group", "tp_rename_group", "tp_delete_group",
    "tp_add_athletes_to_group", "tp_remove_athletes_from_group",
    "tp_list_plan_folders", "tp_copy_training_plan", "tp_create_plan_folder",
    "tp_delete_training_plan", "tp_rename_plan_folder",
    "tp_move_training_plans", "tp_rename_training_plan",
    "tp_rename_library", "tp_copy_library_items", "tp_move_library_items", "tp_delete_library_items",
}

_ATHLETE_PARAM = {
    "type": "string",
    "description": "Target athlete name or ID (coach accounts only). Omit to use your own profile.",
}

for _tool in TOOLS:
    if _tool.name not in _ATHLETE_EXEMPT_TOOLS:
        _tool.input_schema["properties"]["athlete"] = _ATHLETE_PARAM


# ---------------------------------------------------------------------------
# Tool metadata: display titles + behaviour annotations
#
# Derived from tool names plus the explicit exception sets below, so a new tool
# gets correct metadata automatically when its name follows the conventions
# (tp_get_*/tp_list_* read, tp_delete_* destroy, tp_create_* create, ...) and
# only needs listing here when it does not. tests/test_tool_metadata.py guards
# every tool.
# ---------------------------------------------------------------------------

_READ_ONLY_PREFIXES = ("tp_get_", "tp_list_", "tp_download_", "tp_search_", "tp_validate_", "tp_analyze_")
_READ_ONLY_EXTRA = {"tp_auth_status", "tp_find_threshold_tests", "tp_propose_test_threshold"}

# DestructiveHint covers deletion AND modification that overwrites existing
# user data; the former may be irreversible, and the latter may lose an old
# value even when a user can enter another value later. TrainingPeaks confines
# these writes to the account selected by the authenticated session; the
# Publishing Gate additionally restricts real-athlete mutations.
_DESTRUCTIVE_TOOLS = {
    "tp_batch_delete_beginner_classic_strength",
    "tp_delete_availability",
    "tp_delete_equipment",
    "tp_delete_event",
    "tp_delete_group",
    "tp_delete_library",
    "tp_delete_library_items",
    "tp_move_library_items",
    "tp_rename_library",
    "tp_delete_note",
    "tp_delete_training_plan",
    "tp_delete_training_plan_other",
    "tp_delete_strength_workout",
    "tp_delete_workout",
    "tp_delete_workout_file",
    "tp_remove_athletes_from_group",
    "tp_rename_group",
    "tp_revise_training_plan_library_workouts",
    "tp_revise_transferred_classic_workouts",
    "tp_set_workout_note",
    "tp_update_equipment",
    "tp_update_event",
    "tp_update_ftp",
    "tp_update_hr_zones",
    "tp_update_library_item",
    "tp_update_note",
    "tp_update_nutrition",
    "tp_update_speed_zones",
    "tp_restore_zone_set",
    "tp_manage_zone_set",
    "tp_update_strength_workout",
    "tp_update_workout",
}

# Writes that append or create: repeating the call duplicates data. Updates,
# sets, deletes and membership changes converge on the same state and are
# therefore idempotent.
_NON_IDEMPOTENT_WRITES = {
    "tp_ironman_operator",
    "tp_add_note_comment",
    "tp_add_workout_comment",
    "tp_add_training_plan_library_workout",
    "tp_batch_add_training_plan_library_workouts",
    "tp_add_training_plan_note",
    "tp_attach_native_note_pdf",
    "tp_apply_training_plan",
    "tp_create_training_plan",
    "tp_copy_workout",
    "tp_copy_training_plan",
    "tp_copy_library_items",
    "tp_create_availability",
    "tp_create_equipment",
    "tp_create_event",
    "tp_create_group",
    "tp_create_library",
    "tp_create_library_item",
    "tp_sync_intermediate_native_notes",
    "tp_create_note",
    "tp_batch_add_intermediate_strength",
    "tp_batch_add_beginner_strength",
    "tp_create_strength_plan_lab_probe",
    "tp_create_strength_workout",
    "tp_save_custom_exercise",
    "tp_create_workout",
    "tp_create_zones",
    "tp_log_metrics",
    "tp_schedule_library_workout",
    "tp_upload_workout_file",
}

# The current tools access a bounded authenticated TrainingPeaks account,
# including its private athlete roster, libraries, calendar and settings.
# No tool accepts an arbitrary remote host, web URL or external recipient as
# an action destination. Per OpenAI's MCP annotation guidance, this is a
# closed-world workspace even though the API is hosted outside the Mac.
# For a future open-ended/web/public publishing tool, add it explicitly here.
_OPEN_WORLD_TOOLS: set[str] = {"tp_publish_public_asset"}

_TITLE_ACRONYMS = {"atp": "ATP", "ftp": "FTP", "hr": "HR", "prs": "PRs"}
_TITLE_OVERRIDES = {
    "tp_auth_status": "Check auth status",
    "tp_get_atp": "Get ATP (annual training plan)",
}


def _derive_title(name: str) -> str:
    words = name.removeprefix("tp_").split("_")
    words = [_TITLE_ACRONYMS.get(w, w) for w in words]
    return (words[0].capitalize() + " " + " ".join(words[1:])).strip()


for _tool in TOOLS:
    _read_only = _tool.name.startswith(_READ_ONLY_PREFIXES) or _tool.name in _READ_ONLY_EXTRA
    _tool.title = _TITLE_OVERRIDES.get(_tool.name, _derive_title(_tool.name))
    _tool.annotations = ToolAnnotations(
        read_only_hint=_read_only,
        destructive_hint=_tool.name in _DESTRUCTIVE_TOOLS,
        idempotent_hint=_tool.name not in _NON_IDEMPOTENT_WRITES,
        open_world_hint=_tool.name in _OPEN_WORLD_TOOLS,
    )


async def list_tools() -> list[Tool]:
    """List available tools (plain function - tests call it directly)."""
    return TOOLS


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------

# Map tool names to handler functions for cleaner dispatch
_TOOL_HANDLERS: dict[str, Any] = {}


def _handler(name: str):
    """Decorator to register a tool handler."""
    def decorator(fn):
        _TOOL_HANDLERS[name] = fn
        return fn
    return decorator


# --- Auth & Profile ---
@_handler("tp_auth_status")
async def _h_auth_status(args): return await tp_auth_status()

@_handler("tp_get_profile")
async def _h_get_profile(args): return await tp_get_profile()

@_handler("tp_list_athletes")
async def _h_list_athletes(args): return await tp_list_athletes()

@_handler("tp_list_groups")
async def _h_list_groups(args): return await tp_list_groups()

@_handler("tp_list_athletes_in_group")
async def _h_list_athletes_in_group(args): return await tp_list_athletes_in_group(group_id=args["group_id"])

@_handler("tp_create_group")
async def _h_create_group(args): return await tp_create_group(name=args["name"])

@_handler("tp_rename_group")
async def _h_rename_group(args): return await tp_rename_group(group_id=args["group_id"], name=args["name"])

@_handler("tp_delete_group")
async def _h_delete_group(args): return await tp_delete_group(group_id=args["group_id"])

@_handler("tp_add_athletes_to_group")
async def _h_add_athletes_to_group(args):
    return await tp_add_athletes_to_group(
        group_id=args["group_id"], athlete_ids=args["athlete_ids"]
    )

@_handler("tp_remove_athletes_from_group")
async def _h_remove_athletes_from_group(args):
    return await tp_remove_athletes_from_group(
        group_id=args["group_id"], athlete_ids=args["athlete_ids"]
    )

@_handler("tp_move_athletes_between_groups")
async def _h_move_athletes_between_groups(args):
    return await tp_move_athletes_between_groups(
        from_group_id=args["from_group_id"],
        to_group_id=args["to_group_id"],
        athlete_ids=args["athlete_ids"],
    )

@_handler("tp_refresh_auth")
async def _h_refresh_auth(args): return await tp_refresh_auth(browser=args.get("browser", "auto"))

# --- Workouts ---
@_handler("tp_get_workouts")
async def _h_get_workouts(args):
    return await tp_get_workouts(
        start_date=args["start_date"], end_date=args["end_date"],
        workout_filter=args.get("type", "all"),
    )

@_handler("tp_get_workout")
async def _h_get_workout(args): return await tp_get_workout(workout_id=args["workout_id"])

@_handler("tp_create_workout")
async def _h_create_workout(args):
    return await tp_create_workout(
        date_str=args["date"], sport=args["sport"], title=args["title"],
        duration_minutes=args.get("duration_minutes"),
        description=args.get("description"), distance_km=args.get("distance_km"),
        tss_planned=args.get("tss_planned"), structure=args.get("structure"),
        structured_workout=args.get("structured_workout"),
        subtype_id=args.get("subtype_id"), tags=args.get("tags"),
        feeling=args.get("feeling"), rpe=args.get("rpe"),
        is_hidden=args.get("is_hidden", False),
    )

@_handler("tp_update_workout")
async def _h_update_workout(args):
    selectors = {"workout_ids", "start_date", "end_date"}
    if selectors & args.keys():
        if args.keys() - (selectors | {"is_hidden", "dry_run", "expected_preview_digest"}):
            return {"isError": True, "error_code": "VALIDATION_ERROR",
                    "message": "Batch selectors support classic workout visibility only."}
        return await set_classic_visibility(
            args.get("is_hidden"), args.get("workout_ids"), args.get("start_date"), args.get("end_date"),
            args.get("dry_run", True), args.get("expected_preview_digest"),
        )
    if "workout_id" not in args or {"dry_run", "expected_preview_digest"} & args.keys():
        return {"isError": True, "error_code": "VALIDATION_ERROR",
                "message": "Supply a workout ID, or batch visibility selectors."}
    return await tp_update_workout(
        workout_id=args["workout_id"], sport=args.get("sport"),
        subtype_id=args.get("subtype_id"), title=args.get("title"),
        description=args.get("description"), date=args.get("date"),
        duration_minutes=args.get("duration_minutes"),
        distance_km=args.get("distance_km"), tss_planned=args.get("tss_planned"),
        tags=args.get("tags"), athlete_comment=args.get("athlete_comment"),
        coach_comment=args.get("coach_comment"), feeling=args.get("feeling"),
        rpe=args.get("rpe"), structure=args.get("structure"),
        structured_workout=args.get("structured_workout"),
        is_hidden=args.get("is_hidden"),
    )

@_handler("tp_delete_workout")
async def _h_delete_workout(args): return await tp_delete_workout(workout_id=args["workout_id"])

@_handler("tp_copy_workout")
async def _h_copy_workout(args):
    return await tp_copy_workout(
        workout_id=args["workout_id"], target_date=args.get("target_date"),
        title=args.get("title"), library_id=args.get("library_id"),
        source_plan_id=args.get("source_plan_id"), dry_run=args.get("dry_run", False),
    )

@_handler("tp_reorder_workouts")
async def _h_reorder(args): return await tp_reorder_workouts(workout_ids=args["workout_ids"])

@_handler("tp_unpair_workout")
async def _h_unpair(args): return await tp_unpair_workout(workout_id=args["workout_id"])

@_handler("tp_pair_workout")
async def _h_pair(args):
    return await tp_pair_workout(
        completed_workout_id=args["completed_workout_id"],
        planned_workout_id=args["planned_workout_id"],
    )

@_handler("tp_get_workout_comments")
async def _h_get_comments(args): return await tp_get_workout_comments(workout_id=args["workout_id"])

@_handler("tp_add_workout_comment")
async def _h_add_comment(args):
    return await tp_add_workout_comment(workout_id=args["workout_id"], comment=args["comment"])

@_handler("tp_get_workout_note")
async def _h_get_workout_note(args):
    return await tp_get_workout_note(workout_id=args["workout_id"])

@_handler("tp_set_workout_note")
async def _h_set_workout_note(args):
    return await tp_set_workout_note(workout_id=args["workout_id"], note=args["note"])

@_handler("tp_upload_workout_file")
async def _h_upload_workout_file(args):
    return await tp_upload_workout_file(
        workout_id=args["workout_id"],
        file_path=args.get("file_path"),
        file_data_base64=args.get("file_data_base64"),
        workout_day=args.get("workout_day"),
    )

@_handler("tp_download_workout_file")
async def _h_download_workout_file(args):
    return await tp_download_workout_file(
        workout_id=args["workout_id"],
        file_id=args["file_id"],
        output_path=args.get("output_path"),
    )

@_handler("tp_get_workout_fit_data")
async def _h_get_workout_fit_data(args):
    return await tp_get_workout_fit_data(
        workout_id=args["workout_id"],
        file_id=args.get("file_id"),
        sample_seconds=args.get("sample_seconds", 10),
        start_seconds=args.get("start_seconds", 0.0),
        end_seconds=args.get("end_seconds"),
        max_records=args.get("max_records", 1800),
    )

@_handler("tp_delete_workout_file")
async def _h_delete_workout_file(args):
    return await tp_delete_workout_file(
        workout_id=args["workout_id"],
        file_id=args["file_id"],
    )

@_handler("tp_validate_structure")
async def _h_validate_structure(args): return await tp_validate_structure(structure=args["structure"])

# --- Analysis & Peaks ---
@_handler("tp_get_workout_prs")
async def _h_get_prs(args): return await tp_get_workout_prs(workout_id=args["workout_id"])

@_handler("tp_get_peaks")
async def _h_get_peaks(args):
    return await tp_get_peaks(sport=args["sport"], pr_type=args["pr_type"], days=args.get("days", 3650))

@_handler("tp_analyze_workout")
async def _h_analyze(args):
    return await tp_analyze_workout(
        workout_id=args["workout_id"],
        sample_seconds=args.get("sample_seconds", 30),
        max_time_series_points=args.get("max_time_series_points", 2000),
    )

# --- Structured strength / gym ---
@_handler("tp_search_exercises")
async def _h_search_exercises(args):
    return await tp_search_exercises(
        query=args.get("query", ""), limit=args.get("limit", 20),
        muscle_group=args.get("muscle_group"), scope=args.get("scope", "snapshot"),
        exercise_id=args.get("exercise_id"))

@_handler("tp_save_custom_exercise")
async def _h_save_custom_exercise(args):
    return await tp_save_custom_exercise(
        fields=args["fields"], exercise_id=args.get("exercise_id"),
        equivalent_names=args.get("equivalent_names"), dry_run=args.get("dry_run", True),
    )


@_handler("tp_batch_add_intermediate_strength")
async def _h_batch_add_intermediate_strength(args):
    return await tp_batch_add_intermediate_strength(
        items=args["items"], expected_plan_count=args["expected_plan_count"],
        dry_run=args.get("dry_run", True))

@_handler("tp_batch_add_beginner_strength")
async def _h_batch_add_beginner_strength(args):
    return await tp_batch_add_beginner_strength(
        items=args["items"], expected_plan_count=args["expected_plan_count"],
        dry_run=args.get("dry_run", True))

@_handler("tp_batch_delete_beginner_classic_strength")
async def _h_batch_delete_beginner_classic_strength(args):
    return await tp_batch_delete_beginner_classic_strength(
        items=args["items"], expected_plan_count=args["expected_plan_count"],
        dry_run=args.get("dry_run", True))

@_handler("tp_create_strength_plan_lab_probe")
async def _h_create_strength_plan_lab_probe(args):
    return await tp_create_strength_plan_lab_probe(dry_run=args.get("dry_run", True))

@_handler("tp_create_strength_workout")
async def _h_create_strength(args):
    return await tp_create_strength_workout(
        date=args["date"], title=args["title"],
        blocks=args.get("blocks") or [], instructions=args.get("instructions"),
        strength_duration_seconds=args.get("strength_duration_seconds"), is_hidden=args.get("is_hidden"))

@_handler("tp_get_strength_summary")
async def _h_get_strength_summary(args):
    return await tp_get_strength_summary(workout_id=args["workout_id"])

@_handler("tp_get_strength_workouts")
async def _h_get_strength_workouts(args):
    return await tp_get_strength_workouts(
        start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_get_strength_workout")
async def _h_get_strength_workout(args):
    return await tp_get_strength_workout(workout_id=args["workout_id"])

@_handler("tp_update_strength_workout")
async def _h_update_strength(args):
    return await tp_update_strength_workout(
        workout_id=args.get("workout_id"), blocks=args.get("blocks"),
        title=args.get("title"), instructions=args.get("instructions"),
        mode=args.get("mode", "replace"),
        mark_complete=bool(args.get("mark_complete", False)),
        dry_run=args.get("dry_run", args.get("workout_id") is None),
        prescription_edits=args.get("prescription_edits"),
        strength_duration_seconds=args.get("strength_duration_seconds"), is_hidden=args.get("is_hidden"),
        workout_ids=args.get("workout_ids"), start_date=args.get("start_date"), end_date=args.get("end_date"),
        plan_id=args.get("plan_id"), move_to_date=args.get("move_to_date"),
        move_to_week=args.get("move_to_week"), move_to_weekday=args.get("move_to_weekday"))

@_handler("tp_delete_strength_workout")
async def _h_delete_strength(args):
    return await tp_delete_strength_workout(workout_id=args["workout_id"])

@_handler("tp_get_coaching_radar")
async def _h_get_coaching_radar(args):
    return await tp_get_coaching_radar(athlete_id=args["athlete_id"])

@_handler("tp_publish_public_asset")
async def _h_publish_public_asset(args):
    return await tp_publish_public_asset(
        source_url=args["source_url"],
        object_key=args["object_key"],
        content_type=args.get("content_type", "image/png"),
    )

# --- Fitness & Summary ---
@_handler("tp_get_fitness")
async def _h_get_fitness(args):
    return await tp_get_fitness(
        days=args.get("days", 90), start_date=args.get("start_date"),
        end_date=args.get("end_date"),
    )

@_handler("tp_get_weekly_summary")
async def _h_weekly_summary(args): return await tp_get_weekly_summary(week_of=args.get("week_of"))

@_handler("tp_get_atp")
async def _h_get_atp(args): return await tp_get_atp(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_create_training_plan")
async def _h_create_training_plan(args):
    return await tp_create_training_plan(
        title=args["title"], start_date=args["start_date"],
        week_count=args.get("week_count", 1),
        description=args.get("description"),
    )

@_handler("tp_add_training_plan_library_workout")
async def _h_add_training_plan_library_workout(args):
    return await tp_add_training_plan_library_workout(
        plan_id=args["plan_id"], library_id=args["library_id"],
        item_id=args["item_id"], workout_date=args["workout_date"],
    )

@_handler("tp_batch_add_training_plan_library_workouts")
async def _h_batch_add_training_plan_library_workouts(args):
    return await tp_batch_add_training_plan_library_workouts(
        plan_id=args["plan_id"], items=args["items"],
        dry_run=args.get("dry_run", True),
        expected_plan_title=args.get("expected_plan_title"),
        expected_preview_digest=args.get("expected_preview_digest"),
    )

@_handler("tp_add_training_plan_note")
async def _h_add_training_plan_note(args):
    return await tp_add_training_plan_note(
        plan_id=args["plan_id"], note_date=args["note_date"],
        title=args["title"], description=args["description"],
    )

@_handler("tp_attach_native_note_pdf")
async def _h_attach_native_note_pdf(args):
    return await tp_attach_native_note_pdf(
        target_type=args["target_type"], target_id=args["target_id"],
        note_id=args["note_id"], file_name=args["file_name"],
        source_url=args["source_url"], expected_sha256=args["expected_sha256"],
        expected_size_bytes=args["expected_size_bytes"],
        expected_note_title=args.get("expected_note_title"),
        expected_note_date=args.get("expected_note_date"),
    )

@_handler("tp_delete_training_plan_other")
async def _h_delete_training_plan_other(args):
    return await tp_delete_training_plan_other(
        plan_id=args["plan_id"], expected_title=args["expected_title"],
        dry_run=args.get("dry_run", True),
    )

@_handler("tp_list_plan_folders")
async def _h_list_plan_folders(args):
    return await tp_list_plan_folders(include_plans=args.get("include_plans", True))

@_handler("tp_copy_training_plan")
async def _h_copy_training_plan(args):
    return await tp_copy_training_plan(plan_id=args["plan_id"], title=args["title"])

@_handler("tp_delete_training_plan")
async def _h_delete_training_plan(args):
    return await tp_delete_training_plan(
        plan_id=args["plan_id"], expected_title=args["expected_title"])

@_handler("tp_create_plan_folder")
async def _h_create_plan_folder(args):
    return await tp_create_plan_folder(name=args["name"])

@_handler("tp_rename_plan_folder")
async def _h_rename_plan_folder(args):
    return await tp_rename_plan_folder(folder_id=args["folder_id"], name=args["name"])

@_handler("tp_move_training_plans")
async def _h_move_training_plans(args):
    return await tp_move_training_plans(
        plan_ids=args["plan_ids"], to_folder_id=args["to_folder_id"])

@_handler("tp_rename_training_plan")
async def _h_rename_training_plan(args):
    return await tp_rename_training_plan(plan_id=args["plan_id"], title=args["title"])

@_handler("tp_list_training_plans")
async def _h_list_training_plans(args): return await tp_list_training_plans()

@_handler("tp_get_training_plan")
async def _h_get_training_plan(args): return await tp_get_training_plan(plan_id=args["plan_id"])

@_handler("tp_get_training_plan_notes")
async def _h_get_training_plan_notes(args):
    return await tp_get_training_plan_notes(plan_id=args["plan_id"])

@_handler("tp_revise_training_plan_library_workouts")
async def _h_revise_training_plan_library_workouts(args):
    return await tp_revise_training_plan_library_workouts(
        plan_id=args["plan_id"], expected_plan_title=args["expected_plan_title"],
        items=args["items"], dry_run=args.get("dry_run", True),
        expected_preview_digest=args.get("expected_preview_digest"),
    )


@_handler("tp_get_training_plan_workouts")
async def _h_get_training_plan_workouts(args):
    return await tp_get_training_plan_workouts(
        plan_id=args["plan_id"], include_native_strength=args.get("include_native_strength", False),
    )

@_handler("tp_apply_training_plan")
async def _h_apply_training_plan(args):
    return await tp_apply_training_plan(plan_id=args["plan_id"], start_date=args["start_date"])

@_handler("tp_copy_training_plan_to_athlete")
async def _h_copy_training_plan_to_athlete(args):
    return await tp_copy_training_plan_to_athlete(
        plan_id=args["plan_id"], athlete_id=args["athlete_id"],
        start_date=args["start_date"], request_id=args["request_id"],
        visible_through=args.get("visible_through"),
        expected_source_digest=args.get("expected_source_digest"),
        execute=args.get("execute", False),
    )

@_handler("tp_revise_transferred_classic_workouts")
async def _h_revise_transferred_classic_workouts(args):
    return await tp_revise_transferred_classic_workouts(
        plan_id=args["plan_id"], expected_plan_title=args["expected_plan_title"], athlete_id=args["athlete_id"],
        transfer_request_id=args["transfer_request_id"], source_workout_ids=args["source_workout_ids"],
        execute=args.get("execute", False), expected_preview_digest=args.get("expected_preview_digest"),
    )

# --- Athlete Settings ---
@_handler("tp_get_athlete_settings")
async def _h_get_settings(args): return await tp_get_athlete_settings()

@_handler("tp_update_ftp")
async def _h_update_ftp(args):
    return await tp_update_ftp(ftp=args["ftp"], workout_type=args.get("workout_type", "bike"))

@_handler("tp_update_hr_zones")
async def _h_update_hr(args):
    return await tp_update_hr_zones(
        threshold_hr=args.get("threshold_hr"), max_hr=args.get("max_hr"),
        resting_hr=args.get("resting_hr"), workout_type=args.get("workout_type", "general"),
    )

@_handler("tp_update_speed_zones")
async def _h_update_speed(args):
    return await tp_update_speed_zones(
        run_threshold_pace=args.get("run_threshold_pace"),
        swim_threshold_pace=args.get("swim_threshold_pace"),
    )

@_handler("tp_manage_zone_set")
async def _h_manage_zone_set(args):
    return await tp_manage_zone_set(**{k: v for k, v in args.items() if k != "athlete"})

@_handler("tp_get_zone_snapshot")
async def _h_get_zone_snapshot(args):
    return await tp_get_zone_snapshot(args["expected_athlete_id"], args["snapshot_id"])

@_handler("tp_find_threshold_tests")
async def _h_find_threshold_tests(args):
    return await tp_find_threshold_tests(
        args["expected_athlete_id"], args["start_date"], args["end_date"],
    )

@_handler("tp_propose_test_threshold")
async def _h_propose_test_threshold(args):
    return await tp_propose_test_threshold(
        args["expected_athlete_id"], args["workout_id"], args["protocol"],
        args["lap_groups"], args.get("file_id"),
    )

@_handler("tp_restore_zone_set")
async def _h_restore_zone_set(args):
    return await tp_restore_zone_set(
        metric=args["metric"], workout_type_id=args["workout_type_id"],
        expected_athlete_id=args["expected_athlete_id"],
        expected_current=args["expected_current"], restore_snapshot=args["restore_snapshot"],
        dry_run=args.get("dry_run", True),
        expected_preview_digest=args.get("expected_preview_digest"),
    )

@_handler("tp_create_zones")
async def _h_create_zones(args):
    return await tp_create_zones(
        metric=args["metric"], workout_type=args["workout_type"],
        calculation_method=args["calculation_method"],
        threshold=args.get("threshold"), pace=args.get("pace"),
        max_hr=args.get("max_hr"), resting_hr=args.get("resting_hr"),
        distance=args.get("distance", 0),
    )

@_handler("tp_update_nutrition")
async def _h_update_nutrition(args): return await tp_update_nutrition(planned_calories=args["planned_calories"])

@_handler("tp_get_pool_length_settings")
async def _h_pool(args): return await tp_get_pool_length_settings()

# --- Health Metrics ---
@_handler("tp_log_metrics")
async def _h_log_metrics(args):
    return await tp_log_metrics(
        date=args["date"], weight_kg=args.get("weight_kg"), pulse=args.get("pulse"),
        hrv=args.get("hrv"), sleep_hours=args.get("sleep_hours"), spo2=args.get("spo2"),
        steps=args.get("steps"), rmr=args.get("rmr"), injury=args.get("injury"),
    )

@_handler("tp_get_metrics")
async def _h_get_metrics(args):
    return await tp_get_metrics(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_get_nutrition")
async def _h_get_nutrition(args):
    return await tp_get_nutrition(start_date=args["start_date"], end_date=args["end_date"])

# --- Equipment ---
@_handler("tp_get_equipment")
async def _h_get_equipment(args): return await tp_get_equipment(type=args.get("type", "all"))

@_handler("tp_create_equipment")
async def _h_create_equipment(args):
    return await tp_create_equipment(
        name=args["name"], type=args["type"], brand=args.get("brand"),
        model=args.get("model"), notes=args.get("notes"),
        date_of_purchase=args.get("date_of_purchase"),
        starting_distance_km=args.get("starting_distance_km"),
        max_distance_km=args.get("max_distance_km"),
        is_default=args.get("is_default", False),
        wheels=args.get("wheels"), crank_length_mm=args.get("crank_length_mm"),
    )

@_handler("tp_update_equipment")
async def _h_update_equipment(args):
    return await tp_update_equipment(
        equipment_id=args["equipment_id"], name=args.get("name"),
        brand=args.get("brand"), model=args.get("model"), notes=args.get("notes"),
        retired=args.get("retired"), is_default=args.get("is_default"),
        max_distance_km=args.get("max_distance_km"),
        wheels=args.get("wheels"), crank_length_mm=args.get("crank_length_mm"),
    )

@_handler("tp_delete_equipment")
async def _h_delete_equipment(args): return await tp_delete_equipment(equipment_id=args["equipment_id"])

# --- Events & Calendar ---
@_handler("tp_get_focus_event")
async def _h_focus_event(args): return await tp_get_focus_event()

@_handler("tp_get_next_event")
async def _h_next_event(args): return await tp_get_next_event()

@_handler("tp_get_events")
async def _h_get_events(args):
    return await tp_get_events(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_create_event")
async def _h_create_event(args):
    return await tp_create_event(
        name=args["name"], date=args["date"], event_type=args.get("event_type"),
        priority=args.get("priority"), distance_km=args.get("distance_km"),
        ctl_target=args.get("ctl_target"), description=args.get("description"),
    )

@_handler("tp_update_event")
async def _h_update_event(args):
    return await tp_update_event(
        event_id=args["event_id"], name=args.get("name"), date=args.get("date"),
        event_type=args.get("event_type"), priority=args.get("priority"),
        distance_km=args.get("distance_km"), ctl_target=args.get("ctl_target"),
        description=args.get("description"), workout_ids=args.get("workout_ids"),
    )

@_handler("tp_delete_event")
async def _h_delete_event(args): return await tp_delete_event(event_id=args["event_id"])

@_handler("tp_create_note")
async def _h_create_note(args):
    return await tp_create_note(
        date=args["date"], title=args["title"], description=args.get("description"),
    )

@_handler("tp_delete_note")
async def _h_delete_note(args): return await tp_delete_note(note_id=args["note_id"])

@_handler("tp_get_note")
async def _h_get_note(args): return await tp_get_note(note_id=args["note_id"])

@_handler("tp_update_note")
async def _h_update_note(args):
    return await tp_update_note(
        note_id=args["note_id"],
        title=args.get("title"),
        description=args.get("description"),
        date=args.get("date"),
        is_hidden=args.get("is_hidden"),
    )

@_handler("tp_get_note_comments")
async def _h_get_note_comments(args): return await tp_get_note_comments(note_id=args["note_id"])

@_handler("tp_add_note_comment")
async def _h_add_note_comment(args):
    return await tp_add_note_comment(note_id=args["note_id"], comment=args["comment"])

@_handler("tp_list_notes")
async def _h_list_notes(args):
    return await tp_list_notes(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_get_availability")
async def _h_get_avail(args):
    return await tp_get_availability(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_create_availability")
async def _h_create_avail(args):
    return await tp_create_availability(
        start_date=args["start_date"], end_date=args["end_date"],
        limited=args.get("limited", False), sport_types=args.get("sport_types"),
        description=args.get("description"),
    )

@_handler("tp_delete_availability")
async def _h_delete_avail(args): return await tp_delete_availability(availability_id=args["availability_id"])

# --- Workout Types ---
@_handler("tp_get_workout_types")
async def _h_workout_types(args): return await tp_get_workout_types()

@_handler("tp_get_zone_methods")
async def _h_zone_methods(args): return await tp_get_zone_methods(metric=args.get("metric"))

# --- Workout Library ---
@_handler("tp_get_libraries")
async def _h_get_libs(args): return await tp_get_libraries()

@_handler("tp_get_library_items")
async def _h_get_lib_items(args):
    return await tp_get_library_items(
        library_id=args["library_id"], native_strength=args.get("native_strength", False),
        full_details=args.get("full_details", False), offset=args.get("offset", 0),
        limit=args.get("limit"),
    )

@_handler("tp_get_ironman_publisher_status")
async def _h_ironman_publisher_status(args):
    return await tp_get_ironman_publisher_status()


@_handler("tp_ironman_operator")
async def _h_ironman_operator(args):
    return await tp_ironman_operator(
        job=args["job"],
        revision=args["revision"],
        operation=args.get("operation", "preview"),
        ack_scope=args.get("ack_scope"),
        target_plan_id=args.get("target_plan_id"),
    )

@_handler("tp_sync_intermediate_native_notes")
async def _h_sync_native_notes(args):
    return await tp_sync_intermediate_native_notes(
        mode=args.get("mode", "preview"),
        ack_library_id=args.get("ack_library_id"),
        max_items=args.get("max_items", 35),
    )

@_handler("tp_get_library_item")
async def _h_get_lib_item(args):
    return await tp_get_library_item(library_id=args["library_id"], item_id=args["item_id"])

@_handler("tp_create_library")
async def _h_create_lib(args): return await tp_create_library(name=args["name"])

@_handler("tp_rename_library")
async def _h_rename_library(args):
    return await tp_rename_library(library_id=args["library_id"], name=args["name"])

@_handler("tp_copy_library_items")
async def _h_copy_library_items(args):
    return await tp_copy_library_items(
        source_library_id=args["source_library_id"],
        to_library_id=args["to_library_id"],
        item_ids=args["item_ids"],
    )

@_handler("tp_move_library_items")
async def _h_move_library_items(args):
    return await tp_move_library_items(
        source_library_id=args["source_library_id"],
        to_library_id=args["to_library_id"],
        item_ids=args["item_ids"],
    )

@_handler("tp_delete_library_items")
async def _h_delete_library_items(args):
    return await tp_delete_library_items(
        library_id=args["library_id"],
        item_ids=args["item_ids"],
    )

@_handler("tp_delete_library")
async def _h_delete_lib(args): return await tp_delete_library(library_id=args["library_id"])

@_handler("tp_create_library_item")
async def _h_create_lib_item(args):
    return await tp_create_library_item(
        library_id=args["library_id"], name=args["name"],
        sport_family_id=args.get("sport_family_id"), sport_type_id=args.get("sport_type_id"),
        duration_hours=args.get("duration_hours"), tss=args.get("tss"),
        description=args.get("description"), structure=args.get("structure"),
        distance_meters=args.get("distance_meters"), strength_blocks=args.get("strength_blocks"),
        strength_duration_seconds=args.get("strength_duration_seconds"),
        seed_library_id=args.get("seed_library_id"), seed_item_id=args.get("seed_item_id"), dry_run=args.get("dry_run"),
    )

@_handler("tp_update_library_item")
async def _h_update_lib_item(args):
    return await tp_update_library_item(
        library_id=args["library_id"], item_id=args["item_id"],
        name=args.get("name"), duration_hours=args.get("duration_hours"),
        tss=args.get("tss"), description=args.get("description"),
        structure=args.get("structure"),
        workout_type_id=args.get("workout_type_id"),
        workout_sub_type_id=args.get("workout_sub_type_id"),
        distance_meters=args.get("distance_meters"), strength_duration_seconds=args.get("strength_duration_seconds"),
        strength_blocks=args.get("strength_blocks"), prescription_edits=args.get("prescription_edits"),
        dry_run=args.get("dry_run", False),
        clear_planned_duration=args.get("clear_planned_duration", False),
    )

@_handler("tp_schedule_library_workout")
async def _h_schedule_lib(args):
    return await tp_schedule_library_workout(
        library_id=args["library_id"], item_id=args["item_id"], date=args.get("date", ""),
        athletes=args.get("athletes"), native_strength=args.get("native_strength", False),
        dry_run=args.get("dry_run", False), plan_id=args.get("plan_id"),
        week=args.get("week"), weekday=args.get("weekday"),
    )


_TOOLS_BY_NAME = {_tool.name: _tool for _tool in TOOLS}


async def call_tool(name: str, arguments: dict[str, Any] | None = None) -> list[TextContent]:
    """Handle tool calls (plain function - tests call it directly).

    SDK v2 applies no argument validation of its own (v1's decorator validated
    against inputSchema), so required keys are checked here to keep missing-arg
    errors readable for the model instead of surfacing as internal errors.
    """
    logger.info("Tool call: %s", name)

    # A client may legally omit arguments entirely for no-arg tools.
    args = dict(arguments or {})
    # Extract athlete targeting for coach accounts and set context var
    athlete_target = args.pop("athlete", None)
    token = athlete_override.set(athlete_target)
    try:
        handler = _TOOL_HANDLERS.get(name)
        tool = _TOOLS_BY_NAME.get(name)
        if not handler or tool is None:
            result = {
                "isError": True,
                "error_code": "UNKNOWN_TOOL",
                "message": f"Unknown tool: {name}",
            }
        else:
            missing = [k for k in tool.input_schema.get("required", []) if k not in args]
            if missing:
                result = {
                    "isError": True,
                    "error_code": "INVALID_ARGS",
                    "message": f"Missing required argument(s) for {name}: {', '.join(missing)}",
                }
            else:
                result = await handler(args)

        return [TextContent(type="text", text=json.dumps(result, indent=2))]

    except Exception:
        logger.exception("Error in tool %s", name)
        error_result = {
            "isError": True,
            "error_code": "API_ERROR",
            "message": "An internal error occurred. Check server logs.",
        }
        return [TextContent(type="text", text=json.dumps(error_result, indent=2))]
    finally:
        athlete_override.reset(token)


# ---------------------------------------------------------------------------
# SDK v2 protocol adapters + server construction
# ---------------------------------------------------------------------------

# MCP Apps: stamp _meta.ui.resourceUri onto app-bound tools and serve their
# ui:// HTML resources. Hand-rolled wiring per the adoption PRD (the SDK's
# Apps extension targets MCPServer only).
apps.stamp_tools(TOOLS)

_TOOLS_LIST_TTL_MS = 3600000  # TOOLS is a module-level constant; 1h freshness hint


async def _on_list_tools(ctx: ServerRequestContext, params: PaginatedRequestParams | None) -> ListToolsResult:
    return ListToolsResult(tools=await list_tools(), ttl_ms=_TOOLS_LIST_TTL_MS)


async def _on_call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
    contents = await call_tool(params.name, params.arguments)
    return CallToolResult(content=list(contents))


async def _on_list_resources(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListResourcesResult:
    return ListResourcesResult(
        resources=[Resource(**r) for r in apps.list_resources()],
        ttl_ms=_TOOLS_LIST_TTL_MS,
    )


async def _on_read_resource(ctx: ServerRequestContext, params: ReadResourceRequestParams) -> ReadResourceResult:
    found = apps.read_resource(str(params.uri))
    if found is None:
        raise ValueError(f"Unknown resource: {params.uri}")
    mime, html = found
    return ReadResourceResult(contents=[TextResourceContents(uri=params.uri, mime_type=mime, text=html)])


server = Server(
    "trainingpeaks-mcp",
    version=__version__,
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
    on_list_resources=_on_list_resources,
    on_read_resource=_on_read_resource,
)
server.extensions[apps.EXTENSION_ID] = {}


async def _validate_auth_on_startup() -> bool:
    """Validate authentication on server startup."""
    cred = get_credential()
    if not cred.success or not cred.cookie:
        logger.warning("No credential stored. Run 'tp-mcp auth' to authenticate.")
        return False

    result = await validate_auth(cred.cookie)
    if result.is_valid:
        logger.info("Authentication valid (athlete_id: %s)", result.athlete_id)
        return True
    else:
        logger.warning("Authentication invalid: %s", result.message)
        return False


async def run_server_async() -> None:
    """Run the MCP server (async)."""
    logger.info("Starting TrainingPeaks MCP Server")
    if os.environ.get("TP_MCP_SKIP_STARTUP_VALIDATION") != "1":
        await _validate_auth_on_startup()

    private_bridge = None
    try:
        private_bridge = maybe_start_private_bridge()
        if private_bridge is not None:
            host, port = private_bridge.server.server_address
            logger.info("IRONMAN private read-only bridge listening on %s:%s", host, port)

        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        if private_bridge is not None:
            private_bridge.close()


def run_server() -> int:
    """Run the MCP server (entry point)."""
    try:
        asyncio.run(run_server_async())
        return 0
    except KeyboardInterrupt:
        logger.info("Server stopped")
        return 0
    except Exception:
        logger.exception("Server error")
        return 1
