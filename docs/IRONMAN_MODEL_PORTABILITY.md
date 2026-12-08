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
recovery. Wiring the waiting state to that ledger remains a separate integration
step. The agent definitions JSON is a versioned candidate, not an installed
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

Run from repository root in the existing dev environment:
    python -m pytest -q tests/test_ironman_model_inference.py

Next acceptance: independent CI on this isolated branch; recover historical tests
with synthetic identities only; audit the private frozen AI-3/AI-4 manifest in its
existing staging location using an authorized read-only path; wire the boundary
to existing durable request state; run a local model benchmark on representative
hardware only after approval and privacy review. Keep PR60 and V2 independent.
