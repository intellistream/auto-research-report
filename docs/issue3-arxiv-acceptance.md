# Issue #3 | arXiv first-stage collector: scope and acceptance

Baseline: `main` at `45152a7` (2026-10-29 Beijing). The #2 `SourceRetrieval` and shared `CollectionBundle` are not merged at this baseline.
This branch **does not modify** `schemas.py`, `pipeline.py` or `cli.py`. The collector is a standalone path; the daily pipeline does not call it yet.

## Commands (Windows PowerShell, conda active)

```powershell
# Format, lint, and offline tests
ruff format src/sage_vllm_daily/collectors/arxiv_collect.py src/sage_vllm_daily/collectors/arxiv_replay.py src/sage_vllm_daily/collectors/arxiv_sage.py scripts/arxiv_sage_collect.py tests/test_arxiv_collect.py tests/test_arxiv_replay.py tests/test_arxiv_reliability.py tests/test_arxiv_final.py tests/test_arxiv_sage.py tests/test_arxiv_pagination_regression.py
ruff check .
ruff format --check .
python -m pytest

# Real SAGE collect: one known paper, no model key (uses 1 arXiv request if service responds normally)
python scripts/arxiv_sage_collect.py --date 2017-06-13 --keyword 'Attention Is All You Need' --category cs.CL --category cs.LG --page-size 10 --max-requests 3 --max-pages 2

# Optional domain query (budget may produce partial if source contains more matches)
python scripts/arxiv_sage_collect.py --date 2026-10-28 --keyword 'vLLM' --keyword 'LLM serving' --category cs.DC --category cs.LG --max-requests 10 --max-pages 10

# Daily query plan configuration (see config file before using; can take several calls)
python scripts/arxiv_sage_collect.py --date 2026-10-28 --config config/arxiv_queries.example.json --max-requests 30 --max-pages 30

# Offline replay any archive, including partial/failed; no network
python scripts/arxiv_replay_smoke.py --input 'data/arxiv-sage/2017-06-13/arxiv-RUN_ID'

# Review diff before committing
git status -sb
git diff --check
git diff --stat
```

The true SAGE smoke uses `ArxivCollectionSource (BatchFunction) -> VerifyCollectionSink (SinkFunction)` and requires `isage==0.3.2.4`. It has been run successfully in a local Conda environment; see the receipts below. Run `sage-daily demo --date 2026-10-24` to confirm the original flow is unchanged.

## Configuration

`arxiv_sage_collect.py` takes either repeated `--keyword`/`--category` pairs or a single `--config` JSON file (exactly `{"keywords": [...], "categories": [...]}`; combining both forms is rejected).

| Flag | Default | Meaning |
| --- | --- | --- |
| `--date` | required | Beijing report date. The window is `[00:00, next 00:00)` local time, converted to UTC for `submittedDate`. |
| `--keyword` | repeatable | one query per keyword, sent as the phrase `all:"..."` |
| `--category` | repeatable, default none | OR-ed `cat:` alternatives applied inside every query |
| `--config` | none | keyword/category file; see `config/arxiv_queries.example.json` |
| `--output` | `data/arxiv-sage` | each run writes `<output>/<date>/arxiv-<run_id>/` |
| `--page-size` | 100 | `max_results` per request, 1..2000 |
| `--max-requests` | 30 | hard cap on HTTP attempts, retries included |
| `--max-pages` | 30 | cap on successfully parsed pages across all queries |
| `--max-records` | 500 | cap on unique in-window papers |
| `--max-raw-bytes` | 16,000,000 | cap on archived Atom bytes per run |
| `--max-elapsed-seconds` | 600 | wall-clock cap per run |

`max_attempts` (3), per-request timeout (20 s) and the retry-delay ceiling (60 s) are collector defaults and are not exposed on the CLI. Every budget is validated before the first request; an exhausted budget produces `partial`, never a silently truncated `complete`.

## File map

- `arxiv_query.py` — pure query planning: Beijing half-open window -> reproducible arXiv expression, stable `query_id`, `start`/`max_results` params. No HTTP.
- `arxiv_atom.py` — Atom/OpenSearch parsing: rejects DTD and entities, splits arXiv identity from version, validates abstract/PDF URLs and timestamps. No HTTP.
- `arxiv_collect.py` — bounded collection against `export.arxiv.org`: paced requests, 429/5xx/timeout retries honouring `Retry-After`, page/record/byte/time budgets, sha256 Atom blobs, per-query trace, `complete`/`partial`/`failed`.
- `arxiv_replay.py` — offline replay: verifies every archived blob against its sha256 and re-derives the normalized records, for complete, partial and failed runs, including the pagination-drift error. Verification proves archive consistency, not coverage.
- `arxiv_sage.py` — standalone SAGE graph `ArxivCollectionSource (BatchFunction) -> VerifyCollectionSink (SinkFunction)`; a minimal integration proof, **not** Issue #2's shared `SourceRetrieval`.
- `arxiv_sage_collect.py` — CLI over the SAGE graph: date, keyword/config, output root, budgets.
- `arxiv_collect_smoke.py` — collector-only CLI without SAGE, for debugging the HTTP layer.
- `arxiv_replay_smoke.py` — CLI over `arxiv_replay.py`.

## Paper and event semantics

- Stable paper identity `arxiv:<arxiv_id>` is **not** version identity; an `arxiv_id` is deduplicated across query hits. The observed `version`, `published`, `updated`, and exact Atom response ID are kept separately.
- `submittedDate` queries discover **first-submission candidates**. The API can return the most recently revised version when queried by keyword (for example, a 2017 submission is observed as v7). Later abstract contents are not historical v1 content. The first-submission timestamp is not the arXiv announcement date.
- The current adapter does **not** exhaustively discover historical version updates. Such coverage may be implemented in a separate version-aware plan or marked as a limitation. Do not claim otherwise.
- Query rules cover targeted terms and broader inference/serving terms. They are candidates, not verified performance or Ascend applicability. A known-paper recovery smoke is NOT a recall benchmark.
- `complete` means no detected missing pages/budget truncation **within the configured queries**, not exhaustive retrieval from arXiv. `verified_partial` means a partial archive was replayed faithfully, NOT that it is complete.
- The default request pacer applies within one collection process. Coordinate multiple processes sharing the same arXiv access. Query time window is Beijing `[00:00,next 00:00)` and results are re-filtered locally.

## Field mapping

`papers.jsonl` is derived only from the archived Atom bytes; the mapping is fixed so a reviewer can check any record against `raw/<sha256>.atom.xml`.

| Normalized field | Atom source | Note |
| --- | --- | --- |
| `record_id` | derived | `arxiv:<arxiv_id>`; paper identity only, never version identity |
| `source_type` | constant | `arxiv` — must never be written as `github` |
| `arxiv_id` | `<id>` path, version stripped | e.g. `1706.03762` |
| `version` | `<id>` suffix | the version **observed now**, not the version at submission |
| `title`, `abstract` | `<title>`, `<summary>` | whitespace-normalized |
| `authors` | `<author><name>` | order as returned |
| `categories` | `<category term>` | order preserved, duplicates removed |
| `primary_category` | `arxiv:primary_category@term` | may be null |
| `abs_url` | `<id>` | includes the observed version suffix |
| `pdf_url` | `<link title="pdf">@href` | may be null; host checked |
| `published` | `<published>` | ISO-8601 UTC; first-submission timestamp, not the announcement date |
| `updated` | `<updated>` | ISO-8601 UTC; last revision observed |
| `matched_query_ids` | collector | every query that returned this paper, deduplicated across queries |
| `response_ids` | collector | every attempt id (`r00001`, ...) that carried it |

`manifest.json` records `status`, `request` (budgets and filters), the Beijing window, `queries[]` per-query traces, `attempts[]` per-request records (`request_url`, `http_status`, `content_type`, `sha256`, `raw_file`, `error_code`, `body_truncated`, `retry_index`), `errors[]`, `statistics` and `coverage_limitations`. `sha256` and `raw_file` are always consistent or both null; a blob is never referenced without its digest.

## Issue checklist — evidence gates

1. **CLI/date/query/category/output** — **PASS**. A real SAGE command exercised all five inputs and produced an archive with raw Atom, manifest and normalized records.
2. **Real dated-window retrieval** — **PASS**. The 2017-06-13 known paper is archived with request URL, `captured_at`, sha256 and the raw Atom blob; replay re-verifies the bytes offline.
3. **Known-item retrieval coverage** — **PASS (bounded)**. 8 unique on-topic papers on 2026-10-21 plus the known 2017 paper. This is a smoke set, not a recall benchmark.
4. **Dedup/version** — **PASS** for cross-query dedup; **PARTIAL** for version events. `arxiv:2610.29820` hit two queries and merged into one record carrying both ids. Historical version *events* remain undiscoverable through `submittedDate`.
5. **Date/time/version/links** — **PASS** for what the archive supports. Window boundaries, `published`, `updated` and the versioned `abs_url` all come from the saved Atom; the historical v1 abstract is not reconstructed and is not claimed.
6. **Offline tests** — **PASS**. Partial, failed, retry, pagination, pagination-drift and tamper cases are covered and green locally.
7. **Shared #2 SourceRetrieval** — **BLOCKED**. The public contract lives in the unmerged PR #5; its `QueryTrace` and replay dispatch are GitHub-specific. `arxiv_sage.py` is a standalone bridge, not the shared path.
8. **Documentation/sample/checks** — **PASS (pending team review)**. This document and the local receipts cover the gate; a reviewed PR is still required.

## Handoff requirements to #2

- `RetrievalRequest.sources`: keep `ArxivSource` separate from `GitHubSource`.
- `QueryTrace`: use an arXiv-specific trace (query expression, page offsets, totalResults, pages, attempt refs, status), NOT fake `repository` or `qualifier`.
- `RawResponse`: support `application/atom+xml` and sha256 `.atom.xml` archive, with response ID and captured_at.
- `SourceRecord`: arxiv identity + abstract content and observed version metadata; no PR number.
- `SourceEvent`: initially `first_submission` with timestamp = published and `date_membership=in_window`; do not infer all `version_update` events from current `updated` value.
- `Material`: `paper_abstract`, content SHA-256, `versioned_record` for pinned version and captured_at; later version is not historical cutoff proof.
- `replay_collection` and `SourceRetrieval`: dispatch by source type and aggregate status without treating partial as empty success.

## Local verification receipts (2026-10-29, Beijing)

Environment: local Conda env, Python 3.12.16, `isage==0.3.2.4` (real SAGE runtime present), ruff 0.14.14, pytest 9.1.1.

- `ruff format` on the ten listed files: 8 reformatted, 2 unchanged. `ruff check .` clean; `ruff format --check .` reports 30 files already formatted.
- `python -m compileall -q src scripts tests`: exit 0.
- `python -m pytest`: **60 passed, 0 skipped**. `test_arxiv_sage.py` executed rather than skipping because `isage` is installed in this environment.
- `sage-daily demo --date 2026-10-24`: original graph unchanged, draft written under `outputs/2026-10-24/`.
- Replay of all five local archives: 3 × `verified` (1, 8 and 0 papers), 2 × `verified_failed` (the HTTP 429 runs below).
- Real SAGE collect, known item: `verified`, 1 query / 1 response / 1 paper, archive `data/arxiv-sage/2017-06-13/arxiv-6aa0c00b9768`. The archived record is `arxiv:1706.03762` at **v7**, `published=2017-06-12T17:57:34Z`, `updated=2023-08-02T00:41:18Z` — direct evidence that a first-submission query returns the currently published version.
- Real dated-window domain collect: `verified`, 3 queries / 3 responses / **8 papers**, archive `data/arxiv-sage/2026-10-21/arxiv-01c8320c1340`. `arxiv:2610.29820` matched two queries and was deduplicated into a single record carrying both query IDs.
- Sparse-window observation: the same expression family returned `totalResults=0` for 2026-10-22, 2026-10-23, 2026-10-25 and 2026-10-28, while `(all:"vLLM") AND (cat:cs.DC)` totals 208 all-time and 53 across 2026-10-01..28. A single day in this domain is genuinely sparse; `status=complete, records=0` is a correct result and must not be read as a collector recall failure.
- Tamper check on real bytes: flipping one byte of an archived `.atom.xml` raises `ValueError: Raw response SHA-256 mismatch`.

### Pagination drift guard (regression fix, 2026-10-29)

A same-query duplicate across pages used to be absorbed by record-level dedup: the run reported `complete` with `records=1` while `reported_total=2`. Root cause is that `offset` advanced by the number of returned entries, so a repeated page satisfied the loop's termination condition and the missing item was never observed.

- Fix: `collect_arxiv` tracks `arxiv_id` values returned within one query and emits `duplicate_result_in_query` (status `partial`) instead of accepting the page; papers shared by *different* queries remain legitimate dedup and still carry both query IDs.
- `replay_arxiv_collection` independently re-derives the same condition, verifies the archived page's pagination metadata and raw sha256, and rejects an archived duplicate error that the Atom bytes do not support. It also rejects unrecorded duplicates inside a successful page.
- Reproduced before the fix (`assert 'complete' == 'partial'` failed on the new test), fixed after: `tests/test_arxiv_pagination_regression.py` 2 passed, full suite **60 passed**, ruff clean, and every pre-existing archive still replays with its original status (`verified` or `verified_failed`).

### Upstream rate limiting observed (2026-10-29)

A multi-page real run (`--page-size 2`, `--max-requests 8`) on `2026-10-21` returned HTTP 429 on all 8 attempts, i.e. arXiv throttled this host after roughly 20 requests within ~15 minutes. The collector behaved as specified: three paced retries per query, then `failed`, archive `data/arxiv-sage/2026-10-21/arxiv-69cfab0f4327`, replay `verified_failed` with `responses=8, papers=0` and no raw blobs.

A second attempt after a ~3.5 minute cool-down (single query, `--page-size 2`) also returned 429 on all three retries (archive `data/arxiv-sage/2026-10-21/arxiv-39f0fc1cb2bf`, replay `verified_failed`). The throttle did not clear within that window, so retries were stopped rather than looped. **Multi-page live-pagination validation is therefore still outstanding** and must be repeated after a longer cool-down. The 3-second pacer is per-process and clearly insufficient for repeated interactive runs against one arXiv access; budget for a single deliberate run, not exploratory bursts.

All archives live under git-ignored `data/`. Nothing has been committed, pushed or opened as a PR from the working machine; `scripts/issue3_pr_prepare.ps1` runs the same gates and performs those steps only when the user executes it.

## Known missing features / scope statements

Persistent cross-run HTTP cache reuse, exact old-version event reconstruction, coordinated cross-process rate limit, and verified joint source `CollectionBundle` integration are **not** proven by this patch. Existing sha256 blobs deduplicate within a run; offline replay reuses archived bytes, without re-querying arXiv. Do not mark Issue #3 complete while the #2 shared contract integration remains pending.
