"""Streamable HTTP transport (JSON responses only) on top of http.server.

Standard library only. Binds to 127.0.0.1, validates Host and Origin to block
DNS rebinding, optionally requires a bearer token, and hands each POST body to
an ``mcp_protocol.Dispatcher``.
"""

import hmac
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MCP_PATHS = ("/mcp", "/mcp/")
MAX_BODY_BYTES = 16 * 1024 * 1024
LOCAL_HOSTNAMES = ("127.0.0.1", "localhost", "::1")


def _log_noop(level, message):
    pass


def is_allowed_host(host_header, port):
    """True if the Host header names this loopback server (blocks DNS rebinding)."""
    if host_header is None:
        return True  # HTTP/1.0 clients; a browser always sends Host.
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:7789
        end = host.find("]")
        if end < 0:
            return False
        name, rest = host[1:end], host[end + 1:]
        if rest and not rest.startswith(":"):
            return False
        host_port = rest[1:] if rest else None
    else:
        name, _sep, host_port = host.partition(":")
        host_port = host_port or None
    if name not in LOCAL_HOSTNAMES:
        return False
    if host_port is None:
        return True
    return host_port == str(port)


def is_allowed_origin(origin):
    """True if there is no Origin header or it is a loopback origin."""
    if origin is None:
        return True
    try:
        parts = urlsplit(origin.strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and (parts.hostname or "") in LOCAL_HOSTNAMES


def _rpc_error_body(code, message):
    return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}


class MCPRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CuraMCPServer"
    sys_version = ""
    timeout = 120  # socket timeout for reading requests / writing responses

    # Cura is a windowed app: sys.stderr may be None, so never use the default logging.
    def log_message(self, format, *args):  # noqa: A002 - signature from BaseHTTPRequestHandler
        self.server.log("d", "MCP HTTP %s - %s" % (self.address_string(), format % args))

    def log_error(self, format, *args):  # noqa: A002
        self.server.log("w", "MCP HTTP %s - %s" % (self.address_string(), format % args))

    # ----------------------------------------------------------- responses
    def _send_json(self, status, payload, extra_headers=None):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _check_common(self):
        """Host/Origin/auth checks shared by every method. Returns False if a response was sent."""
        if not is_allowed_host(self.headers.get("Host"), self.server.server_address[1]):
            self._send_json(403, _rpc_error_body(-32600, "Forbidden: Host header is not localhost"))
            return False
        if not is_allowed_origin(self.headers.get("Origin")):
            self._send_json(403, _rpc_error_body(-32600, "Forbidden: Origin is not localhost"))
            return False
        token = self.server.token
        if token:
            auth = self.headers.get("Authorization") or ""
            scheme, _sep, supplied = auth.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode("utf-8"), token.encode("utf-8")):
                self._send_json(401, _rpc_error_body(-32600, "Unauthorized: missing or wrong bearer token"),
                                {"WWW-Authenticate": 'Bearer realm="cura-mcp"'})
                return False
        return True

    def _path_ok(self):
        return urlsplit(self.path).path in MCP_PATHS

    # ------------------------------------------------------------- methods
    def do_POST(self):  # noqa: N802
        if not self._check_common():
            return
        if not self._path_ok():
            self._send_json(404, _rpc_error_body(-32600, "Not found: the MCP endpoint is /mcp"))
            return
        try:
            body = self._read_body()
        except ValueError as exc:
            self.close_connection = True
            self._send_json(400 if "large" not in str(exc) else 413, _rpc_error_body(-32700, str(exc)))
            return
        headers = {key.lower(): value for key, value in self.headers.items()}
        status, payload = self.server.dispatcher.handle_http(headers, body)
        self._send_json(status, payload)

    def _method_not_allowed(self):
        if not self._check_common():
            return
        if self._path_ok():
            self._send_json(405, _rpc_error_body(-32600, "Method not allowed: use POST"), {"Allow": "POST"})
        else:
            self._send_json(404, _rpc_error_body(-32600, "Not found: the MCP endpoint is /mcp"))

    do_GET = _method_not_allowed  # noqa: N815
    do_DELETE = _method_not_allowed  # noqa: N815
    do_PUT = _method_not_allowed  # noqa: N815
    do_PATCH = _method_not_allowed  # noqa: N815
    do_OPTIONS = _method_not_allowed  # noqa: N815
    do_HEAD = _method_not_allowed  # noqa: N815

    def _read_body(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks, total = [], 0
            while True:
                line = self.rfile.readline(1024)
                if not line:
                    raise ValueError("Parse error: truncated chunked body")
                size = int(line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                total += size
                if total > MAX_BODY_BYTES:
                    raise ValueError("Request body too large")
                chunks.append(self.rfile.read(size))
                self.rfile.readline(1024)
            return b"".join(chunks)
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ValueError("Parse error: missing Content-Length")
        try:
            length = int(length_header)
        except ValueError:
            raise ValueError("Parse error: bad Content-Length")
        if length < 0:
            raise ValueError("Parse error: bad Content-Length")
        if length > MAX_BODY_BYTES:
            raise ValueError("Request body too large")
        return self.rfile.read(length)


class MCPHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second server steal a port that is in use, so it stays off there
    # (server_bind sets SO_EXCLUSIVEADDRUSE instead). On Linux/macOS it only skips TIME_WAIT sockets, which
    # a quick "Restart server" or Cura restart would otherwise trip over.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, host, port, dispatcher, token=None, logger=None):
        self.dispatcher = dispatcher
        self.token = token or None
        self.log = logger or _log_noop
        super().__init__((host, port), MCPRequestHandler)

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        import traceback
        self.log("w", "MCP HTTP error for %s:\n%s" % (client_address, traceback.format_exc()))


class MCPServerRunner:
    """Owns the HTTP server and its serving thread."""

    def __init__(self, dispatcher, port, token=None, host="127.0.0.1", logger=None):
        self._dispatcher = dispatcher
        self._host = host
        self._port = port
        self._token = token
        self._log = logger or _log_noop
        self._server = None
        self._thread = None

    @property
    def running(self):
        return self._server is not None

    @property
    def port(self):
        return self._server.server_address[1] if self._server else self._port

    @property
    def url(self):
        return "http://%s:%d/mcp" % (self._host, self.port)

    def start(self):
        """Bind and start serving. Raises OSError if the port can't be bound."""
        if self._server is not None:
            return
        server = MCPHTTPServer(self._host, self._port, self._dispatcher, token=self._token, logger=self._log)
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5},
                                        name="CuraMCPServer-http", daemon=True)
        self._thread.start()
        self._log("i", "MCP server listening on %s" % self.url)

    def stop(self):
        server, self._server = self._server, None
        if server is None:
            return
        try:
            server.shutdown()
        finally:
            server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self._log("i", "MCP server stopped")
