"""Standalone SDK against real loopback HTTP, plus the real ASGI machine API."""

import asyncio
import importlib.util
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_agent_tool_wallet import file_platform_os, minimal_system_environment

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "clients/sage_research_tool.py"
spec = importlib.util.spec_from_file_location("standalone_research_tool", CLIENT)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
TOKEN = "offline-Bearer-Key_qM2j7xR6H9L4vC8sAzP0nE3"
SECRET = "offline-Signing-Key_2x7Q9N3vLpJr6GzD4mF8C"
OWNER = "offline-team"


def status(job_id, state="complete", **extra):
    payload = {"id": job_id, "status": state, "stage": state, "errorCode": None, "retryable": False}
    if state == "complete":
        payload["reports"] = {
            "markdown": tool.JOBS + "/" + job_id + "/report.md",
            "json": tool.JOBS + "/" + job_id + "/report.json",
        }
    return {**payload, **extra}


@contextmanager
def local_server(scenario):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            item = {
                "method": self.command,
                "path": self.path,
                "body": body,
                "headers": dict(self.headers),
                "at": time.monotonic(),
            }
            self.server.calls.append(item)
            try:
                answer = self.server.scenario(item)
                if answer is None:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                code, headers, payload = answer
                slow = headers.pop("_slow", False)
                no_length = headers.pop("_no_length", False)
                self.send_response(code)
                self.send_header("Connection", "close")
                if isinstance(payload, dict):
                    payload = json.dumps(payload).encode()
                    headers.setdefault("Content-Type", "application/json")
                if not no_length:
                    headers.setdefault("Content-Length", str(len(payload)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                if slow:
                    for byte in payload:
                        if self.server.stopping.wait(0.01):
                            break
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                else:
                    self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.scenario = scenario
    server.calls = []
    server.stopping = threading.Event()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield server
    finally:
        server.stopping.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def client(server, **kwargs):
    return tool.ResearchToolClient(server.url, token=TOKEN, allow_insecure_loopback=True, **kwargs)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid",
        "http://127.0.0.2",
        "http://127.1",
        "http://2130706433",
        "https://user:pass@example.invalid",
        "https://example.invalid/api",
        "https://example.invalid/?key=x",
        "https://example.invalid/#fragment",
        "https://example.invalid:0",
        "https://example.invalid/\n",
        "file:///tmp/secret",
        "https://example.invalid\\@127.0.0.1",
    ],
)
def test_base_url_refuses_ambiguous_destinations_without_network(url):
    with pytest.raises(tool.ResearchToolError):
        tool.ResearchToolClient(url, token=TOKEN, allow_insecure_loopback=True)


def test_insecure_loopback_is_explicit_and_tls_default_port_is_443():
    for url in ("http://127.0.0.1", "http://localhost", "http://[::1]"):
        with pytest.raises(tool.ResearchToolError):
            tool.ResearchToolClient(url, token=TOKEN)
        assert (
            tool.ResearchToolClient(url, token=TOKEN, allow_insecure_loopback=True).base_url == url
        )
    guard = SimpleNamespace()
    assert tool._Connection("api.example.invalid", guard=guard, tls=True).port == 443
    assert tool._Connection("api.example.invalid:8443", guard=guard, tls=True).port == 8443


def test_localhost_dns_is_bounded_and_async_calls_do_not_block_event_loop():
    job = str(uuid4())
    with local_server(lambda _: (200, {}, status(job))) as server:
        sdk = tool.ResearchToolClient(
            server.url.replace("127.0.0.1", "localhost"), token=TOKEN, allow_insecure_loopback=True
        )

        async def run():
            ticks = []

            async def tick():
                for _ in range(3):
                    ticks.append(1)
                    await asyncio.sleep(0)

            result, _ = await asyncio.gather(sdk.get_status(job), tick())
            assert result["id"] == job and len(ticks) == 3

        asyncio.run(run())
        assert server.calls[0]["headers"]["Authorization"] == "Bearer " + TOKEN


@pytest.mark.parametrize("initial", ["503", "disconnect"])
def test_post_retry_reuses_key_and_creates_only_one_logical_job(initial):
    job = str(uuid4())
    calls = []
    accepted = {}

    def scenario(item):
        assert item["method"] == "POST" and item["path"] == tool.JOBS
        key = item["headers"]["Idempotency-Key"]
        accepted.setdefault(key, job)
        calls.append(item)
        if len(calls) == 1:
            return None if initial == "disconnect" else (503, {"Retry-After": "0"}, b"unavailable")
        return (
            202,
            {},
            {
                "id": accepted[key],
                "status": "queued",
                "statusUrl": tool.JOBS + "/" + job,
                "cached": False,
                "idempotentReplay": True,
            },
        )

    with local_server(scenario) as server:
        result = asyncio.run(
            client(server).submit_research("offline query", idempotency_key="stable-request")
        )
        assert result["id"] == job and len(accepted) == 1 and len(calls) == 2
        assert calls[0]["body"] == calls[1]["body"]


@pytest.mark.parametrize("code", [401, 403, 404, 409, 422])
def test_terminal_http_errors_never_loop_or_echo_server_details(code):
    job = str(uuid4())
    with local_server(lambda _: (code, {}, {"detail": "private server detail " + TOKEN})) as server:
        with pytest.raises(tool.ResearchToolError) as error:
            asyncio.run(client(server).get_status(job))
        assert error.value.status == code and error.value.job_id == job and len(server.calls) == 1
        assert TOKEN not in str(error.value) and "private server" not in str(error.value)


def test_retry_after_and_overall_deadline_are_honored():
    job = str(uuid4())
    count = []

    def scenario(_):
        count.append(1)
        return (429, {"Retry-After": "1"}, b"wait") if len(count) == 1 else (200, {}, status(job))

    with local_server(scenario) as server:
        asyncio.run(client(server, operation_timeout=3).get_status(job))
        assert server.calls[1]["at"] - server.calls[0]["at"] >= 0.95
    with local_server(lambda _: (503, {"Retry-After": "60"}, b"wait")) as server:
        started = time.monotonic()
        with pytest.raises(tool.ResearchTimeout) as error:
            asyncio.run(client(server, operation_timeout=0.2).get_status(job))
        assert (
            time.monotonic() - started < 0.5
            and error.value.job_id == job
            and len(server.calls) == 1
        )


def test_redirect_never_receives_bearer_and_proxies_are_disabled(monkeypatch):
    job = str(uuid4())
    with local_server(lambda _: (200, {}, status(job))) as trap:
        monkeypatch.setenv("HTTP_PROXY", trap.url)
        monkeypatch.setenv("HTTPS_PROXY", trap.url)
        monkeypatch.setenv("ALL_PROXY", trap.url)
        monkeypatch.setenv("NO_PROXY", "")
        with local_server(lambda _: (302, {"Location": trap.url + "/steal"}, b"")) as server:
            with pytest.raises(tool.ResearchToolError) as error:
                asyncio.run(client(server).get_status(job))
            assert error.value.errorCode == "redirect_blocked"
            assert len(server.calls) == 1 and not trap.calls


@pytest.mark.parametrize(
    "bad_path",
    [
        "https://elsewhere.invalid/report.md",
        "//elsewhere.invalid/report.md",
        "/api/agent/research/jobs/another/report.md",
        "../report.md",
    ],
)
def test_download_rejects_untrusted_report_paths_before_fetch(tmp_path, bad_path):
    job = str(uuid4())
    wrong = status(job)
    wrong["reports"]["markdown"] = bad_path
    with local_server(lambda _: (200, {}, wrong)) as server:
        with pytest.raises(tool.ResearchToolError):
            asyncio.run(client(server).download_markdown(job, tmp_path / "report.md"))
        assert len(server.calls) == 1 and not (tmp_path / "report.md").exists()


@pytest.mark.parametrize("failure", ["type", "charset", "length", "stream", "utf8", "truncated"])
def test_failed_download_preserves_existing_file_and_cleans_temporary(tmp_path, failure):
    job = str(uuid4())
    target = tmp_path / "report.md"
    target.write_text("old report")

    def scenario(item):
        if not item["path"].endswith("report.md"):
            return 200, {}, status(job)
        headers = {"Content-Type": "text/markdown"}
        body = b"new report"
        if failure == "type":
            headers["Content-Type"] = "text/html"
        elif failure == "charset":
            headers["Content-Type"] = "text/markdown; charset=iso-8859-1"
        elif failure == "length":
            headers["Content-Length"] = "100"
        elif failure == "stream":
            body = b"x" * 33
            headers["_no_length"] = True
        elif failure == "utf8":
            body = b"\xff"
        else:
            headers["Content-Length"] = "30"
        return 200, headers, body

    with local_server(scenario) as server:
        with pytest.raises(tool.ResearchToolError):
            asyncio.run(
                client(server, max_download_bytes=32, max_retries=0).download_markdown(job, target)
            )
    assert target.read_text() == "old report" and list(tmp_path.iterdir()) == [target]


def test_wait_failure_and_timeout_never_create_a_new_paid_submission(tmp_path):
    job = str(uuid4())
    with local_server(
        lambda _: (
            200,
            {},
            status(job, "failed", errorCode="model_budget_exceeded", retryable=True),
        )
    ) as server:
        with pytest.raises(tool.ResearchFailed) as error:
            asyncio.run(
                client(server).wait_and_download_markdown(
                    job, tmp_path / "r.md", timeout=1, poll_interval=0.01
                )
            )
        assert (
            error.value.errorCode == "model_budget_exceeded"
            and error.value.retryable
            and error.value.job_id == job
        )
        assert all(call["method"] == "GET" for call in server.calls)
    with local_server(lambda _: (200, {}, status(job, "running"))) as server:
        with pytest.raises(tool.ResearchTimeout) as error:
            asyncio.run(
                client(server).wait_and_download_markdown(
                    job, tmp_path / "r.md", timeout=0.15, poll_interval=0.01
                )
            )
        assert error.value.job_id == job and all(call["method"] == "GET" for call in server.calls)


@pytest.mark.parametrize("cancel", [False, True])
def test_absolute_download_timeout_and_cancellation_cannot_commit_late_file(tmp_path, cancel):
    job = str(uuid4())
    receiving = threading.Event()
    target = tmp_path / "report.md"
    target.write_text("old")

    def scenario(item):
        if item["path"].endswith("report.md"):
            receiving.set()
            return 200, {"Content-Type": "text/markdown", "_slow": True}, b"x" * 128
        return 200, {}, status(job)

    with local_server(scenario) as server:

        async def run():
            task = asyncio.create_task(
                client(
                    server, operation_timeout=1 if cancel else 0.15, max_retries=0
                ).download_markdown(job, target)
            )
            if cancel:
                while not receiving.is_set():
                    await asyncio.sleep(0.005)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(tool.ResearchTimeout) as error:
                    await task
                assert error.value.job_id == job
            await asyncio.sleep(0.05)

        asyncio.run(run())
    assert target.read_text() == "old" and list(tmp_path.iterdir()) == [target]


def test_client_webhook_interoperates_with_server_and_persists_atomic_dedup(tmp_path):
    from sage_vllm_daily.topics.agent_webhook import sign_webhook

    job = str(uuid4())
    event = {
        "service": "agent-research",
        "owner": OWNER,
        "eventId": str(uuid4()),
        "jobId": job,
        "status": "complete",
        "finishedAt": "2026-12-19T02:00:00Z",
        "reports": status(job)["reports"],
    }
    body = json.dumps(event, separators=(",", ":")).encode()
    stamp = int(time.time())
    headers = {
        "X-Research-Timestamp": str(stamp),
        "X-Research-Signature": sign_webhook(SECRET, stamp, body),
    }

    def apply(db, event):
        db.execute("CREATE TABLE IF NOT EXISTS effects(event TEXT PRIMARY KEY)")
        db.execute("INSERT INTO effects VALUES (?)", (event["eventId"],))

    path = tmp_path / "inbox.sqlite3"
    inbox = tool.ReplayStore(path, owner=OWNER, handler=apply)

    def receive(_):
        return tool.verify_webhook(body, headers, secret=SECRET, replay_store=inbox)[
            "alreadyProcessed"
        ]

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(receive, range(12)))
    assert answers.count(False) == 1 and answers.count(True) == 11
    reopened = tool.ReplayStore(path, owner=OWNER)
    assert tool.verify_webhook(body, headers, secret=SECRET, replay_store=reopened)[
        "alreadyProcessed"
    ]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM effects").fetchone()[0] == 1
    for bad_body, bad_headers in [
        (body + b" ", headers),
        (body, {**headers, "X-Research-Timestamp": str(stamp - 301)}),
        (b"x" * 16385, headers),
    ]:
        with pytest.raises(tool.ResearchToolError):
            tool.verify_webhook(bad_body, bad_headers, secret=SECRET, replay_store=inbox)
    wrong = tool.ReplayStore(tmp_path / "other.sqlite3", owner="other-team")
    with pytest.raises(tool.ResearchToolError):
        tool.verify_webhook(body, headers, secret=SECRET, replay_store=wrong)


def test_cli_four_commands_are_standalone_and_do_not_expose_tokens(tmp_path):
    job = str(uuid4())

    def scenario(item):
        if item["method"] == "POST":
            return 202, {}, {"id": job, "status": "queued", "statusUrl": tool.JOBS + "/" + job}
        if item["path"].endswith(".md"):
            return 200, {"Content-Type": "text/markdown"}, "# 中文原稿\n".encode()
        return 200, {}, status(job)

    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    token_file.chmod(0o600)
    env = {**minimal_system_environment(), "SAGE_RESEARCH_API_TOKEN": TOKEN}
    with local_server(scenario) as server:
        for command, extra in [
            ("submit", ["--query", "private prompt", "--idempotency-key", "cli-stable"]),
            ("status", ["--job-id", job]),
            ("wait", ["--job-id", job, "--output", str(tmp_path / "wait.md")]),
            ("download", ["--job-id", job, "--output", str(tmp_path / "download.md")]),
        ]:
            auth = (
                ["--token-file", str(token_file)]
                if command == "status"
                else ["--token-env", "SAGE_RESEARCH_API_TOKEN"]
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    str(CLIENT),
                    command,
                    "--base-url",
                    server.url,
                    "--allow-insecure-loopback",
                    *auth,
                    *extra,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            assert result.returncode == 0, (result.stdout, result.stderr)
            assert json.loads(result.stdout)["ok"] is True
            assert (
                TOKEN not in result.stdout + result.stderr
                and "private prompt" not in result.stdout + result.stderr
            )
        bad = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                str(CLIENT),
                "status",
                "--base-url",
                server.url,
                "--job-id",
                job,
                "--token",
                TOKEN,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert bad.returncode != 0 and TOKEN not in bad.stdout + bad.stderr
    assert (tmp_path / "wait.md").read_text(encoding="utf-8") == "# 中文原稿\n"


def test_token_file_requires_private_regular_file_and_schema_hides_configuration(tmp_path):
    path = tmp_path / "token"
    path.write_text(TOKEN)
    path.chmod(0o644)
    if os.name == "posix":
        with pytest.raises(tool.ResearchToolError):
            tool._private_text(path)
    else:
        # NTFS chmod does not describe ACL privacy; do not assert POSIX bits.
        assert tool._private_text(path) == TOKEN
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(tool.ResearchToolError):
        tool._private_text(link)
    assert tool._private_text(path) == TOKEN
    schema = json.loads(
        (ROOT / "clients/sage_research_tool.schema.json").read_text(encoding="utf-8")
    )
    assert [row["name"] for row in schema["tools"]] == [
        "sage_submit_research",
        "sage_get_status",
        "sage_download_markdown",
    ]
    for row in schema["tools"]:
        assert row["inputSchema"]["additionalProperties"] is False
        assert not {"token", "base_url", "output_path", "path", "budget", "max_cost"} & set(
            row["inputSchema"]["properties"]
        )


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o620, 0o604, 0o602, 0o644])
def test_token_file_platform_permissions_remain_strict_on_posix(
    tmp_path, monkeypatch, platform, mode
):
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="ascii")
    path.chmod(mode)
    # POSIX uses real chmod/fstat; Windows simulates the POSIX branch explicitly.
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == mode
    simulated_mode = None if os.name == "posix" else stat.S_IFREG | mode
    monkeypatch.setattr(tool, "os", file_platform_os(platform, mode=simulated_mode))
    if platform == "posix" and mode != 0o600:
        with pytest.raises(tool.ResearchToolError):
            tool._private_text(path)
    else:
        assert tool._private_text(path) == TOKEN


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("fault", ["owner", "not-regular"])
def test_token_file_owner_and_regular_file_checks(tmp_path, monkeypatch, platform, fault):
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="ascii")
    path.chmod(0o600)
    mode = stat.S_IFDIR | 0o600 if fault == "not-regular" else stat.S_IFREG | 0o600
    monkeypatch.setattr(
        tool, "os", file_platform_os(platform, mode=mode, foreign_owner=fault == "owner")
    )
    if platform == "posix" or fault == "not-regular":
        with pytest.raises(tool.ResearchToolError):
            tool._private_text(path)
    else:
        assert tool._private_text(path) == TOKEN


@pytest.mark.parametrize("size", [31, 32, 33])
def test_stream_limit_counts_utf8_bytes_even_without_content_length(tmp_path, size):
    job = str(uuid4())
    payload = b"x" * (size - 3) + "中".encode()
    target = tmp_path / "report.md"
    target.write_bytes(b"old")

    def scenario(item):
        if item["path"].endswith(".md"):
            return (
                200,
                {"Content-Type": "text/markdown; charset=utf-8", "_no_length": True},
                payload,
            )
        return 200, {}, status(job)

    with local_server(scenario) as server:
        if size <= 32:
            asyncio.run(client(server, max_download_bytes=32).download_markdown(job, target))
            assert target.read_bytes() == payload
        else:
            with pytest.raises(tool.ResearchToolError) as error:
                asyncio.run(client(server, max_download_bytes=32).download_markdown(job, target))
            assert error.value.errorCode == "download_too_large" and target.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]


def test_submit_timeout_preserves_unknown_id_and_the_original_idempotency_key():
    with local_server(lambda _: (503, {"Retry-After": "60"}, b"wait")) as server:
        with pytest.raises(tool.ResearchTimeout) as error:
            asyncio.run(
                client(server, operation_timeout=0.2).submit_research(
                    "offline", idempotency_key="known-workflow"
                )
            )
        assert error.value.job_id is None and error.value.idempotency_key == "known-workflow"
        assert len(server.calls) == 1


def test_webhook_correct_signatures_expire_and_handler_failure_rolls_back(tmp_path, monkeypatch):
    from sage_vllm_daily.topics.agent_webhook import sign_webhook

    job = str(uuid4())
    stamp = int(time.time())
    event = {
        "service": "agent-research",
        "owner": OWNER,
        "eventId": str(uuid4()),
        "jobId": job,
        "status": "complete",
        "finishedAt": "2026-12-19T02:00:00Z",
        "reports": status(job)["reports"],
    }
    body = json.dumps(event, separators=(",", ":")).encode()

    def signed(delta):
        return {
            "X-Research-Timestamp": str(stamp + delta),
            "X-Research-Signature": sign_webhook(SECRET, stamp + delta, body),
        }

    inbox = tool.ReplayStore(tmp_path / "inbox.sqlite3", owner=OWNER)
    for delta in (-301, 301):
        with pytest.raises(tool.ResearchToolError):
            tool.verify_webhook(body, signed(delta), secret=SECRET, replay_store=inbox, now=stamp)
    calls = []
    original = tool.hmac.compare_digest
    monkeypatch.setattr(
        tool.hmac, "compare_digest", lambda a, b: (calls.append(1), original(a, b))[1]
    )
    assert not tool.verify_webhook(
        body, signed(-300), secret=SECRET, replay_store=inbox, now=stamp
    )["alreadyProcessed"]
    assert tool.verify_webhook(body, signed(300), secret=SECRET, replay_store=inbox, now=stamp)[
        "alreadyProcessed"
    ]
    assert len(calls) == 2
    fresh = tool.ReplayStore(
        tmp_path / "rollback.sqlite3",
        owner=OWNER,
        handler=lambda *a: (_ for _ in ()).throw(RuntimeError("private handler failure")),
    )
    with pytest.raises(tool.ResearchToolError) as error:
        tool.verify_webhook(body, signed(0), secret=SECRET, replay_store=fresh, now=stamp)
    assert "private handler" not in str(error.value)
    reopened = tool.ReplayStore(fresh.path, owner=OWNER)
    assert not tool.verify_webhook(
        body, signed(0), secret=SECRET, replay_store=reopened, now=stamp
    )["alreadyProcessed"]


def test_real_machine_api_local_end_to_end_with_signed_webhook_and_original_markdown(
    tmp_path, monkeypatch
):
    import http.client

    import uvicorn
    from test_topic_agent_jobs import REPORT, SOURCE

    from sage_vllm_daily.topics.agent_app import create_agent_app
    from sage_vllm_daily.topics.agent_auth import AgentKeyRegistry
    from sage_vllm_daily.topics.agent_storage import AgentResearchStore
    from sage_vllm_daily.topics.agent_webhook import OutboxDispatcher, WebhookRegistry

    for key in list(os.environ):
        if key.startswith("AGENT_RESEARCH_"):
            monkeypatch.delenv(key)
    store = AgentResearchStore(tmp_path / "machine")
    inbox = tool.ReplayStore(tmp_path / "receiver.sqlite3", owner=OWNER)
    received = []
    delivered = threading.Event()

    def receive(item):
        result = tool.verify_webhook(
            item["body"], item["headers"], secret=SECRET, replay_store=inbox
        )
        received.append((item, result))
        delivered.set()
        return 200, {}, {"alreadyProcessed": result["alreadyProcessed"]}

    class OfflineWorker:
        def __init__(self):
            self.stopping = threading.Event()
            self.thread = None

        def start(self):
            def run():
                while not self.stopping.wait(0.01):
                    job = store.claim_next()
                    if job:
                        store.complete_job(
                            job["id"],
                            REPORT,
                            owner_key_id=OWNER,
                            source_commit=SOURCE,
                            model_attempts_used=0,
                        )

            self.thread = threading.Thread(target=run, daemon=True)
            self.thread.start()

        def stop(self):
            self.stopping.set()
            self.thread.join(timeout=2)

    with local_server(receive) as receiver:

        def fake_public_post(target, body, headers, *, deadline):
            assert target[0] == "callback.example.org" and target[3] == ("8.8.8.8",)
            conn = http.client.HTTPConnection("127.0.0.1", receiver.server_port, timeout=2)
            try:
                conn.request("POST", "/hook", body, headers)
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()

        registry = WebhookRegistry(
            {OWNER: {"rsi": {"url": "https://callback.example.org/hook", "secret": SECRET}}}
        )
        dispatcher = OutboxDispatcher(
            store,
            registry,
            resolve=lambda *a: ["8.8.8.8"],
            post=fake_public_post,
            poll_seconds=0.01,
        )
        worker = OfflineWorker()
        app = create_agent_app(
            store=store,
            auth=AgentKeyRegistry({OWNER: TOKEN}),
            worker=worker,
            webhooks=registry,
            webhook_dispatcher=dispatcher,
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="on"))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 3
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started

            async def run():
                sdk = tool.ResearchToolClient(
                    f"http://127.0.0.1:{port}", token=TOKEN, allow_insecure_loopback=True
                )
                job = await sdk.submit_research(
                    "offline full API path", idempotency_key="e2e-stable", webhook_id="rsi"
                )
                file = await sdk.wait_and_download_markdown(
                    job["id"], tmp_path / "real.md", timeout=3, poll_interval=0.01
                )
                assert file.read_bytes() == store.read_report_artifact(
                    job["id"], owner_key_id=OWNER, fmt="md"
                )
                assert (await sdk.get_status(job["id"]))["quality"] == REPORT["quality"]
                return job["id"]

            job_id = asyncio.run(run())
            assert delivered.wait(2) and received[0][1]["event"]["jobId"] == job_id
            first = received[0][0]
            assert not received[0][1]["alreadyProcessed"]
            assert tool.verify_webhook(
                first["body"], first["headers"], secret=SECRET, replay_store=inbox
            )["alreadyProcessed"]
            assert (
                b"offline full API path" not in first["body"]
                and "Authorization" not in first["headers"]
            )
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()
            assert not thread.is_alive()
