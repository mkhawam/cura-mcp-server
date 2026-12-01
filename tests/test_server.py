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
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, "CuraMCPServer")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_cura  # noqa: E402

ENV = fake_cura.install()  # fake modules must exist before cura_tools is imported

from CuraMCPServer import tool_defs  # noqa: E402
from CuraMCPServer.printers import creality, moonraker as moonraker_printers  # noqa: E402

REAL_PROBE_WEBRTC = creality.probe_webrtc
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
        os.environ["CURA_MCP_HISTORY_DIR"] = os.path.join(self.tmp, "history")
        # The fake printers' addresses are real ones on the user's network: never probe them from a test.
        patcher = mock.patch.object(creality, "probe_webrtc", lambda host, timeout, port=None: False)
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def call(self, tool, **arguments):
        status, _headers, body = self.rpc("tools/call", {"name": tool, "arguments": arguments})
        self.assertEqual(status, 200, body)
        result = body["result"]
        text = next((c["text"] for c in result["content"] if c["type"] == "text"), None)
        return result, text

    def ok(self, tool, **arguments):
        result, text = self.call(tool, **arguments)
        self.assertFalse(result["isError"], text)
        return json.loads(text)

    def err(self, tool, **arguments):
        result, text = self.call(tool, **arguments)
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
        self.assertEqual(status["quality"]["layer_height"], 0.2)
        self.assertEqual(status["quality"]["profile_layer_height"], 0.2)
        self.ok("set_settings", settings={"layer_height": 0.15})
        quality = self.ok("get_status")["quality"]
        self.assertEqual((quality["layer_height"], quality["profile_layer_height"]), (0.15, 0.2))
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

    def test_slow_printer_switch_is_not_a_timeout(self):
        # A real switch can take over 30 s (the default main-thread wait); it must still report success.
        main = self.runner._dispatcher._call_tool.__self__._main
        main._default_timeout = 0.2
        manager = self.env.app.getMachineManager()
        switch = manager.setActiveMachine
        manager.setActiveMachine = lambda stack_id: (time.sleep(0.5), switch(stack_id))
        self.assertEqual(self.ok("set_active_printer", printer="Other Printer")["active_printer"]["id"],
                         "other_printer_1")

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

    def test_slice_retries_interrupted_slice(self):
        self.load()
        self.env.app.backend.interruptions = 1  # Cura cancelled the first attempt itself
        self.assertEqual(self.ok("slice")["state"], "done")
        self.assertEqual(self.env.app.backend.force_slice_calls, 2)
        self.env.app.backend.interruptions = 5
        self.assertIn("See the Cura window", self.err("slice"))
        self.assertEqual(self.env.app.backend.force_slice_calls, 5)  # gives up after three attempts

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


class FeatureTests(ServerTestCase):
    """Materials/nozzles, per-object settings, support blockers, undo/redo and layer preview."""

    def load(self, name="cube.stl"):
        return self.ok("load_model", path=self.model_file(name))["objects"]

    def test_list_materials(self):
        listing = self.ok("list_materials")
        self.assertEqual(listing["nozzle"], "0.4mm Nozzle")
        self.assertEqual(listing["available_nozzles"], ["0.4mm Nozzle", "0.6mm Nozzle"])
        ids = [m["id"] for m in listing["materials"]]
        self.assertEqual(ids[0], "generic_pla")  # active material first
        self.assertTrue(listing["materials"][0]["active"])
        self.assertNotIn("generic_pla_285", ids)  # 2.85 mm filament doesn't fit a 1.75 mm extruder
        self.assertEqual([m["id"] for m in self.ok("list_materials", query="petg")["materials"]], ["generic_petg"])
        self.assertEqual([m["id"] for m in self.ok("list_materials", brand="custom")["materials"]], ["inland_pla"])
        self.assertEqual(len(self.ok("list_materials", type="PLA")["materials"]), 2)
        self.assertIn("does not exist", self.err("list_materials", extruder=4))

    def test_set_material(self):
        result = self.ok("set_material", material="Generic PETG")
        self.assertEqual(result["material"]["id"], "generic_petg")
        self.assertEqual(self.env.app.machine_manager.material_calls, [("0", "generic_petg")])
        self.assertEqual(self.ok("get_status")["extruders"][0]["material"], "Generic PETG")
        self.assertEqual(self.ok("set_material", material="inland_pla")["material"]["name"], "Inland 3d PLA")
        self.assertIn("matches 2 materials", self.err("set_material", material="pla"))
        self.assertIn("No material matching", self.err("set_material", material="generic_pla_285"))

    def test_set_nozzle(self):
        self.ok("set_material", material="inland_pla")
        result = self.ok("set_nozzle", nozzle="0.6")
        self.assertEqual(result["nozzle"], "0.6mm Nozzle")
        # Inland PLA has no 0.6 mm profile, so Cura falls back to another material.
        self.assertEqual(result["material"]["id"], "generic_pla")
        self.assertIn("Unknown nozzle", self.err("set_nozzle", nozzle="1.2mm"))

    def test_object_settings(self):
        self.load()
        info = self.ok("set_object_settings", id=1, settings={"infill_sparse_density": 50, "wall_line_count": 4})
        self.assertEqual(info["mesh_type"], "normal")
        self.assertEqual(info["overrides"]["infill_sparse_density"]["value"], 50.0)
        self.assertEqual(info["overrides"]["wall_line_count"]["effective"], 4)
        listed = self.ok("list_objects")["objects"][0]
        self.assertEqual(listed["per_object_settings"], ["infill_sparse_density", "wall_line_count"])
        self.assertIn("can't be set per object", self.err("set_object_settings", id=1,
                                                         settings={"layer_height": 0.1}))
        warned = self.ok("set_object_settings", id=1, settings={"infill_sparse_density": 150})
        self.assertIn("recommended maximum of 100", warned["warnings"][0])
        text = self.err("set_object_settings", id=1, settings={"wall_line_count": 6, "magic_spiralize": True})
        self.assertIn("not changed", text)
        self.assertEqual(self.ok("get_object_settings", id=1)["overrides"]["wall_line_count"]["value"], 4)
        self.assertNotIn("magic_spiralize", self.ok("get_object_settings", id=1)["overrides"])
        self.assertIn("mesh_type", self.err("set_object_settings", id=1, settings={"support_mesh": True}))

        info = self.ok("set_object_settings", id=1, mesh_type="infill_mesh")
        self.assertEqual(info["mesh_type"], "infill_mesh")
        self.assertIn("wall_thickness", info["overrides"])  # Cura's infill-mesh defaults
        self.assertEqual(self.ok("list_objects")["objects"][0]["mesh_type"], "infill_mesh")
        info = self.ok("set_object_settings", id=1, mesh_type="normal")
        self.assertEqual(info["mesh_type"], "normal")
        self.assertNotIn("wall_thickness", info["overrides"])

        info = self.ok("set_object_settings", id=1, reset=["wall_line_count"])
        self.assertEqual(list(info["overrides"]), ["infill_sparse_density"])
        self.assertEqual(self.ok("set_object_settings", id=1, reset="all")["overrides"], {})
        self.assertEqual(self.ok("set_object_settings", id=1, extruder=0)["extruder"], 0)
        self.assertIn("does not exist", self.err("set_object_settings", id=1, extruder=3))
        self.assertIn("Give settings", self.err("set_object_settings", id=1))

    def test_support_blocker(self):
        self.load()  # 20 x 30 x 10 mm, centred on the plate
        result = self.ok("add_support_blocker", id=1, x=5, y=5, size=4)
        blocker = result["blocker"]
        self.assertEqual(blocker["id"], 2)
        self.assertEqual(blocker["mesh_type"], "anti_overhang_mesh")
        self.assertEqual(blocker["position"], {"x": 5.0, "y": 5.0, "z": 0.0})
        self.assertEqual(blocker["size"], {"x": 4.0, "y": 4.0, "z": 4.0})
        self.assertNotIn("warning", result)
        objects = self.ok("list_objects")["objects"]
        self.assertEqual([o["id"] for o in objects], [1])  # the blocker is an attachment, not an object
        self.assertEqual([a["id"] for a in objects[0]["attachments"]], [2])
        moved = self.ok("move_object", id=1, x=10, relative=True)["object"]
        self.assertEqual(moved["attachments"][0]["position"]["x"], 15.0)  # moves with its object
        self.assertIn("attached to object 1", self.err("rotate_object", id=2, z=90))
        box = self.ok("add_support_blocker", id=1, size={"x": 2, "y": 3, "z": 8})["blocker"]
        self.assertEqual(box["size"], {"x": 2.0, "y": 3.0, "z": 8.0})
        far = self.ok("add_support_blocker", id=1, x=100, y=100)
        self.assertIn("doesn't overlap", far["warning"])
        self.assertEqual(self.ok("delete_object", id=2)["deleted"]["name"], "Support blocker")
        self.assertEqual(len(self.ok("list_objects")["objects"][0]["attachments"]), 2)

    def test_undo_redo(self):
        self.load()
        self.ok("move_object", id=1, x=30)
        objects = self.ok("undo")["objects"]
        self.assertEqual(objects[0]["position"]["x"], 0.0)
        self.assertEqual(self.ok("redo")["objects"][0]["position"]["x"], 30.0)
        self.ok("rotate_object", id=1, z=90)
        self.assertEqual(self.ok("list_objects")["objects"][0]["size"]["x"], 30.0)
        undone = self.ok("undo")  # rotate + re-centre is one undo step
        self.assertEqual(undone["undone"], 1)
        self.assertEqual(undone["objects"][0]["size"], {"x": 20.0, "y": 30.0, "z": 10.0})
        self.assertEqual(undone["objects"][0]["position"]["x"], 30.0)
        self.ok("scale_object", id=1, factor=2)
        self.assertEqual(self.ok("undo")["objects"][0]["size"], {"x": 20.0, "y": 30.0, "z": 10.0})
        self.ok("add_support_blocker", id=1)
        self.assertNotIn("attachments", self.ok("undo")["objects"][0])
        result = self.ok("undo", steps=10)
        self.assertIn("Nothing more to undo", result["note"])
        self.assertEqual(result["objects"][0]["position"]["x"], 0.0)

    def test_preview_layers(self):
        self.assertIn("Call slice first", self.err("preview_layers"))
        self.load()
        self.ok("slice")
        controller = self.env.app.controller
        result, text = self.call("preview_layers", layer=10, camera="top", size=800)
        self.assertFalse(result["isError"], text)
        self.assertEqual(result["content"][0]["type"], "image")
        summary = json.loads(text)
        self.assertEqual((summary["layer"], summary["layer_count"]), (10, 50))
        self.assertEqual(summary["layer_z_mm"], 2.0)
        self.assertEqual(summary["width"], 800)
        self.assertEqual(controller.simulation.layer, 9)  # SimulationView is 0-based
        self.assertEqual(controller.camera_calls, [("y", 90)])
        self.assertEqual(controller.stage_history, ["PreviewStage", "PrepareStage"])  # back where it was
        summary = json.loads(self.call("preview_layers")[1])
        self.assertEqual(summary["layer"], 50)  # default: the top layer
        self.assertEqual(json.loads(self.call("preview_layers", layer=999)[1])["layer"], 50)
        summary = json.loads(self.call("preview_layers", layer=1, stay_in_preview=True)[1])
        self.assertEqual(controller.stage.getPluginId(), "PreviewStage")
        self.assertEqual(summary["view"], "preview")

    def test_snapshot_camera(self):
        self.load()
        result, text = self.call("get_snapshot", mode="window", camera="left")
        self.assertFalse(result["isError"], text)
        self.assertEqual(self.env.app.controller.camera_calls, [("x", 90)])
        self.assertIn("camera must be one of", self.err("get_snapshot", camera="sideways"))


class PrinterTests(ServerTestCase):
    """get_printer_status / send_to_printer against a fake OctoPrint Connection device."""

    def octoprint(self):
        return next(d for d in self.env.app.output_devices.devices if d.getId() == "octoprint_ender")

    def sliced(self):
        self.ok("load_model", path=self.model_file())
        self.ok("slice")

    def test_status(self):
        result, text = self.call("get_printer_status")
        self.assertFalse(result["isError"], text)
        self.assertNotIn("SECRET-API-KEY", text)
        devices = json.loads(text)["devices"]
        self.assertEqual([d["id"] for d in devices], ["octoprint_ender"])  # the local-file device is skipped
        device = devices[0]
        self.assertEqual((device["type"], device["connection"]), ("octoprint", "connected"))
        self.assertEqual(device["octoprint"], {"version": "1.10.2", "printer_profile": "Ender-3 S1",
                                               "starts_print_after_upload": True,
                                               "connects_printer_automatically": False,
                                               "asks_for_upload_options": False})
        printer = device["printers"][0]
        self.assertEqual(printer["state"], "idle")
        self.assertEqual(printer["bed_c"], {"actual": 23.0, "target": 0.0})
        self.assertEqual(printer["hotends_c"], [{"extruder": 0, "actual": 24.5, "target": 0.0}])
        self.assertNotIn("job", printer)

    def test_no_devices(self):
        self.env.app.output_devices.devices = []
        result = self.ok("get_printer_status")
        self.assertEqual(result["devices"], [])
        self.assertIn("OctoPrint Connection", result["note"])
        self.sliced()
        self.assertIn("no printer connection", self.err("send_to_printer", confirm=True))

    def test_send_requires_confirm_and_slice(self):
        self.assertIn("confirm=true", self.err("send_to_printer", confirm=False))
        self.assertIn("Call slice first", self.err("send_to_printer", confirm=True))
        self.assertEqual(self.octoprint().requests, [])

    def test_send_starts_print(self):
        self.sliced()
        result, text = self.call("send_to_printer", confirm=True)
        self.assertFalse(result["isError"], text)
        self.assertNotIn("SECRET-API-KEY", text)
        sent = json.loads(text)
        self.assertEqual(sent["status"], "print_started")
        self.assertEqual(sent["job_name"], "CFFF_cube")
        request = self.octoprint().requests[0]
        self.assertEqual(request["file_name"], "CFFF_cube")
        self.assertTrue(request["kwargs"]["filter_by_machine"])
        self.assertIs(request["nodes"][0], self.env.app.scene.getRoot())
        job = sent["printer"]["printers"][0]["job"]
        self.assertEqual((job["name"], job["state"], job["progress_pct"]), ("CFFF_cube", "printing", 25.0))
        self.assertEqual(job["remaining"], "30m 0s")

    def test_status_reports_real_auto_print_setting(self):
        # Regression: the device's upload options hold a stale default until a job is sent, so the status
        # once said "upload only" while the plugin was set to start printing (its default).
        self.assertFalse(self.octoprint()._upload_options.autoPrint)
        device = self.ok("get_printer_status")["devices"][0]
        self.assertTrue(device["octoprint"]["starts_print_after_upload"])
        self.env.global_stack.metadata["octoprint_auto_print"] = "False"
        self.env.global_stack.metadata["octoprint_auto_connect"] = "True"
        device = self.ok("get_printer_status")["devices"][0]
        self.assertFalse(device["octoprint"]["starts_print_after_upload"])
        self.assertTrue(device["octoprint"]["connects_printer_automatically"])

    def test_send_warns_it_will_print(self):
        self.sliced()
        sent = self.ok("send_to_printer", confirm=True)
        self.assertTrue(sent["will_start_printing"])
        self.assertIn("WILL START PRINTING", sent["warning"])

    def test_send_upload_only(self):
        self.sliced()
        self.env.global_stack.metadata["octoprint_auto_print"] = "False"
        sent = self.ok("send_to_printer", confirm=True)
        self.assertEqual(sent["status"], "uploaded")
        self.assertFalse(sent["will_start_printing"])
        self.assertNotIn("warning", sent)
        self.assertIn("not printing", sent["note"])

    def test_pause_resume_cancel(self):
        self.assertIn("No print job is running", self.err("pause_print"))
        self.sliced()
        self.ok("send_to_printer", confirm=True)
        job = self.octoprint().printers[0].activePrintJob
        paused = self.ok("pause_print")
        self.assertEqual(paused["printer"]["printers"][0]["job"]["state"], "paused")
        self.assertIn("is paused", self.err("pause_print"))
        self.ok("resume_print")
        self.assertEqual(job.state, "printing")
        self.assertIn("confirm=true", self.err("cancel_print", confirm=False))
        self.ok("cancel_print", confirm=True)
        self.assertEqual(job.state_requests, ["pause", "print", "abort"])

    def test_send_when_busy(self):
        self.sliced()
        self.octoprint().printers[0].state = "printing"
        text = self.err("send_to_printer", confirm=True)
        self.assertIn("OctoPrint is busy", text)
        self.assertIn("queue", text)

    def test_error_during_upload_is_not_a_failure(self):
        # The plugin's status polling can show an error while the upload runs; the upload still finishes and
        # prints. Reporting a failure then could make a client send again and start a second print.
        self.sliced()
        device = self.octoprint()
        device.polling_error = "OctoPrint responded with an unknown error"
        sent = self.ok("send_to_printer", confirm=True)
        self.assertEqual(sent["status"], "print_started")
        self.assertIn("unknown error", sent["warnings"][0])
        self.assertIn("carried on", sent["warnings"][0])
        self.assertEqual(device.printers[0].state, "printing")

    def test_failed_upload_is_reported(self):
        self.sliced()
        device = self.octoprint()
        device.polling_error = "OctoPrint responded with an unknown error"
        device.upload_error = "Can't store the print job with the same name as the one that is currently printing."
        text = self.err("send_to_printer", confirm=True)
        self.assertIn("Can't store the print job", text)
        self.assertIn("Check get_printer_status before sending again", text)
        self.assertEqual(device.printers[0].state, "idle")

    def test_send_waits_for_upload_dialog(self):
        self.sliced()
        self.octoprint().confirmUploadOptions = True
        sent = self.ok("send_to_printer", confirm=True)
        self.assertEqual(sent["status"], "waiting_for_confirmation")
        self.assertIn("upload options dialog", sent["note"])

    def test_send_not_connected_or_unknown_device(self):
        self.sliced()
        self.assertIn("No printer device", self.err("send_to_printer", confirm=True, device="nope"))
        self.octoprint().connectionState = fake_cura.ConnectionState.Closed
        self.assertIn("not connected", self.err("send_to_printer", confirm=True))
        self.assertEqual(self.octoprint().requests, [])


class CameraServer:
    """A webcam like mjpg-streamer/camera-streamer behind OctoPrint: ?action=snapshot and ?action=stream."""

    def __init__(self):
        import http.server
        import threading

        frame = fake_cura.FAKE_JPEG
        seen = self.seen_auth = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                path, _, query = self.path.partition("?")
                seen.append(self.headers.get("Authorization"))
                if path == "/call/webrtc_local":  # Creality's WebRTC signalling endpoint answers a GET with {}
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                if not path.startswith(("/webcam/", "/auth/", "/streamonly/")):
                    self.send_response(404)
                    self.end_headers()
                    return
                if path.startswith("/auth/") and self.headers.get("Authorization") != "Basic dXNlcjpwYXNz":
                    self.send_response(401)
                    self.end_headers()
                    return
                if "action=snapshot" in query and not path.startswith("/streamonly/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(frame)))
                    self.end_headers()
                    self.wfile.write(frame)
                    return
                if "action=stream" in query:
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=frame")
                    self.end_headers()
                    length = "" if "nolength" in path else "Content-Length: %d\r\n" % len(frame)
                    try:
                        for _ in range(40):
                            self.wfile.write(("--frame\r\nContent-Type: image/jpeg\r\n%s\r\n" % length).encode()
                                             + frame + b"\r\n")
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        pass  # the client hung up after its frame
                    return
                self.send_response(404)
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class MonitoringTests(ServerTestCase):
    """get_print_progress, get_webcam_snapshot, log_print, get_print_history."""

    def setUp(self):
        super().setUp()
        self.camera = CameraServer()
        self.addCleanup(self.camera.stop)
        self.device = next(d for d in self.env.app.output_devices.devices if d.getId() == "octoprint_ender")
        self.set_camera("/webcam/?action=stream")

    def set_camera(self, path, rotation=0, mirror=False, base=None):
        self.device.webcamsModel.items = [{"name": "_default", "stream_url": (base or self.camera.base) + path,
                                           "rotation": rotation, "mirror": mirror}]

    def send(self):
        self.ok("load_model", path=self.model_file())
        self.ok("slice")
        return self.ok("send_to_printer", confirm=True)

    def offset(self, marker, nth=1):
        position = -1
        for _ in range(nth):
            position = self.device.uploaded.index(marker, position + 1)
        return position

    def test_progress_tracks_layer_and_feature(self):
        sent = self.send()
        self.assertEqual(sent["history_id"], 1)
        self.device.filepos = self.offset(b"G1 X30", nth=2) + 2  # layer 2, inside the infill
        result, text = self.call("get_print_progress")
        self.assertFalse(result["isError"], text)
        self.assertNotIn("SECRET-API-KEY", text)
        progress = json.loads(text)
        layer = progress["layer"]
        self.assertEqual((layer["layer"], layer["layer_count"], layer["z_mm"], layer["feature"], layer["phase"]),
                         (2, 3, 0.4, "FILL", "printing"))
        self.assertEqual(layer["cura_layer_number"], 1)
        self.assertEqual(progress["octoprint"]["state"], "Printing")
        self.assertEqual(progress["octoprint"]["print_time_left"], "30m 0s")
        self.assertEqual(progress["history_id"], 1)
        self.assertEqual(progress["printer_state"], "printing")
        # Our own query string keeps the plugin's polling callback for "job" intact.
        self.assertEqual(self.device.api_requests[-1], "job?source=cura-mcp")

    def test_progress_when_octoprint_changed_the_file(self):
        # Some OctoPrint plugins edit files on upload (e.g. a display message per layer), so OctoPrint's copy is a
        # little bigger than Cura's G-code. Same job name and a close size: estimate the layer proportionally.
        self.send()
        extra = 6  # the fake G-code is tiny; stay within the 3 % tolerance
        job = self.device.job_api()
        job["job"]["file"]["size"] += extra
        job["progress"]["filepos"] = self.offset(b"G1 X30", nth=2) + 2 + extra
        self.device.job_override = job
        progress = self.ok("get_print_progress")
        layer = progress["layer"]
        self.assertTrue(layer["approximate"])
        self.assertEqual((layer["layer"], layer["z_mm"]), (2, 0.4))
        self.assertIn("is 6 bytes larger than the G-code Cura sliced", layer["source"])
        self.assertEqual(progress["history_id"], 1)

        job["job"]["file"]["name"] = "something_else.gcode"
        progress = self.ok("get_print_progress")
        self.assertNotIn("layer", progress)
        self.assertIn("layer_note", progress)
        self.assertNotIn("history_id", progress)

    def test_progress_start_end_and_finished(self):
        self.send()
        self.device.filepos = 5
        self.assertEqual(self.ok("get_print_progress")["layer"]["phase"], "start_gcode")
        self.device.filepos = len(self.device.uploaded) - 2
        self.device.activePrinter.state = "idle"
        progress = self.ok("get_print_progress")
        self.assertEqual((progress["layer"]["layer"], progress["layer"]["phase"]), (3, "end_gcode"))
        self.device.filepos = len(self.device.uploaded)
        self.assertIn("log_print(id=1", self.ok("get_print_progress")["next_step"])

    def test_progress_with_post_processing_and_cura_button(self):
        # Printed with Cura's own button (not send_to_printer) and a post-processing script.
        self.ok("load_model", path=self.model_file())
        self.ok("slice")
        fake_cura.PluginRegistry.getInstance().getPluginObject("PostProcessingPlugin")._script_list = ["script"]
        self.env.app.callLater(lambda: self.device.requestWrite([], "button_job"))
        deadline = time.time() + 5
        while self.device.uploaded is None and time.time() < deadline:
            time.sleep(0.05)
        self.assertIn(b";POSTPROCESSED", self.device.uploaded)
        self.device.filepos = self.offset(b";LAYER:2") + 3
        progress = self.ok("get_print_progress")
        self.assertEqual(progress["layer"]["layer"], 3)
        self.assertNotIn("history_id", progress)

    def test_progress_for_a_foreign_file(self):
        self.device.job_override = {"state": "Printing", "job": {"file": {"name": "other.gcode", "size": 12345}},
                                    "progress": {"completion": 10.0, "filepos": 1234, "printTime": 60,
                                                 "printTimeLeft": 600}}
        progress = self.ok("get_print_progress")
        self.assertNotIn("layer", progress)
        self.assertIn("wasn't sliced in this Cura", progress["layer_note"])  # nothing sliced at all
        self.ok("load_model", path=self.model_file())
        self.ok("slice")
        progress = self.ok("get_print_progress")
        self.assertIn("wasn't sliced in this Cura", progress["layer_note"])
        self.assertEqual(progress["octoprint"]["completion_pct"], 10.0)

    def test_progress_when_octoprint_fails(self):
        self.device.api_status = 403
        progress = self.ok("get_print_progress")
        self.assertIn("HTTP 403", progress["note"])
        self.assertEqual(progress["printer_state"], "idle")

    def test_webcam_snapshot(self):
        result, text = self.call("get_webcam_snapshot")
        self.assertFalse(result["isError"], text)
        info = json.loads(text)
        self.assertEqual((info["camera"], info["width"], info["height"]), ("default", 640, 480))
        self.assertTrue(info["source"].endswith("/webcam/?action=snapshot"))
        self.assertEqual(info["print"]["printer_state"], "idle")
        image = next(c for c in result["content"] if c["type"] == "image")
        self.assertEqual(image["mimeType"], "image/jpeg")
        self.assertEqual(base64.b64decode(image["data"]), fake_cura.FAKE_JPEG)  # untouched when nothing to fix

    def test_webcam_stream_fallback_rotation_and_size(self):
        for path in ("/streamonly/?action=stream", "/streamonly/nolength/?action=stream"):
            self.set_camera(path, rotation=-90, mirror=True)
            result, text = self.call("get_webcam_snapshot", max_size=320, include_status=False)
            self.assertFalse(result["isError"], text)
            info = json.loads(text)
            self.assertTrue(info["source"].endswith("action=stream"), info["source"])
            self.assertEqual((info["width"], info["height"]), (240, 320))
            self.assertIn("rotation -90", info["orientation"])
            data = base64.b64decode(next(c for c in result["content"] if c["type"] == "image")["data"])
            self.assertIn(b"mirror-v,rotate-90,scaled", data)
            self.assertNotIn("print", info)

    def test_webcam_login_is_used_but_never_shown(self):
        host = self.camera.base.replace("http://", "http://user:pass@")
        self.set_camera("/auth/?action=stream", base=host)
        result, text = self.call("get_webcam_snapshot")
        self.assertFalse(result["isError"], text)
        self.assertNotIn("pass", text)
        self.assertIn("Basic dXNlcjpwYXNz", self.camera.seen_auth)

    def test_webcam_errors(self):
        self.device.webcamsModel.items = []
        self.assertIn("No camera is set up", self.err("get_webcam_snapshot"))
        self.set_camera("/missing/?action=stream")
        self.assertIn("Couldn't get an image", self.err("get_webcam_snapshot"))
        self.set_camera("/webcam/?action=stream")
        self.assertIn("No camera 'side'", self.err("get_webcam_snapshot", camera="side"))
        self.assertIn("No printer device", self.err("get_webcam_snapshot", device="nope"))

    def test_send_records_the_print(self):
        self.ok("load_model", path=self.model_file())
        self.ok("set_settings", settings={"infill_sparse_density": 30})
        self.ok("slice")
        self.ok("send_to_printer", confirm=True)
        entry = self.ok("get_print_history", id=1)
        self.assertEqual((entry["source"], entry["outcome"], entry["job_name"]), ("send_to_printer", "sent", "CFFF_cube"))
        self.assertEqual(entry["file_size_bytes"], len(self.device.uploaded))
        self.assertEqual(entry["user_changes"]["extruder_0"]["infill_sparse_density"], 30)
        self.assertEqual(entry["settings"]["infill_sparse_density"], 30)
        self.assertEqual(entry["printer"]["name"], "My Fake Printer")
        self.assertEqual(entry["objects"][0]["name"], "cube.stl")
        self.assertIn("print_time_s", entry["estimate"])
        self.assertTrue(entry["history_file"].startswith(os.path.join(self.tmp, "history")))

    def test_log_print_and_history(self):
        self.send()
        photo = os.path.join(self.tmp, "result.jpg")
        with open(photo, "wb") as handle:
            handle.write(fake_cura.FAKE_JPEG)
        logged = self.ok("log_print", id=1, outcome="partial", rating=3, defects=["stringing", "z_seam"],
                         notes="Strings between the towers", lesson="Try retraction 6 mm",
                         photos=[photo], attach_webcam_snapshot=True)
        self.assertEqual(logged["recorded"]["photos"], 2)
        self.assertEqual(logged["recorded"]["lessons"], ["Try retraction 6 mm"])
        folder = os.path.join(self.tmp, "history", "photos")
        self.assertEqual(sorted(os.listdir(folder)), ["print-1-1.jpg", "print-1-2.jpg"])
        # Logging the same note again doesn't duplicate it.
        self.ok("log_print", id=1, notes="Strings between the towers")
        # A print made without send_to_printer.
        new = self.ok("log_print", outcome="success", rating=5, job_name="bracket")
        self.assertEqual(new["recorded"]["id"], 2)
        self.assertEqual(self.ok("get_print_history", id=2)["source"], "log_print")

        history = self.ok("get_print_history")
        self.assertEqual(history["summary"]["prints"], 2)
        self.assertEqual(history["summary"]["by_outcome"], {"partial": 1, "success": 1})
        self.assertEqual(history["summary"]["defects"], {"stringing": 1, "z_seam": 1})
        self.assertEqual([p["id"] for p in history["prints"]], [2, 1])
        self.assertEqual(history["prints"][1]["notes"], ["Strings between the towers"])
        self.assertEqual(self.ok("get_print_history", defect="stringing")["summary"]["prints"], 1)
        self.assertEqual(self.ok("get_print_history", outcome="failed")["summary"]["prints"], 0)
        self.assertEqual(self.ok("get_print_history", printer="fake")["summary"]["prints"], 2)
        self.assertEqual(self.ok("get_print_history", printer="ender")["summary"]["prints"], 0)
        self.assertEqual(self.ok("get_print_history", query="retraction")["summary"]["prints"], 1)
        self.assertEqual(self.ok("get_print_history", limit=1)["prints"][0]["id"], 2)

        result, _ = self.call("get_print_history", id=1, include_photos=True)
        self.assertEqual(len([c for c in result["content"] if c["type"] == "image"]), 2)

        self.assertIn("No recorded print #9", self.err("log_print", id=9, outcome="success"))
        self.assertIn("outcome must be", self.err("log_print", outcome="sent"))
        self.assertIn("Give the outcome", self.err("log_print", notes="hm"))
        self.assertIn("rating must be", self.err("log_print", id=1, rating=6))
        self.assertIn("defects must be", self.err("log_print", id=1, defects=["wobbly"]))
        self.assertIn("Photo not found", self.err("log_print", id=1, photos=[os.path.join(self.tmp, "nope.jpg")]))

    def test_log_print_without_camera_still_records(self):
        self.device.webcamsModel.items = []
        logged = self.ok("log_print", outcome="failed", defects=["spaghetti"], attach_webcam_snapshot=True)
        self.assertIn("No webcam photo", logged["warnings"][0])
        self.assertNotIn("photos", logged["recorded"])


class MoonrakerTests(ServerTestCase):
    """A Klipper printer reached through Moonraker's OctoPrint emulation (e.g. a Creality K2 Pro)."""

    def setUp(self):
        super().setUp()
        devices = self.env.app.output_devices.devices
        index = next(i for i, d in enumerate(devices) if d.getId() == "octoprint_ender")
        self.device = devices[index] = fake_cura.MoonrakerOctoPrintOutputDevice(self.env)

    def send(self):
        self.ok("load_model", path=self.model_file())
        self.ok("slice")
        return self.ok("send_to_printer", confirm=True)

    def test_camera_from_moonraker_webcam_list(self):
        self.assertIn("No camera is set up", self.err("get_webcam_snapshot"))
        camera = CameraServer()
        self.addCleanup(camera.stop)
        self.device.webcams = [{"name": "nozzle", "stream_url": camera.base + "/webcam/?action=stream",
                                "snapshot_url": camera.base + "/webcam/?action=snapshot"}]
        result, text = self.call("get_webcam_snapshot", include_status=False)
        self.assertFalse(result["isError"], text)
        info = json.loads(text)
        self.assertEqual((info["device"], info["camera"]), ("octoprint_k2", "nozzle"))
        self.assertTrue(info["source"].endswith("action=snapshot"))

    def test_detected_and_progress_read_from_moonraker(self):
        idle = self.ok("get_print_progress")
        self.assertEqual(idle["moonraker"], {"state": "standby", "file": None})
        self.assertNotIn("layer", idle)
        status = self.ok("get_printer_status")["devices"][0]
        self.assertEqual(status["octoprint"]["server"], "moonraker")
        self.assertEqual(self.device.native_requests.count(("GET", "server/info")), 1)  # asked once

        sent = self.send()
        self.device.filepos = self.device.uploaded.index(b"G1 X30", self.device.uploaded.index(b"G1 X30") + 1) + 2
        result, text = self.call("get_print_progress")
        self.assertFalse(result["isError"], text)
        self.assertNotIn("SECRET-API-KEY", text)
        progress = json.loads(text)
        self.assertNotIn("octoprint", progress)
        self.assertNotIn("job", progress)  # Cura's Monitor model only has Moonraker's empty /api/job
        moon = progress["moonraker"]
        self.assertEqual((moon["state"], moon["file"], moon["file_size_bytes"]),
                         ("printing", self.device.uploaded_name, len(self.device.uploaded)))
        self.assertEqual(moon["print_time"], "10m 0s")
        self.assertIn("from the position in the file", moon["time_left_estimate"])
        self.assertEqual(moon["printer_layer"], {"current": 2, "total": 3})
        layer = progress["layer"]
        self.assertEqual((layer["layer"], layer["layer_count"], layer["feature"]), (2, 3, "FILL"))
        self.assertNotIn("approximate", layer)
        self.assertEqual(progress["history_id"], sent["history_id"])
        self.assertFalse(any(path.startswith("job") for path in self.device.api_requests))

        self.device.klipper_state = "complete"
        done = self.ok("get_print_progress")
        self.assertIn("has finished", done["next_step"])

    def test_pause_resume_cancel_use_moonraker(self):
        self.assertIn("Can't pause: the printer is standby", self.err("pause_print"))
        self.send()
        job = self.device.activePrinter.activePrintJob
        paused = self.ok("pause_print")
        self.assertEqual((paused["state_before"], paused["state_now"], paused["confirmed"]),
                         ("printing", "paused", True))
        self.assertIn(("POST", "printer/print/pause"), self.device.native_requests)
        self.assertIn("Can't pause: the printer is paused", self.err("pause_print"))
        self.assertEqual(self.ok("resume_print")["state_now"], "printing")
        self.assertIn("confirm=true", self.err("cancel_print", confirm=False))
        cancelled = self.ok("cancel_print", confirm=True, device="octoprint_k2")
        self.assertEqual((cancelled["state_now"], cancelled["confirmed"]), ("cancelled", True))
        self.assertEqual(job.state_requests, [])  # OctoPrint's job commands, which Moonraker ignores, weren't used
        self.assertIn("been cancelled", self.ok("get_print_progress")["next_step"])

    def test_unconfirmed_and_refused_commands(self):
        self.send()
        self.device.ignore_control = True
        with mock.patch.object(moonraker_printers, "CONFIRM_S", 1.2):
            paused = self.ok("pause_print")
        self.assertFalse(paused["confirmed"])
        self.assertIn("still reports 'printing'", paused["warning"])
        self.device.control_error = (400, "Print is not paused, cannot resume")
        self.device.klipper_state = "paused"
        text = self.err("resume_print")
        self.assertIn("Moonraker refused to resume the print", text)
        self.assertIn("Print is not paused", text)
        self.assertNotIn("Traceback", text)

    def test_loaded_materials_without_klipper(self):
        # OctoPrint itself reports no loaded filament: only Cura's side.
        devices = self.env.app.output_devices.devices
        index = next(i for i, d in enumerate(devices) if d.getId() == "octoprint_k2")
        devices[index] = fake_cura.OctoPrintOutputDevice(self.env)
        loaded = self.ok("get_loaded_materials")
        self.assertNotIn("accessories", loaded)
        self.assertIn("Only Klipper printers", loaded["notes"][0])
        self.assertEqual(loaded["cura_extruders"][0]["material_type"], "PLA")

    def test_unreachable_server_is_not_guessed(self):
        self.send()
        self.device.native_status = 0
        self.assertIn("Couldn't reach octoprint_k2", self.err("pause_print"))
        self.assertEqual(self.device.activePrinter.activePrintJob.state_requests, [])
        self.assertIn("Couldn't tell whether octoprint_k2", self.ok("get_print_progress")["note"])


class MoonrakerPluginTests(ServerTestCase):
    """A Klipper printer reached through the Klipper/Moonraker Connection plugin (upload only, no polling)."""

    def setUp(self):
        super().setUp()
        devices = self.env.app.output_devices.devices
        index = next(i for i, d in enumerate(devices) if d.getId() == "octoprint_ender")
        self.device = devices[index] = fake_cura.MoonrakerOutputDevice(self.env)

    def sliced(self):
        self.ok("load_model", path=self.model_file())
        self.ok("slice")

    def test_status_send_progress_and_control(self):
        result, text = self.call("get_printer_status")
        self.assertFalse(result["isError"], text)
        self.assertNotIn("SECRET-API-KEY", text)
        device = json.loads(text)["devices"][0]
        self.assertEqual((device["type"], device["moonraker"]["klipper"]), ("moonraker", "ready"))
        self.assertIn("not kept", device["connection"])
        self.assertTrue(device["moonraker"]["starts_print_after_upload"])
        printer = device["printers"][0]
        self.assertEqual((printer["state"], printer["bed_c"]["actual"]), ("standby", 28.0))
        self.assertNotIn(("GET", "server/info"), self.device.native_requests)  # the plugin is always Moonraker

        self.sliced()
        sent = self.ok("send_to_printer", confirm=True)
        self.assertEqual((sent["status"], sent["will_start_printing"]), ("print_started", True))
        self.assertIn("WILL START PRINTING", sent["warning"])
        self.assertIn(("GET", "server/info"), self.device.native_requests)  # Klipper checked before the upload
        self.assertEqual(self.device.writeSuccess._slots, [])  # our listeners are removed again

        uploaded = self.device.uploaded
        self.device.filepos = uploaded.index(b"G1 X30", uploaded.index(b"G1 X30") + 1) + 2
        progress = self.ok("get_print_progress")
        self.assertEqual((progress["printer_state"], progress["klipper"]), ("printing", "ready"))
        self.assertEqual(progress["hotends_c"], [{"extruder": 0, "actual": 220.4, "target": 220.0}])
        self.assertEqual((progress["layer"]["layer"], progress["layer"]["feature"]), (2, "FILL"))
        self.assertEqual(progress["history_id"], sent["history_id"])

        self.assertEqual(self.ok("pause_print")["state_now"], "paused")
        self.assertEqual(self.ok("resume_print")["state_now"], "printing")
        self.assertEqual(self.ok("cancel_print", confirm=True)["state_now"], "cancelled")
        self.assertIn(("POST", "printer/print/cancel"), self.device.native_requests)

    def test_send_options_and_refusals(self):
        self.sliced()
        self.device.klippy = "shutdown"
        self.assertIn("Klipper is shutdown", self.err("send_to_printer", confirm=True))
        self.assertIsNone(self.device.uploaded)

        self.device.klippy = "ready"
        self.device.upload_fails = True
        self.assertIn("couldn't upload", self.err("send_to_printer", confirm=True))
        self.assertEqual(self.device.writeError._slots, [])

        self.device.upload_fails = False
        self.device._uploadStartPrintJob = False
        sent = self.ok("send_to_printer", confirm=True)
        self.assertEqual((sent["status"], sent["will_start_printing"]), ("uploaded", False))
        self.assertEqual(self.device.print_state, "standby")

        self.device._uploadDialog = True
        waiting = self.ok("send_to_printer", confirm=True)
        self.assertEqual(waiting["status"], "waiting_for_confirmation")
        self.assertNotIn("warning", waiting)

        self.device.native_status = 0
        self.assertIn("Couldn't reach the printer", self.err("send_to_printer", confirm=True))

    def test_loaded_materials_from_cfs(self):
        result, text = self.call("get_loaded_materials")
        self.assertFalse(result["isError"], text)
        self.assertNotIn("SECRET-API-KEY", text)
        self.assertNotIn("SERIAL-NUMBER", text)
        loaded = json.loads(text)
        cfs = loaded["accessories"][0]
        self.assertEqual((cfs["accessory"], cfs["state"], cfs["auto_refill"], cfs["loaded_slots"]),
                         ("cfs", "connect", True, 2))
        self.assertEqual(len(cfs["units"]), 1)  # units 2-4 aren't connected
        slots = cfs["units"][0]["slots"]
        self.assertEqual([(s["slot"], s["tool"], s["loaded"]) for s in slots],
                         [("1A", "T0", True), ("1B", "T1", False), ("1C", "T2", True), ("1D", "T3", False)])
        self.assertEqual({k: slots[0][k] for k in ("material", "colour", "cura_extruder", "matches_cura")},
                         {"material": "PLA", "colour": "#ffffff", "cura_extruder": 0, "matches_cura": True})
        self.assertNotIn("vendor", slots[0])  # "unknown"
        self.assertEqual((slots[2]["material"], slots[2]["vendor"], slots[2]["remaining_reported"]),
                         ("PETG", "Creality", 212))
        self.assertNotIn("cura_extruder", slots[2])  # Cura's printer has one extruder
        self.assertEqual(cfs["units"][0]["humidity_pct"], 39)
        self.assertEqual(cfs["external_spool"], {"loaded": False})
        self.assertIn("one extruder", loaded["notes"][0])
        self.assertEqual(loaded["cura_extruders"][0]["material_type"], "PLA")
        self.assertIn(("GET", "printer/objects/query?box&filament_rack"), self.device.native_requests)

        self.device.cfs["box"]["T1"]["material_type"][0] = "003001"  # PETG in 1A, Cura still set to PLA
        slots = self.ok("get_loaded_materials")["accessories"][0]["units"][0]["slots"]
        self.assertEqual((slots[0]["material"], slots[0]["cura_material"], slots[0]["matches_cura"]),
                         ("PETG", "Generic PLA", False))

        self.device.cfs = None
        self.assertEqual(self.ok("get_loaded_materials")["notes"], ["The printer reports no filament system."])

    def test_camera_from_moonraker_webcam_list(self):
        camera = CameraServer()
        self.addCleanup(camera.stop)
        self.device.webcams = [
            {"name": "off", "enabled": False, "stream_url": camera.base + "/webcam/?action=stream"},
            {"name": "chamber", "enabled": True, "service": "mjpegstreamer-adaptive", "rotation": 90,
             "flip_horizontal": True, "flip_vertical": False,
             "stream_url": camera.base + "/streamonly/?action=stream", "snapshot_url": ""}]
        result, text = self.call("get_webcam_snapshot", include_status=False)
        self.assertFalse(result["isError"], text)
        info = json.loads(text)
        self.assertEqual((info["camera"], info["camera_from"]), ("chamber", "Moonraker's webcam list"))
        self.assertIn("flipped horizontally", info["orientation"])
        data = base64.b64decode(next(c for c in result["content"] if c["type"] == "image")["data"])
        self.assertIn(b"mirror-h,rotate90", data)
        self.assertNotIn("SECRET-API-KEY", text)

        # The plugin's own camera comes first; when it fails, the next camera is used and the failure reported.
        self.device.activePrinter.cameraUrl = fake_cura.QUrl(camera.base + "/missing/?action=stream")
        info = json.loads(self.call("get_webcam_snapshot", include_status=False)[1])
        self.assertEqual((info["camera"], info["cameras"]), ("chamber", ["default", "chamber"]))
        self.assertIn("Not Found", info["skipped_cameras"][0])
        self.assertIn("No camera 'side'", self.err("get_webcam_snapshot", camera="side"))
        self.assertIn("Couldn't get an image", self.err("get_webcam_snapshot", camera="default"))

    def test_creality_webrtc_camera_is_explained(self):
        probed = []

        def probe(host, timeout):
            probed.append(host)
            return True

        with mock.patch.object(creality, "probe_webrtc", probe):
            message = self.err("get_webcam_snapshot")
        self.assertEqual(probed, ["k2.home.arpa"])
        self.assertIn("No camera is set up", message)
        self.assertIn("WebRTC-only", message)
        self.assertIn("webrtc:http://k2.home.arpa:8000/call/webrtc_local#format=creality", message)

        # A broken camera URL (e.g. Fluidd's /webcam/ with no camera behind it) gets the same explanation.
        self.device.activePrinter.cameraUrl = fake_cura.QUrl("http://127.0.0.1:9/webcam/?action=stream")
        with mock.patch.object(creality, "probe_webrtc", lambda host, timeout: True):
            message = self.err("get_webcam_snapshot")
        self.assertIn("Couldn't get an image", message)
        self.assertIn("WebRTC-only", message)

        with mock.patch.object(creality, "probe_webrtc", lambda host, timeout: False):
            self.assertNotIn("WebRTC", self.err("get_webcam_snapshot"))

    def test_webrtc_probe_and_relative_webcam_urls(self):
        camera = CameraServer()
        self.addCleanup(camera.stop)
        port = int(camera.base.rsplit(":", 1)[1])
        self.assertTrue(REAL_PROBE_WEBRTC("127.0.0.1", 3, port=port))
        self.assertFalse(REAL_PROBE_WEBRTC("127.0.0.1", 3, port=int(self.url.rsplit(":", 1)[1].split("/")[0])))
        camera.stop()
        self.assertFalse(REAL_PROBE_WEBRTC("127.0.0.1", 3, port=port))
        self.assertEqual(moonraker_printers._absolute("/webcam/?action=stream", "http://k2.home.arpa:7125/"),
                         "http://k2.home.arpa/webcam/?action=stream")
        self.assertEqual(moonraker_printers._absolute("webcam2/?action=snapshot", "http://[fe80::1]:7125/"),
                         "http://[fe80::1]/webcam2/?action=snapshot")
        self.assertEqual(moonraker_printers._absolute("https://cam.local/x.jpg", "http://k2:7125/"),
                         "https://cam.local/x.jpg")
        self.assertIsNone(moonraker_printers._absolute("", "http://k2:7125/"))

    def test_camera_from_plugin_setting(self):
        self.assertIn("Camera URL setting", self.err("get_webcam_snapshot"))
        camera = CameraServer()
        self.addCleanup(camera.stop)
        self.device.activePrinter.cameraUrl = fake_cura.QUrl(camera.base + "/webcam/?action=stream")
        result, text = self.call("get_webcam_snapshot", include_status=False)
        self.assertFalse(result["isError"], text)
        self.assertEqual(json.loads(text)["device"], "MoonrakerOutputDevice@Creality K2 Pro")


class MachineTests(ServerTestCase):
    """search_printer_definitions, add_printer, remove_printer, get/set_machine_settings."""

    def test_search_definitions(self):
        found = self.ok("search_printer_definitions", query="ender 3 v3")
        self.assertEqual([r["definition"] for r in found["results"]], ["creality_ender3v3", "creality_ender3v3se"])
        self.assertEqual(found["results"][0]["build_volume_mm"], {"x": 220.0, "y": 220.0, "z": 250.0})
        by_maker = self.ok("search_printer_definitions", manufacturer="creality")["results"]
        self.assertNotIn("creality_base", [r["definition"] for r in by_maker])  # hidden base profiles
        nothing = self.ok("search_printer_definitions", query="voron 2.4")
        self.assertEqual(nothing["results"], [])
        self.assertIn("Custom FFF", nothing["note"])

    def test_add_known_printer(self):
        self.assertIn("matches 2 printers", self.err("add_printer", definition="ender 3 v3"))
        added = self.ok("add_printer", definition="Creality Ender-3 V3", name="Workshop Ender")
        self.assertEqual(added["printer"], {"id": "Workshop Ender", "name": "Workshop Ender",
                                            "definition": "creality_ender3v3"})
        self.assertIn("previously My Fake Printer", added["note"])
        self.assertEqual(self.ok("get_status")["printer"]["name"], "Workshop Ender")
        again = self.ok("add_printer", definition="creality_ender3v3", name="Workshop Ender")
        self.assertEqual(again["printer"]["name"], "Workshop Ender #2")  # Cura keeps names unique
        self.assertEqual(len(self.ok("list_printers")["printers"]), 4)

    def test_add_custom_printer_from_specs(self):
        added = self.ok("add_printer", name="Big Box", specs={
            "machine_width": 300, "machine_depth": 310, "machine_height": 400, "machine_heated_bed": True,
            "machine_center_is_zero": True, "machine_nozzle_size": 0.6, "material_diameter": 2.85,
            "machine_start_gcode": "G28\nG29", "machine_end_gcode": "M84"})
        self.assertEqual(added["printer"]["definition"], "custom")
        machine = added["machine"]
        self.assertEqual((machine["machine_width"], machine["machine_depth"], machine["machine_height"]),
                         (300.0, 310.0, 400.0))
        self.assertEqual(machine["machine_start_gcode"], "G28\nG29")
        self.assertEqual(added["extruders"][0]["machine_nozzle_size"], 0.6)
        self.assertIn("machine_width", added["changed_from_definition"])  # stored like the Machine Settings dialog
        stack = self.env.global_stack
        self.assertEqual(stack.definitionChanges.values["machine_height"], 400.0)
        self.assertEqual(stack.userChanges.values, {})  # not as print settings
        self.assertEqual(self.ok("get_status")["printer"]["build_volume_mm"], {"x": 300.0, "y": 310.0, "z": 400.0})

    def test_add_printer_is_all_or_nothing(self):
        before = len(self.ok("list_printers")["printers"])
        self.assertIn("allowed minimum", self.err("add_printer", specs={"machine_nozzle_size": -1}))
        self.assertIn("not a Machine Settings field", self.err("add_printer", specs={"infill_sparse_density": 5}))
        self.assertEqual(len(self.ok("list_printers")["printers"]), before)
        self.assertEqual(self.ok("get_status")["printer"]["name"], "My Fake Printer")
        self.assertIn("Give a definition", self.err("add_printer"))

    def test_machine_settings(self):
        self.ok("add_printer", name="Dual", specs={"machine_width": 250})
        self.assertEqual(self.ok("set_machine_settings", settings={"machine_extruder_count": 2})["machine"]
                         ["machine_extruder_count"], 2)
        self.assertIn("pass extruder", self.err("set_machine_settings", settings={"machine_nozzle_size": 0.6}))
        result = self.ok("set_machine_settings", settings={"machine_nozzle_size": 0.6}, extruder=1)
        self.assertEqual([e["machine_nozzle_size"] for e in result["extruders"]], [0.4, 0.6])
        self.ok("set_machine_settings", settings={"machine_nozzle_size": 0.8}, extruder="all")
        self.assertEqual([e["machine_nozzle_size"] for e in self.ok("get_machine_settings")["extruders"]], [0.8, 0.8])
        self.assertIn("1 to 8", self.err("set_machine_settings", settings={"machine_extruder_count": 9}))
        self.ok("set_settings", settings={"gantry_height": 30})
        shadowed = self.ok("set_machine_settings", settings={"gantry_height": 40})
        self.assertIn("takes precedence", shadowed["warnings"][0])

    def test_remove_printer(self):
        self.ok("add_printer", definition="creality_ender3v3")
        self.assertIn("confirm=true", self.err("remove_printer", printer="Creality Ender-3 V3", confirm=False))
        removed = self.ok("remove_printer", printer="Creality Ender-3 V3", confirm=True)
        self.assertEqual(removed["removed"], "Creality Ender-3 V3")
        self.assertEqual(removed["active_printer"], "My Fake Printer")
        self.assertIn("No printer", self.err("remove_printer", printer="nope", confirm=True))


class OptimizeTests(ServerTestCase):
    """compare_variants and optimize_orientation (the fake backend's estimate depends on settings/height)."""

    def load(self):
        return self.ok("load_model", path=self.model_file())["objects"]

    def test_compare_variants(self):
        self.assertIn("empty", self.err("compare_variants", variants=[{"settings": {"layer_height": 0.1}}]))
        self.load()
        result = self.ok("compare_variants", variants=[
            {"name": "fine", "settings": {"layer_height": 0.1}},
            {"settings": {"infill_sparse_density": 50}},
            {"name": "bad", "settings": {"support_angle": 120}},
        ])
        current = result["current"]
        self.assertEqual(current["print_time_s"], 3725)
        fine, dense, bad = result["variants"]
        self.assertEqual(fine["print_time_s"], 2 * 3725)
        self.assertEqual(fine["time_vs_current_pct"], 100.0)
        self.assertEqual(dense["name"], "infill_sparse_density=50")
        self.assertAlmostEqual(dense["weight_vs_current_pct"], 30.0, delta=1.0)  # weights are rounded to 0.1 g
        self.assertIn("allowed maximum", bad["error"])
        self.assertEqual(result["fastest"], "infill_sparse_density=50")
        # The user's settings are untouched and Cura ends up sliced with them.
        for stack in [self.env.global_stack] + self.env.global_stack.extruderList:
            self.assertEqual(stack.userChanges.values, {})
        self.assertEqual(self.ok("get_print_estimate")["print_time_s"], 3725)

    def test_compare_restores_existing_user_values(self):
        self.load()
        self.ok("set_settings", settings={"infill_sparse_density": 15})
        self.ok("compare_variants", variants=[{"settings": {"infill_sparse_density": 80}}], include_current=False)
        self.assertEqual(self.env.global_stack.extruderList[0].userChanges.values["infill_sparse_density"], 15.0)

    def tall(self):
        self.load()
        node = self.env.app.scene.getRoot().getChildren()[0]
        node._half = fake_cura.Vector(5, 20, 5)  # 10 x 10 x 40 mm tower
        node._position = fake_cura.Vector(0, 20, 0)
        return node

    def test_optimize_least_support(self):
        self.tall()
        result = self.ok("optimize_orientation", id=1)
        rows = {r["orientation"]: r for r in result["candidates"]}
        self.assertEqual(rows["as is"]["height_mm"], 40.0)
        self.assertEqual(rows["as is"]["support_time_s"], 800)  # support was on for the comparison
        self.assertEqual(result["best"], "x +90")  # lying down: 10 mm tall, least support
        self.assertTrue(result["applied"])
        self.assertEqual(result["object"]["size"]["z"], 10.0)
        self.assertEqual(result["object"]["position"]["z"], 0.0)
        self.assertIn("off again", result["note_support"])
        self.assertNotIn("support_enable", self.env.global_stack.userChanges.values)
        self.assertEqual(self.ok("undo")["objects"][0]["size"]["z"], 40.0)  # one Ctrl+Z

    def test_optimize_without_applying(self):
        self.tall()
        result = self.ok("optimize_orientation", id=1, goal="lowest_height", search="extended", apply=False)
        self.assertEqual(len(result["candidates"]), 10)
        self.assertFalse(result["applied"])
        self.assertEqual(self.ok("list_objects")["objects"][0]["size"]["z"], 40.0)  # untouched
        self.assertIn("goal must be", self.err("optimize_orientation", id=1, goal="prettiest"))
        self.assertIn("Support is turned off", self.err("optimize_orientation", id=1,
                                                         evaluate_with_support=False))


class CalibrationTests(ServerTestCase):
    """save/delete_custom_profile, prepare_calibration_print, clear_calibration."""

    def setUp(self):
        super().setUp()
        self.env.app.backend.realistic_gcode = True
        self.device = next(d for d in self.env.app.output_devices.devices if d.getId() == "octoprint_ender")
        self.stack = self.env.global_stack

    def scripts(self):
        return [e for e in (self.stack.getMetaDataEntry("post_processing_scripts") or "").split("\n") if e]

    def test_temperature_tower(self):
        result = self.ok("prepare_calibration_print", kind="temperature_tower")
        self.assertEqual(result["values"], [225, 220, 215, 210, 205, 200, 195])
        self.assertEqual(result["current"], 210.0)
        self.assertEqual(result["post_processing_scripts_added"], 7)
        self.assertEqual([(b["z_from_mm"], b["z_to_mm"]) for b in result["bands"][:2]], [(1.0, 9.0), (9.0, 17.0)])
        check = result["gcode_check"]
        self.assertTrue(check["ok"], check)
        self.assertEqual([b["measured"] for b in check["bands"]], [[float(v)] for v in result["values"]])
        self.assertIn("Bands from the bottom: 225 deg C at z 1-9 mm", result["how_to_read"])
        self.assertIn("estimate", result)

        objects = self.ok("list_objects")["objects"]
        self.assertEqual([o["name"] for o in objects], ["temperature_tower.stl"])
        self.assertEqual(objects[0]["size"], {"x": 34.0, "y": 10.0, "z": 57.0})
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "history", "calibration_models",
                                                    "temperature_tower.stl")))
        status = self.ok("get_status")
        self.assertEqual(status["post_processing_scripts"], ["ChangeAtZ"] * 7)
        self.assertEqual(status["calibration"], {"kind": "temperature_tower", "values": result["values"],
                                                 "scripts_active": 7, "objects_on_plate": True})

        sent = self.ok("send_to_printer", confirm=True)
        self.assertIn("7 ChangeAtZ scripts were removed", sent["calibration_note"])
        self.assertIn(b"M104 S225", self.device.uploaded)
        self.assertIn(b"M104 S195", self.device.uploaded)
        self.assertEqual(self.scripts(), [])
        self.assertNotIn("calibration", self.ok("get_status"))

        entry = self.ok("get_print_history", id=sent["history_id"])
        self.assertEqual(entry["calibration"]["kind"], "temperature_tower")
        self.assertEqual(len(entry["calibration"]["bands"]), 7)
        self.assertNotIn("scripts", entry["calibration"])
        logged = self.ok("log_print", id=sent["history_id"], outcome="success", best_value=205,
                         lesson="205 C strings least")
        self.assertEqual(logged["recorded"]["calibration"]["best_value"], 205)
        logged = self.ok("log_print", id=sent["history_id"], best_value=207)
        self.assertIn("isn't one of the tested values", logged["warnings"][0])
        self.assertEqual(self.ok("get_print_history", query="temperature_tower")["summary"]["prints"], 1)
        self.assertIn("best_value must be", self.err("log_print", id=1, best_value="hot"))

    def test_retraction_tower(self):
        result = self.ok("prepare_calibration_print", kind="retraction_tower", band_height_mm=5)
        self.assertEqual((result["setting"], result["values"]), ("retraction_amount", [0.2, 0.4, 0.6, 0.8, 1, 1.2]))
        self.assertTrue(result["gcode_check"]["ok"], result["gcode_check"])
        self.assertEqual([b["measured"] for b in result["gcode_check"]["bands"]], [0.2, 0.4, 0.6, 0.8, 1.0, 1.2])

        result = self.ok("prepare_calibration_print", kind="retraction_tower", parameter="speed",
                         values=[20, 30, 50], replace_objects=True)
        self.assertIn("Removed the 6 scripts of the previous calibration.", result["warnings"])
        self.assertEqual(result["setting"], "retraction_speed")
        self.assertEqual([b["measured"] for b in result["gcode_check"]["bands"]], [20.0, 30.0, 50.0])
        self.assertEqual(len(self.scripts()), 3)
        self.assertEqual(len(self.ok("list_objects")["objects"]), 1)

        self.ok("clear_calibration", remove_objects=True)
        self.ok("set_settings", settings={"relative_extrusion": True})
        self.assertIn("absolute extrusion", self.err("prepare_calibration_print", kind="retraction_tower"))
        self.ok("set_settings", settings={"relative_extrusion": False, "retraction_enable": False})
        self.assertIn("Retraction is off", self.err("prepare_calibration_print", kind="retraction_tower"))

    def test_check_reports_bands_that_did_not_change(self):
        # Without a working ChangeAtZ the G-code keeps the profile's temperature: the check must say so.
        original = fake_cura.FakeChangeAtZ.execute
        fake_cura.FakeChangeAtZ.execute = lambda script, data: data
        self.addCleanup(setattr, fake_cura.FakeChangeAtZ, "execute", original)
        result = self.ok("prepare_calibration_print", kind="temperature_tower", values=[215, 210])
        self.assertFalse(result["gcode_check"]["ok"])
        self.assertEqual(result["gcode_check"]["bands"][1]["ok"], True)  # 210 is the profile's own value
        self.assertIn("should use 215", result["warnings"][0])
        self.assertIn("Don't print it", result["warnings"][0])

    def test_flow_and_first_layer(self):
        result = self.ok("prepare_calibration_print", kind="flow")
        self.assertEqual(result["values"], [90, 95, 100, 105, 110])
        self.assertEqual([o["position_mm"]["x"] for o in result["objects"]], [-52.0, -26.0, 0.0, 26.0, 52.0])
        self.assertEqual(result["post_processing_scripts_added"], 0)
        self.assertNotIn("gcode_check", result)
        first = result["objects"][0]
        settings = self.ok("get_object_settings", id=first["id"])
        self.assertEqual(settings["overrides"]["material_flow"]["value"], 90)
        self.assertEqual(first["name"], "flow_90.stl")

        self.assertIn("build plate has 5 object", self.err("prepare_calibration_print", kind="first_layer"))
        result = self.ok("prepare_calibration_print", kind="first_layer", replace_objects=True, values=[1, 2])
        self.assertIn("values are ignored for the first-layer test.", result["warnings"])
        self.assertEqual([s["where"] for s in result["squares"]],
                         ["front left", "front right", "centre", "back left", "back right"])
        objects = self.ok("list_objects")["objects"]
        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["size"], {"x": 170.0, "y": 170.0, "z": 0.2})

        self.assertIn("outside the range", self.err("prepare_calibration_print", kind="flow", values=[40, 100],
                                                     replace_objects=True))
        self.assertIn("values must be", self.err("prepare_calibration_print", kind="flow", values=[100],
                                                  replace_objects=True))
        self.stack.definitionChanges.values["machine_height"] = 150.0
        self.assertIn("more than this printer", self.err("prepare_calibration_print", kind="temperature_tower",
                                                          band_height_mm=20, replace_objects=True,
                                                          values=[200, 205, 210, 215, 220, 225, 230, 235, 240, 245]))

    def test_guard_and_clear_keep_other_scripts(self):
        own = "[PauseAtHeight]\\\\\\npause_height = 5\\\\\\n\\\\\\n"
        self.stack.setMetaDataEntry("post_processing_scripts", own)
        self.ok("prepare_calibration_print", kind="temperature_tower", values=[215, 205], slice=False)
        self.assertEqual(len(self.scripts()), 3)
        self.ok("load_model", path=self.model_file())
        self.ok("slice")
        self.assertIn("call clear_calibration first", self.err("send_to_printer", confirm=True).lower())
        self.assertIn("clear_calibration", self.err("export_gcode", path=os.path.join(self.tmp, "x.gcode")))
        self.assertIsNone(self.device.uploaded)

        cleared = self.ok("clear_calibration", remove_objects=True)
        self.assertEqual(cleared["removed_scripts"], 2)
        self.assertEqual([o["name"] for o in cleared["removed_objects"]], ["temperature_tower.stl"])
        self.assertEqual(self.scripts(), [own])
        self.assertEqual([o["name"] for o in self.ok("list_objects")["objects"]], ["cube.stl"])
        self.assertIn("No calibration", self.ok("clear_calibration")["note"])
        self.ok("export_gcode", path=os.path.join(self.tmp, "x.gcode"))

    def test_custom_profiles(self):
        self.ok("set_settings", settings={"infill_sparse_density": 30, "layer_height": 0.15})
        saved = self.ok("save_custom_profile", name="Tuned PLA")
        self.assertEqual((saved["created"], saved["active_profile"]), ("Tuned PLA", "Tuned PLA"))
        self.assertEqual(saved["moved_from_user_changes"], {"global": {"layer_height": 0.15},
                                                            "extruder_0": {"infill_sparse_density": 30}})
        self.assertEqual(saved["profile_settings"]["extruder_0"], {"infill_sparse_density": 30})
        self.assertEqual(self.ok("get_status")["user_changed_settings"], 0)
        self.assertEqual(self.stack.getProperty("layer_height", "value"), 0.15)
        profiles = self.ok("list_quality_profiles")
        self.assertEqual([(p["name"], p["active"]) for p in profiles["custom_profiles"]], [("Tuned PLA", True)])

        self.ok("set_settings", settings={"infill_sparse_density": 40})
        updated = self.ok("save_custom_profile", name="tuned pla")
        self.assertEqual(updated["updated"], "Tuned PLA")
        self.assertEqual(updated["profile_settings"]["extruder_0"], {"infill_sparse_density": 40})

        renamed = self.ok("save_custom_profile", name="Normal")
        self.assertEqual(renamed["created"], "Normal #2")
        self.assertIn("already used", renamed["note"])
        self.assertIn("no setting changes", self.ok("save_custom_profile", name="Third")["note"])
        self.assertIn("already exists", self.err("save_custom_profile", name="Tuned PLA"))

        self.assertIn("confirm=true", self.err("delete_custom_profile", name="Third", confirm=False))
        deleted = self.ok("delete_custom_profile", name="third", confirm=True)
        self.assertEqual((deleted["deleted"], deleted["was_active"], deleted["active_profile"]),
                         ("Third", True, "Normal"))
        self.ok("delete_custom_profile", name="Normal #2", confirm=True)
        self.assertIn("No custom profile named 'Gone'", self.err("delete_custom_profile", name="Gone", confirm=True))
        self.assertEqual([p["name"] for p in self.ok("list_quality_profiles")["custom_profiles"]], ["Tuned PLA"])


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
