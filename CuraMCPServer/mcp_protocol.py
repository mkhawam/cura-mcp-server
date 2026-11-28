"""JSON-RPC / MCP dispatcher, standard library only, no Cura imports.

Serves both protocol eras statelessly:

* modern (2026-07-28 and later): every request carries
  ``params._meta["io.modelcontextprotocol/protocolVersion"]``; no handshake, no
  sessions, ``server/discover`` is mandatory, every result has ``resultType``.
* legacy (2025-11-25, 2025-06-18, 2025-03-26): ``initialize`` handshake, ``ping``.
  No session id is ever minted, so legacy clients are served statelessly too.

The dispatcher knows nothing about tools beyond their definitions: tool calls go
to a ``call_tool(name, arguments) -> dict`` callable supplied by the caller.

This module has no relative imports so the stdio bridge can import it directly.
"""

import base64
import binascii
import json
import traceback

META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

# JSON-RPC / MCP error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

MODERN_METHODS = ("server/discover", "tools/list", "tools/call")
LEGACY_METHODS = ("initialize", "ping", "tools/list", "tools/call", "server/discover")

LIST_TTL_MS = 60 * 60 * 1000  # the tool list only changes when the plugin is updated


class ProtocolError(Exception):
    """A JSON-RPC error, optionally with the HTTP status the transport should use."""

    def __init__(self, code, message, data=None, http_status=200):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.http_status = http_status

    def to_error(self):
        err = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


class ToolCallError(Exception):
    """Raised by a call_tool implementation for an expected, user-facing failure.

    The dispatcher turns it into an ``isError: true`` tool result.
    """


def decode_header_value(value):
    """Decode the ``=?base64?...?=`` sentinel form used by Mcp-Name / Mcp-Param-*."""
    if value is None:
        return None
    if value.startswith("=?base64?") and value.endswith("?=") and len(value) >= len("=?base64??="):
        encoded = value[len("=?base64?"):-2]
        try:
            return base64.b64decode(encoded.encode("ascii"), validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeError):
            raise ProtocolError(HEADER_MISMATCH, "Header mismatch: malformed base64 header value", http_status=400)
    return value


def encode_header_value(value):
    """Encode a value for Mcp-Name / Mcp-Param-* headers (client side, used by the bridge)."""
    text = str(value)
    safe = (
        text == text.strip()
        and all(0x20 <= ord(ch) <= 0x7E or ch == "\t" for ch in text)
        and not (text.startswith("=?base64?") and text.endswith("?="))
    )
    if safe:
        return text
    return "=?base64?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="


def tool_result_text(text, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


class Dispatcher:
    """Turns JSON-RPC messages into responses for both protocol eras."""

    def __init__(self, tools, call_tool, server_info, instructions,
                 modern_versions, legacy_versions, default_legacy_version,
                 headerless_legacy_version="2025-03-26", logger=None):
        """
        :param tools: list of tool definition dicts (name, description, inputSchema, ...).
        :param call_tool: callable(name, arguments) -> tool result dict with ``content``.
            May raise ToolCallError (becomes isError) or ProtocolError.
        :param server_info: dict with ``name`` and ``version`` (and optionally ``title``).
        :param logger: optional callable(level, message), level in "d", "i", "w", "e".
        """
        self._tools = list(tools)
        self._tool_names = {t["name"] for t in self._tools}
        self._call_tool = call_tool
        self._server_info = dict(server_info)
        self._instructions = instructions
        self._modern_versions = list(modern_versions)
        self._legacy_versions = list(legacy_versions)
        self._default_legacy_version = default_legacy_version
        self._headerless_legacy_version = headerless_legacy_version
        self._log = logger or (lambda level, message: None)

    @property
    def supported_versions(self):
        return self._modern_versions + self._legacy_versions

    # ------------------------------------------------------------------ HTTP
    def handle_http(self, headers, body):
        """Handle one POST body.

        :param headers: mapping of lower-cased header names to values.
        :param body: raw request body (bytes or str).
        :return: (http_status, json_payload_or_None). None means "no body" (202).
        """
        try:
            message = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
        except (ValueError, UnicodeError):
            return 400, _error_response(None, ProtocolError(PARSE_ERROR, "Parse error: body is not valid JSON"))

        if isinstance(message, list):
            # JSON-RPC batches existed only in 2025-03-26; answer them element by element.
            if not message:
                return 400, _error_response(None, ProtocolError(INVALID_REQUEST, "Invalid Request: empty batch"))
            responses = []
            for item in message:
                _status, payload = self._handle_http_single(headers, item, in_batch=True)
                if payload is not None:
                    responses.append(payload)
            return (200, responses) if responses else (202, None)

        return self._handle_http_single(headers, message, in_batch=False)

    def _handle_http_single(self, headers, message, in_batch):
        request_id = message.get("id") if isinstance(message, dict) else None
        try:
            method, params, is_notification = _parse_message(message)
            if method is None:
                # A JSON-RPC response from the client; we never send requests, so just accept it.
                return 202, None

            version = _meta_version(params)
            if version is not None and version not in self._legacy_versions:
                result = self._handle_modern_http(headers, method, params, version, is_notification)
            else:
                result = self._handle_legacy_http(headers, method, params, version, is_notification, in_batch)

            if is_notification:
                return 202, None
            return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}
        except ProtocolError as error:
            if error.code not in (HEADER_MISMATCH, UNSUPPORTED_PROTOCOL_VERSION, PARSE_ERROR, INVALID_REQUEST):
                if isinstance(message, dict) and "id" not in message:
                    # Notifications never get a JSON-RPC response.
                    return 202, None
            return error.http_status, _error_response(request_id, error)
        except Exception as exc:  # pragma: no cover - defensive
            self._log("e", "Unhandled error in MCP dispatcher: %s\n%s" % (exc, traceback.format_exc()))
            return 500, _error_response(request_id, ProtocolError(INTERNAL_ERROR, "Internal error: %s" % exc))

    def _handle_modern_http(self, headers, method, params, version, is_notification):
        header_version = headers.get("mcp-protocol-version")
        if header_version is None:
            raise ProtocolError(HEADER_MISMATCH, "Header mismatch: missing MCP-Protocol-Version header", http_status=400)
        if header_version != version:
            raise ProtocolError(
                HEADER_MISMATCH,
                "Header mismatch: MCP-Protocol-Version header value '%s' does not match body value '%s'"
                % (header_version, version),
                http_status=400,
            )
        if version not in self._modern_versions:
            raise self._unsupported_version(version)
        if is_notification:
            return None

        header_method = headers.get("mcp-method")
        if header_method is None:
            raise ProtocolError(HEADER_MISMATCH, "Header mismatch: missing Mcp-Method header", http_status=400)
        if header_method != method:
            raise ProtocolError(
                HEADER_MISMATCH,
                "Header mismatch: Mcp-Method header value '%s' does not match body value '%s'" % (header_method, method),
                http_status=400,
            )
        if method == "tools/call":
            raw_name = headers.get("mcp-name")
            if raw_name is None:
                raise ProtocolError(HEADER_MISMATCH, "Header mismatch: missing Mcp-Name header", http_status=400)
            header_name = decode_header_value(raw_name)
            body_name = params.get("name")
            if header_name != body_name:
                raise ProtocolError(
                    HEADER_MISMATCH,
                    "Header mismatch: Mcp-Name header value '%s' does not match body value '%s'" % (header_name, body_name),
                    http_status=400,
                )
        return self._dispatch_modern(method, params, not_found_status=404)

    def _handle_legacy_http(self, headers, method, params, meta_version, is_notification, in_batch):
        header_version = headers.get("mcp-protocol-version")
        if header_version is not None and header_version not in self._legacy_versions:
            if header_version in self._modern_versions:
                raise ProtocolError(
                    HEADER_MISMATCH,
                    "Header mismatch: MCP-Protocol-Version is '%s' but params._meta has no '%s'"
                    % (header_version, META_PROTOCOL_VERSION),
                    http_status=400,
                )
            raise self._unsupported_version(header_version)
        if is_notification:
            return None
        return self._dispatch_legacy(method, params)

    def _unsupported_version(self, requested):
        return ProtocolError(
            UNSUPPORTED_PROTOCOL_VERSION,
            "Unsupported protocol version",
            data={"supported": self.supported_versions, "requested": requested},
            http_status=400,
        )

    # ----------------------------------------------------------------- stdio
    def handle_stdio(self, message):
        """Handle one parsed stdio message. Returns a response dict or None (notification)."""
        request_id = message.get("id") if isinstance(message, dict) else None
        try:
            method, params, is_notification = _parse_message(message)
            if method is None:
                return None
            version = _meta_version(params)
            if version is not None and version not in self._legacy_versions:
                if version not in self._modern_versions:
                    raise self._unsupported_version(version)
                if is_notification:
                    return None
                result = self._dispatch_modern(method, params)
            else:
                if is_notification:
                    return None
                result = self._dispatch_legacy(method, params)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except ProtocolError as error:
            if isinstance(message, dict) and "method" in message and "id" not in message:
                return None
            return _error_response(request_id, error)
        except Exception as exc:  # pragma: no cover - defensive
            self._log("e", "Unhandled error in MCP dispatcher: %s\n%s" % (exc, traceback.format_exc()))
            return _error_response(request_id, ProtocolError(INTERNAL_ERROR, "Internal error: %s" % exc))

    # -------------------------------------------------------------- dispatch
    def _dispatch_modern(self, method, params, not_found_status=200):
        if method == "server/discover":
            result = {
                "supportedVersions": self.supported_versions,
                "capabilities": {"tools": {}},
                "instructions": self._instructions,
                "ttlMs": LIST_TTL_MS,
                "cacheScope": "private",
            }
        elif method == "tools/list":
            result = {"tools": self._tools, "ttlMs": LIST_TTL_MS, "cacheScope": "private"}
        elif method == "tools/call":
            result = self._tools_call(params)
        else:
            raise ProtocolError(METHOD_NOT_FOUND, "Method not found: %s" % method, http_status=not_found_status)
        result["resultType"] = "complete"
        meta = dict(result.get("_meta") or {})
        meta[META_SERVER_INFO] = self._server_info
        result["_meta"] = meta
        return result

    def _dispatch_legacy(self, method, params):
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in self._legacy_versions else self._default_legacy_version
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": self._server_info,
                "instructions": self._instructions,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._tools}
        if method == "tools/call":
            return self._tools_call(params)
        if method == "server/discover":
            # Not a legacy method, but answering it costs nothing and helps clients probing without _meta.
            return self._dispatch_modern(method, params)
        raise ProtocolError(METHOD_NOT_FOUND, "Method not found: %s" % method)

    def _tools_call(self, params):
        name = params.get("name")
        if not isinstance(name, str):
            raise ProtocolError(INVALID_PARAMS, "Invalid params: 'name' must be a string")
        if name not in self._tool_names:
            raise ProtocolError(INVALID_PARAMS, "Unknown tool: %s" % name)
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ProtocolError(INVALID_PARAMS, "Invalid params: 'arguments' must be an object")
        try:
            result = self._call_tool(name, arguments)
        except ProtocolError:
            raise
        except ToolCallError as exc:
            return tool_result_text(str(exc), is_error=True)
        except Exception as exc:
            self._log("e", "Tool %s failed: %s\n%s" % (name, exc, traceback.format_exc()))
            return tool_result_text("%s failed: %s: %s" % (name, type(exc).__name__, exc), is_error=True)
        if not isinstance(result, dict) or "content" not in result:
            return tool_result_text("%s returned an invalid result" % name, is_error=True)
        result = dict(result)
        result.setdefault("isError", False)
        return result


def _parse_message(message):
    """Return (method, params, is_notification); method is None for client responses."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise ProtocolError(INVALID_REQUEST, "Invalid Request: expected a JSON-RPC 2.0 object", http_status=400)
    if "method" not in message:
        if "result" in message or "error" in message:
            return None, {}, False
        raise ProtocolError(INVALID_REQUEST, "Invalid Request: missing 'method'", http_status=400)
    method = message["method"]
    if not isinstance(method, str):
        raise ProtocolError(INVALID_REQUEST, "Invalid Request: 'method' must be a string", http_status=400)
    if "id" in message:
        request_id = message["id"]
        if request_id is None or isinstance(request_id, bool) or not isinstance(request_id, (str, int, float)):
            raise ProtocolError(INVALID_REQUEST, "Invalid Request: 'id' must be a string or number", http_status=400)
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ProtocolError(INVALID_PARAMS, "Invalid params: 'params' must be an object", http_status=400)
    return method, params, "id" not in message


def _meta_version(params):
    meta = params.get("_meta")
    if isinstance(meta, dict):
        version = meta.get(META_PROTOCOL_VERSION)
        if isinstance(version, str):
            return version
    return None


def _error_response(request_id, error):
    return {"jsonrpc": "2.0", "id": request_id, "error": error.to_error()}
