# Internal research execution service v1

This is a minimal internal service for research queries, not the daily-report pipeline
or a website account center. It reuses topics.jobs.ResearchWorker and lazily calls
topics.query.run_query; GitHub login, membership, personal quota, research/report ownership
and browser access belong to the independent website repository backend.

Install upstream API/generation dependencies in a dedicated environment. From this checkout:
PYTHONPATH=src python -m sage_vllm_daily.internal_engine.runner --config /absolute/private/engine.json --check
PYTHONPATH=src python -m sage_vllm_daily.internal_engine.runner --config /absolute/private/engine.json --port 8768

The runner binds 127.0.0.1 only, single process, no access log. A fixed internal reverse
proxy may provide private HTTPS. Never expose the old anonymous topics.api listener as a
fallback. The --check command refuses missing real producer dependencies and does not open
the execution DB or a listener. Tests inject a controlled producer and do not claim SAGE/
model calls succeeded.

The private JSON must be mode0600; include ENGINE_DATA_DIR, ENGINE_SERVER_TOKEN (32+ ASCII
random characters), ENGINE_GENERATION_CONFIG (default or a reviewed immutable configuration
identifier), RESEARCH_MODEL_BACKEND and its model credential. Supported backends and existing
model settings stay in the research project. OAuth/session/white-list settings are rejected.
HTTP_PROXY/HTTPS_PROXY/ALL_PROXY/NO_PROXY and lowercase variants can be explicitly preserved
for engine network access. No secrets belong in checked-in examples or frontend variables.
Change the configuration identity whenever the generation preset changes; the same execution
ID can never silently adopt a different request.

## Server-only protocol

All /internal/v1 and /readyz require exactly one Authorization: Bearer <server-token>.
Origin or Cookie headers are refused even with the token. No CORS. /healthz contains only
service liveness. Missing token configuration refuses construction/startup.
- PUT /internal/v1/executions/{UUID}: 202 new, 200 same immutable execution.
- GET the same path: durable status.
- GET its /artifacts/html, /artifacts/json, /artifacts/pdf: fixed bytes, length/type/hash ETag
  and X-Artifact-Version. No server-returned path/URL is followed.
- POST its /cancel or /ack, body {requestDigest}: cooperative cancellation or terminal GC.

PUT accepts exactly {protocolVersion:1,requestDigest,query,days,generationConfig,expiresAt}.
Digest covers the other five fields as UTF8 canonical JSON (ensure_ascii=False,
sort_keys=True,separators=(",",":"),allow_nan=False). expiresAt is fixed UTC integer epoch,
at most seven days ahead; query 2..120 characters, days 7/30/90/180/365.
No owner, GitHub credentials or personal limits accepted.

Same ID/digest always means the original execution, not a second generation. Different
digest 409 execution_conflict; unknown expired submission 422 execution_expired;
configuration mismatch 409 configuration_changed. A timeout is UNKNOWN: query the original
ID before repeating exactly the same request. No timeout refund or new model attempt.

Status directly includes protocolVersion,executionId,requestDigest,generationConfig,status,
started,stage,createdAt,updatedAt,startedAt,finishedAt,revision,cancelRequested,errorCode,
artifacts. Timestamps UTC epoch; monotonic revision and started never regress.
States queued/running/complete/failed/cancelled/cleared. A complete report requires JSON/HTML,
PDF is optional. Manifest per format {sha256,bytes,version:1,contentType}; each max64MiB.
The website validates all these facts before storing results in its own business DB.

Cancelling an UNKNOWN execution atomically reserves a cancelled/started=false tombstone.
A delayed matching PUT can only return that cancellation. Queued cancel never starts.
Running cancel is cooperative at existing progress/final-write checkpoints; physical model
execution need not stop instantly, but its late output is discarded. Acknowledgement only
clears terminal bytes/payload, retains ID/digest/started metadata forever, and is idempotent.
Running ack is 409 execution_active. A cleared ID is 409 execution_gone and cannot resurrect.

## Persistence and restart

ENGINE_DATA_DIR is a separate private0700 directory with executions.sqlite3 (0600). It has
only engine_meta and executions tables; website or anonymous/legacy schemas are rejected.
The original InstanceLock provides single-process ownership. The initialized marker prevents
silently starting from a missing DB. At restart queued executions remain queued; old running
executions become failed/interrupted with started=true, never automatically reexecuted.
Only an explicit website user retry creates a new execution and new personal charge.

The website alone owns charge/refund decisions. Before-start rejection/cancellation can
confirm no execution started; network uncertainty cannot. Membership disable/deletion facts
are applied immediately by the website, with cancellation and terminal acknowledgement
retried durably. Completed/cleared metadata never grants a browser report access.

Backup execution DB consistently and preserve its tombstones. Never restore an older engine
snapshot while permitting newer website dispatch mappings to resend without reconciliation.
No backup, migration, production listener or real model request is performed by these tools.
