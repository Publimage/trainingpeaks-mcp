# TrainingPeaks operations coverage

Scope: canonical IRONMAN decision 05 December 2026, `IRONMAN_ALL_TP_OPERATIONS_ONE_ENGINE_DECISION_20261205`, and roadmap marker `IRONMAN_TP_CAPABILITY_UNIVERSE_SYSTEMATIC_AUDIT_20261205`. Baseline source: trusted commit `d86820d1`. The table records the available implementation per operation family and names the unresolved routes explicitly. A tool name proves a source route only. Each execution still binds the account, resource, source and destination and must produce its own readback.

## Resource and surface

| Resource | Workout Library | Training Plan | Athlete calendar | Cross-surface coverage |
| --- | --- | --- | --- | --- |
| Classic workout and Builder | Create, full read, in-place update with readback, copy/move/delete published | List/read, add library item, reviewed in-place patch, delete | Create/read/update/delete, reorder and copy | Library→Library/Plan/Athlete and Athlete→Library/Athlete have dedicated routes. Plan→Athlete verified for the preserved transfer case. Plan→Library, Athlete→Plan and incremental sync need verified adapters or tests for this exact direction. |
| Native Strength Builder | Full read, rename/instructions update, copy/move/delete. This PR adds create from authored blocks via native seed-copy/save | List/read through native path, add/copy from verified sources and whole-plan transfer. General in-place structural edit is open | Create/read/update/delete via native API | Library→Library/Plan/Athlete and Plan/Athlete→Library have separate routes. Plan→Athlete verified in whole-plan transfer. A route may be conditional on prescription, provider type and account ownership. |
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
| 03 | Workout create and revise | Classic calendar CRUD, library CRUD, reviewed plan edits and library insert | One request dispatch with exact scope across the three surfaces, incremental edit propagation |
| 04 | Native Builder | Shared distance/time builder, visual/metric QA, native Strength builder and catalogue | Native structural edit in Library/Plan, mixed-target coverage and device rendering across all combinations |
| 05 | Workout Library | Folder management, classic/native inventory, edit/copy/move/delete. Native creation implemented in this PR | Native structural updates, permissions/sharing/lineage, complete plan/athlete return paths, live create canary |
| 06 | Plans | List/read/create/copy/delete, folders, insertion, reviewed patch. Mixed Winter plan→TEST and Giannoni verified | Native apply/unapply, Dynamic plans, generic patch/rebase of existing independent copies, distribution properties |
| 07 | Notes, guide, PDF, media | Athlete notes, reviewed plan notes, scoped native PDFs. Two PDFs survived verified plan transfer | Generic NoteTemplate CRUD, version/replace and attachment transfer on all cross-surface routes |
| 08 | Completed and device data | Workout files, upload/download/delete, FIT detail, pair/unpair | Preservation of provenance and author-only data, provider-format and edge-case LAB matrix |
| 09 | Analysis and performance | Fitness, peaks, weekly summary, workout analysis, Fit details, coaching radar | Durability/decoupling and missing metrics require reliable input and explicit derivation |
| 10 | Tests, zones, settings | Settings, FTP, HR/pace zones, zone methods, pool length read | Native CSS/other threshold writers and historical recomputation contracts |
| 11 | Availability, recovery | Availability read/create/delete, notes and planned workout dates | Provider hide/lock outside confirmed transfer route, injury and readiness workflow with coach decision |
| 12 | Nutrition and wellness | Daily nutrition read/write, metrics read/log | External feeds, individual schemas and field-level coverage |
| 13 | Events, goals, ATP | Event CRUD, focus/next event and ATP read | ATP write, native goal lifecycle and forecast verification |
| 14 | Communication and notifications | Read/post athlete workout and note comments, private workout notes | Full feed/notification contract, general comment edit/delete, external messaging authorization |
| 15 | Equipment and devices | Equipment CRUD and file operations | Device provisioning, equipment assignment and sync/export equivalence |
| 16 | Coach workspace and Marketplace | Coach-authorized plan/folder ops and guarded known metadata paths | Sharing, dynamic roles, store publishing, buyers, pricing and payments require separate scopes |
| 17 | Versioning and portability | Drive archive, provider plan-copy/transfer fingerprints and receipts | Lossless export/import and incremental sync/restore across all resource types |
| 18 | Coach automations and QA | Existing radar/weekly summaries, signed and read-only orchestration components | End-to-end Manager/Prefect integration and safe scheduling/review transitions |
| 19 | Control plane | Proven scoped operator and transfer ledger; generic contract in PR18/19 | One typed dispatcher, independent receipt recovery, cross-worker locks and authorization for each adapter transition |

## Native creation

The existing `tp_create_library_item` entry point accepts either classic sport fields or native blocks, duration in seconds and explicit seed library/item IDs. The native seed comes from `tp_get_library_items(native_strength=true)` and the caller can reuse any owned undated template as a carrier. Preview is the native default. The actual operation uses the copy and save endpoints proven on 16 Winter templates out of the verified 35 in the shared Strength library. It compiles the new prescription with the same block compiler as athlete Strength, checks exercise media, reads the native object after every provider write, checks that other templates in the destination were preserved and never blindly repeats a POST. An unfinished copy is left under a deterministic draft title with its ID for reconciliation. The shared title and prescription readback prevents duplicate creation for a matching completed request.

Live release proof requires isolated LAB preview (zero writes), create, independent native readback, repeated invocation recognizing the same ID, and cleanup of only the disposable fixture when authorized. Mock provider cases cover denied/uncertain operations so failure paths need no destructive live probes.
