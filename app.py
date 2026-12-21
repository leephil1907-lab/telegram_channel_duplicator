"""Vercel entrypoint: serves the Relay dashboard as a WSGI application.

Vercel's Python runtime loads the top-level ``app`` and routes every
request to it. Each incoming request is replayed through the project's
own ``DashboardHandler`` over an in-process socketpair, so routing,
cookies, sessions and APIs behave exactly like
``telegram-channel-duplicator --serve``. Workspace state lives under
``/tmp`` (the only writable path on Vercel) and resets on cold starts.

Environment (all optional): ``TCD_DATA_DIR``, ``TCD_TOKEN``,
``TCD_REQUIRE_LOGIN`` (default on for the public URL), ``TCD_ALLOW_REGISTRATION``,
``TCD_SECURE_COOKIES`` (default on — Vercel serves HTTPS).
"""
from __future__ import annotations

import os
import socket
import threading
from urllib.parse import quote

# The only writable directory on Vercel is /tmp; set before the package
# resolves its data root.
os.environ.setdefault("TCD_DATA_DIR", "/tmp/tcd-data")

from telegram_channel_duplicator.dashboard import DashboardHandler, DashboardServer
from telegram_channel_duplicator.workspaces import WorkspaceManager

_DATA_DIR = os.environ.get("TCD_DATA_DIR", "/tmp/tcd-data")
_TOKEN = os.environ.get("TCD_TOKEN") or None


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() not in {"", "0", "false", "no"}


_REQUIRE_LOGIN = _flag("TCD_REQUIRE_LOGIN", "1")
_ALLOW_REGISTRATION = _flag("TCD_ALLOW_REGISTRATION", "1")
_SECURE_COOKIES = _flag("TCD_SECURE_COOKIES", "1")

_server: "DashboardServer | None" = None
_server_lock = threading.Lock()


def _get_server() -> DashboardServer:
    """Process-wide dashboard server shared by all requests."""
    global _server
    if _server is None:
        with _server_lock:
            if _server is None:
                manager = WorkspaceManager(
                    _DATA_DIR,
                    dry_run=False,
                    allow_registration=_ALLOW_REGISTRATION,
                    bot_factory=None,
                )
                try:
                    server = DashboardServer(
                        ("127.0.0.1", 0),
                        manager,
                        token=_TOKEN,
                        require_login=_REQUIRE_LOGIN,
                        secure_cookies=_SECURE_COOKIES,
                    )
                except OSError:
                    # Some serverless sandboxes forbid bind(); the handler
                    # only reads these five attributes from its server.
                    server = DashboardServer.__new__(DashboardServer)
                    server.manager = manager
                    server.token = _TOKEN
                    server.require_login = _REQUIRE_LOGIN
                    server.secure_cookies = _SECURE_COOKIES
                    server.telegraph_session = None
                _server = server
    return _server


# Request headers that must not be forwarded verbatim: the adapter
# re-frames the body with its own Content-Length and Connection.
_SKIP_HEADERS = {"HTTP_CONNECTION", "HTTP_TRANSFER_ENCODING",
                 "HTTP_CONTENT_LENGTH", "HTTP_CONTENT_TYPE"}


def _raw_request(environ: dict) -> bytes:
    """Serialize a WSGI request as raw HTTP/1.1 for the handler."""
    method = str(environ.get("REQUEST_METHOD") or "GET").upper()
    path = environ.get("PATH_INFO") or "/"
    query = environ.get("QUERY_STRING") or ""
    target = quote(path, safe="/") + ("?" + query if query else "")
    host = str(environ.get("HTTP_HOST") or "")
    if not host:
        host = "%s:%s" % (environ.get("SERVER_NAME", "localhost"),
                          environ.get("SERVER_PORT", "80"))
    lines = ["%s %s HTTP/1.1" % (method, target), "Host: %s" % host]
    for key, value in environ.items():
        if key.startswith("HTTP_") and key not in _SKIP_HEADERS:
            name = key[5:].replace("_", "-")
            lines.append("%s: %s" % (name, value))
    content_type = environ.get("CONTENT_TYPE")
    if content_type:
        lines.append("Content-Type: %s" % content_type)
    body = b""
    if method in ("POST", "PUT", "PATCH"):
        stream = environ.get("wsgi.input")
        if stream is not None:
            length = environ.get("CONTENT_LENGTH")
            try:
                body = stream.read(int(length)) if length else stream.read()
            except (TypeError, ValueError):
                body = stream.read() if hasattr(stream, "read") else b""
        if not isinstance(body, (bytes, bytearray)):
            body = bytes(body)
        body = bytes(body)
    lines.append("Content-Length: %d" % len(body))
    lines.append("Connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace")
    return head + body


def _replay(raw: bytes) -> bytes:
    """Run one request through DashboardHandler over a socketpair."""
    server = _get_server()
    receiver, sender = socket.socketpair()

    def serve_one() -> None:
        try:
            DashboardHandler(receiver, ("127.0.0.1", 0), server)
        except Exception:  # noqa: BLE001 - a broken handler must not kill the worker
            pass
        finally:
            try:
                receiver.close()
            except OSError:
                pass

    worker = threading.Thread(target=serve_one, daemon=True)
    worker.start()
    try:
        sender.sendall(raw)
        chunks: list[bytes] = []
        while True:
            data = sender.recv(65536)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)
    finally:
        try:
            sender.close()
        except OSError:
            pass
        worker.join(timeout=15)


def _parse_response(raw: bytes) -> tuple[str, list[tuple[str, str]], bytes]:
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep or not head:
        return "502 Bad Gateway", [], b'{"ok":false,"error":"empty response from handler"}'
    lines = head.split(b"\r\n")
    parts = lines[0].decode("latin-1", "replace").split(" ", 2)
    status = "%s %s" % (parts[1] if len(parts) > 1 else "502",
                        parts[2] if len(parts) > 2 else "Bad Gateway")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if b":" in line:
            name, value = line.split(b":", 1)
            headers.append((name.decode("latin-1").strip(),
                            value.decode("latin-1").strip()))
    return status, headers, body


def app(environ: dict, start_response) -> list:
    """WSGI application loaded by Vercel's Python runtime."""
    try:
        status, headers, body = _parse_response(_replay(_raw_request(environ)))
    except Exception:  # noqa: BLE001 - never surface an unhandled traceback
        status = "500 Internal Server Error"
        headers = []
        body = b'{"ok":false,"error":"serverless adapter failure"}'
    headers = [(k, v) for k, v in headers
               if k.lower() not in ("connection", "transfer-encoding", "content-length")]
    headers.append(("Content-Length", str(len(body))))
    start_response(status, headers)
    return [body]
