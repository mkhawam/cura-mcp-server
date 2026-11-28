"""End-to-end tests: real HTTP server + stub Cura (tests/fake_cura.py) + stdio bridge."""

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, "CuraMCPServer")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_cura  # noqa: E402

ENV = fake_cura.install()  # fake modules must exist before cura_tools is imported

from CuraMCPServer import tool_defs  # noqa: E402
from CuraMCPServer.cura_tools import CuraTools  # noqa: E402
from CuraMCPServer.http_transport import MCPServerRunner  # noqa: E402
from CuraMCPServer.main_thread import MainThreadDispatcher  # noqa: E402
from CuraMCPServer.mcp_protocol import Dispatcher  # noqa: E402

MODERN = "2026-07-28"
PV = "io.modelcontextprotocol/protocolVersion"


def build_server(env, token=None, port=0):
    main = MainThreadDispatcher(env.app.callLater, is_main_thread=env.is_main_thread, default_timeout=10)
    holder = {}
    tools = CuraTools(main, server_url=lambda: holder["runner"].url)
    dispatcher = Dispatcher(
        tools=tool_defs.TOOLS, call_tool=tools.call,
        server_info={"name": tool_defs.SERVER_NAME, "version": tool_defs.SERVER_VERSION},
        instructions=tool_defs.INSTRUCTIONS, modern_versions=tool_defs.MODERN_VERSIONS,
        legacy_versions=tool_defs.LEGACY_VERSIONS, default_legacy_version=tool_defs.DEFAULT_LEGACY_VERSION)
    runner = MCPServerRunner(dispatcher, port, token=token)
    holder["runner"] = runner
    runner.start()
    return runner


def http(url, body=None, headers=None, method="POST"):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, dict(response.headers), (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, dict(error.headers), (json.loads(raw) if raw else None)


class ServerTestCase(unittest.TestCase):
    token = None

    def setUp(self):
        global ENV
        ENV = fake_cura.install()
        self.env = ENV
        self.runner = build_server(self.env, token=self.token)
        self.url = self.runner.url
        self._ids = 0
        self.tmp = tempfile.mkdtemp(prefix="cura-mcp-test-")

    def tearDown(self):
        self.runner.stop()
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def rpc(self, method, params=None, headers=None):
        self._ids += 1
        params = dict(params or {})
        params["_meta"] = {PV: MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "MCP-Protocol-Version": MODERN, "Mcp-Method": method}
        if method == "tools/call":
            h["Mcp-Name"] = params["name"]
        h.update(headers or {})
        return http(self.url, {"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params}, h)

    def call(self, name, **arguments):
        status, _headers, body = self.rpc("tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(status, 200, body)
        result = body["result"]
        text = next((c["text"] for c in result["content"] if c["type"] == "text"), None)
        return result, text

    def ok(self, name, **arguments):
        result, text = self.call(name, **arguments)
        self.assertFalse(result["isError"], text)
        return json.loads(text)

    def err(self, name, **arguments):
        result, text = self.call(name, **arguments)
        self.assertTrue(result["isError"], text)
        return text

    def model_file(self, name="cube.stl"):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as handle:
            handle.write(b"solid cube\nendsolid cube\n")
        return path


class TransportTests(ServerTestCase):
    def test_get_and_delete_are_405(self):
        for method in ("GET", "DELETE"):
            status, headers, body = http(self.url, method=method)
            self.assertEqual(status, 405)
            self.assertEqual(headers.get("Allow"), "POST")

    def test_other_path_404(self):
        status, _h, _b = http(self.url.replace("/mcp", "/other"), {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(status, 404)

    def test_bad_origin_403(self):
        status, _h, _b = self.rpc("tools/list", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _h, _b = self.rpc("tools/list", headers={"Origin": "http://localhost:5173"})
        self.assertEqual(status, 200)

    def test_bad_host_403(self):
        port = self.runner.port
        status, _h, _b = self.rpc("tools/list", headers={"Host": "evil.example:%d" % port})
        self.assertEqual(status, 403)
        status, _h, _b = self.rpc("tools/list", headers={"Host": "localhost:%d" % port})
        self.assertEqual(status, 200)
        status, _h, _b = self.rpc("tools/list", headers={"Host": "127.0.0.1:1"})
        self.assertEqual(status, 403)

    def test_no_session_id_and_session_header_ignored(self):
        status, headers, body = self.rpc("tools/list", headers={"Mcp-Session-Id": "abc", "Last-Event-ID": "5"})
        self.assertEqual(status, 200)
        self.assertNotIn("Mcp-Session-Id", headers)
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_legacy_initialize_over_http(self):
        status, headers, body = http(self.url, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                           "clientInfo": {"name": "t", "version": "0"}}},
                                     {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        self.assertNotIn("Mcp-Session-Id", headers)
        status, _h, body = http(self.url, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                                {"Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"})
        self.assertEqual((status, body), (202, None))

    def test_port_in_use(self):
        dispatcher = self.runner._dispatcher
        second = MCPServerRunner(dispatcher, self.runner.port)
        with self.assertRaises(OSError):
            second.start()


class TokenTests(ServerTestCase):
    token = "s3cret"

    def test_token_required(self):
        status, headers, _b = self.rpc("tools/list")
        self.assertEqual(status, 401)
        self.assertIn("Bearer", headers.get("WWW-Authenticate", ""))
        status, _h, _b = self.rpc("tools/list", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        status, _h, _b = self.rpc("tools/list", headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(status, 200)


class ToolTests(ServerTestCase):
    def load(self, name="cube.stl"):
        return self.ok("load_model", path=self.model_file(name))["objects"]

    def test_status(self):
        status = self.ok("get_status")
        self.assertEqual(status["cura_version"], "5.14.0")
        self.assertEqual(status["printer"]["build_volume_mm"], {"x": 220.0, "y": 220.0, "z": 250.0})
        self.assertEqual(status["extruders"][0]["material"], "Generic PLA")
        self.assertEqual(status["quality"]["quality_type"], "normal")
        self.assertEqual(status["object_count"], 0)
        self.assertEqual(status["slice_state"], "not_started")
        self.assertEqual(status["server_url"], self.url)

    def test_load_model(self):
        objects = self.load()
        self.assertEqual(len(objects), 1)
        obj = objects[0]
        self.assertEqual(obj["id"], 1)
        self.assertEqual(obj["name"], "cube.stl")
        self.assertEqual(obj["size"], {"x": 20.0, "y": 30.0, "z": 10.0})
        self.assertEqual(obj["position"], {"x": 0.0, "y": 0.0, "z": 0.0})
        self.assertFalse(obj["outside_build_area"])
        self.assertEqual(self.env.app.read_files[0].replace("/", "\\").lower(),
                         self.model_file().replace("/", "\\").lower())
        second = self.load("other.obj")
        self.assertEqual(second[0]["id"], 2)
        self.assertEqual([o["id"] for o in self.ok("list_objects")["objects"]], [1, 2])

    def test_load_errors(self):
        self.assertIn("File not found", self.err("load_model", path=os.path.join(self.tmp, "missing.stl")))
        self.assertIn("absolute", self.err("load_model", path="relative.stl"))
        self.assertIn("no reader", self.err("load_model", path=self.model_file("thing.xyz")))
        self.assertIn("G-code", self.err("load_model", path=self.model_file("print.gcode")))

    def test_load_timeout(self):
        self.env.app.load_delay = 5
        text = self.err("load_model", path=self.model_file(), timeout_s=1)
        self.assertIn("did not finish", text)

    def test_move(self):
        self.load()
        obj = self.ok("move_object", id=1, x=30, y=-20)["object"]
        self.assertEqual((obj["position"]["x"], obj["position"]["y"], obj["position"]["z"]), (30.0, -20.0, 0.0))
        obj = self.ok("move_object", id=1, x=5, relative=True)["object"]
        self.assertEqual(obj["position"]["x"], 35.0)
        result = self.ok("move_object", id=1, z=5)
        self.assertEqual(result["object"]["position"]["z"], 5.0)  # the fake has no PlatformPhysics
        self.assertNotIn("note", result)
        obj = self.ok("move_object", id=1, x=200)["object"]
        self.assertTrue(obj["outside_build_area"])
        self.assertIn("No object with id 9", self.err("move_object", id=9, x=0))
        self.assertIn("at least one", self.err("move_object", id=1))

    def test_rotate(self):
        self.load()
        obj = self.ok("rotate_object", id=1, z=90)["object"]
        self.assertEqual(obj["size"], {"x": 30.0, "y": 20.0, "z": 10.0})
        obj = self.ok("rotate_object", id=1, x=90)["object"]
        self.assertEqual(obj["size"], {"x": 30.0, "y": 10.0, "z": 20.0})
        self.assertEqual(obj["position"]["z"], 0.0)  # dropped back to the plate

    def test_rotate_direction(self):
        # +90 deg about printer z (counter-clockwise seen from above) must turn printer +x into printer +y.
        self.load()
        node = self.env.app.scene.getRoot().getChildren()[0]
        self.ok("rotate_object", id=1, z=90)
        m = node._orientation
        scene_vec = [m[0][0], m[1][0], m[2][0]]  # where scene +x went
        printer_vec = (round(scene_vec[0], 6), round(-scene_vec[2], 6), round(scene_vec[1], 6))
        self.assertEqual(printer_vec, (0.0, 1.0, 0.0))

    def test_scale(self):
        self.load()
        self.ok("move_object", id=1, x=30, y=40)
        obj = self.ok("scale_object", id=1, factor=2)["object"]
        self.assertEqual(obj["size"], {"x": 40.0, "y": 60.0, "z": 20.0})
        self.assertEqual(obj["position"], {"x": 30.0, "y": 40.0, "z": 0.0})  # scaled in place
        obj = self.ok("scale_object", id=1, size={"x": 10})["object"]
        self.assertEqual(obj["size"], {"x": 10.0, "y": 15.0, "z": 5.0})
        self.assertEqual(obj["scale"], {"x": 0.5, "y": 0.5, "z": 0.5})
        obj = self.ok("scale_object", id=1, size={"z": 20}, uniform=False)["object"]
        self.assertEqual(obj["size"], {"x": 10.0, "y": 15.0, "z": 20.0})
        obj = self.ok("scale_object", id=1, scale={"y": 1})["object"]
        self.assertEqual(obj["size"]["y"], 30.0)
        self.assertIn("exactly one", self.err("scale_object", id=1))
        self.assertIn("exactly one", self.err("scale_object", id=1, factor=2, size={"x": 3}))

    def test_delete_clear_arrange(self):
        self.load()
        self.load("b.stl")
        self.load("c.stl")
        arranged = self.ok("arrange_all")["objects"]
        xs = [o["position"]["x"] for o in arranged]
        self.assertEqual(len(set(xs)), 3)
        self.assertEqual(self.ok("delete_object", id=2)["deleted"]["id"], 2)
        self.assertEqual([o["id"] for o in self.ok("list_objects")["objects"]], [1, 3])
        self.assertEqual(self.ok("clear_build_plate")["removed_objects"], 2)
        self.assertEqual(self.ok("list_objects")["objects"], [])

    def test_get_and_search_settings(self):
        info = self.ok("get_settings", keys=["layer_height", "infill_sparse_density", "bogus"])["settings"]
        self.assertEqual(info[0]["value"], 0.2)
        self.assertEqual(info[0]["unit"], "mm")
        self.assertFalse(info[0]["settable_per_extruder"])
        self.assertEqual(info[1]["extruder"], 0)
        self.assertIn("Unknown setting", info[2]["error"])
        results = self.ok("search_settings", query="brim")["results"]
        self.assertEqual(results[0]["key"], "brim_width")
        self.assertIn("adhesion_type", [r["key"] for r in results])  # via its "Brim" option
        keys = [r["key"] for r in self.ok("search_settings", query="support")["results"]]
        self.assertIn("support_enable", keys)
        self.assertNotIn("support", keys)  # categories are skipped
        enabled_only = self.ok("search_settings", query="support angle", include_disabled=False)["results"]
        self.assertNotIn("support_angle", [r["key"] for r in enabled_only])  # disabled until support_enable
        everything = self.ok("search_settings", query="support angle")["results"]
        self.assertEqual(everything[0]["key"], "support_angle")

    def test_set_settings(self):
        result = self.ok("set_settings", settings={"layer_height": "0.15", "support_enable": "true",
                                                   "adhesion_type": "Brim", "wall_line_count": 3.0})
        applied = {a["key"]: a["value"] for a in result["applied"]}
        self.assertEqual(applied, {"layer_height": 0.15, "support_enable": True, "adhesion_type": "brim",
                                   "wall_line_count": 3})
        ext = self.env.global_stack.extruderList[0]
        self.assertEqual(ext.userChanges.values["wall_line_count"], 3)
        self.assertEqual(self.env.global_stack.userChanges.values["adhesion_type"], "brim")
        warned = self.ok("set_settings", settings={"infill_sparse_density": 150})
        self.assertEqual(warned["warnings"], ["infill_sparse_density = 150.0 is above the recommended maximum of 100"])
        self.assertIn("allowed maximum of 90", self.err("set_settings", settings={"support_angle": 120}))
        # Errors found by Cura's validator after applying roll every change back.
        text = self.err("set_settings", settings={"layer_height": 0.1, "magic_spiralize": True})
        self.assertIn("Nothing was changed", text)
        self.assertIn("magic_spiralize", text)
        self.assertEqual(self.env.global_stack.userChanges.values["layer_height"], 0.15)
        self.assertNotIn("magic_spiralize", self.env.global_stack.userChanges.values)
        self.assertIn("expects an integer", self.err("set_settings", settings={"wall_line_count": 2.5}))
        self.assertIn("must be one of", self.err("set_settings", settings={"adhesion_type": "glue"}))
        self.assertIn("Unknown setting", self.err("set_settings", settings={"nope": 1}))
        # Validation is atomic: nothing is applied when any value is bad.
        self.err("set_settings", settings={"layer_height": 0.1, "wall_line_count": "x"})
        self.assertEqual(self.env.global_stack.userChanges.values["layer_height"], 0.15)
        changed = self.ok("get_settings")["user_changed_settings"]
        self.assertEqual({c["key"] for c in changed},
                         {"layer_height", "support_enable", "adhesion_type", "wall_line_count", "infill_sparse_density"})
        disabled = self.ok("set_settings", settings={"support_enable": False, "support_angle": 45})
        self.assertTrue(any("disabled" in w for w in disabled["warnings"]))

    def test_reset_settings(self):
        self.ok("set_settings", settings={"layer_height": 0.1, "wall_line_count": 4})
        reset = self.ok("reset_settings", keys=["layer_height"])["reset"]
        self.assertEqual(reset, [{"key": "layer_height", "stack": "global"}])
        self.assertIn("wall_line_count", self.env.global_stack.extruderList[0].userChanges.values)
        self.ok("reset_settings", all=True)
        self.assertEqual(self.env.global_stack.extruderList[0].userChanges.values, {})
        self.assertIn("Give keys", self.err("reset_settings"))

    def test_quality_profiles(self):
        listing = self.ok("list_quality_profiles")
        self.assertEqual([p["quality_type"] for p in listing["quality_profiles"]], ["fine", "normal", "draft"])
        normal = listing["quality_profiles"][1]
        self.assertTrue(normal["active"])
        self.assertEqual(normal["intents"], ["default", "visual"])
        result = self.ok("set_quality_profile", quality_type="draft", intent="engineering")
        self.assertEqual(result["quality_type"], "draft")
        self.assertEqual(self.env.global_stack.extruderList[0].intent, "draft_engineering")
        self.assertIn("not available", self.err("set_quality_profile", quality_type="fine", intent="visual"))
        self.assertIn("Unknown quality_type", self.err("set_quality_profile", quality_type="ultra"))
        self.ok("set_settings", settings={"layer_height": 0.12})
        self.ok("set_quality_profile", quality_type="fine", keep_user_changes=False)
        self.assertEqual(self.env.global_stack.userChanges.values, {})

    def test_printers(self):
        printers = self.ok("list_printers")["printers"]
        self.assertEqual([p["name"] for p in printers], ["My Fake Printer", "Other Printer"])
        self.assertTrue(printers[0]["active"])
        self.assertEqual(self.ok("set_active_printer", printer="other printer")["active_printer"]["id"],
                         "other_printer_1")
        self.assertIn("No printer", self.err("set_active_printer", printer="nope"))

    def test_slice_estimate_export(self):
        self.assertIn("empty", self.err("slice"))
        self.assertIn("Call slice first", self.err("get_print_estimate"))
        self.assertIn("Call slice first", self.err("export_gcode", path=self.tmp))
        self.load()
        result = self.ok("slice")
        self.assertEqual(result["state"], "done")
        estimate = result["estimate"]
        self.assertEqual(estimate["print_time_s"], 3725)
        self.assertEqual(estimate["print_time"], "1h 2m")
        self.assertEqual(estimate["time_by_feature_s"], {"inset_0": 1000, "infill": 2725})
        self.assertEqual(estimate["materials"][0], {"extruder": 0, "length_m": 1.234, "weight_g": 3.7,
                                                    "cost": 0.09, "material": "PLA"})
        self.assertEqual(self.ok("get_print_estimate")["print_time_s"], 3725)

        exported = self.ok("export_gcode", path=self.tmp)
        self.assertEqual(exported["path"], os.path.join(self.tmp, "CFFF_cube.gcode"))
        with open(exported["path"], encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("G28", text)
        self.assertIn(";SETTING_3", text)
        self.assertNotIn(";POSTPROCESSED", text)
        self.assertIn("already exists", self.err("export_gcode", path=exported["path"]))

        plugin = fake_cura.PluginRegistry.getInstance().plugins["PostProcessingPlugin"]
        plugin._script_list = ["fake script"]
        exported = self.ok("export_gcode", path=exported["path"], overwrite=True)
        self.assertEqual(exported["post_processing_scripts_applied"], 1)
        with open(exported["path"], encoding="utf-8") as handle:
            self.assertIn(";POSTPROCESSED", handle.read())
        self.assertIn("Folder does not exist", self.err("export_gcode", path=os.path.join(self.tmp, "no", "x.gcode")))

    def test_slice_error(self):
        self.load()
        warned = self.ok("set_settings", settings={"layer_height": 0.35})
        self.assertIn("recommended maximum", warned["warnings"][0])
        text = self.err("slice")
        self.assertIn("Layer Height", text)
        self.assertIn("layer_height", text)

    def test_slice_all_outside(self):
        self.load()
        self.ok("move_object", id=1, x=500)
        self.assertIn("outside the printable area", self.err("slice"))

    def test_snapshot(self):
        result, text = self.call("get_snapshot")
        self.assertIn("empty", text)  # falls back to the window capture
        self.load()
        result, text = self.call("get_snapshot", size=256)
        self.assertFalse(result["isError"])
        image = result["content"][0]
        self.assertEqual(image["type"], "image")
        self.assertEqual(image["mimeType"], "image/png")
        self.assertTrue(base64.b64decode(image["data"]).startswith(b"\x89PNG"))
        self.assertEqual(json.loads(text)["width"], 256)
        self.assertEqual(fake_cura.Snapshot.calls[-1], (256, 256))
        result, text = self.call("get_snapshot", mode="window", size=800)
        self.assertEqual(json.loads(text)["height"], 450)
        self.assertNotIn("notes", json.loads(text))

    def test_object_ids_survive_copies(self):
        self.load()
        node = self.env.app.scene.getRoot().getChildren()[0]
        copy = fake_cura.SceneNode("copy", parent=self.env.app.scene.getRoot())
        copy._mcp_id = node._mcp_id  # what a deepcopy would carry over
        copy.translate(fake_cura.Vector(0, 10, 0))
        ids = [o["id"] for o in self.ok("list_objects")["objects"]]
        self.assertEqual(ids, [1, 2])


class BridgeTests(ServerTestCase):
    def bridge_env(self, url=None):
        env = dict(os.environ)
        env["CURA_MCP_URL"] = url or self.url
        return env

    def run_bridge(self, messages, url=None):
        lines = "".join(json.dumps(m) + "\n" for m in messages).encode("utf-8")
        process = subprocess.run([sys.executable, os.path.join(PLUGIN_DIR, "cura_mcp_bridge.py")], input=lines,
                                 capture_output=True, env=self.bridge_env(url), timeout=60)
        self.assertEqual(process.returncode, 0, process.stderr)
        responses = [json.loads(line) for line in process.stdout.decode("utf-8").splitlines() if line.strip()]
        return {r["id"]: r for r in responses}

    def test_bridge_modern(self):
        meta = {"_meta": {PV: MODERN, "io.modelcontextprotocol/clientCapabilities": {}}}
        responses = self.run_bridge([
            {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": meta},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": meta},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": dict(meta, name="get_status", arguments={})},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": dict(meta, name="nope", arguments={})},
        ])
        self.assertIn(MODERN, responses[1]["result"]["supportedVersions"])
        self.assertEqual(len(responses[2]["result"]["tools"]), len(tool_defs.TOOLS))
        status = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertEqual(status["cura_version"], "5.14.0")
        self.assertEqual(responses[3]["result"]["resultType"], "complete")
        self.assertEqual(responses[4]["error"]["code"], -32602)

    def test_bridge_legacy(self):
        responses = self.run_bridge([
            {"jsonrpc": "2.0", "id": 0, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "d", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_objects", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ])
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(json.loads(responses[1]["result"]["content"][0]["text"]), {"objects": []})
        self.assertNotIn("resultType", responses[1]["result"])
        self.assertEqual(responses[2]["result"], {})

    def test_bridge_cura_not_running(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        responses = self.run_bridge([
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_status", "arguments": {}}},
        ], url="http://127.0.0.1:%d/mcp" % dead_port)
        self.assertEqual(len(responses[1]["result"]["tools"]), len(tool_defs.TOOLS))
        self.assertTrue(responses[2]["result"]["isError"])
        self.assertIn("Open Cura", responses[2]["result"]["content"][0]["text"])


class MainThreadTests(unittest.TestCase):
    def test_timeout_and_exception(self):
        env = fake_cura.install()
        try:
            main = MainThreadDispatcher(env.app.callLater, is_main_thread=env.is_main_thread)
            self.assertEqual(main.run(lambda: 42), 42)
            with self.assertRaises(ZeroDivisionError):
                main.run(lambda: 1 / 0)
            from CuraMCPServer.main_thread import MainThreadTimeout
            with self.assertRaises(MainThreadTimeout):
                main.run(time.sleep, 1, timeout=0.2)
        finally:
            time.sleep(1)
            env.stop()


if __name__ == "__main__":
    unittest.main()
