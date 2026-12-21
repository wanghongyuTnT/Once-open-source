"""仅监听本机并使用临时会话令牌的管理台 HTTP 入口。"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlsplit

from once.domain.canonical import strict_loads


STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {"index.html": "text/html; charset=utf-8", "style.css": "text/css; charset=utf-8",
                "app.js": "text/javascript; charset=utf-8"}
ERROR_STATUS = {"not_authorized": 403, "conflict": 409, "not_active_version": 409, "not_previous_version": 409,
                "version_mismatch": 409, "unknown_run": 404, "unknown_version": 404, "unavailable": 503}


class ConsoleHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, service, port):
        super().__init__(("127.0.0.1", port), ConsoleHandler)
        self.service = service
        self.token = secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.expected_host = f"127.0.0.1:{self.server_port}"

    @property
    def url(self):
        return self.origin + "/#" + self.token


class ConsoleHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _respond(self, status, content, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self' data:; base-uri 'none'; object-src 'none'; "
                         "frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, result, status=None):
        if status is None:
            status = ERROR_STATUS.get(result["error"], 400) if "error" in result else 200
        self._respond(status, json.dumps(result, ensure_ascii=False, allow_nan=False).encode(), "application/json; charset=utf-8")

    def _local(self):
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if hosts != [self.server.expected_host] or origins not in ([], [self.server.origin]):
            self._json({"error": "forbidden"}, 403)
            return False
        return True

    def _authenticated(self):
        values = self.headers.get_all("X-Once-Token", [])
        if len(values) != 1:
            self._json({"error": "forbidden"}, 403)
            return False
        try:
            valid = hmac.compare_digest(values[0].encode(), self.server.token.encode())
        except UnicodeError:
            valid = False
        if not valid:
            self._json({"error": "forbidden"}, 403)
        return valid

    def _route(self):
        try:
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.fragment:
                raise ValueError
            return url
        except ValueError:
            self._json({"error": "invalid_request"}, 400)
            return None

    def do_GET(self):
        if not self._local():
            return
        url = self._route()
        if url is None:
            return
        filename = "index.html" if url.path == "/" else url.path.removeprefix("/")
        if filename in STATIC_FILES and not url.query:
            try:
                content = (STATIC_DIR / filename).read_bytes()
            except OSError:
                self._json({"error": "unavailable"}, 503)
                return
            self._respond(200, content, STATIC_FILES[filename])
            return
        if not url.path.startswith("/api/"):
            self._json({"error": "not_found"}, 404)
            return
        if not self._authenticated():
            return
        query = parse_qs(url.query, keep_blank_values=True)
        service = self.server.service
        if url.path == "/api/snapshot" and not query:
            self._json(service.snapshot())
            return
        if url.path == "/api/capability" and set(query) == {"capability", "version"} and all(len(values) == 1 for values in query.values()):
            try:
                version = int(query["version"][0])
            except ValueError:
                self._json({"error": "invalid_context"}, 400)
                return
            self._json(service.capability(query["capability"][0], version))
            return
        if url.path == "/api/run" and set(query) == {"id"} and len(query["id"]) == 1:
            self._json(service.run(query["id"][0]))
            return
        self._json({"error": "not_found"}, 404)

    def do_POST(self):
        if not self._local() or not self._authenticated():
            return
        url = self._route()
        if url is None:
            return
        if url.path not in ("/api/action", "/api/schedule-action") or url.query:
            self._json({"error": "not_found"}, 404)
            return
        try:
            media = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            lengths = self.headers.get_all("Content-Length", [])
            if media != "application/json" or len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
                raise ValueError
            length = int(lengths[0])
            if not 1 <= length <= 8192:
                raise ValueError
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            request = strict_loads(raw)
        except (ValueError, RecursionError):
            self._json({"error": "invalid_action"}, 400)
            return
        service = self.server.service
        handler = service.action if url.path == "/api/action" else service.schedule_action
        self._json(handler(request))


def create_server(service, port=0):
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("invalid_port")
    return ConsoleHTTPServer(service, port)


def serve_console(service, port=0):
    with create_server(service, port) as server:
        print(server.url, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return {"state": "stopped"}
