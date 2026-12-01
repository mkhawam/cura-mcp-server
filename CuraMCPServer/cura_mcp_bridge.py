#!/usr/bin/env python3
"""stdio <-> HTTP bridge for MCP clients that only launch stdio servers (e.g. Claude Desktop).

Run with any Python 3.8+; standard library only:

    python cura_mcp_bridge.py

Answers server/discover, initialize, ping and tools/list itself (so the client
connects even while Cura is closed) and forwards tools/call to the plugin's HTTP
endpoint inside Cura.

Environment:
    CURA_MCP_URL    full endpoint URL (default http://127.0.0.1:7789/mcp)
    CURA_MCP_PORT   port, if CURA_MCP_URL is not set
    CURA_MCP_TOKEN  bearer token, if one is configured in Cura
"""

import itertools
import json
import os
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mcp_protocol  # noqa: E402
import tool_defs  # noqa: E402

FORWARD_VERSION = tool_defs.MODERN_VERSIONS[0]
NOT_RUNNING = "Open Cura and make sure the MCP Server plugin is loaded."


def _log(level, message):
    sys.stderr.write("[cura-mcp-bridge] %s %s\n" % (level, message))
    sys.stderr.flush()


class HttpForwarder:
    def __init__(self, url, token=None):
        self.url = url
        self.token = token
        self._ids = itertools.count(1)

    def call_tool(self, name, arguments):
        request_id = next(self._ids)
        body = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments,
                "_meta": {
                    mcp_protocol.META_PROTOCOL_VERSION: FORWARD_VERSION,
                    mcp_protocol.META_CLIENT_CAPABILITIES: {},
                    mcp_protocol.META_CLIENT_INFO: {"name": "cura-mcp-bridge", "version": tool_defs.SERVER_VERSION},
                },
            },
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": FORWARD_VERSION,
            "Mcp-Method": "tools/call",
            "Mcp-Name": mcp_protocol.encode_header_value(name),
        }
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        # Wait a bit longer than the tool's own timeout (slice defaults to 600 s, load_model to 120 s).
        tool_timeout = arguments.get("timeout_s")
        if name in ("compare_variants", "optimize_orientation"):
            # One slice per variant/orientation (up to 11), each bounded by timeout_s.
            per_slice = float(tool_timeout) if isinstance(tool_timeout, (int, float)) else 300.0
            timeout = per_slice * 11 + 120.0
        elif name == "prepare_calibration_print":
            # Loads up to 10 small models, then one slice bounded by timeout_s.
            per_slice = float(tool_timeout) if isinstance(tool_timeout, (int, float)) else 600.0
            timeout = per_slice + 300.0
        elif isinstance(tool_timeout, (int, float)) and not isinstance(tool_timeout, bool):
            timeout = float(tool_timeout) + 60.0
        else:
            timeout = {"slice": 660.0, "load_model": 180.0, "add_printer": 180.0,
                       "set_active_printer": 180.0, "remove_printer": 180.0}.get(name, 120.0)
        request = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), headers=headers,
                                         method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raw = error.read()
            if error.code == 401:
                raise mcp_protocol.ToolCallError(
                    "Cura's MCP server requires a bearer token. Set CURA_MCP_TOKEN for the bridge.")
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeError):
                raise mcp_protocol.ToolCallError("Cura's MCP server answered HTTP %d. %s" % (error.code, NOT_RUNNING))
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise mcp_protocol.ToolCallError("%s (Could not reach %s: %s)" % (NOT_RUNNING, self.url, reason))
        except ValueError:
            raise mcp_protocol.ToolCallError("Cura's MCP server sent an invalid response.")

        if "error" in payload:
            err = payload["error"]
            raise mcp_protocol.ProtocolError(err.get("code", mcp_protocol.INTERNAL_ERROR), err.get("message", ""),
                                             err.get("data"))
        result = dict(payload.get("result") or {})
        result.pop("resultType", None)
        result.pop("_meta", None)
        if "content" not in result:
            raise mcp_protocol.ToolCallError("Cura's MCP server sent a result without content.")
        return result


def _endpoint():
    url = os.environ.get("CURA_MCP_URL")
    if url:
        return url
    port = os.environ.get("CURA_MCP_PORT") or str(tool_defs.DEFAULT_PORT)
    return "http://127.0.0.1:%s/mcp" % port


def make_dispatcher(forwarder):
    return mcp_protocol.Dispatcher(
        tools=tool_defs.TOOLS,
        call_tool=forwarder.call_tool,
        server_info={"name": tool_defs.SERVER_NAME, "title": tool_defs.SERVER_TITLE,
                     "version": tool_defs.SERVER_VERSION},
        instructions=tool_defs.INSTRUCTIONS,
        modern_versions=tool_defs.MODERN_VERSIONS,
        legacy_versions=tool_defs.LEGACY_VERSIONS,
        default_legacy_version=tool_defs.DEFAULT_LEGACY_VERSION,
        headerless_legacy_version=tool_defs.HEADERLESS_LEGACY_VERSION,
        logger=_log,
    )


def serve(stdin, stdout, dispatcher):
    """Read newline-delimited JSON-RPC from stdin (bytes) and write responses to stdout (bytes)."""
    write_lock = threading.Lock()
    workers = []

    def send(message):
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with write_lock:
            stdout.write(data)
            stdout.flush()

    def handle(message):
        response = dispatcher.handle_stdio(message)
        if response is not None:
            send(response)

    for line in iter(stdin.readline, b""):
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeError):
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": mcp_protocol.PARSE_ERROR, "message": "Parse error"}})
            continue
        if isinstance(message, dict) and message.get("method") == "tools/call":
            # Tool calls can take minutes (slicing); keep answering other requests meanwhile.
            worker = threading.Thread(target=handle, args=(message,), daemon=True)
            worker.start()
            workers.append(worker)
            workers[:] = [w for w in workers if w.is_alive()]
        else:
            handle(message)
    for worker in workers:
        worker.join(timeout=5)


def main():
    url = _endpoint()
    _log("i", "forwarding tool calls to %s" % url)
    dispatcher = make_dispatcher(HttpForwarder(url, os.environ.get("CURA_MCP_TOKEN")))
    serve(sys.stdin.buffer, sys.stdout.buffer, dispatcher)


if __name__ == "__main__":
    main()
