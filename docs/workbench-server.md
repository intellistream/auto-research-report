# v4.0 workbench composition and release preparation

The private entry is `sage_vllm_daily.workbench.app:create_app`. It combines
T01 authentication (upstream PR #84) and T02 studies/reports (upstream PR #85).
The website depends on website PR #87. T04's PRs contain composition, acceptance,
release packaging and operating tools; they do not duplicate those components.

This delivery does not deploy Pages, create OAuth/DNS/tunnel resources, migrate a
production database, or stop a live anonymous service. All commands below require
reviewed versions and explicit paths. `/srv/research-workbench` and
`workbench.example.invalid` are examples, not discovered production resources.

## Entry, identity and persistence

The public Pages site remains public. Its research navigation links to a fixed
HTTPS workbench origin when configured. The private page, GitHub callback,
session API, research API and reports all use that one origin. No CORS, Quick
Tunnel discovery, anonymous fallback or public report directory is installed.

The app obtains the existing `InstanceLock`, rejects legacy/unknown tables and
initializes auth before research in `workbench.sqlite3`. Auth supplies current
membership and limits; research re-reads them inside its acceptance transaction,
owns the only generation ledger and uses the existing `ResearchWorker`.
There is no admin content override. The old `topics.api` router is never mounted.

Use a dedicated service account, read-only code/web releases and persistent,
private data and revocation directories (0700, database/journal/config 0600).
Do not put a database, journal, config, private report, diagnostic or test state
under the public website repository or static artifact. Preserve the SQLite
WAL/SHM files during normal running. Preserve the private initialized marker too: a missing database after successful initialization is refused rather than replaced with an empty history. Backups use SQLite's online backup API.

`WORKBENCH_REVOCATION_DIR/research-deletions.jsonl` is the latest write-ahead,
body-free deletion/expiry record. Preserve it separately from old database
snapshots. Never replace it with the journal from an older backup. Startup and
worker maintenance apply current retention; T04 also expires pending OAuth,
invitation and notice rows and retains auth audit/session-revocation metadata
for the configured audit period. Maintenance failures stop new generation.

## Build and configure

Use Python 3.11+ (acceptance used 3.12.16), the repository API dependencies, and
Node.js 22 for the website. The real SAGE/query implementation remains in this
repository; the test harness is never a production entry.

In a clean website checkout containing the reviewed T03 and T04 commits:

~~~sh
node scripts/build-workbench.mjs --output /absolute/new/web-release
~~~

The tool fixes the private build flag, root asset base and same-origin API,
clears legacy endpoint/proxy settings and refuses missing private UI capability,
dirty source, an existing output, symlinks or runtime database/key/log files.
It writes `workbench-release.json` with the source SHA and each file hash.
The backend verifies the receipt and serves only listed files. A normal Pages
build has no such receipt and is refused as a private artifact. Keep releases
immutable; receipt verification is a startup check, not a live file monitor.

Copy `deploy/workbench/service.json.example` to an explicit private config and
supply real values through the approved secret channel:

| Setting | Meaning |
| --- | --- |
| WORKBENCH_ORIGIN | Exact fixed HTTPS origin, no path/query/credential/temporary hostname |
| WORKBENCH_DATA_DIR | Dedicated persistent data directory, separate from all legacy data |
| WORKBENCH_REVOCATION_DIR | Persistent latest deletion facts, never rolled back with SQLite |
| WORKBENCH_WEB_DIR | Reviewed immutable workbench artifact |
| WORKBENCH_GITHUB_CLIENT_ID / WORKBENCH_GITHUB_CLIENT_SECRET | OAuth application for that origin |
| WORKBENCH_BOOTSTRAP_GITHUB_ID | Explicitly verified stable GitHub ID of first administrator |
| WORKBENCH_SESSION_ABSOLUTE_SECONDS / WORKBENCH_SESSION_IDLE_SECONDS | Suggested 7 days / 24 hours |
| WORKBENCH_DEFAULT_DAILY_LIMIT / WORKBENCH_DEFAULT_ACTIVE_LIMIT | Suggested 5 accepted generations/day / 1 unfinished, across all studies |
| WORKBENCH_REPORT_DAYS / WORKBENCH_STUDY_DAYS / WORKBENCH_AUDIT_DAYS | Suggested 90 / 180 / 90 days, separate policies |
| WORKBENCH_GLOBAL_ACTIVE_LIMIT | Suggested 10 unfinished jobs; not a measured load capacity |
| WORKBENCH_MINIMUM_FREE_BYTES | Default 256 MiB reserve; low disk stops new generation, does not delete promised history |
| WORKBENCH_MAINTENANCE | 1 stops new generation while preserving authenticated history access |
| RESEARCH_MODEL_BACKEND and its credential | Existing opencode-go or longcat report path |
| GITHUB_TOKEN / TOPIC_PDF_FONT | Existing source retrieval and reviewed CJK PDF font |

The placeholder config deliberately cannot log anyone in. No first-login
administrator, special identity header or fake-provider environment flag exists.
The callback is exactly `<WORKBENCH_ORIGIN>/auth/github/callback`. Confirm the
actual administrator/A/B IDs and final quota/retention policy before a pilot.

~~~sh
python scripts/run_workbench_server.py --config /absolute/private/service.json --check
python scripts/run_workbench_server.py --config /absolute/private/service.json --port 8767
~~~

Check mode opens no database or listener. Startup clears inherited settings,
sets a private umask, disables core dumps/privilege acquisition on Linux, and
runs one Uvicorn worker on 127.0.0.1 with no trusted proxy headers or access log.
Missing/unsafe OAuth, origin, model or static configuration fails safely.

Use the reviewed nginx or Named Tunnel example for the fixed origin. They are
alternatives; neither starts or registers anything. Preserve the exact Host.
Serve HTTPS externally: secure, HTTP-only host cookies must never be loosened
for a public HTTP host. The explicit loopback HTTP setting is only for local
development. Block unmatched proxy hosts, keep direct ports private and still
require the app's session on direct HTTP requests.

The Supervisor example rotates each log at 5 MiB with three backups. Application
logs use metadata-only formatting: arbitrary HTTP/library messages and
tracebacks are discarded, including OAuth URLs, Cookie values, questions and
report text. Proxy access logs contain time/method/status/bytes only. Review
platform, tunnel and monitoring diagnostics separately; local app tests do not
certify an unknown production logging platform.

`/healthz` is liveness. `/readyz` checks worker availability, maintenance, disk
reserve and the database role. It is not an OAuth, content-quality or production
acceptance result. Body input is bounded to 16 KiB/10 seconds at the entry;
auth has its own smaller JSON bound. Pending/global/member limits remain
separate from history retention.

## Offline operations: plan first

These tools never infer ownership from IP, browser, question or a known link,
and never shut down a service, change a tunnel, delete an archive or overwrite
a live database. All mutating operations default to dry-run.

Inventory every actual service, host/container direct port, tunnel, endpoint
publisher, cached frontend and fallback using an explicit copy of
`deploy/workbench/legacy-entries.json.example`:

~~~sh
PYTHONPATH=src python -m sage_vllm_daily.workbench.operations inventory --manifest /absolute/reviewed-entries.json
~~~

The output is an unverified closure checklist, not a network probe. It includes
anonymous submit/list/status, all three report formats, attachment variants and
the requirement to check every direct port/tunnel. Unknown old UUIDs do not
prove privacy; use disposable controlled evidence in the actual change window.

For an online consistent member backup, or a separate legacy anonymous archive:

~~~sh
PYTHONPATH=src python -m sage_vllm_daily.workbench.operations backup --source-db /absolute/member-data/workbench.sqlite3 --output-dir /absolute/private/backups --source-commit REVIEWED_40_CHARACTER_BACKEND_SHA
PYTHONPATH=src python -m sage_vllm_daily.workbench.operations archive-legacy --source-db /absolute/verified-anonymous/research.sqlite3 --output-dir /absolute/private/legacy-archives --source-commit REVIEWED_40_CHARACTER_LEGACY_SHA
~~~

Inspect the plan; append `--execute` only in the separately approved operating
window. Sources are read-only and outputs exclusively created. The backup
contains WAL-visible data, an integrity result, streaming hash, role and source version. Hashing and restore comparison avoid loading the whole report database into memory.
Legacy archive requires its existing explicit public audience marker; internal,
unmarked or mixed databases are refused and require separate review. No new
member receives a legacy job. Current reports are stored in the SQLite blobs;
if a different legacy version used external files, inventory and preserve those
files separately before any cutover. Do not infer that this tool copied them.

The archive is private and remains outside all web builds. Suggested daily
backups/7 copies and legacy archives/30 days still require an agreed policy;
this tool implements no automatic deletion.

## Restore without reviving deleted data or access

Restore needs the selected verified member-backup receipt, the latest member
database for authoritative current qualifications/usage, and the independently
preserved latest deletion journal. The current service must be stopped: execution
obtains its same directory lock. The target must be a new offline directory.

~~~sh
PYTHONPATH=src python -m sage_vllm_daily.workbench.operations restore-stage --receipt /absolute/backups/selected.json --current-db /absolute/current-data/workbench.sqlite3 --deletion-journal /absolute/latest-revocations/research-deletions.jsonl --target-dir /absolute/new/offline-restore --report-days 90 --study-days 180
~~~

Review the plan, then explicitly add `--execute` in an isolated recovery drill.
The tool checks checksum/role/deployment identity and that the journal contains
every current database tombstone. It applies current member status/limits and
usage, removes all restored sessions/OAuth/invitations/notices, replays deletion
and expiry, applies current retention and marks interrupted work honestly.
It never starts a worker or promotes the result to live.

If newer research, a renamed study or newer report state exists, restoration is
refused and `restore-pending.json` remains. The application will not start that
directory. Reconcile newer data with its owner and version evidence before
promotion; do not delete the marker to bypass the check. A ready receipt means
ready for reviewed startup and A/B acceptance, not automatically production safe.

If latest membership state or deletion facts are unavailable, keep the recovered
service offline and perform a separately reviewed reconstruction/revalidation.
An old backup alone cannot prove that a member remains authorized. Do not
recover old sessions or assume the missing journal was empty.

## Reviewed cutover and rollback

1. Confirm real fixed origin/OAuth callback, versions, administrator/A/B identities,
   durable paths, policy, budget and the actual old entry inventory.
2. Complete controlled and real-account A/B acceptance before exposing private
   operations. Keep all reports out of Pages and check proxy/platform logs.
3. In the approved window stop old anonymous submission, drain accepted work or
   record interruption, then create and verify its consistent private archive.
4. Disable every old service/direct port/tunnel/publisher and frontend fallback.
   Verify submit/status/preview/HTML/PDF/JSON/HEAD/attachment routes at every entry.
   Starting this new app alone does not close an old running service.
5. Configure the public Pages research origin and publish only after separate
   approval. Daily reports, topics and published MOD remain directly readable.
6. Re-run real fixed-entry A/B privacy, persistence, background work, shutdown,
   all-device logout, disable/re-enable, admin privacy and format downloads.
7. If acceptance fails, keep new data and ownership, set maintenance and stop new
   generation. Roll back only compatible code; do not replace newer data or
   reopen anonymous access. Investigate offline before a reviewed restart.

## Reproducible local acceptance

From a checkout combining the exact dependency commits and T04:

~~~sh
PYTHONPATH=src python -m pytest tests/test_workbench_auth.py tests/test_workbench_research.py tests/test_workbench_boundary.py tests/test_workbench_web.py tests/test_workbench_operations.py tests/test_workbench_logging.py tests/test_workbench_runner.py tests/test_workbench_integration.py tests/test_workbench_restore.py tests/test_topic_storage.py tests/test_topic_api.py tests/test_topic_public_api.py tests/test_topic_request_body.py
~~~

The combined tests use controlled GitHub providers and generation, actual
cookies/CSRF/routes/SQLite and the original worker. When the Windows CJK font is
available under WSL, the controlled generation tests use the original Chinese
PDF renderer too. No paid model is called. Integration test modules explicitly
skip if their unmerged T01/T02 code is absent; such a skip is not acceptance.

`tests/serve_workbench_acceptance.py` is an isolated, loopback-only browser
harness taking a new state directory and reviewed web artifact. It offers
clearly labeled controlled A/B/M identities and is never a production login
setting. Stop it after QA. Browser/HTTP test success does not certify real
GitHub OAuth, a fixed public HTTPS origin or production cutover.


### Concurrent local acceptance previews

The local-only browser harness uses port-specific cookie names. Browsers scope
cookies by host, not TCP port; using the same names in several preview ports
can otherwise replace a live session or consume another preview's login notice.
Keep each preview's explicit origin, immutable web artifact and isolated state
directory together. Existing pre-isolation previews may still conflict with
each other; a new harness process has its own names without changing or
deleting their state. This test configuration is not imported by production.
