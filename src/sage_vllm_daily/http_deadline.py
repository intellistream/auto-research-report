"""Synchronous HTTP streaming with a monotonic, connection-closing deadline."""

import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager

import httpx
from httpcore import ConnectError, ConnectTimeout
from httpcore._backends.sync import SyncBackend, SyncStream

# Isolated stdlib-only resolver: no application import, inherited Python hooks,
# request body or credentials. Tests replace this program to stall the *child*;
# monkeypatching the parent's getaddrinfo cannot model this execution boundary.
_DNS_PROGRAM = """
import json, socket, sys
print(json.dumps(socket.getaddrinfo(sys.argv[1], int(sys.argv[2]), 0, socket.SOCK_STREAM)))
"""


def _resolve_addresses(host, port, deadline):
    if time.monotonic() >= deadline:
        raise ConnectTimeout("absolute_deadline")
    allowed_env = (
        ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "COMSPEC", "TEMP", "TMP", "PATHEXT")
        if os.name == "nt"
        else (
            "PATH",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "RES_OPTIONS",
            "HOSTALIASES",
            "LOCALDOMAIN",
            "TZ",
            "TMPDIR",
        )
    )
    env = {key: os.environ[key] for key in allowed_env if key in os.environ}
    # File-backed stdout avoids communicate()'s Windows reader threads. Kill and
    # wait on every unfinished exit, including cancellation and malformed output.
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", "-c", _DNS_PROGRAM, host, str(port)],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ConnectTimeout("absolute_deadline") from None
            if time.monotonic() >= deadline:
                raise ConnectTimeout("absolute_deadline")
            if process.returncode:
                raise ConnectError("DNS resolution failed")
            output.seek(0)
            addresses = json.load(output)
            if not addresses:
                raise ConnectError("DNS returned no addresses")
            return addresses
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


class _DeadlineStream(SyncStream):
    def __init__(self, sock, backend):
        super().__init__(sock)
        self.backend = backend
        backend.register(self)

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        timeout = self.backend.remaining(timeout)
        if isinstance(self._sock, ssl.SSLSocket):
            # httpcore's TLS-in-TLS keeps the registered underlying SSL socket.
            return super().start_tls(ssl_context, server_hostname, timeout)
        stream = self
        try:
            self._sock.settimeout(timeout)
            sock = ssl_context.wrap_socket(
                self._sock, server_hostname=server_hostname, do_handshake_on_connect=False
            )
            stream = _DeadlineStream(sock, self.backend)
            sock.settimeout(self.backend.remaining(timeout))
            sock.do_handshake()
            return stream
        except socket.timeout:
            stream.close()
            raise ConnectTimeout("absolute_deadline") from None
        except OSError as error:
            stream.close()
            raise ConnectError(str(error)) from error
        except BaseException:
            stream.close()
            raise


class _DeadlineBackend(SyncBackend):
    """Request-local sockets, registered before connect; URL/Host/SNI stay intact."""

    def __init__(self, deadline, register):
        self.deadline, self.register = deadline, register

    def remaining(self, timeout=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ConnectTimeout("absolute_deadline")
        return remaining if timeout is None else min(timeout, remaining)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        connect_deadline = time.monotonic() + self.remaining(timeout)
        addresses = _resolve_addresses(host, port, connect_deadline)
        local = _resolve_addresses(local_address, 0, connect_deadline) if local_address else []
        last_error = None
        for family, kind, protocol, _, address in addresses:
            # Recompute for *every* address; never reset the total connect budget.
            remaining = min(connect_deadline, self.deadline) - time.monotonic()
            if remaining <= 0:
                raise ConnectTimeout("absolute_deadline")
            sock = socket.socket(family, kind, protocol)
            stream = _DeadlineStream(sock, self)
            try:
                sock.settimeout(remaining)
                if local:
                    source = next((a[4] for a in local if a[0] == family), None)
                    if source is None:
                        stream.close()
                        continue
                    sock.bind(tuple(source))
                for option in socket_options or ():
                    sock.setsockopt(*option)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                # A numeric sockaddr bypasses getaddrinfo in the requesting process.
                sock.connect(tuple(address))
                self.remaining()
                return stream
            except OSError as error:
                stream.close()
                last_error = error
            except BaseException:
                stream.close()
                raise
        if isinstance(last_error, socket.timeout) or time.monotonic() >= connect_deadline:
            raise ConnectTimeout("absolute_deadline") from last_error
        raise ConnectError("TCP connection failed") from last_error

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stream = _DeadlineStream(sock, self)
        try:
            sock.settimeout(self.remaining(timeout))
            for option in socket_options or ():
                sock.setsockopt(*option)
            sock.connect(path)
            self.remaining()
            return stream
        except OSError as error:
            stream.close()
            if isinstance(error, socket.timeout):
                raise ConnectTimeout("absolute_deadline") from error
            raise ConnectError(str(error)) from error
        except BaseException:
            stream.close()
            raise

    def sleep(self, seconds):
        time.sleep(min(seconds, self.remaining()))
        self.remaining()


@contextmanager
def stream_before(client, request, deadline):
    """Interrupt network waits at the deadline; never retry a possibly billed send.

    DNS runs in a killable subprocess, then a request-local httpcore backend
    registers sockets before TCP/TLS connect. A watchdog shuts them down, interrupting
    a receive that continuously delivers partial headers or body chunks.
    The timer is cancelled and joined on every exit; no request worker remains.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.ReadTimeout("absolute_deadline", request=request)
    stopped = threading.Event()
    lock = threading.Lock()
    streams = []
    previous_trace = request.extensions.get("trace")

    def close_stream(stream):
        # close() alone does not interrupt recv() on all supported platforms.
        sock = stream.get_extra_info("socket") if hasattr(stream, "get_extra_info") else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            stream.close()
        except OSError:
            pass

    def register(stream):
        if stream is None or not hasattr(stream, "close"):
            return
        with lock:
            if stopped.is_set() or time.monotonic() >= deadline:
                close_stream(stream)
            else:
                streams.append(stream)

    def expire():
        with lock:
            stopped.set()
            for stream in streams:
                close_stream(stream)

    def trace(name, info):
        cleanup = name.endswith(".failed") or ".response_closed." in name
        if name.endswith(
            ("connect_tcp.complete", "connect_unix_socket.complete", "start_tls.complete")
        ):
            # Register even a connect completing after expiry, so it is closed.
            register(info.get("return_value"))
        if previous_trace is not None:
            previous_trace(name, info)
        # Raising inside httpcore's cleanup trace can prevent pool-slot release.
        if cleanup:
            return
        check()
        # httpcore passes this same kwargs mapping to connect/TLS. Recompute
        # the budget after earlier phases, rather than resetting their timeout.
        if name.endswith(".started") and "timeout" in info:
            timeout = info["timeout"]
            info["timeout"] = min(deadline - time.monotonic(), timeout or remaining)
        check()

    def check():
        if stopped.is_set() or time.monotonic() >= deadline:
            raise httpx.ReadTimeout("absolute_deadline", request=request)

    bindings = []
    response = None
    timer = None
    timer_started = False
    try:
        request.extensions["trace"] = trace
        # Do not keep a deadline-controlled connection for a later, unguarded send.
        request.headers["Connection"] = "close"
        # Injected serial clients can already have a keep-alive connection. Its
        # connect trace will not fire again, so register that socket before waiting
        # for headers too. HTTPX/httpcore expose no public pre-header stream hook.
        transport = client._transport_for_url(request.url)
        pool = getattr(transport, "_pool", None)
        if isinstance(transport, httpx.HTTPTransport):
            backend = _DeadlineBackend(deadline, register)
            # These clients are used serially. Restore the pool and existing wrapper
            # connections even on failure; preserve proxy routing and SSL contexts.
            objects = [pool, *getattr(pool, "connections", ())]
            seen = set()
            while objects:
                obj = objects.pop()
                if obj is None or id(obj) in seen:
                    continue
                seen.add(id(obj))
                objects.append(getattr(obj, "_connection", None))
                if hasattr(obj, "_network_backend"):
                    bindings.append((obj, obj._network_backend))
                    obj._network_backend = backend
        timeouts = request.extensions.setdefault("timeout", {})
        for phase in ("connect", "pool", "read", "write"):
            timeout = timeouts.get(phase)
            timeouts[phase] = min(
                deadline - time.monotonic(), timeout if timeout is not None else remaining
            )
        for connection in getattr(pool, "connections", ()):
            if connection.is_idle():
                while connection is not None:
                    register(getattr(connection, "_network_stream", None))
                    connection = getattr(connection, "_connection", None)
        timer = threading.Timer(max(0, deadline - time.monotonic()), expire)
        timer.daemon = True
        timer.start()
        timer_started = True
        check()
        response = client.send(request, stream=True, follow_redirects=False, auth=None)
        register(response.extensions.get("network_stream"))
        register(response.stream)
        check()

        def chunks():
            iterator = iter(response.iter_bytes())
            while True:
                check()
                try:
                    chunk = next(iterator)
                except StopIteration:
                    check()
                    return
                check()
                yield chunk

        yield response, chunks()
        check()
    finally:
        try:
            if timer_started:
                timer.cancel()
                timer.join()
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                try:
                    for stream in streams:
                        close_stream(stream)
                finally:
                    for obj, original in reversed(bindings):
                        obj._network_backend = original
