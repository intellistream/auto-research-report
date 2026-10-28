# arXiv T5 offline fixtures

One real inference-kernel optimization paper: Jay Shah et al., *FlashAttention-3:
Fast and Accurate Attention with Asynchrony and Low-precision*, **2407.08608v2**.
Retrieved 2026-10-28. These are parser inputs, not evidence of a local reproduction
or of vLLM/Ascend end-to-end speedups.

- `2407.08608v2.atom.xml`: recorded response from
  `https://export.arxiv.org/api/query?id_list=2407.08608v2&max_results=1`.
- `2407.08608v2.html`: cropped from `https://arxiv.org/html/2407.08608v2`,
  whose paper is labelled CC BY 4.0. Attribution: the authors listed in Atom.
  Retains the original headings and first direct paragraph of S1, S3, S3.SS1,
  S4, S4.SS1 and S5, plus the complete Table 2 (`S4.T2`). The wrapper was
  simplified and markup reserialized; omitted text is not represented as a full
  paper snapshot. No benchmark numbers or prose were invented in this excerpt.
- `no-html.html`: synthetic HTTP 200 availability page. HTTP 404/410 and other
  failure scenarios are supplied by MockTransport in the tests.

All automated tests use these local files and synthetic in-memory mutations;
they never contact arXiv, sleep in real time, or require credentials.

## Integration conventions

Reuse `ArxivClient` per card for cumulative budgets and cached fixed-version HTML.
The four module functions additionally accept keyword-only `client` and
`retrieved_round` (default 0). The client accepts `ArxivConfig` and an optional
`httpx.Client`; `RequestPacer` supports a fake clock for offline tests. Intervals
below 3 seconds are rejected. Default limits: 12 requests, 120 seconds, 8 MB
decoded bytes, 3 attempts per request, 20 seconds per HTTP operation. Production
clients share process-wide pacing; multiple processes need an external shared
limiter. Redirects are rejected, including redirects to a different version.

`paper_meta` is the only tool that may resolve an unversioned ID. Its locator and
text contain the returned version. A client remembers the first resolved version;
all section/table/search calls require a fixed version. IDs hash source type,
locator and extracted text, and do not change with retrieval time/round.
HTML is normalized to readable text; captured source snapshots for v2 quote
validation must use that same representation.

`TOOL_SPECS` is a list of `{name, description, parameters, allowed_domains}`
dictionaries. Bind the corresponding client methods (and trusted retrieved_round)
in T9; no T3-specific registry adapter is assumed. `want=()` selects all sections.
Search is case-insensitive literal search, returning the first hit with up to 160
characters on either side per section/table; a genuine no-match returns `[]`.

T1 has no availability field. Missing HTML returns an EvidenceItem whose ID starts
with `arxiv_unavailable:` and whose text explicitly says it is a tool status, not
paper evidence. **T9 must call `is_unavailable(item)` and treat it as unsuccessful
retrieval, never as support for a claim.** Other transport/parsing/version errors
raise `ArxivError`; budgets raise `ArxivBudgetExceeded`. PDF parsing is deferred.
An optional future T1 status field would remove the need for this convention.

Requested table locators end in `#T<n>`. arXiv often actually uses `#S4.T2`;
the text's `HTML anchor:` line preserves that clickable original anchor. Header
rows and cells remain in order. Merged cells retain explicit rowspan/colspan
annotations, without inventing duplicated values. Unnumbered/layout/equation
tables are not returned. This is a LaTeXML section/table parser, not a PDF or
arbitrary publisher HTML parser.

The tools live in the `sage_vllm_daily.lookup` package so they do not shadow the
existing `evidence.py` v2 contract module. No shared schema changes are required for T5.

## Validation in the Windows task sandbox

All 60 new tests and the full 250-test suite passed. Ruff lint and format checks
passed (38 Python files). The initial plain pytest invocation hit WinError 5 in
34 pre-existing tests' tmp_path setup: Python's Windows mode=0700 directory ACL
made newly created pytest scratch directories inaccessible to this sandbox.
The successful full run changed only os.mkdir's 0700 mode to 0777 **inside that
test process**, disabled the cache provider and used a separate basetemp. No
repository test or production file was changed for this workaround:

```python
import os
import pytest

original = os.mkdir
os.mkdir = lambda path, mode=0o777, *args, **kwargs: original(
    path, 0o777 if mode == 0o700 else mode, *args, **kwargs
)
raise SystemExit(pytest.main([
    "-p", "no:cacheprovider", "--basetemp=.pytest_cache/t5-rerun", "--tb=short"
]))
```

Use a fresh basetemp beneath the workspace for a rerun. Ruff excluded `pytest-*`
and `.pytest-t5-validation` scratch directories; no source files were excluded.
Automated approval rejected the attempted cleanup of the inaccessible empty
scratch directories without a more specific reason. They were left in place;
successful-run artifacts were moved into ignored `.pytest_cache/t5-validation`.
No git write operations were performed.
