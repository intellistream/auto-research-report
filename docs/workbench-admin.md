# Safe administration metadata

The composed private app augments the existing admin-only queue and daily usage
projections with current GitHub display names keyed by stable internal user ID.
The research module continues to authorize each request and own ordering, timing,
date validation and its single usage ledger. No job acceptance, quota, ownership,
session, membership or producer behavior changes.

Only the returned IDs are looked up in `wb_auth_members(user_id, github_login)`.
The composition does not search study names, questions, reports, artifacts or
secrets for identity information. Missing names remain null; clients can retain
the provided stable ID. Names are current display values, not a frozen historical
name at event time. This mapping works beyond the first member-list page.

## Existing routes and compatible fields

- `GET /api/admin/research/queue?limit=20&offset=0` keeps `jobs,total,limit,offset`
  and every existing job metadata field. Each item adds nullable `githubLogin`.
  `waitSeconds` and nullable `runningSeconds` are the research store's existing
  measured values. Jobs stay ordered by submission time and stable ID.
- `GET /api/admin/research/usage?day=YYYY-MM-DD` keeps the response's `day`, each
  row's `day`, and the original counters; rows add nullable `githubLogin`.
  Dates describe acceptance in Asia/Shanghai. `charged` already excludes refunds.
  No owner without usage that day is invented as a zero row. The compatible
  `active` field remains a current count and must not appear in the historical
  daily table. No model-cost or token figures are available.
- `GET /api/admin/audit?limit=50&offset=0` keeps `events,total,next_offset` and
  existing event fields. New fields are `actorType` (`member`, `system` or
  `unknown`), nullable `actorUserId`, `actorGithubLogin`, `targetUserId`
  and `targetGithubLogin`. The audit page uses a consistent read transaction
  for the two audit tables, total and names.

For authentication events, target identity comes from the original
`target_user_id`. Only verified automatic `research.job.complete`,
`research.job.fail` and `auth.administrator.bootstrap` events are system actors.
Their actor identity is null; the research event's recorded owner becomes its
target member. Other actorless events are unrecorded. Unknown actions do not
become system events just because their spelling resembles a known action.
The legacy `userId` field retains its original value for compatibility, including
the recorded research owner on automatic events.

Action and result facts remain intact. Historical `member.update` means only
an update of member settings; it does not identify the exact changed fields.
`job.fail` means generation failed even when the audit result is `ok` (the event
was recorded). It must never be presented as a successful report. Missing
targets/names are not inferred. Number expansion remains limited to existing
safe identifiers, exact times and results, with no private-content route.

All four admin APIs retain their existing membership/administrator checks and
no-store behavior. An administrator still cannot read another owner's study,
job or report in any format. There is no new identity-editing, cancellation,
retry, role, bulk or report-reading operation.

Member limit updates retain the authentication API's existing response
`{member}`. Frontends should use its confirmed values, save both fields for the
intended member, and disable unchanged or invalid input. Updating limits must
not reset usage or cancel previously accepted jobs.

Validation uses isolated controlled identities and actual HTTP/SQLite/worker
behavior; it does not establish real OAuth, public HTTPS or production rollout.
