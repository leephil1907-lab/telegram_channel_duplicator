"""Multi-user control panel (stdlib HTTP server, zero front-end dependencies).

Every signed-in account AND every anonymous browser gets an isolated workspace
(config, SQLite state, Telegram session, bot thread).  The page is fully
self-contained: inline CSS/JS, no CDN, works in a sandboxed iframe.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import tempfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from loguru import logger
import requests
import yaml

from .auth import AuthError, Identity, new_guest_id, valid_guest_id
from .account_recovery import RecoveryError
from .recovery_backup import MAX_UPLOAD_BYTES
from .config_controller import ConfigController, ConfigError
from .pdf_telegraph import (
    ConversionError as PdfConversionError,
    convert_pdf_bytes,
    count_images,
    extract_attachments,
    html_to_nodes,
    nodes_to_html,
    publish_nodes,
    suggest_title,
)
from .workspaces import WorkspaceManager
from .member_manager import MemberToolError, scan_members, invite_one

# The UI is kept as a packaged, self-contained HTML document.  Each app path is
# served by the same shell and has a distinct, reloadable URL.
PAGE = (Path(__file__).resolve().parent / "dashboard.html").read_text(encoding="utf8")
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(PAGE.split("<script>", 1)[1].split("</script>", 1)[0].encode("utf8")).digest()).decode("ascii")
APP_PATHS = {"/", "/index.html", "/overview", "/channels", "/configuration", "/activity", "/telegraph", "/members", "/recovery", "/settings"}


_SECRET_LINE = re.compile(r"^\s*(account_phone|api_id|api_hash)\s*:", re.I)
_SECRET_NAMES = {"account_phone", "api_id", "api_hash"}
REDACTED = '"*** redacted ***"'


def _secret_spans(text: str):
    """Find whole YAML values, including multiline scalars, without resolving envs.

    An alias referring to an earlier value can put its node before the key. In
    that ambiguous case fail closed rather than accidentally rendering a secret.
    """
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return None
    if root is None:
        return []
    if not isinstance(root, yaml.MappingNode):
        return []
    result = []
    for key, value in root.value:
        if isinstance(key, yaml.ScalarNode) and key.value.lower() in _SECRET_NAMES:
            if value.start_mark.index < key.end_mark.index:
                return None
            result.append((key.value.lower(), value.start_mark.index, value.end_mark.index, value))
    return result


def redact_config(text: str) -> str:
    spans = _secret_spans(text)
    if spans is None:
        # Never expose potentially multiline/quoted secrets from malformed YAML.
        return "# This configuration cannot be safely displayed. Replace it here or repair it on the server.\n"
    result = text
    for _key, start, end, _node in reversed(spans):
        original = text[start:end]
        line_end = "\n" if original.endswith("\n") else ""
        result = result[:start] + REDACTED + line_end + result[end:]
    return result


def merge_config_text(new_text: str, old_text: str) -> str:
    """Preserve unchanged redacted YAML values without exposing their contents."""
    old_spans = _secret_spans(old_text)
    secrets = {key: old_text[start:end] for key, start, end, _node in (old_spans or [])}
    new_spans = _secret_spans(new_text)
    if new_spans is not None:
        result = new_text
        for key, start, end, node in reversed(new_spans):
            if isinstance(node, yaml.ScalarNode) and node.value == "*** redacted ***" and key in secrets:
                replacement = secrets[key]
                # A block scalar's span already includes its trailing newline;
                # the editor's redaction line has its own newline.
                if replacement.endswith("\n") and new_text[end:end + 1] == "\n":
                    replacement = replacement[:-1]
                result = result[:start] + replacement + result[end:]
        return result

    # If the edited YAML is temporarily invalid, merge simple marker lines so
    # validation can report the actual syntax issue without discarding secrets.
    out = []
    for line in new_text.splitlines(keepends=True):
        match = _SECRET_LINE.match(line)
        ending = "\n" if line.endswith("\n") else ""
        if match and line[match.end():].strip() == REDACTED and match.group(1).lower() in secrets:
            value = secrets[match.group(1).lower()].rstrip("\n")
            out.append(line[:match.end()] + " " + value + ending)
        else:
            out.append(line)
    return "".join(out)


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address,
        manager: WorkspaceManager,
        *,
        token: Optional[str] = None,
        require_login: bool = False,
        secure_cookies: bool = False,
        telegraph_session=None,
    ):
        super().__init__(address, DashboardHandler)
        self.manager = manager
        self.token = token
        self.require_login = require_login
        self.secure_cookies = secure_cookies
        # Use a real HTTP session in production; tests may inject a fake.
        self.telegraph_session = telegraph_session if telegraph_session is not None else requests.Session()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "DuplicatorDashboard/2.0"

    def log_message(self, *_args):
        pass

    # ------------------------------------------------------------- plumbing
    def _begin(self):
        self._set_cookies = []
        self._new_guest_key = None
        self._identity_cache = None

    def _cookie(self, name: str, value: str, max_age: int) -> str:
        same_site = "Lax"
        parts = [f"{name}={value}", "Path=/", "HttpOnly", f"SameSite={same_site}", f"Max-Age={max_age}"]
        if self.server.secure_cookies:
            parts.append("Secure")
        return "; ".join(parts)

    def _headers(self, content_type="application/json; charset=utf-8"):
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        # The app and API are same-origin. Do not allow arbitrary sites to
        # read or issue credentialed cross-origin requests to recovery APIs.
        self.send_header("Content-Security-Policy", f"default-src 'none'; script-src 'sha256-{_SCRIPT_HASH}'; style-src 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; form-action 'self'; base-uri 'none'")
        for cookie in getattr(self, "_set_cookies", []):
            self.send_header("Set-Cookie", cookie)
        if getattr(self, "_new_guest_key", None):
            self.send_header("X-New-Guest-Key", self._new_guest_key)

    def _json(self, payload: Any, status: int = 200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf8")
        self.send_response(status)
        self._headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _download(self, data: bytes, content_type: str, filename: str):
        self.send_response(200)
        self._headers(content_type)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self, max_bytes=1024 * 1024) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0:
            raise ValueError("invalid Content-Length")
        if length > max_bytes:
            raise OverflowError("request body is too large")
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("request body must contain valid JSON") from exc

    def _cookies(self) -> SimpleCookie:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except Exception:  # malformed cookie header
            pass
        return jar

    def _shared_token_ok(self) -> bool:
        token = self.server.token
        if not token:
            return True
        supplied = self.headers.get("X-Token") or parse_qs(urlparse(self.path).query).get("token", [None])[0]
        return supplied == token

    def _identity(self) -> Identity:
        if self._identity_cache is not None:
            return self._identity_cache
        jar = self._cookies()
        auth_header = self.headers.get("Authorization") or ""
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else None
        if not token and "tcd_token" in jar:
            token = jar["tcd_token"].value

        identity = self.server.manager.auth.identity_for_token(token)
        if identity is not None:
            self._identity_cache = identity
            return identity

        guest = self.headers.get("X-Guest-Key")
        if not valid_guest_id(guest) and "tcd_guest" in jar:
            guest = jar["tcd_guest"].value
        if not valid_guest_id(guest):
            guest = new_guest_id()
            self._new_guest_key = guest
            self._set_cookies.append(self._cookie("tcd_guest", guest, 60 * 60 * 24 * 365))
        identity = Identity(key=guest, username=None, is_guest=True)
        self._identity_cache = identity
        return identity

    def _workspace(self, identity: Identity):
        return self.server.manager.workspace(identity.key)

    def _guard(self):
        """Return an error payload when the request may not proceed."""
        if not self._shared_token_ok():
            return {"error": "unauthorized"}, 401
        identity = self._identity()
        if self.server.require_login and identity.is_guest:
            return {"error": "login required"}, 401
        return None, None

    # -------------------------------------------------------------- routes
    def do_OPTIONS(self):
        self._begin()
        self.send_response(204)
        self._headers()
        self.end_headers()

    def do_HEAD(self):
        self._begin()
        path = urlparse(self.path).path
        if path in APP_PATHS or (path != "/" and path.rstrip("/") in APP_PATHS):
            body = PAGE.encode("utf8")
            self.send_response(200)
            self._headers("text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
        elif path == "/api/health":
            body = json.dumps({"ok": True}).encode("utf8")
            self.send_response(200)
            self._headers()
            self.send_header("Content-Length", str(len(body)))
        else:
            self.send_response(404)
            self._headers()
            self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._begin()
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if path in APP_PATHS or (path != "/" and path.rstrip("/") in APP_PATHS):
            body = PAGE.encode("utf8")
            self.send_response(200)
            self._headers("text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/health":
            return self._json({"ok": True})
        if path == "/api/admin/backup/status":
            secret = os.environ.get("BACKUP_ADMIN_TOKEN", "")
            if not secret:
                return self._json({"error": "backup administration is not configured"}, 503)
            if not hmac.compare_digest(self.headers.get("X-Backup-Admin-Token", ""), secret):
                return self._json({"error": "unauthorized"}, 401)
            return self._json({"ok": True, "backup": self.server.manager.backup_service.status()})

        # /api/me must stay reachable for guests so the UI can show the login gate.
        if path == "/api/me":
            if not self._shared_token_ok():
                return self._json({"error": "unauthorized"}, 401)
            identity = self._identity()
            return self._json(
                {
                    "identity": {
                        "username": identity.username,
                        "is_guest": identity.is_guest,
                        "short": identity.key[:9] if identity.is_guest else None,
                    },
                    "require_login": self.server.require_login,
                    "allow_registration": self.server.manager.auth.allow_registration,
                }
            )

        if path not in {"/api/status", "/api/events", "/api/config", "/api/recovery/status",
                        "/api/telegraph/status", "/api/members/status"}:
            return self._json({"error": "not found"}, 404)
        error, status = self._guard()
        if error:
            return self._json(error, status)
        identity = self._identity()
        if path in ("/api/recovery/status", "/api/members/status") and identity.is_guest:
            return self._json({"error": "Sign in to use account recovery"}, 403)
        if path == "/api/telegraph/status":
            # Never expose the token itself, only whether the server has one.
            return self._json({"token_configured": bool(os.getenv("TELEGRAPH_ACCESS_TOKEN"))})
        ws = self._workspace(identity)

        if path == "/api/recovery/status":
            return self._json(ws.recovery.status())
        if path == "/api/members/status":
            status = ws.recovery.status()
            return self._json({"telegram": status, "connected": status.get("state") == "connected"})
        if path == "/api/status":
            data = ws.runner.status()
            data["stats"] = ws.store.stats()
            data["identity"] = {"username": identity.username, "is_guest": identity.is_guest}
            return self._json(data)
        if path == "/api/events":
            try:
                limit = int(query.get("limit", [100])[0])
                since = int(query.get("since_id", [0])[0])
                if since < 0:
                    raise ValueError
            except (TypeError, ValueError):
                return self._json({"error": "limit and since_id must be valid integers"}, 400)
            return self._json({"events": ws.store.events(limit=limit, since_id=since)})
        if path == "/api/config":
            raw = self._read_config(ws)
            try:
                ConfigController.validate_text(raw, use_dotenv=True, allow_unresolved_env=True)
                error = None
            except ConfigError as exc:
                error = str(exc)
            return self._json(
                {
                    "redacted": redact_config(raw),
                    "validation_error": error,
                    "env_missing": ConfigController.missing_env(raw),
                }
            )
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        self._begin()
        path = urlparse(self.path).path
        if path not in {"/api/auth/register", "/api/auth/login", "/api/auth/logout", "/api/start",
                        "/api/stop", "/api/reset", "/api/config/validate", "/api/config", "/api/telegram/challenge",
                        "/api/telegraph/extract", "/api/telegraph/publish", "/api/telegraph/check", "/api/telegraph/upload",
                        "/api/telegraph/load", "/api/telegraph/pages", "/api/telegraph/views",
                        "/api/recovery/connect", "/api/recovery/disconnect", "/api/recovery/challenge", "/api/recovery/resend",
                        "/api/recovery/verify", "/api/recovery/export", "/api/recovery/import",
                        "/api/recovery/codes", "/api/recovery/phone/request", "/api/recovery/phone/confirm",
                        "/api/recovery/reminder", "/api/recovery/revoke",
                        "/api/members/scan", "/api/members/invite", "/api/admin/backup/run"}:
            return self._json({"error": "not found"}, 404)
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return self._json({"error": "Content-Type must be application/json"}, 415)
        try:
            if path in ("/api/telegraph/extract", "/api/telegraph/publish"):
                max_bytes = 30_000_000
            elif path == "/api/telegraph/upload":
                max_bytes = 7_500_000  # accommodates a 20 MiB PDF after base64 expansion and JSON overhead
            elif path == "/api/recovery/import":
                max_bytes = 1_500_000
            else:
                max_bytes = 1024 * 1024
            body = self._body(max_bytes=max_bytes)
        except OverflowError as exc:
            return self._json({"error": str(exc)}, 413)
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        if not isinstance(body, dict):
            return self._json({"error": "request body must be a JSON object"}, 400)
        manager = self.server.manager
        if path == "/api/admin/backup/run":
            secret = os.environ.get("BACKUP_ADMIN_TOKEN", "")
            if not secret:
                return self._json({"error": "backup administration is not configured"}, 503)
            if not hmac.compare_digest(self.headers.get("X-Backup-Admin-Token", ""), secret):
                return self._json({"error": "unauthorized"}, 401)
            try:
                result = manager.backup_service.run_backup()
                return self._json({"ok": True, "backup": result})
            except Exception:
                return self._json({"ok": False, "error": "Backup failed. Review the protected backup status and server logs."}, 502)

        # Auth endpoints must work even when login is required.
        if path in ("/api/auth/register", "/api/auth/login"):
            if not self._shared_token_ok():
                return self._json({"error": "unauthorized"}, 401)
            try:
                if path.endswith("register"):
                    manager.auth.register(str(body.get("username", "")), str(body.get("password", "")))
                token, identity = manager.auth.login(str(body.get("username", "")), str(body.get("password", "")))
            except AuthError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            self._set_cookies.append(self._cookie("tcd_token", token, 60 * 60 * 24 * 30))
            self._set_cookies.append(self._cookie("tcd_guest", "", 0))
            self._identity_cache = identity
            return self._json(
                {"ok": True, "token": token, "identity": {"username": identity.username, "is_guest": False}}
            )
        if path == "/api/auth/logout":
            if not self._shared_token_ok():
                return self._json({"error": "unauthorized"}, 401)
            identity = self._identity()
            if not identity.is_guest:
                try:
                    manager.workspace(identity.key).recovery.disconnect()
                except RecoveryError:
                    pass  # Still invalidate the website token even if shutdown is slow.
            manager.auth.logout(identity.token)
            self._set_cookies.append(self._cookie("tcd_token", "", 0))
            return self._json({"ok": True})

        error, status = self._guard()
        if error:
            return self._json(error, status)
        identity = self._identity()
        if path.startswith(("/api/recovery/", "/api/members/")) and identity.is_guest:
            return self._json({"error": "Sign in to use account recovery"}, 403)
        ws = self._workspace(identity)

        if path.startswith("/api/recovery/"):
            return self._recovery_post(path, body, identity, ws)
        if path.startswith("/api/members/"):
            return self._members_post(path, body, identity, ws)

        # No pre-approved actions: state-changing calls require an explicit flag.
        if path in ("/api/start", "/api/stop", "/api/reset", "/api/config",
                    "/api/telegraph/publish"):
            if body.get("confirm") is not True:
                return self._json({"error": "explicit confirmation required"}, 400)

        if path == "/api/start":
            dry_run = body.get("dry_run")
            if not isinstance(dry_run, bool):
                return self._json({"ok": False, "error": "dry_run must be a boolean"}, 400)
            ok, message = ws.runner.start(dry_run=dry_run)
            return self._json({"ok": ok, "message": message, "status": ws.runner.status()})
        if path == "/api/stop":
            ok, message = ws.runner.stop()
            return self._json({"ok": ok, "message": message})
        if path == "/api/reset":
            ok, message = ws.runner.reset_state()
            return self._json({"ok": ok, "message": message} if ok else {"ok": False, "error": message}, 200 if ok else 409)
        if path == "/api/config/validate":
            try:
                # Validation must use the same redacted-secret merge as saving.
                # Otherwise the redacted api_id in an already-saved file fails
                # validation even though saving exactly that text works.
                candidate = merge_config_text(str(body.get("yaml", "")), self._read_config(ws))
                config = ConfigController.validate_text(
                    candidate, use_dotenv=True, allow_unresolved_env=True
                )
                return self._json({"ok": True, "groups": len(config["groups"]), "delay": config["delay"]})
            except ConfigError as exc:
                return self._json({"ok": False, "error": str(exc)})
        if path == "/api/telegram/challenge":
            kind = str(body.get("kind", ""))
            value, challenge_id = body.get("value", ""), body.get("id")
            if body.get("confirm") is not True:
                return self._json({"error": "explicit confirmation required"}, 400)
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                return self._json({"ok": False, "error": "Enter the requested value (up to 256 characters)"}, 400)
            if type(challenge_id) is not int or not ws.runner.challenge.submit(kind, value, challenge_id=challenge_id):
                return self._json({"ok": False, "error": "No matching Telegram verification is waiting"}, 409)
            return self._json({"ok": True, "message": "Verification submitted"})
        if path == "/api/config":
            old = self._read_config(ws)
            merged = merge_config_text(str(body.get("yaml", "")), old)
            try:
                config = ConfigController.validate_text(merged, use_dotenv=True, allow_unresolved_env=True)
            except ConfigError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            # Replace atomically so concurrent status reads never see a partly
            # written file. The temporary file is private even before replace.
            temporary = None
            try:
                fd, temporary = tempfile.mkstemp(prefix=".config-", dir=ws.path)
                with os.fdopen(fd, "w", encoding="utf8") as f:
                    os.chmod(temporary, 0o600)
                    f.write(merged)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temporary, ws.paths["config"])
                temporary = None
            except OSError:
                logger.exception("Could not save workspace configuration")
                return self._json({"ok": False, "error": "Could not save configuration on the server"}, 500)
            finally:
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
            ws.store.event("config", f"Configuration updated: {len(config['groups'])} group(s)", "SUCCESS")
            return self._json({"ok": True, "message": f"{len(config['groups'])} group(s) validated"})

        if path == "/api/telegraph/upload":
            encoded = body.get("image")
            filename = os.path.basename(str(body.get("filename") or "image"))
            if not isinstance(encoded, str) or not encoded.strip():
                return self._json({"ok": False, "error": "Choose an image to upload."}, 400)
            if encoded.startswith("data:") and "," in encoded:
                encoded = encoded.split(",", 1)[1]
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                return self._json({"ok": False, "error": "The image data is invalid."}, 400)
            if not raw or len(raw) > 5 * 1024 * 1024:
                return self._json({"ok": False, "error": "Images must be between 1 byte and 5 MB."}, 413)
            suffix = os.path.splitext(filename)[1].lower()
            allowed = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif"}
            content_type = allowed.get(suffix)
            if content_type is None:
                return self._json({"ok": False, "error": "Use a JPG, PNG or GIF image."}, 415)
            # Send the image directly to Telegraph; no third-party mirror or permanent local copy.
            try:
                response = self.server.telegraph_session.post(
                    "https://telegra.ph/upload",
                    files={"file": (filename, raw, content_type)},
                    timeout=45,
                )
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, list) or not result or not isinstance(result[0], dict) or not result[0].get("src", "").startswith("/file/"):
                    return self._json({"ok": False, "error": "Telegraph did not accept this image."}, 502)
                return self._json({"ok": True, "url": "https://telegra.ph" + result[0]["src"]})
            except (requests.RequestException, ValueError):
                return self._json({"ok": False, "error": "Could not upload the image to Telegraph. Try again."}, 502)

        if path == "/api/telegraph/load":
            from urllib.parse import urlsplit, unquote
            raw = str(body.get("url") or "").strip()
            try:
                parsed = urlsplit(raw)
                page = unquote(parsed.path).strip("/")
                if parsed.scheme not in ("https", "http") or parsed.hostname != "telegra.ph" or not page or "/" in page:
                    return self._json({"ok": False, "error": "Enter a valid telegra.ph article URL."}, 400)
                response = self.server.telegraph_session.get(
                    "https://api.telegra.ph/getPage/" + requests.utils.quote(page, safe=""),
                    params={"return_content": "true"}, timeout=20)
                result = response.json()
                if not isinstance(result, dict) or not result.get("ok"):
                    return self._json({"ok": False, "error": "Telegraph could not load this page."}, 400)
                article = result.get("result") or {}
                return self._json({"ok": True, "title": article.get("title", ""),
                    "author_name": article.get("author_name", ""), "author_url": article.get("author_url", ""),
                    "html": nodes_to_html(article.get("content") or [])})
            except (requests.RequestException, ValueError):
                return self._json({"ok": False, "error": "Could not load the Telegraph page."}, 502)

        if path == "/api/telegraph/check":
            supplied = str(body.get("token") or "").strip()
            if identity.is_guest and not supplied:
                return self._json({"ok": False, "error": "Sign in to check the server token, or enter your own token."}, 403)
            token = supplied or os.getenv("TELEGRAPH_ACCESS_TOKEN", "").strip()
            if not token:
                return self._json({"ok": False, "error": "No Telegraph token configured."}, 400)
            try:
                response = self.server.telegraph_session.post(
                    "https://api.telegra.ph/getAccountInfo",
                    data={"access_token": token, "fields": '["short_name","author_name","page_count"]'},
                    timeout=15,
                )
                result = response.json()
                if not isinstance(result, dict) or not result.get("ok"):
                    return self._json({"ok": False, "error": "Telegraph rejected the token or account check."}, 400)
                account = result.get("result") or {}
                return self._json({"ok": True, "account": {
                    "short_name": account.get("short_name", ""),
                    "author_name": account.get("author_name", ""),
                    "page_count": account.get("page_count", 0),
                }})
            except (requests.RequestException, ValueError):
                return self._json({"ok": False, "error": "Could not reach Telegraph. Try again."}, 502)

        if path == "/api/telegraph/pages":
            supplied = str(body.get("token") or "").strip()
            if identity.is_guest and not supplied:
                return self._json({"ok": False, "error": "Sign in or enter your own token."}, 403)
            token = supplied or os.getenv("TELEGRAPH_ACCESS_TOKEN", "").strip()
            if not token:
                return self._json({"ok": False, "error": "A Telegraph token is required."}, 400)
            try:
                offset = max(0, int(body.get("offset", 0)))
                response = self.server.telegraph_session.post(
                    "https://api.telegra.ph/getPageList",
                    data={"access_token": token, "offset": offset, "limit": 50}, timeout=20)
                result = response.json()
                if not isinstance(result, dict) or not result.get("ok"):
                    return self._json({"ok": False, "error": "Telegraph rejected the page list request."}, 400)
                return self._json({"ok": True, "pages": result["result"].get("pages", []),
                                   "total": result["result"].get("total_count", 0)})
            except (requests.RequestException, ValueError, TypeError, KeyError):
                return self._json({"ok": False, "error": "Could not load your Telegraph pages."}, 502)

        if path == "/api/telegraph/views":
            import re
            page = str(body.get("path") or "")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", page):
                return self._json({"ok": False, "error": "Invalid page path."}, 400)
            try:
                response = self.server.telegraph_session.get(
                    "https://api.telegra.ph/getViews/" + page, timeout=20)
                result = response.json()
                if not isinstance(result, dict) or not result.get("ok"):
                    return self._json({"ok": False, "error": "Could not retrieve page views."}, 400)
                return self._json({"ok": True, "views": result["result"].get("views", 0)})
            except (requests.RequestException, ValueError, KeyError):
                return self._json({"ok": False, "error": "Could not reach Telegraph."}, 502)

        if path == "/api/telegraph/extract":
            # Stateless conversion: raw PDF in, editable HTML out. No network.
            encoded = body.get("pdf")
            if not isinstance(encoded, str) or not encoded.strip():
                return self._json({"ok": False, "error": "Choose a PDF file to convert."}, 400)
            if encoded.strip().startswith("data:") and "," in encoded:
                encoded = encoded.split(",", 1)[1]
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                return self._json({"ok": False, "error": "The uploaded file is not valid base64 data."}, 400)
            if not raw:
                return self._json({"ok": False, "error": "The uploaded PDF is empty."}, 400)
            if len(raw) > 20 * 1024 * 1024:
                return self._json({"ok": False, "error": "The PDF must be 20 MB or smaller."}, 413)
            try:
                strip = not (isinstance(body, dict) and body.get("keep_furniture") is True)
                nodes = convert_pdf_bytes(raw, strip_page_furniture=strip)
                html_out = nodes_to_html(nodes)
                attachments = extract_attachments(raw)
            except PdfConversionError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            filename = str(body.get("filename") or "document.pdf")
            fallback = os.path.splitext(os.path.basename(filename))[0]
            return self._json({
                "ok": True,
                "title": suggest_title(nodes, fallback=fallback),
                "html": html_out,
                "images": count_images(nodes),
                "attachments": [
                    {"name": a["name"], "size": a["size"], "data": a["data"]}
                    for a in attachments
                ],
            })

        if path == "/api/telegraph/publish":
            html_in = body.get("html")
            if not isinstance(html_in, str) or not html_in.strip():
                return self._json({"ok": False, "error": "Nothing to publish — extract a PDF first."}, 400)
            if len(html_in) > 24_000_000:
                return self._json({"ok": False, "error": "The page content is too large."}, 413)
            supplied_token = str(body.get("token") or "").strip()
            server_token = os.getenv("TELEGRAPH_ACCESS_TOKEN", "").strip()
            # A server-wide publishing credential must never be usable by
            # anonymous guest workspaces. Guests may still provide their own
            # per-request token, which is not persisted.
            if server_token and not supplied_token and identity.is_guest:
                return self._json({
                    "ok": False,
                    "error": "Sign in to use the server-configured Telegraph token, or paste your own token.",
                }, 403)
            token = supplied_token or server_token
            if not token:
                return self._json({
                    "ok": False,
                    "error": "A Telegraph access token is required. Paste one below or set "
                             "TELEGRAPH_ACCESS_TOKEN on the server.",
                }, 400)
            title = str(body.get("title") or "").strip()[:256] or "Untitled"
            author_name = str(body.get("author_name") or "").strip()
            author_url = str(body.get("author_url") or "").strip()
            import re
            edit_path = str(body.get("edit_path") or "").strip()
            if edit_path and not re.fullmatch(r"[A-Za-z0-9_-]+", edit_path):
                return self._json({"ok": False, "error": "Invalid page path."}, 400)
            try:
                nodes = html_to_nodes(html_in)
                url = publish_nodes(
                    nodes,
                    token=token,
                    title=title,
                    author_name=author_name or None,
                    author_url=author_url or None,
                    session=self.server.telegraph_session,
                    edit_path=edit_path or None,
                )
            except PdfConversionError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            except requests.RequestException as exc:
                logger.warning("Telegraph publish failed ({})", type(exc).__name__)
                return self._json({
                    "ok": False,
                    "error": "Could not reach Telegraph. Check the network and try again.",
                }, 502)
            ws.store.event("telegraph", f"Published '{title}' to {url}", "SUCCESS")
            return self._json({"ok": True, "url": url})

        return self._json({"error": "not found"}, 404)

    def _members_post(self, path, body, identity, ws):
        # Member operations are individual and explicitly confirmed. Re-enter
        # the Relay password before using the connected Telegram user session.
        if body.get("confirm") is not True:
            return self._json({"error": "explicit confirmation required"}, 400)
        password = body.get("relay_password")
        if not isinstance(password, str):
            return self._json({"error": "Re-enter your Relay password to continue"}, 403)
        try:
            self.server.manager.auth.verify_password(identity.username, password)
        except AuthError as exc:
            return self._json({"error": str(exc)}, 403)
        if ws.recovery.status().get("state") != "connected":
            return self._json({"ok": False, "error": "Connect your Telegram user account in Recovery center first."}, 409)
        try:
            if path == "/api/members/scan":
                source = body.get("source")
                limit = body.get("limit", 500)
                members = ws.recovery._call(
                    lambda client: scan_members(client, source, limit), timeout=120
                )
                ws.store.event("members", "Scanned %s member(s) from a source group" % len(members), "SUCCESS")
                return self._json({"ok": True, "members": members, "count": len(members)})
            if path == "/api/members/invite":
                result = ws.recovery._call(
                    lambda client: invite_one(client, body.get("destination"), body.get("source"), body.get("user_id")),
                    timeout=90,
                )
                level = "SUCCESS" if result.get("status") in ("added", "already_member") else "WARNING"
                ws.store.event("members", result.get("message", "Member invitation processed"), level)
                return self._json({"ok": True, **result})
        except MemberToolError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        except RecoveryError as exc:
            return self._json({"ok": False, "error": str(exc)}, 409)
        except Exception as exc:
            logger.warning("Member management operation failed ({})", type(exc).__name__)
            return self._json({"ok": False, "error": "Member management operation failed on the server."}, 500)
        return self._json({"error": "not found"}, 404)

    def _recovery_post(self, path, body, identity, ws):
        # All operations require confirmation. The one-use challenge is tied
        # to an authenticated connection that was already reauthenticated.
        if body.get("confirm") is not True:
            return self._json({"error": "explicit confirmation required"}, 400)
        if path not in ("/api/recovery/challenge", "/api/recovery/resend", "/api/recovery/disconnect"):
            password = body.get("relay_password")
            if not isinstance(password, str):
                return self._json({"error": "Re-enter your Relay password to continue"}, 403)
            try:
                self.server.manager.auth.verify_password(identity.username, password)
            except AuthError as exc:
                return self._json({"error": str(exc)}, 403)
        recovery = ws.recovery
        try:
            if path == "/api/recovery/connect":
                credentials = body.get("credentials")
                if credentials is not None and not isinstance(credentials, dict):
                    raise RecoveryError("Enter valid Telegram API credentials")
                return self._json({"ok": True, "message": recovery.connect(credentials)})
            if path == "/api/recovery/disconnect":
                return self._json({"ok": True, "message": recovery.disconnect()})
            if path == "/api/recovery/challenge":
                message = recovery.submit_challenge(body.get("kind"), body.get("value"), body.get("id"))
                return self._json({"ok": True, "message": message})
            if path == "/api/recovery/resend":
                challenge = recovery.resend_code(body.get("id"))
                return self._json({"ok": True, "challenge": challenge,
                                   "message": "Telegram accepted the request. Check the indicated delivery method."})
            if path == "/api/recovery/verify":
                return self._json({"ok": True, "account": recovery.verify()})
            if path == "/api/recovery/export":
                kind = body.get("format", "file")
                if kind not in ("file", "qr"):
                    raise RecoveryError("Choose a recovery backup file or QR image")
                data = recovery.export(body.get("backup_password"), as_qr=(kind == "qr"))
                return self._download(data, "image/png" if kind == "qr" else "application/octet-stream",
                                      "relay-recovery-qr.png" if kind == "qr" else "relay-recovery.rlybackup")
            if path == "/api/recovery/import":
                encoded = body.get("file")
                if not isinstance(encoded, str) or len(encoded) > 1_400_000:
                    raise RecoveryError("Choose a Relay backup file or QR image under 1 MB")
                try:
                    upload = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error):
                    raise RecoveryError("The uploaded recovery file is invalid") from None
                if len(upload) > MAX_UPLOAD_BYTES:
                    raise RecoveryError("Choose a Relay backup file or QR image under 1 MB")
                account = recovery.restore(upload, body.get("backup_password"))
                return self._json({"ok": True, "account": account,
                                   "message": "Backup verified with Telegram and restored. Connect the recovery session to use it."})
            if path == "/api/recovery/codes":
                return self._json({"ok": True, "messages": recovery.login_messages()})
            if path == "/api/recovery/phone/request":
                return self._json({"ok": True, "message": recovery.request_phone_change(body.get("phone"))})
            if path == "/api/recovery/phone/confirm":
                if body.get("acknowledgement") != "CHANGE":
                    raise RecoveryError("Type CHANGE to confirm the Telegram phone-number change")
                return self._json({"ok": True, **recovery.confirm_phone_change(body.get("code"))})
            if path == "/api/recovery/reminder":
                return self._json({"ok": True, "scheduled_for": recovery.schedule_reminder(body.get("days"))})
            if path == "/api/recovery/revoke":
                if body.get("acknowledgement") != "REVOKE":
                    raise RecoveryError("Type REVOKE to confirm revocation")
                return self._json({"ok": True, "message": recovery.revoke()})
        except RecoveryError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            # Do not log request bodies, user secrets or exception messages.
            logger.warning("Recovery API failed ({})", type(exc).__name__)
            return self._json({"ok": False, "error": "Recovery operation failed on the server"}, 500)
        return self._json({"error": "not found"}, 404)

    @staticmethod
    def _read_config(ws) -> str:
        try:
            with open(ws.paths["config"], "r", encoding="utf8") as f:
                return f.read()
        except OSError:
            return ""


def serve(
    *,
    host: str = "0.0.0.0",
    port: int = 8000,
    data_dir: str = "data",
    dry_run: bool = False,
    token: Optional[str] = None,
    require_login: bool = False,
    allow_registration: bool = True,
    secure_cookies: bool = False,
    bot_factory=None,
    telegraph_session=None,
) -> None:
    """Blocking entry point used by the CLI."""
    manager = WorkspaceManager(
        data_dir,
        dry_run=dry_run,
        allow_registration=allow_registration,
        bot_factory=bot_factory,
    )
    server = DashboardServer(
        (host, port),
        manager,
        token=token,
        require_login=require_login,
        secure_cookies=secure_cookies,
        telegraph_session=telegraph_session,
    )
    logger.info(
        f"Dashboard http://{host}:{port} | data={manager.data_dir} | "
        f"login_required={require_login} | autostart=off | token={'yes' if token else 'no'}"
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        manager.close()
        server.server_close()
