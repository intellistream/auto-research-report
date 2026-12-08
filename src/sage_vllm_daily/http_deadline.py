"""Synchronous HTTP streaming with a monotonic, connection-closing deadline."""

import socket
import threading
import time
from contextlib import contextmanager

import httpx


@contextmanager
def stream_before(client, request, deadline):
    """Interrupt network waits at the deadline; never retry a possibly billed send.

    httpcore's trace exposes the stream as soon as TCP/TLS connects, before
    response headers. A watchdog shuts down that socket, also interrupting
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

    request.extensions["trace"] = trace
    # Do not keep a deadline-controlled connection for a later, unguarded send.
    request.headers["Connection"] = "close"
    # Injected serial clients can already have a keep-alive connection. Its
    # connect trace will not fire again, so register that socket before waiting
    # for headers too. HTTPX/httpcore expose no public pre-header stream hook.
    transport = client._transport_for_url(request.url)
    pool = getattr(transport, "_pool", None)
    for connection in getattr(pool, "connections", ()):
        if connection.is_idle():
            while connection is not None:
                register(getattr(connection, "_network_stream", None))
                connection = getattr(connection, "_connection", None)
    response = None
    timer = threading.Timer(max(0, deadline - time.monotonic()), expire)
    timer.daemon = True
    timer.start()
    try:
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
        timer.cancel()
        timer.join()
        if response is not None:
            response.close()
