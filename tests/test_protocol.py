"""Dispatcher tests for both protocol eras (no sockets, no Cura)."""

import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "CuraMCPServer"))

import mcp_protocol  # noqa: E402
import tool_defs  # noqa: E402

MODERN = "2026-07-28"
PV = mcp_protocol.META_PROTOCOL_VERSION


def make_dispatcher(call_tool=None):
    def default_call(name, arguments):
        if name == "get_status":
            return {"content": [{"type": "text", "text": "ok"}]}
        if name == "slice":
            raise mcp_protocol.ToolCallError("The build plate is empty.")
        if name == "list_objects":
            raise RuntimeError("boom")
        return {"content": [{"type": "text", "text": json.dumps(arguments)}]}

    return mcp_protocol.Dispatcher(
        tools=tool_defs.TOOLS,
        call_tool=call_tool or default_call,
        server_info={"name": tool_defs.SERVER_NAME, "version": tool_defs.SERVER_VERSION},
        instructions=tool_defs.INSTRUCTIONS,
        modern_versions=tool_defs.MODERN_VERSIONS,
        legacy_versions=tool_defs.LEGACY_VERSIONS,
        default_legacy_version=tool_defs.DEFAULT_LEGACY_VERSION,
    )


def modern_request(method, params=None, request_id=1, version=MODERN):
    params = dict(params or {})
    params["_meta"] = {PV: version, mcp_protocol.META_CLIENT_CAPABILITIES: {}}
    message = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        message["id"] = request_id
    return message


def modern_headers(method, name=None, version=MODERN):
    headers = {"mcp-protocol-version": version, "mcp-method": method}
    if name is not None:
        headers["mcp-name"] = name
    return headers


def post(dispatcher, message, headers=None):
    return dispatcher.handle_http(headers or {}, json.dumps(message).encode("utf-8"))


class ModernHttpTests(unittest.TestCase):
    def setUp(self):
        self.d = make_dispatcher()

    def test_discover(self):
        status, body = post(self.d, modern_request("server/discover"), modern_headers("server/discover"))
        self.assertEqual(status, 200)
        result = body["result"]
        self.assertEqual(result["resultType"], "complete")
        self.assertIn(MODERN, result["supportedVersions"])
        self.assertIn("2025-11-25", result["supportedVersions"])
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(result["_meta"][mcp_protocol.META_SERVER_INFO]["name"], tool_defs.SERVER_NAME)
        self.assertIn("ttlMs", result)
        self.assertEqual(result["cacheScope"], "private")
        self.assertIn("workflow", result["instructions"])

    def test_tools_list_is_deterministic_and_cacheable(self):
        _, first = post(self.d, modern_request("tools/list"), modern_headers("tools/list"))
        _, second = post(self.d, modern_request("tools/list"), modern_headers("tools/list"))
        self.assertEqual(first, second)
        result = first["result"]
        self.assertEqual([t["name"] for t in result["tools"]], [t["name"] for t in tool_defs.TOOLS])
        self.assertEqual(result["resultType"], "complete")
        self.assertEqual(result["cacheScope"], "private")
        self.assertIsInstance(result["ttlMs"], int)
        self.assertIn(mcp_protocol.META_SERVER_INFO, result["_meta"])

    def test_tools_call(self):
        msg = modern_request("tools/call", {"name": "get_status", "arguments": {}})
        status, body = post(self.d, msg, modern_headers("tools/call", "get_status"))
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["content"][0]["text"], "ok")
        self.assertIs(body["result"]["isError"], False)
        self.assertEqual(body["result"]["resultType"], "complete")

    def test_tool_error_is_result(self):
        msg = modern_request("tools/call", {"name": "slice", "arguments": {}})
        status, body = post(self.d, msg, modern_headers("tools/call", "slice"))
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertIn("build plate is empty", body["result"]["content"][0]["text"])

    def test_unexpected_exception_is_result(self):
        msg = modern_request("tools/call", {"name": "list_objects", "arguments": {}})
        status, body = post(self.d, msg, modern_headers("tools/call", "list_objects"))
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertIn("boom", body["result"]["content"][0]["text"])

    def test_unknown_tool(self):
        msg = modern_request("tools/call", {"name": "nope", "arguments": {}})
        status, body = post(self.d, msg, modern_headers("tools/call", "nope"))
        self.assertEqual(status, 200)
        self.assertEqual(body["error"]["code"], -32602)

    def test_unknown_method_404(self):
        status, body = post(self.d, modern_request("resources/list"), modern_headers("resources/list"))
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], -32601)

    def test_no_initialize_or_ping_in_modern(self):
        for method in ("initialize", "ping"):
            status, body = post(self.d, modern_request(method), modern_headers(method))
            self.assertEqual(status, 404, method)
            self.assertEqual(body["error"]["code"], -32601)

    def test_unsupported_version(self):
        msg = modern_request("tools/list", version="2099-01-01")
        status, body = post(self.d, msg, modern_headers("tools/list", version="2099-01-01"))
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32022)
        self.assertEqual(body["error"]["data"]["requested"], "2099-01-01")
        self.assertIn(MODERN, body["error"]["data"]["supported"])
        self.assertEqual(body["id"], 1)

    def test_missing_version_header(self):
        headers = modern_headers("tools/list")
        del headers["mcp-protocol-version"]
        status, body = post(self.d, modern_request("tools/list"), headers)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32020)

    def test_version_header_mismatch(self):
        status, body = post(self.d, modern_request("tools/list"), modern_headers("tools/list", version="2025-11-25"))
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32020)

    def test_method_header_missing_or_mismatched(self):
        headers = modern_headers("tools/list")
        del headers["mcp-method"]
        self.assertEqual(post(self.d, modern_request("tools/list"), headers)[1]["error"]["code"], -32020)
        status, body = post(self.d, modern_request("tools/list"), modern_headers("server/discover"))
        self.assertEqual((status, body["error"]["code"]), (400, -32020))

    def test_name_header(self):
        msg = modern_request("tools/call", {"name": "get_status", "arguments": {}})
        status, body = post(self.d, msg, modern_headers("tools/call"))
        self.assertEqual((status, body["error"]["code"]), (400, -32020))
        status, body = post(self.d, msg, modern_headers("tools/call", "list_objects"))
        self.assertEqual((status, body["error"]["code"]), (400, -32020))
        encoded = "=?base64?" + base64.b64encode(b"get_status").decode() + "?="
        status, body = post(self.d, msg, modern_headers("tools/call", encoded))
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["content"][0]["text"], "ok")
        status, body = post(self.d, msg, modern_headers("tools/call", "=?base64?!!!?="))
        self.assertEqual((status, body["error"]["code"]), (400, -32020))

    def test_notification_202(self):
        msg = modern_request("notifications/cancelled", {"requestId": 1}, request_id=None)
        self.assertEqual(post(self.d, msg, modern_headers("notifications/cancelled")), (202, None))

    def test_parse_error(self):
        status, body = self.d.handle_http({}, b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32700)

    def test_invalid_request(self):
        status, body = self.d.handle_http({}, b'{"id": 1, "method": "tools/list"}')
        self.assertEqual((status, body["error"]["code"]), (400, -32600))

    def test_header_encoding_round_trip(self):
        for value in ("get_status", "Hello, 世界", " padded ", "line1\nline2", "=?base64?literal?="):
            encoded = mcp_protocol.encode_header_value(value)
            self.assertEqual(mcp_protocol.decode_header_value(encoded), value)
            encoded.encode("ascii")
        self.assertEqual(mcp_protocol.encode_header_value("get_status"), "get_status")


class LegacyHttpTests(unittest.TestCase):
    def setUp(self):
        self.d = make_dispatcher()

    def legacy(self, method, params=None, request_id=1):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if request_id is not None:
            message["id"] = request_id
        return message

    def test_initialize_echoes_supported_version(self):
        for version in ("2025-11-25", "2025-06-18", "2025-03-26"):
            status, body = post(self.d, self.legacy("initialize", {"protocolVersion": version, "capabilities": {},
                                                                   "clientInfo": {"name": "t", "version": "1"}}))
            self.assertEqual(status, 200)
            self.assertEqual(body["result"]["protocolVersion"], version)
            self.assertIn("tools", body["result"]["capabilities"])
            self.assertEqual(body["result"]["serverInfo"]["name"], tool_defs.SERVER_NAME)
            self.assertNotIn("resultType", body["result"])

    def test_initialize_unknown_version_falls_back(self):
        _, body = post(self.d, self.legacy("initialize", {"protocolVersion": "2024-11-05"}))
        self.assertEqual(body["result"]["protocolVersion"], "2025-11-25")

    def test_initialized_notification(self):
        status, body = post(self.d, self.legacy("notifications/initialized", request_id=None),
                            {"mcp-protocol-version": "2025-11-25"})
        self.assertEqual((status, body), (202, None))

    def test_ping_and_list_and_call(self):
        headers = {"mcp-protocol-version": "2025-06-18"}
        self.assertEqual(post(self.d, self.legacy("ping"), headers)[1]["result"], {})
        tools = post(self.d, self.legacy("tools/list"), headers)[1]["result"]["tools"]
        self.assertEqual(len(tools), len(tool_defs.TOOLS))
        result = post(self.d, self.legacy("tools/call", {"name": "get_status"}), headers)[1]["result"]
        self.assertEqual(result["content"][0]["text"], "ok")
        self.assertNotIn("resultType", result)

    def test_headerless_request_is_2025_03_26(self):
        status, body = post(self.d, self.legacy("tools/list"))
        self.assertEqual(status, 200)
        self.assertIn("tools", body["result"])

    def test_bad_legacy_version_header(self):
        status, body = post(self.d, self.legacy("tools/list"), {"mcp-protocol-version": "1999-01-01"})
        self.assertEqual((status, body["error"]["code"]), (400, -32022))

    def test_modern_header_without_meta(self):
        status, body = post(self.d, self.legacy("tools/list"), {"mcp-protocol-version": MODERN})
        self.assertEqual((status, body["error"]["code"]), (400, -32020))

    def test_unknown_method(self):
        status, body = post(self.d, self.legacy("prompts/list"))
        self.assertEqual(body["error"]["code"], -32601)

    def test_batch(self):
        batch = [self.legacy("ping", request_id=1), self.legacy("notifications/initialized", request_id=None),
                 self.legacy("tools/list", request_id=2)]
        status, body = self.d.handle_http({}, json.dumps(batch).encode())
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in body], [1, 2])

    def test_client_response_accepted(self):
        self.assertEqual(post(self.d, {"jsonrpc": "2.0", "id": 5, "result": {}}), (202, None))


class StdioTests(unittest.TestCase):
    def setUp(self):
        self.d = make_dispatcher()

    def test_dual_era_probe(self):
        response = self.d.handle_stdio(modern_request("server/discover"))
        self.assertEqual(response["result"]["resultType"], "complete")
        self.assertIn(MODERN, response["result"]["supportedVersions"])

    def test_modern_without_headers(self):
        response = self.d.handle_stdio(modern_request("tools/call", {"name": "get_status"}))
        self.assertEqual(response["result"]["content"][0]["text"], "ok")
        self.assertEqual(response["result"]["resultType"], "complete")

    def test_unsupported_version(self):
        response = self.d.handle_stdio(modern_request("tools/list", version="2099-01-01"))
        self.assertEqual(response["error"]["code"], -32022)

    def test_legacy_handshake(self):
        response = self.d.handle_stdio({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                        "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")
        self.assertIsNone(self.d.handle_stdio({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.d.handle_stdio({"jsonrpc": "2.0", "id": 1, "method": "ping"})["result"], {})

    def test_modern_unknown_method(self):
        response = self.d.handle_stdio(modern_request("initialize"))
        self.assertEqual(response["error"]["code"], -32601)


class ToolDefsTests(unittest.TestCase):
    def test_tool_set(self):
        names = [t["name"] for t in tool_defs.TOOLS]
        self.assertEqual(len(names), len(set(names)))
        expected = {"get_status", "list_objects", "get_settings", "search_settings", "list_quality_profiles",
                    "list_printers", "get_print_estimate", "get_snapshot", "load_model", "clear_build_plate",
                    "delete_object", "move_object", "rotate_object", "scale_object", "arrange_all", "set_settings",
                    "reset_settings", "set_quality_profile", "set_active_printer", "slice", "export_gcode",
                    "list_materials", "set_material", "set_nozzle", "get_object_settings", "set_object_settings",
                    "add_support_blocker", "preview_layers", "undo", "redo",
                    "get_printer_status", "send_to_printer", "pause_print", "resume_print", "cancel_print",
                    "search_printer_definitions", "add_printer", "remove_printer", "get_machine_settings",
                    "set_machine_settings", "compare_variants", "optimize_orientation",
                    "get_print_progress", "get_loaded_materials", "get_webcam_snapshot", "log_print", "get_print_history",
                    "save_custom_profile", "delete_custom_profile", "prepare_calibration_print",
                    "clear_calibration"}
        self.assertEqual(set(names), expected)
        for tool in tool_defs.TOOLS:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            ann = tool["annotations"]
            for hint in ("readOnlyHint", "destructiveHint", "idempotentHint"):
                self.assertIsInstance(ann[hint], bool, tool["name"])
            json.dumps(tool)


if __name__ == "__main__":
    unittest.main()
