"""All responses are hand-written synthetic fixtures; no network is permitted."""

import inspect
import json
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from sage_vllm_daily.evidence import EvidenceCardV2
from sage_vllm_daily.lookup import github as gh
from sage_vllm_daily.schemas import EvidenceItem

FIXTURES = Path(__file__).parent / "fixtures" / "github"
REPO = "vllm-project/vllm"
PR = f"https://github.com/{REPO}/pull/42"
ROOT = f"/repos/{REPO}"
CUTOFF = datetime(2026, 10, 25, tzinfo=timezone.utc)


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(gh, "_utcnow", lambda: CUTOFF)

    def forbidden(*args, **kwargs):
        raise AssertionError("Real HTTP transport is forbidden in evidence tests")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    # Patch only the lookup module; subprocess also uses the stdlib time module.
    monkeypatch.setattr(gh, "time", SimpleNamespace(sleep=forbidden, monotonic=time.monotonic))


def test_offline_fixture_leaves_standard_library_waits_available():
    assert time.sleep(0) is None
    with pytest.raises(AssertionError, match="Real HTTP transport"):
        gh.time.sleep(0)


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.routes = {ROOT + "/pulls/42": [fixture("pr")]}
        for endpoint, name in (
            ("pulls/42/files", "files"),
            ("pulls/42/commits", "commits"),
            ("pulls/42/comments", "reviews"),
            ("issues/42/comments", "comments"),
        ):
            self.routes[ROOT + "/" + endpoint] = [
                fixture(name + "_page1"),
                fixture(name + "_page2"),
            ]
        for number in (7, 8, 11):
            issue = fixture("issue")
            issue.update(number=number, html_url=f"https://github.com/{REPO}/issues/{number}")
            if number == 8:
                issue["updated_at"] = "2026-10-27T00:00:00Z"
            if number == 11:
                issue["pull_request"] = {"url": gh.API + ROOT + "/pulls/11"}
            self.routes[ROOT + f"/issues/{number}"] = [issue]

    def handle(self, request):
        self.calls.append(request)
        assert request.url.host == "api.github.com"
        assert request.method == "GET"
        assert request.url.path in self.routes, f"Unexpected endpoint: {request.url.path}"
        pages = self.routes[request.url.path]
        page = int(request.url.params.get("page", "1"))
        headers = {}
        if page < len(pages):
            headers["Link"] = (
                f'<{gh.API}{request.url.path}?per_page=100&page={page + 1}>; rel="next"'
            )
        return httpx.Response(200, json=pages[page - 1], headers=headers)

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handle), follow_redirects=True)


@pytest.fixture
def api():
    return FakeGitHub()


def call(function, client, **kwargs):
    kwargs.setdefault("report", gh.RetrievalReport())
    return function(REPO, 42, retrieved_round=2, client=client, **kwargs)


def test_file_pagination_priority_locators_and_identity(api):
    report = gh.RetrievalReport()
    with api.client() as client:
        items = call(gh.pr_files, client, max_patch_chars=1000, report=report)
        again = gh.pr_files(
            REPO,
            42,
            max_patch_chars=1000,
            retrieved_round=3,
            client=client,
            report=gh.RetrievalReport(),
        )
    assert type(items) is list and all(isinstance(item, EvidenceItem) for item in items)
    assert [item.locator for item in items] == [
        PR + "/files#benchmarks/perf.py:L2-L4",
        PR + "/files#benchmarks/perf.py:L41-L41",
        PR + "/files#tests/data%20sample.bin",
        PR + "/files#src/kernel.py:L10-L11",
    ]
    assert all(item.retrieved_at == CUTOFF and item.retrieved_round == 2 for item in items)
    assert [item.item_id for item in items] == [item.item_id for item in again]
    assert report.missing_patches == 1 and report.requests == 3
    assert api.calls[1].url.params["per_page"] == "100"
    assert api.calls[2].url.params["page"] == "2"


def test_path_filter_and_total_per_file_patch_cap(api):
    report = gh.RetrievalReport()
    with api.client() as client:
        items = call(
            gh.pr_files, client, path_filter="benchmarks/*", max_patch_chars=80, report=report
        )
    assert all("benchmarks/" in item.locator for item in items)
    assert sum(len(item.text) for item in items) == 80
    assert report.truncated_patches == 1 and report.missing_patches == 0


def test_deletion_only_hunk_uses_old_lines_and_escapes_path(api):
    row = api.routes[ROOT + "/pulls/42/files"][0][0]
    row.update(filename="old#file: x.py", patch="@@ -8,2 +7,0 @@\n-a\n-b")
    with api.client() as client:
        items = call(gh.pr_files, client, path_filter="old*", max_patch_chars=1000)
    assert items[0].locator == PR + "/files#old%23file%3A%20x.py:L8-L9"


@pytest.mark.parametrize(
    "function,expected,filtered",
    [
        (gh.pr_issue_comments, ["#issuecomment-101", "#issuecomment-103"], 2),
        (gh.pr_review_comments, ["#discussion_r201"], 1),
    ],
)
def test_comments_paginate_and_filter_created_and_updated_times(api, function, expected, filtered):
    report = gh.RetrievalReport()
    with api.client() as client:
        items = call(function, client, as_of=CUTOFF, report=report)
    assert [item.locator for item in items] == [PR + suffix for suffix in expected]
    assert report.filtered_comments == filtered
    assert report.requests == 2


def test_filter_counts_are_visible_without_report(api):
    with (
        api.client() as client,
        pytest.warns(gh.EvidenceCoverageWarning, match="filtered_comments=2"),
    ):
        gh.pr_issue_comments(REPO, 42, retrieved_round=0, as_of=CUTOFF, client=client)


def test_historical_files_check_all_commit_pages(api):
    report = gh.RetrievalReport()
    with api.client() as client:
        items = call(gh.pr_files, client, as_of=CUTOFF, max_patch_chars=1000, report=report)
    assert items
    assert report.filtered_commits == 0
    assert report.requests == 5


def test_future_committer_date_excludes_current_aggregate_diff(api):
    api.routes[ROOT + "/pulls/42/commits"][1][0]["commit"]["committer"]["date"] = (
        "2026-10-26T00:00:00Z"
    )
    report = gh.RetrievalReport()
    with api.client() as client:
        assert call(gh.pr_files, client, as_of=CUTOFF, max_patch_chars=1000, report=report) == []
    assert report.filtered_commits == 1 and report.filtered_files == 3
    assert not any(request.url.path.endswith("/files") for request in api.calls)


def test_later_pr_update_omits_diff_even_with_old_commit_dates(api):
    api.routes[ROOT + "/pulls/42"][0]["updated_at"] = "2026-10-26T00:00:00Z"
    report = gh.RetrievalReport()
    with api.client() as client:
        assert call(gh.pr_files, client, as_of=CUTOFF, max_patch_chars=1000, report=report) == []
    assert report.filtered_files == 3 and report.filtered_commits == 0


@pytest.mark.parametrize("field,value", [("commits", 251), ("changed_files", 3001)])
def test_truncated_api_lists_fail_instead_of_partial_success(api, field, value):
    api.routes[ROOT + "/pulls/42"][0][field] = value
    with api.client() as client, pytest.raises(gh.GitHubEvidenceError, match="Incomplete"):
        call(gh.pr_files, client, as_of=CUTOFF, max_patch_chars=1000)


def test_linked_issues_deduplicate_same_repo_and_skip_prs(api):
    report = gh.RetrievalReport()
    with api.client() as client:
        items = call(gh.linked_issues, client, as_of=CUTOFF, report=report)
    assert [item.locator for item in items] == [f"https://github.com/{REPO}/issues/7"]
    assert items[0].text == fixture("issue")["body"]
    assert report.filtered_bodies == 1
    assert len(api.calls) == 4


def test_linked_issue_refs_from_future_edited_body_are_not_followed(api):
    api.routes[ROOT + "/pulls/42"][0]["updated_at"] = "2026-10-26T00:00:00Z"
    report = gh.RetrievalReport()
    with api.client() as client:
        assert call(gh.linked_issues, client, as_of=CUTOFF, report=report) == []
    assert report.filtered_bodies == 1 and len(api.calls) == 1


def test_literal_search_covers_all_materials_and_preserves_verbatim_snippets(api):
    with api.client() as client:
        items = call(gh.search_in_pr, client, query="LATENCY", as_of=CUTOFF)
    assert {item.source_type for item in items} == {"diff", "review_comment", "issue_comment"}
    assert any(item.locator.endswith("/issues/7") for item in items)
    assert all("latency" in item.text.lower() for item in items)
    with api.client() as client:
        body = call(gh.search_in_pr, client, query="Fixes")
    assert body[0].locator == PR and body[0].source_type == "pr_body"


def test_search_reaches_late_hunks_and_handles_regex_and_no_match(api):
    with api.client() as client:
        items = call(gh.search_in_pr, client, query=r"re:throughput\s*=\s*200")
        absent = call(gh.search_in_pr, client, query="no such measurement")
        literal = call(gh.search_in_pr, client, query="latency.*80")
    assert len(items) == 1 and items[0].text == "+throughput = 200"
    assert items[0].locator.endswith(":L41-L41")
    assert absent == literal == []


def test_regex_backtracking_cannot_hang_the_harness(api, monkeypatch):
    monkeypatch.setattr(gh, "_REGEX_TIMEOUT_SECONDS", 0.3)
    api.routes[ROOT + "/pulls/42"][0]["body"] = "a" * 1000 + "!"
    with (
        api.client() as client,
        pytest.raises(gh.EvidenceBudgetExceeded, match="regex search time"),
    ):
        call(gh.search_in_pr, client, query="re:(a+)+$")


def test_search_repeated_identical_snippets_do_not_duplicate_evidence_ids(api):
    api.routes[ROOT + "/pulls/42"][0]["body"] = "latency\n\nlatency\n"
    with api.client() as client:
        items = call(gh.search_in_pr, client, query="latency")
    assert len({item.item_id for item in items}) == len(items)


@pytest.mark.parametrize("query", ["", " ", "re:", "re:[", "x" * 513])
def test_bad_query_fails_before_http(api, query):
    with api.client() as client, pytest.raises(ValueError):
        call(gh.search_in_pr, client, query=query)
    assert api.calls == []


@pytest.mark.parametrize("index,delay", [(0, 2), (1, 3)])
def test_rate_limit_fixture_is_retried_with_server_deadline(monkeypatch, index, delay):
    limited = fixture("rate_limits")[index]
    calls, sleeps = [], []
    monkeypatch.setattr(gh.time, "sleep", sleeps.append)

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                limited["status"], headers=limited["headers"], json=limited["body"]
            )
        return httpx.Response(200, json=[])

    report = gh.RetrievalReport()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert call(gh.pr_issue_comments, client, report=report) == []
    assert sleeps == [delay]
    assert report.requests == 2 and report.retries == 1 and report.waited_seconds == delay


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({"Retry-After": "86400"}, "wait budget"),
        ({"Retry-After": "nan"}, "headers"),
        ({"Retry-After": "bad-date"}, "headers"),
        ({}, "wait budget"),
    ],
)
def test_rate_limit_budget_or_invalid_headers_never_sleep(headers, expected):
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, headers=headers))
    ) as client:
        with pytest.raises(gh.GitHubEvidenceError, match=expected):
            call(gh.pr_issue_comments, client)


def test_rate_limit_retry_count_is_bounded(monkeypatch):
    sleeps = []
    monkeypatch.setattr(gh.time, "sleep", sleeps.append)
    report = gh.RetrievalReport()
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, headers={"Retry-After": "0"}))
    ) as client:
        with pytest.raises(gh.EvidenceBudgetExceeded, match="retries exhausted"):
            call(gh.pr_issue_comments, client, budget=gh.GitHubBudget(max_retries=2), report=report)
    assert len(sleeps) == 2 and report.requests == 3


def test_retry_after_http_date(monkeypatch):
    sleeps = []
    monkeypatch.setattr(gh.time, "sleep", sleeps.append)
    responses = [
        httpx.Response(429, headers={"Retry-After": "Sun, 25 Oct 2026 00:00:04 GMT"}),
        httpx.Response(200, json=[]),
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda r: responses.pop(0))) as client:
        call(gh.pr_issue_comments, client)
    assert sleeps == [4]


def test_secondary_limit_does_not_wait_for_unexhausted_primary_window(monkeypatch):
    sleeps = []
    monkeypatch.setattr(gh.time, "sleep", sleeps.append)
    responses = [
        httpx.Response(
            429,
            headers={
                "Retry-After": "1",
                "X-RateLimit-Remaining": "100",
                "X-RateLimit-Reset": "1792890000",
            },
        ),
        httpx.Response(200, json=[]),
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda r: responses.pop(0))) as client:
        call(gh.pr_issue_comments, client)
    assert sleeps == [1]


def test_primary_and_secondary_deadlines_both_respected(monkeypatch):
    sleeps = []
    monkeypatch.setattr(gh.time, "sleep", sleeps.append)
    responses = [
        httpx.Response(
            403,
            headers={
                "Retry-After": "1",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1792886403",
            },
        ),
        httpx.Response(200, json=[]),
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda r: responses.pop(0))) as client:
        call(gh.pr_issue_comments, client)
    assert sleeps == [3]


@pytest.mark.parametrize("status", [301, 401, 403, 404, 422, 500, 503])
def test_http_failure_is_not_an_empty_comment_list(status):
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(status, headers={"Location": "https://example.invalid"})
        )
    ) as client:
        with pytest.raises(gh.GitHubEvidenceError, match=f"HTTP {status}"):
            call(gh.pr_issue_comments, client)


def test_second_page_failure_discards_partial_results(api):
    def handler(request):
        if request.url.params.get("page") == "2":
            return httpx.Response(500)
        return api.handle(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(gh.GitHubEvidenceError, match="HTTP 500"):
            call(gh.pr_issue_comments, client)


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.invalid/x",
        "http://api.github.com/repos/vllm-project/vllm/issues/42/comments",
        "https://api.github.com.evil.invalid/x",
        "https://user@api.github.com/x",
        "https://api.github.com/repos/other/repo/issues/42/comments",
        f"{gh.API}{ROOT}/issues/42/comments?access_token=bad",
        f"{gh.API}{ROOT}/issues/42/comments?per_page=100&page=1",
        f"{gh.API}{ROOT}/issues/42/comments?page=2&page=3",
    ],
)
def test_untrusted_next_links_cannot_escape_or_loop(target):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=[], headers={"Link": f'<{target}>; rel="next"'})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(gh.GitHubEvidenceError):
            call(gh.pr_issue_comments, client)
    assert len(calls) == 1


def test_redirects_are_disabled_even_on_injected_client():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.invalid"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(gh.GitHubEvidenceError, match="302"):
            call(gh.pr_issue_comments, client)
    assert len(calls) == 1


def test_token_only_in_request_header_and_never_in_failure(monkeypatch, capsys):
    secret = "synthetic-credential-for-test"
    monkeypatch.setenv("GITHUB_TOKEN", secret)

    def handler(request):
        assert request.headers["Authorization"] == "Bearer " + secret
        assert secret not in str(request.url)
        return httpx.Response(500, text=secret)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(gh.GitHubEvidenceError) as error:
            call(gh.pr_issue_comments, client)
    assert secret not in str(error.value)
    assert secret not in str(capsys.readouterr())


def test_transport_failure_is_sanitized():
    def handler(request):
        raise httpx.ConnectError("do not expose credentials or upstream text")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(gh.GitHubEvidenceError, match="transport failed") as error:
            call(gh.pr_issue_comments, client)
    assert "credentials" not in str(error.value)


@pytest.mark.parametrize("payload", [{"message": "not a list"}, [None], ["bad"]])
def test_bad_response_shape_fails(payload):
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    ) as client:
        with pytest.raises(gh.GitHubEvidenceError):
            call(gh.pr_issue_comments, client)


def test_non_json_fails():
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="invalid"))
    ) as client:
        with pytest.raises(gh.GitHubEvidenceError, match="not JSON"):
            call(gh.pr_issue_comments, client)


@pytest.mark.parametrize(
    "arguments",
    [
        {"repo": "other/repo"},
        {"number": 0},
        {"number": True},
        {"number": "../42"},
        {"retrieved_round": -1},
        {"retrieved_round": True},
        {"as_of": datetime(2026, 10, 25)},
    ],
)
def test_invalid_arguments_fail_before_http(api, arguments):
    args = {"repo": REPO, "number": 42, "retrieved_round": 1, **arguments}
    with api.client() as client, pytest.raises(ValueError):
        gh.pr_issue_comments(**args, client=client)
    assert api.calls == []


def test_request_budget_shared_by_entire_search(api):
    report = gh.RetrievalReport()
    with api.client() as client, pytest.raises(gh.EvidenceBudgetExceeded, match="request budget"):
        call(
            gh.search_in_pr,
            client,
            query="latency",
            budget=gh.GitHubBudget(max_requests=4),
            report=report,
        )
    assert report.requests == len(api.calls) == 4


def test_elapsed_budget_rejects_slow_response(api, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(gh.time, "monotonic", lambda: clock[0])

    def handler(request):
        clock[0] += 2
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(gh.EvidenceBudgetExceeded, match="elapsed-time"):
            call(gh.pr_issue_comments, client, budget=gh.GitHubBudget(max_elapsed_seconds=1))


def test_missing_historical_timestamp_is_not_assumed_old(api):
    del api.routes[ROOT + "/issues/42/comments"][0][0]["updated_at"]
    with api.client() as client, pytest.raises(gh.GitHubEvidenceError, match="timestamp"):
        call(gh.pr_issue_comments, client, as_of=CUTOFF)


def test_edited_content_gets_new_id(api):
    with api.client() as client:
        old = call(gh.pr_issue_comments, client)
        api.routes[ROOT + "/issues/42/comments"][0][0]["body"] += " Updated."
        new = call(gh.pr_issue_comments, client)
    assert old[0].locator == new[0].locator
    assert old[0].item_id != new[0].item_id


def test_duplicate_paginated_comments_fail(api):
    api.routes[ROOT + "/issues/42/comments"][1].append(
        deepcopy(api.routes[ROOT + "/issues/42/comments"][0][0])
    )
    with api.client() as client, pytest.raises(gh.GitHubEvidenceError, match="Duplicate"):
        call(gh.pr_issue_comments, client)


def test_duplicate_commits_cannot_establish_historical_coverage(api):
    api.routes[ROOT + "/pulls/42/commits"][1][0] = deepcopy(
        api.routes[ROOT + "/pulls/42/commits"][0][0]
    )
    with api.client() as client, pytest.raises(gh.GitHubEvidenceError, match="Duplicate commits"):
        call(gh.pr_files, client, max_patch_chars=1000, as_of=CUTOFF)


def test_ascend_repository_and_anonymous_request_are_supported():
    def handler(request):
        assert request.url.path == "/repos/vllm-project/vllm-ascend/issues/42/comments"
        assert "Authorization" not in request.headers
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert (
            gh.pr_issue_comments("vllm-project/vllm-ascend", 42, retrieved_round=0, client=client)
            == []
        )


def test_tool_specs_are_json_and_match_callable_interfaces():
    specs = json.loads(json.dumps(gh.TOOL_SPECS))
    assert len(specs) == 5
    for spec in specs:
        signature = inspect.signature(getattr(gh, spec["name"]))
        schema = spec["parameters"]
        assert schema["additionalProperties"] is False
        assert set(schema["properties"]) <= signature.parameters.keys()
        assert set(schema["required"]) == {
            name
            for name, param in signature.parameters.items()
            if param.default is inspect.Parameter.empty
        }
        assert schema["properties"]["repo"]["enum"] == list(gh.REPOSITORIES)


def test_existing_v2_contract_still_loads_through_package():
    assert EvidenceCardV2.__name__ == "EvidenceCardV2"
    from sage_vllm_daily.schemas import EvidenceCardV2 as ReviewCard

    assert issubclass(ReviewCard, EvidenceCardV2)
