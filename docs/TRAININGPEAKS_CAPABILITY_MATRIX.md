# TrainingPeaks operations coverage

Scope: canonical IRONMAN decision 05 December 2026, `IRONMAN_ALL_TP_OPERATIONS_ONE_ENGINE_DECISION_20261205`, and roadmap marker `IRONMAN_TP_CAPABILITY_UNIVERSE_SYSTEMATIC_AUDIT_20261205`. Baseline source: trusted commit `d86820d1`. The table records the available implementation per operation family and names the unresolved routes explicitly. A tool name proves a source route only. Each execution still binds the account, resource, source and destination and must produce its own readback.

## Resource and surface

| Resource | Workout Library | Training Plan | Athlete calendar | Cross-surface coverage |
| --- | --- | --- | --- | --- |
| Classic workout and Builder | Create, full read, in-place update with readback, copy/move/delete published | List/read, add library item, reviewed in-place patch, delete | Create/read/update/delete, reorder and copy. Classic hide/show by IDs or inclusive date range through a reviewed preview and per-workout readback | Library→Library/Plan/Athlete and Athlete→Library/Athlete have dedicated routes. Plan→Athlete verified for the preserved transfer case. Plan→Library, Athlete→Plan and incremental sync need verified adapters or tests for this exact direction. |
| Native Strength Builder | Full read, create from authored blocks, copy/move/delete. Title, instructions, planned duration, replacement blocks and targeted prescriptions use the native template writer | Native list/detail, library insertion, whole-plan copy, duration and prescription edits and relative moves for owned private plans | Native CRUD, planned duration edits, date moves and hide/show per ID, group or date range | Library→Plan/Athlete uses an independently verified destination and one-shot receipts. Plan/Athlete→Library have dedicated routes. Plan→Athlete verified in whole-plan transfer. See the lifecycle evidence below. |
| Native note | Native NoteTemplate historical writer for the reviewed batch, dedicated direct CRUD incomplete | List/add/delete, reviewed edit | Create/read/update/delete, comments | Plan→Athlete verified in full transfer. General NoteTemplate creation, copying or versioned sync across all directions needs direct readback. |
| PDF and technical media | Approved exercise video fields and URLs, NoteTemplate binary fidelity unverified | Attach native PDF and readback, tightly scoped retirement paths | Attach native PDF and readback, workout file operations separate | Plan→Athlete verified in full transfer with both PDFs. Arbitrary same-type copy/replace/remove paths need contract and LAB coverage. |
| Container and order | Folder create/list/rename/delete, item inventory and move | Folder create/list/rename/assign, private plan create/list/copy/delete, workout order | Dated calendar read, supported event/workout reorder | Plan→Athlete transfer uses relative days and dynamically inventories files. It produces independent calendar copies. Native applied-plan association, unapply, recurrence and incremental sync remain open. |
| Completed activity and device files | Creation from completed history is excluded from reusable template mutations | Planned content only | Read/attach/detach/pair/unpair via scope-specific device file tools | No export of another athlete's completed metrics as a new planned or completed instance. Whole-activity portability needs a separate verified contract. |
| Availability, equipment, events, goals, settings | Not a template surface | ATP and plan metadata are separate types | See families 10–15 below | Scope and provider type must be explicit. |

## Full capability universe

| # | Family | Available route or verified result | Open before unrestricted use |
| --- | --- | --- | --- |
| 01 | Identity, roster, permissions | Profile, roster, athlete settings, group membership and group CRUD | Onboarding, athlete sharing/revocation, subscription roles and locale/write scopes |
| 02 | Calendar and time | Workouts/events by date, reorder, copy and guarded plan→athlete transfer | General bulk shift, interval move preserving order/visibility, recurrences and applied-plan association |
| 03 | Workout create and revise | Classic calendar CRUD, library CRUD, reviewed plan edits and library insert. Generic structured batch insertion for accessible libraries and owned private plans, [verified in LAB](https://chatgpt.com/c/6b1726de-d75c-83eb-9631-8bdffe5386b6) with two libraries, exact readback and replay without duplicates. Selected classic plan workouts can be revised from current library values using a verified prior baseline and preview, [verified in LAB](https://chatgpt.com/c/6b172d33-fc98-83ea-bb90-64d7a2621286) for title, description, Builder, duration, preservation of a local edit, and replay with zero writes. | Cross-surface dispatch and automatic revision lineage for older copies |
| 04 | Native Builder | Shared distance/time builder, visual/metric QA, native Strength builder and catalogue | Mixed-target coverage and device rendering. Native Strength block replacement verified in Library, calendar and private Training Plan. |
| 05 | Workout Library | Folder management, classic/native inventory, edit/copy/move/delete. Native Strength creation verified in LAB | Permissions/sharing/lineage and complete return-path verification. Native duration and block replacement verified in LAB. |
| 06 | Plans | List/read/create/copy/delete, folders, insertion, reviewed patch. Mixed Winter plan→TEST and Giannoni verified. Completed transfer receipts record a baseline for selective in-place classic revisions of athlete copies. | Live LAB revision blocked before write by an unstable preview digest in PR67; stability correction requires fresh LAB proof. Older copies whose source version cannot be recovered, native apply/unapply, Dynamic plans, distribution properties |
| 07 | Notes, guide, PDF, media | Athlete notes, reviewed plan notes, scoped native PDFs. Two PDFs survived verified plan transfer | Generic NoteTemplate CRUD, version/replace and attachment transfer on all cross-surface routes |
| 08 | Completed and device data | Workout files, upload/download/delete, FIT detail, pair/unpair | Preservation of provenance and author-only data, provider-format and edge-case LAB matrix |
| 09 | Analysis and performance | Fitness, peaks, weekly summary, workout analysis, Fit details, coaching radar | Durability/decoupling and missing metrics require reliable input and explicit derivation |
| 10 | Tests, zones, settings | Settings, FTP, HR/pace zones, zone methods, pool length read | Native CSS/other threshold writers and historical recomputation contracts |
| 11 | Availability, recovery | Availability read/create/delete, notes, planned dates and native Strength calendar hide/show | LAB proof for edits after creation, native lock and injury/readiness workflow |
| 12 | Nutrition and wellness | Daily nutrition read/write, metrics read/log | External feeds, individual schemas and field-level coverage |
| 13 | Events, goals, ATP | Event CRUD, focus/next event and ATP read | ATP write, native goal lifecycle and forecast verification |
| 14 | Communication and notifications | Read/post athlete workout and note comments, private workout notes | Full feed/notification contract, general comment edit/delete, external messaging authorization |
| 15 | Equipment and devices | Equipment CRUD and file operations | Device provisioning, equipment assignment and sync/export equivalence |
| 16 | Coach workspace and Marketplace | Coach-authorized plan/folder ops and guarded known metadata paths | Sharing, dynamic roles, store publishing, buyers, pricing and payments require separate scopes |
| 17 | Versioning and portability | Drive archive, provider plan-copy/transfer fingerprints and receipts. Verified source and destination IDs and classic baseline in the transfer receipt, with a separate verified revision record. | Lossless export/import and incremental sync/restore for remaining resource types |
| 18 | Coach automations and QA | Existing radar/weekly summaries, signed and read-only orchestration components | End-to-end Manager/Prefect integration and safe scheduling/review transitions |
| 19 | Control plane | Proven scoped operator and transfer ledger; generic contract in PR18/19 | One typed dispatcher, independent receipt recovery, cross-worker locks and authorization for each adapter transition |

## Native creation

The existing `tp_create_library_item` entry point accepts either classic sport fields or native blocks, duration in seconds and explicit seed library/item IDs. The native seed comes from `tp_get_library_items(native_strength=true)` and the caller can reuse any owned undated template as a carrier. Preview is the native default. The actual operation uses the copy and save endpoints proven on 16 Winter templates out of the verified 35 in the shared Strength library. It compiles the new prescription with the same block compiler as athlete Strength, checks exercise media, reads the native object after every provider write, checks that other templates in the destination were preserved and never blindly repeats a POST. An unfinished copy is left under a deterministic draft title with its ID for reconciliation. The shared title and prescription readback prevents duplicate creation for a matching completed request.

Live release proof requires isolated LAB preview (zero writes), create, independent native readback, repeated invocation recognizing the same ID, and cleanup of only the disposable fixture when authorized. Mock provider cases cover denied/uncertain operations so failure paths need no destructive live probes.

## Native Strength lifecycle

| Operation | Workout Library | Athlete calendar | Training Plan |
| --- | --- | --- | --- |
| Create | Native authoring verified in LAB | Native authoring. Optional planned seconds and initial visibility in this revision | Library-to-plan application. Historical plan assembly writes authored blocks through the plan writer. Direct general authoring remains open |
| Read | Full native inventory and detail | Native inventory and detail with planned seconds and visibility | Optional native Strength membership and count reconciliation through the generic plan reader. Separate workout detail |
| Edit prescribed fields | Title, instructions, duration, existing prescribed values and full block replacement. Exact readback of untouched fields | Duration, title, instructions, existing prescribed values, blocks and completion. Planned structural changes require recalculated duration | Same native edit adapter for an owned private plan. No setting of athlete visibility or completion on plan templates |
| Copy or transfer | Same-type copy and receive native from athlete or plan through reviewed creation routes | From library or whole Training Plan. Single native copy between athlete calendars remains open | Library→plan works by relative week and weekday. Plan-to-plan exists at whole-plan level. Single native plan-to-plan copy remains open |
| Move | Native folder move with verified membership | In-place date move of planned workout | In-place move to relative week and weekday on owned private plan |
| Visibility | No athlete-calendar visibility semantics | Single ID, multiple IDs or inclusive date range. Only native Strength, with readback per ID. An executed workout cannot be hidden | Visibility is verified on the athlete copy. No native plan-level hide/show route established |
| Delete | Existing exact native item deletion | Existing native workout deletion | No verified generic native plan deletion route |

Calendar and private plan writers use the same full-document save and independently read back the unchanged ID and all protected data. A genuinely different prescribed value, attachment or video remains a failed verification. Library-to-calendar transfers establish a persistent intent before the provider POST. An existing exact match is verified without another POST. An uncertain or mismatched copy is reconciled against the destination before a new write is considered.

For planned prescription edits the coaching request supplies recalculated duration. It reflects warm-up, working and approach sets, both sides of unilateral exercises, actual recoveries, essential transitions and complementary modules. The caller verifies any affected title, dependent notes or PDF and weekly totals, then checks weekly muscle-group and movement-pattern coverage. Metadata-only changes such as visibility and moves do not change the prescribed dose.

New routes are candidates until deployed and verified live in LAB. The first operational checks are duration before and after transfer, hide/show by ID and by week, and replay with only a single copy. Plan and library edits require their own before/after evidence.

## Evidence for the shared dynamic catalog

Run `python scripts/ci/mcp_contract_audit.py` in the checked-out connector environment.
The JSON report derives from the connector's registrations and dispatch, without a
second tool inventory. It reports declaration/dispatch drift and marks handlers
that pass the argument dictionary indirectly as partially observed. The existing
metadata tests also bind the wording, published parameters and dispatch for the
Strength calendar move from PR62.

For a release check use `--observed observation.json` with the complete MCP
`tools/list` result, including all pages, and `server_name` and `server_version`
from the same connection's initialization. Include `complete: true`, an opaque
`endpoint_id` and `observed_at`. Supply `source_revision` only when the runtime's
loaded revision has independent release evidence. A package version or Git
branch tip alone does not establish the deployed revision. Missing evidence
produces an unknown result, while mismatched identity, descriptions, schema,
annotations or tool membership are reported separately. Observations are private
report inputs. They include no credentials, access grants, or claim of provider
verification. The shared architecture catalog can ingest the report as evidence.
