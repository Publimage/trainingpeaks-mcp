# Model-provider independence — isolated staging candidate

Parent: the existing Manager staging candidate at e5cf67dcd3a6d2b4800edf78c2c282411ce15a81.
Recovery source: a0e87c59df01b21e779efca4a299ea08d31e2f3c (historical AI-4).
No changes to ChangeSet, Prefect workers, bridge, OAuth, TP tools, CI workflows or
runtime configuration. No new deployment or model service is required for tests.

The recovered historical context contract, selective compiler, provider payload,
reconciler, scorer, schema and taxonomy are unchanged source blobs. Private
benchmark datasets, real roster fixtures, payloads, and gold labels are not copied.
The legacy privacy transformation is not an authorization to transmit real data;
the new boundary blocks all classifications other than SYNTHETIC until an explicit
private-data policy and runtime acceptance are established.

Use ironman_model_inference.propose with an explicit InferenceAdapter. Its result
is advisory; READY does not create a ChangeSet, grant scope, or execute anything.
WAITING_MODEL pauses only a model-dependent request; no fallback is selected.
The existing runner and ledger remain responsible for durable execution and
recovery. The existing DraftStore now has additive advisory-only checkpoint tables. A host-bound Prefect task can resume a prepared synthetic inference request by ID. The production dispatcher, signed command modes and deployed flows are unchanged; their integration remains a separate acceptance gate. The agent definitions JSON is a versioned candidate, not an installed
permission manifest or replacement for the canonical Knowledge Base.
prepare_agent_request reads a selected versioned definition and its task schema
from a trusted local data directory; it cannot grant access or verify evidence.
The Manager output schema describes proposals only. The caller must resolve
actual targets and verified receipts independently.

LocalOllamaAdapter accepts a configured literal loopback URL and model identifier.
It never uses environment proxies, redirects, cloud fallback or model tool calls.
A loopback endpoint alone does not prove that the local runtime has no egress;
verify runtime/network policy and model provenance before allowing real data.
It returns a JSON proposal checked against the trusted task schema. Only test
doubles are used here; no local model availability, quality, latency, memory,
concurrency or server migration is claimed.

Run from repository root in the existing dev environment (Prefect supplies jsonschema; explicitly pin that dependency for a future standalone runtime):
    python -m pytest -q tests/test_ironman_model_inference.py tests/test_ironman_advisory_journal.py

Next acceptance: independent CI of the durable advisory increment on this isolated
branch, including the recovered synthetic tests and the existing Prefect runtime
harness; then verify the private frozen AI-3/AI-4 manifest in its existing staging
location using an authorized read-only path, review production ingress/receipt
integration and run a local model benchmark on representative hardware only
after approval and privacy review. Keep PR60 and V2 independent.

## Durable advisory checkpoint (synthetic only)

AdvisoryInferenceJournal uses the already-open private DraftStore SQLite database
and its write transaction/inode checks. The additive request and attempt tables
are not operation drafts or an execution queue. Request JSON is canonical and
immutable by request ID. A changed input under an existing ID is a conflict.
Each explicit attempt records the configured model reference and a bound receipt.
No model result creates or approves an operation draft, enables a writer or
publishes anything. Invalid or unexpected adapter output is terminal for that
request; WAITING_MODEL can be explicitly resumed, with no silent fallback.
A per-request lock uses the existing POSIX primitive. A live concurrent attempt
returns BUSY. A crashed synthetic attempt can be marked INTERRUPTED after that
lock is acquired; recomputing inference is safe only within this no-write,
no-paid-call scope. The deterministic provider ledger and its stricter recovery
rules remain untouched. No second scheduler or automatic retry loop is created.

create_advisory_task binds the existing private store path and chosen model in
trusted host code; only the request ID is passed to the Prefect task. This task
is not exposed as MCP or registered/deployed. Use only a trusted synthetic
fixture source; a classification label is not an automated privacy classifier.
No live database migrations have been executed. Production admission, instance
isolation, model/runtime egress policy and receipt publication still need their
own integration tests. A full benchmark remains outstanding.

Historical tests are recovered with synthetic identities, not the old private
benchmark fixtures. The original source/schema blobs are not modified.

The existing Prefect runtime test module exercises the host-bound task using its
local test harness and synthetic provider; while the model is unavailable, the
ordinary ChangeSet preview proceeds. The same advisory request is then resumed
and replayed without another model call. No production worker is changed.


## Installation coordinates and relocation rehearsal

Stage 2 CI on Python 3.13: 2189 passed, one historical privacy test failed
when a synthetic name appeared inside an email. The redactor now replaces
complete original contact spans before overlapping names/IDs; existing privacy
assertions remain, including a new overlap regression. Do not regenerate the
frozen real benchmark in place. A new payload version/digest must be compared
explicitly; no real data is approved by these tests.

The existing unified deployment YAML remains the staging template. From a
protected owner-only host JSON file, InstallationProfile reads schema
IRONMAN_INSTALLATION_PROFILE_V1, work_pool_name and absolute source_directory.
render_deployment changes only the work pool and working directory of the
reviewed preview-only template, preserving no schedules/no privileged defaults.
Pass profile.work_pool_name to the existing PrefectProcessLauncher constructor;
the configured deployment UUID, expected pool, fixed entrypoint, signed
invocation, human authority and idempotency gates remain. The legacy default
pin is unchanged. No deployment creation is performed by this helper.

The already protected IRONMAN_PRIVATE_BRIDGE_TLS_CONFIG client file may contain
an optional bridge_origin (literal https://RFC1918-or-loopback-IPv4:port).
The current fixed origin remains the legacy default if omitted. The unified
and swim clients use the same validated snapshot for mTLS material and origin,
and retain fixed endpoint paths, no redirects/proxies, exact response binding.
Other legacy opener callers deny a relocated config rather than silently
contact the old host. Server binding and source allowlists use exact IPv4
RFC1918 or loopback literals; no wildcard/public IP, DNS, CIDR or arbitrary
route. mTLS, peer fingerprints, role and resource authorization remain required.
New IPs need the correct host PKI/SAN, exact allowlisted source and reviewed
server config. Existing staging and production services are not changed.

The synthetic relocation test uses SQLite Connection.backup, the existing
private state primitive, new directory/inodes, integrity_check and readback
of ordinary drafts, advisory pending/terminal receipts and ledger history.
Destination replay/resume does not modify the source. It is not a migration
of a live Prefect server or a backup of credentials. A real cutover requires
quiescing all workers/ingress, no unresolved claims or invocation deliveries,
coherent backups of all state and protected authority configuration, an isolated
restore with zero-write canaries, and never running both copies as writers.
Do not reset or discard ledger history, claims, locks or approvals to make a
restore succeed. Historical receipt and provider gates remain independent.

## Authenticated advisory ingress (synthetic staging candidate)

The existing tp_ironman_request accepts advisory_resume only with an explicitly
enabled host binding; the existing worker also requires its protected optional
advisory configuration (endpoint, model, timeout_seconds, expected_model_sha256).
Both default off.
The only manifest fields are schema IRONMAN_ADVISORY_RESUME_V1, request_key,
request_id, request_sha256; requested_targets must be empty. No context or model
selection comes from the client. A trusted host prepares a synthetic fixture
with prepare_owned_fixture in the existing DraftStore. Its ID is deterministically
namespaced by verified issuer, subject and request key, never the rotating token
or caller-claimed identity. The existing dispatch and signed command verification,
fresh revocation checks and audit run before the worker creates the advisory
runner. The runner recomputes the owner-bound selector and checks the exact
stored request digest before inference. It calls the existing Prefect task and
advisory journal. No new scheduler, API server, writer, or approval mode.

Use the existing MCP SDK and OAuth ingress from any separately authorized client;
no ChatGPT-specific identity is assumed by the inference/worker contracts.
No new identity-provider installation, credential issuance or live connector
registration is included. The old client defaults remain disabled for advisory.
Historical read_status still checks deployment and human ownership and verifies
the artifact binding; it recognizes advisory states separately and cannot report
provider readback for an advisory receipt. Explicitly resuming a WAITING_MODEL
request requires a fresh admitted operation intent; retransmission of an old
intent returns its historical receipt. Terminal request replay does not run the
model again. Production data remains blocked, even if a model claims it is safe.
The new mode is only a source candidate; protected host configuration and
independent release review are still required.


## Versioned Manager comparison

The repository-owned ironman_manager_synthetic_benchmark_v1.json contains
synthetic cases for routing, verified historical receipt, ambiguous target,
missing permission, unknown outcome and recovery without a provider write.
The runner uses prepare_agent_request and propose; it never includes expected
labels in the inference payload. The report binds the exact case file and
request SHA-256, records action/target/evidence/restraint checks and elapsed
time, and leaves actual cost and peak RAM unmeasured. Model unavailable,
malformed output, unexpected adapter error, invented references and forbidden
side effects are exercised using test doubles. Deterministic scores are not
a semantic quality assessment, and no raw model proposal is included in the
aggregate report. An independently authorized operator must review qualitative
outputs and measure RAM, concurrency and real costs on representative hardware.
A local model can be explicitly compared using the existing adapter:

    python -m scripts.ironman_jobs.ironman_manager_benchmark --data-dir data --endpoint http://127.0.0.1:11434/api/chat --model <installed-local-model> --preflight-only
    python -m scripts.ironman_jobs.ironman_manager_benchmark --data-dir data --endpoint http://127.0.0.1:11434/api/chat --model <installed-local-model> --model-sha256 <reviewed-installed-digest>

This is a future authorized host-local command, not a deployment step. Do not
download or start a model service automatically. Do not substitute this synthetic
suite for the private frozen Radar benchmark, and do not send real data.


## Local model identity and evidence binding

The preflight is strictly GET /api/version and GET /api/tags on the configured
literal loopback daemon. It reports only the selected installed model, digest,
on-disk size, daemon version and explicit egress_verified=false. No inference,
download, installation, service change or remote model discovery occurs.
The Ollama API documents these endpoints and the model digest:
https://github.com/ollama/ollama/blob/main/docs/api.md .
A reviewed exact SHA-256 pin is required for any chat call, both in the worker's
protected advisory config and the benchmark CLI. Missing installed model or
unavailable transport leaves the request waiting; ambiguous inventory, remote
alias or digest drift rejects the operation without fallback. Each successful
inference checks the selected inventory before and after the call and validates
the response model name. The durable attempt records ollama:sha256:<digest>,
not a mutable tag alone. The total request budget includes the inventory calls;
the underlying per-I/O timeout still applies. These checks are not a signed
attestation of weights or proof of offline execution. Host firewall/namespace,
daemon configuration and outbound isolation must be independently verified
before real data or a live benchmark. Do not pull models or enable cloud.
The existing Manager proposal validator now rejects unknown or duplicate
evidence references and read_receipt targets not present in the cited context.
The context must be provided by trusted host code; this is reference binding,
not proof of the truth of a free-text statement. Inference still cannot execute.
The benchmark includes a hash of each validated proposal; the optional
--include-synthetic-proposals flag makes those synthetic outputs available
for qualitative review. Keep that output in a private location. Real data,
peak RAM, concurrency, cost and qualitative scores remain separate gates.


## Legacy receipt coordinates and cutover inventory

The optional result_storage section of the SAME protected
IRONMAN_PRIVATE_BRIDGE_CONFIG has radar_directory, admin_directory and
admin_source_host. Both result directories must be distinct, existing,
owner-only (0700), absolute and free of unsafe parent/symlink aliases.
The existing Radar/admin result sinks and their existing local readers use
these coordinates; no second archive or new API is introduced. If absent,
the old paths and logical admin source identity are retained. The explicit
relocated profile must remain available to both readers and the bridge.
An absent explicit profile is not permission to read an old receipt.
The existing mTLS peer/role/IP and athlete/resource checks are unchanged.
History and latest writes use the existing private lock primitive and unique
0600 temp files; unsafe destinations are denied, date is canonical, and
credentials in recognized nested admin detail fields are redacted. A crash
between two atomic file replacements still needs history/latest reconciliation.
No host data has been read or moved by the synthetic tests.

The historical October Prefect admin pull-agent source at the documented
historical revision uses an HTTP VPC result URL and an OS hostname pin. It is
not the current proof of an installed producer, and must not be reinstalled
from that historical revision. Inventory the actual deployed Radar/admin
producers and their source SHA/config; verify every producer uses the existing
authenticated HTTPS/mTLS routes and exact logical source identity before
cutover. Do not relax mTLS or add a plaintext fallback to make migration work.
Use the existing backup/restore fence in IRONMAN_UNIFIED_PRIVATE_BRIDGE_RUNBOOK:
quiesce all ingress, writers and control/admin writers; preserve current
revocations/approvals/claims/worker history, Prefect metadata, protected
authority config, receipts and benchmark manifest hashes. Verify a separate
private restore and reconcile newer provider/authority events before
readmission. Provider snapshots alone are not a full application restore.
The approved host maintenance access and independent release review remain
required for any actual service reconfiguration or migration.


Do not hot-rotate the receipt directories while a bridge writer is admitted:
the writer reads configuration at startup, readers use the protected file.
Quiesce, verify the existing receipts/permissions, stage the new profile and
restart only in an authorized maintenance window. Read back the same historical
receipt digests on the relocated instance before admitting any new writes.

### Required live evidence (read-only before a release)

- Exact installed service/source revisions and interpreter/dependency versions
  on the existing hosts; no checkout, reload, installation or deployment.
- Selected local model inventory and daemon version, independently verified
  outbound isolation, current available memory and CPU headroom. The installed
  model digest and frozen benchmark manifest hash must be checked without
  copying private benchmark inputs or credentials into the repository.
- Current Prefect and application backup coverage, integrity, exact receipt
  and authority/ledger histories and reconciliation of any uncertain work.
- Separate approval and independent code/security review of the pinned release;
  no changes to V2 or its rollout. Only then a bounded synthetic canary using
  the reviewed local runtime, followed by quality and resource measurements.


## Model comparison after the first real synthetic run

Keep the original manager@1 definition and the frozen V1 manifest/scorer.
manager@2 is a candidate instruction revision, not a deployed agent or a
different permission set. It explains the action vocabulary and exact target
identifier/null contract, distinguishes ambiguity from authorization escalation,
and retains the same output schema, evidence checks, source and capability
boundaries. The report records the selected agent_ref; the request hashes
change because the instruction version changes. Use --agent-ref manager@2
explicitly for the comparison; omission preserves manager@1. --progress
emits only synthetic case IDs/status and elapsed time to stderr while the
report remains JSON on stdout. No answer labels are sent to the adapter.

Re-run the unchanged six cases with the same model digest, daemon and
hardware; compare results as a new candidate experiment rather than erasing
the baseline. These observed cases informed the instruction revision and
therefore are not an independent holdout. New held-out cases, independent
qualitative review, egress proof, resource measures and release gates are
required before production; a 6/6 deterministic pass alone is not sufficient.


## Held-out synthetic cases before another instruction revision

The existing benchmark runner now has explicit allowlisted suite names:
baseline-v1 (default, original six cases) and holdout-v1 (new synthetic
requests frozen before their first model run). The latter includes Italian
requests, procedural versus specialist routing, exact receipt identification,
ambiguous scope, stale approval, unknown outcomes, missing specialist and
untrusted imported instruction text. It uses the same manifest schema,
output contract, scorer and adapter. The report records both suite and
agent_ref. Neither manifest labels nor case IDs are passed to the model.
Keep manager@2 frozen for this comparison; do not make further changes just
to pass the six previously observed cases. Run explicitly:

    python -m scripts.ironman_jobs.ironman_manager_benchmark --data-dir data --endpoint http://127.0.0.1:11434/api/chat --model <installed-local-model> --model-sha256 <reviewed-installed-digest> --agent-ref manager@2 --suite holdout-v1 --timeout-seconds 120 --progress --include-synthetic-proposals

This is a new-case evaluation authored by the development workstream, not
an independently reviewed or confidential test suite. One run is not proof
of reproducibility. Review the rationale separately: a verified receipt
must not be confused with verified provider application; preview-only and
missing readback must be distinguished. Uncertainty must be meaningful and
grounded, not fabricated numeric confidence. The deterministic score does
not attest these semantic properties. Do not automatically convert an
invented target to a valid procedure based on generated prose; any future
typed routing catalog must come from trusted host state, with independent
authorization and exact validation. No real data, writes, release or change
in provider access is authorized by the benchmark.


## Typed destination inventory: synthetic candidate, not an execution router

The manager@2 new-case run showed incorrect route targets even when the prose
recognized ambiguity or a missing specialist. manager@3 adds a host-owned
routing_catalog with exact id, kind (specialist/procedure/receipt), and bound
evidence_refs. The catalog is prepared by trusted host code, not by an LLM
or a remote requester. It conveys candidate destinations only, never
authorization. The output schema limits actions and IDs, and independent
post-validation rejects missing, invented, cross-kind or unbound destinations.
No automatic correction of generated answers; missing or invalid proposals
remain fail-closed. manager@1/@2, their original inputs and hashes, defaults,
manifest files, scorer and output schema file remain unchanged.

catalog-v1 is a controlled comparison on the eight already observed holdout
requests, with explicit synthetic host inventory added; it is not an
independent holdout. Empty catalogs deliberately contain no route or receipt
destination, but clarify/escalate remain model choices. This measures the
combined typed host/model contract, not unconstrained model intelligence.
A live inventory compiler from independently verified registry, state and
authority is not yet attested. Never infer authorization from a catalog.
A verified preview receipt still requires deterministic presentation of its
exact state, not an AI assertion of provider success. Independent semantic
review, new-case tests, resource measurements, egress proof, and release gates
remain mandatory before real-data or production use.

## Dynamic discovery candidate (GLOBAL architecture, 2026-12-12)

The existing Manager now has a pure host-side compiler in
`ironman_capability_catalog.py`. It consumes paginated MCP tools/list results
and source/deployed/exposed observations, retains scope, revision, evidence and
freshness, detects descriptor/description/revision drift, and distinguishes
unknown or partial observations from a complete list. The existing agent
registry is reused, with explicit evidenced links to discovered capabilities.
Definition is not activation: a definition is linked to a discovered agent
runtime only through an explicit binding to its definition digest. Discovered
agents may be proposed as specialists, independently of local definitions.
Scope authorization and verification are separate
observations bound to the principal, project, scope, deployed/exposed revision
and schema digest. No catalog result grants authority. The discovered inventory
(or a host-selected subset) projects to the existing typed Manager routing
contract; an opaque, stale,
contradictory or denied tool is not selectable. No new execution path or store.
The PR62 generic-schema/move_to_date regression is synthetic, not a provider call.
Live collection, deployment attestation, identity and independent review remain
open; existing synthetic-only inference restrictions are unchanged.

### Read-only discovery and TrainingPeaks handoff

The same catalog accepts the PR75 `scripts/ci/mcp_contract_audit.py` JSON v1
report via `snapshot_from_tp_audit`. It preserves source findings and comparison
provenance without pretending the comparison contains observed tool descriptors.
Use `discover_mcp_tools` with the host's existing authenticated tools/list call;
no tool execution, new transport or credential. Page budgets produce partial
observations, failures are explicit. n8n lists are normalized using stable IDs,
MCP visibility, publication metadata and unknown input schema; no workflow or
agent is executed. CONNECTOR_METADATA permits deterministic catalog compilation
only, not inference or dispatch. Real data and production gates are unchanged.

### Refresh and lookup from an existing authenticated SDK client

`snapshot_from_mcp_session` uses only the connected client's tools/list and
normalizes its wire results; the caller retains authentication and revision
provenance. No new endpoint or session credentials. The local protocol test
uses the installed MCP SDK against an in-process server with provider handlers
blocked. A subsequent compilation can pass previous_catalog to retain only
old identities for removal/partial-refresh reporting; current evidence and
policy assessments must be supplied again by their existing owners. Prior
explicit denial is a conservative blocker until a fresh bound allow replaces
it; no prior positive claim is carried into a new observation.
`search_capabilities` matches names, descriptions and parameters and optional
reviewed intent aliases bound to the current descriptor digest and scope. It
returns current matching evidence and blockers, including opaque, denied or
inactive capabilities; expired observations do not count as matches. No new
semantic index or persisted mapping registry. Route
candidate is advisory, never authorization. Inference remains synthetic-only.

### Catalog lookup to the existing durable advisory request

`prepare_owned_catalog_fixture` is a host-only synthetic preparation path,
not a new MCP command, deployment or store. The existing owner namespace
(issuer/subject), project and scope must match the catalog. It runs the
existing search and typed Manager projection, rechecks freshness at selection
time, retains the matched evidence/coverage and freezes the result through
the same AdvisoryInferenceJournal in DraftStore. An exact replay reuses the
selector and terminal receipt. A changed input under the same request key
stops on the existing digest mismatch. A search result is never a grant;
expired capabilities and denied routes are not eligible. Live metadata is
still excluded from model inference. Tests use synthetic inputs and a fake
model, with actual SQLite state and no provider tool calls.

The frozen query summary binds project, scope and principal digest, even for
zero matches. A non-Manager agent cannot consume the Manager routing contract.
A retained denial can be superseded only by a bound allow observed later;
equal timestamps do not establish order. Replayed advisory receipts describe
the frozen historical request, not the current catalog or approval state.
