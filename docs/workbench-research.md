# Private research backend (v4.0 / T02)

A member owns multiple studies; a study owns independent generation attempts.
Each successful attempt retains one report with HTML, JSON and optional PDF.
Creating/renaming a study uses no generation quota. New generation never reuses
a successful report. Failure/retry remains in the same study and never
overwrites earlier reports.

This is a component, not an anonymous app. The composed workbench must supply
real session/CSRF dependencies and an active-member resolver. Missing
dependencies deny every private request. The legacy topics.api router is not
mounted here; disabling its deployed service/URLs is a separate deployment step.

## Composition

~~~python
from sage_vllm_daily.topics.jobs import ResearchWorker
from sage_vllm_daily.workbench.auth import require_admin, require_member
from sage_vllm_daily.workbench.research import (
    ResearchConfig, ResearchService, ResearchStore,
)

store = ResearchStore(
    "/absolute/private-data/workbench.sqlite3",
    member_resolver=auth.store.require_active_member,
    config=ResearchConfig(
        report_retention_seconds=90 * 86400,
        study_retention_seconds=180 * 86400,
        max_active_jobs=10,
    ),
)
store.recover_interrupted()
worker = ResearchWorker(store, query, pdf_renderer, model_identity=model_identity)
research = ResearchService(
    store,
    member_dependency=require_member,
    admin_dependency=require_admin,
    worker=worker,
    model_identity=model_identity,
)
app.include_router(research.router)
~~~

These are configurable pilot suggestions, not verified production capacity.
The composition layer supplies auth, query, pdf_renderer, model_identity, app
lifespan and the data-directory InstanceLock. Initialize auth in the same
database first. Start/stop/join the existing worker once under that lock.
No second research/model pipeline is introduced.

The resolver accepts resolver(user_id, connection=sqlite_connection), uses the
supplied connection, and returns server-side user_id, status="active", is_admin,
daily_generation_limit and active_job_limit. The quota reservation and job
creation re-read membership/limits in one BEGIN IMMEDIATE transaction.
Membership is checked again on reads and worker stage/completion boundaries.
Authentication and CSRF remain mandatory HTTP dependencies; the store does not
interpret cookies or client-provided owners. There is no fake-identity
production flag.

Only module-owned wb_research_* tables are created; global PRAGMA user_version
is unchanged. A legacy jobs/service_metadata table is rejected rather than
imported or assigned an owner.

## HTTP contract

Bodies use strict field allowlists; no request accepts an owner. Create, submit
and retry require one Idempotency-Key of 1–128 visible ASCII characters. Errors
use detail: {code,message} and never echo inputs/exceptions. Private responses
have Cache-Control: no-store, nosniff and Referrer-Policy: no-referrer.

| Method | Path | Body / result |
| --- | --- | --- |
| GET | /api/research/studies?limit=20&offset=0&search=... | {studies,total,limit,offset}; server-side owner filter |
| POST | /api/research/studies | {name,description?} → study,reused; 201/replay 200 |
| GET/HEAD | /api/research/studies/{study_id} | Study |
| PATCH | same | {name?,description?} |
| DELETE | same | 204; blocked with active children |
| GET | /api/research/studies/{study_id}/jobs | {jobs,total,limit,offset} |
| POST | same | {query,days?} → job,reused; 202 |
| GET/HEAD | /api/research/studies/{study_id}/jobs/{job_id} | Job |
| DELETE | same | 204; terminal record only |
| POST | same + /retry | {} → new attempt/replay; 202 |
| GET/HEAD | same + /report.html, .pdf, .json | Same report's formats; download=1 gives attachment |
| GET | /api/research/usage | Personal daily accounting, active count and limits |
| GET | /api/admin/research/queue | IDs, status, safe stage and timing; paginated |
| GET | /api/admin/research/usage?day=YYYY-MM-DD | Safe per-member counts; current Beijing date by default |

Study fields: id, name, description, createdAt, updatedAt, expiresAt,
reportCount, activeJobCount. Times are UTC ISO strings. expiresAt is null while
an active job protects the study. Viewing/downloading never reorders the list.

Job fields: id, studyId, display number, query, days, retryOf, status
(queued/running/complete/failed), stage, stageHistory, createdAt, updatedAt,
finishedAt, generatedAt, reportExpiresAt, reportExpired, reportVersion,
synthesisStatus, reviewStatus, hasPdf, report (available format → relative URL),
safe errorCode/error and retryable. File expiry and review status are separate
from generation status. Missing PDF does not fail HTML. IDs are opaque;
display numbers are not persistent keys. Questions remain 2–120 printable
characters and days is 7/30/90/180/365.

Illustrative shape, not actual private data:

~~~json
{
  "id": "opaque-job-id",
  "studyId": "opaque-study-id",
  "number": 2,
  "query": "A member-entered question",
  "days": 30,
  "status": "complete",
  "reportExpired": false,
  "report": {
    "html": "/api/research/studies/opaque-study-id/jobs/opaque-job-id/report.html",
    "json": "/api/research/studies/opaque-study-id/jobs/opaque-job-id/report.json"
  }
}
~~~

Wrong owner, wrong parent, missing/deleted study/job all give the same not_found
404. Administrators have no content override. All formats, HEAD and downloads
apply identical checks. Owners can distinguish report_not_ready 409,
report_expired 410, format_unavailable 404, and content_gone 410 for deleted
operation replay. Other safe categories: unauthenticated, member_inactive,
admin_required, invalid_input, invalid_idempotency_key, idempotency_conflict,
active_jobs, not_retryable, daily_limit, active_limit, queue_full, not_ready,
policy_unavailable, storage_unavailable. Rate limits include Retry-After.

## Accounting, recovery and privacy

The single ledger counts accepted/charged/refunded/succeeded/failed requests
across every study/device for an account, on Beijing calendar dates. Deleting
content does not erase charges. Duplicate confirmation or same-owner/
same-study/same-question in-flight merging costs nothing extra. Different
studies/accounts never share a task. New generation after success is fresh.

Failure before the worker starts real work refunds once; after search/model
work starts it remains charged. Retry is a new charge. Queue/not-ready
rejection creates neither job nor charge. Config changes before work refund.
Unstarted disabled-member jobs stop/refund; running work stops at its next
progress/completion boundary. Already dispatched calls cannot be recalled.

Queued work survives restart, running work becomes retryable interrupted, and
successful reports survive. Logout/browser closure does not cancel accepted
generation. The existing worker logs IDs/exception types, not messages.
Unknown stage names map to processing; fixed code maps supply failure text.
Admin responses never reuse private member payloads. Unknown resource usage
is null rather than a fabricated zero.

The wb_research_audit table contains actor ID, action, study/job IDs, time and
result only. Content lives in owned study/job rows, never in audit,
idempotency keys (hashes only), usage or deletion facts. Proxy/model/edge
diagnostic logging still needs deployment review; controlled tests do not
establish an arbitrary production proxy's configuration.

## Retention, deletion and backups

Report files expire independently after completion. Problem/range/status
remain in generation history until study expiry/deletion. New reports do not
extend old files. Study activity refreshes on create/edit, accepted generation
and completion/failure, never on reads. Active jobs/readable reports protect
the parent beyond its own deadline. There is no count-based eviction of
promised reports; capacity failure rejects new work.

Configurable pilot defaults: report 90 days, study 180 days, audit 90 days and
maintenance every 300 seconds. The existing worker's idle claim loop performs
due cleanup without new submissions; prune() supports explicit maintenance.
Expired files are denied immediately, independently of cleanup timing.

Single terminal-record deletion removes only that record/report. Study
deletion requires terminal children. Hash-only confirmations, the usage
ledger and revocation facts outlive content, preventing old requests from
recreating content or resetting quota.

Deletion/expiry fsyncs a mode-0600 append-only JSONL fact BEFORE removing
online content. Default: workbench.deletions.jsonl alongside workbench.sqlite3;
ResearchConfig.deletion_journal can specify a separate absolute path. Facts
contain kind/objectId/ownerUserId/studyId/at/reason, no body/title/question.

Restore with the LATEST authoritative journal, never the old snapshot's
journal. Initialization or replay_deletions() applies those facts plus current
expiry. An expired-report fact also stops an older queued/running snapshot
from regenerating that report. Keep this journal at least as long as every
restorable database backup. A DB-only restore cannot recover lost revocations.
This does not promise forensic removal from backups/WAL or downloaded files.
The auth/operations layer must revoke restored sessions.

## Validation boundary

The test_workbench_research suite uses controlled identities/generation with
real HTTP, SQLite, thread competition and the unchanged ResearchWorker.
It covers every format using GET/HEAD/download, owner/parent/admin isolation,
replay, multiple reports/retries, two deletion/retention layers, older-snapshot
restore, background execution and content-free projections/logs. It is not
real GitHub OAuth, a fixed-domain browser trial or a production migration.
T01 auth and T04 composition require joint acceptance before real frontend
users are told their research is private.
