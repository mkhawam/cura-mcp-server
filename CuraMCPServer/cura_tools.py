"""Tool handlers. All Cura imports live here.

Handlers run on an HTTP worker thread. Anything touching the scene, settings or
backend goes through ``self._main.run(...)`` so it executes on the Qt main
thread; long waits (loading, slicing) poll from the worker thread instead of
blocking the main thread.
"""

import base64
import bisect
import configparser
import http.client
import io
import json
import math
import os
import re
import shutil
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from PyQt6.QtCore import QBuffer, QIODevice, Qt, QUrl

from UM.Backend.Backend import BackendState
from UM.Logger import Logger
from UM.Math.Quaternion import Quaternion
from UM.Math.Vector import Vector
from UM.Mesh.MeshBuilder import MeshBuilder
from UM.Mesh.MeshWriter import MeshWriter
from UM.OutputDevice import OutputDeviceError
from UM.Operations.AddSceneNodeOperation import AddSceneNodeOperation
from UM.Operations.GroupedOperation import GroupedOperation
from UM.Operations.Operation import Operation
from UM.Operations.RemoveSceneNodeOperation import RemoveSceneNodeOperation
from UM.Operations.RotateOperation import RotateOperation
from UM.Operations.ScaleOperation import ScaleOperation
from UM.Operations.TranslateOperation import TranslateOperation
from UM.PluginRegistry import PluginRegistry
from UM.Scene.Selection import Selection
from UM.Settings.ContainerRegistry import ContainerRegistry
from UM.Settings.SettingInstance import SettingInstance
from UM.Signal import CompressTechnique, postponeSignals

from cura.CuraApplication import CuraApplication
from cura.Machines.ContainerTree import ContainerTree
from cura.Operations.SetParentOperation import SetParentOperation
from cura.PrinterOutput.PrinterOutputDevice import ConnectionState, PrinterOutputDevice
from cura.Scene.BuildPlateDecorator import BuildPlateDecorator
from cura.Scene.CuraSceneNode import CuraSceneNode
from cura.Scene.SliceableObjectDecorator import SliceableObjectDecorator
from cura.Settings.ExtruderManager import ExtruderManager
from cura.Settings.IntentManager import IntentManager
from cura.Settings.SettingOverrideDecorator import SettingOverrideDecorator
from cura.Snapshot import Snapshot

from .mcp_protocol import ToolCallError
from .tool_defs import PRINT_DEFECTS, PRINT_OUTCOMES, SERVER_NAME, SERVER_VERSION, TOOLS

STATE_NAMES = {1: "not_started", 2: "processing", 3: "done", 4: "error", 5: "disabled"}
TERMINAL_STATES = (int(BackendState.Done), int(BackendState.Error), int(BackendState.Disabled))

# Printer axis -> scene (Y-up) axis. printer (x, y, z) == scene (x, -z, y).
ROTATION_AXES = {"x": Vector(1, 0, 0), "y": Vector(0, 0, -1), "z": Vector(0, 1, 0)}

# Cura's View menu (resources/qml/Actions.qml): preset -> Controller.setCameraRotation arguments.
CAMERA_PRESETS = {"3d": ("3d", 0), "front": ("home", 0), "top": ("y", 90), "bottom": ("y", -90),
                  "left": ("x", 90), "right": ("x", -90)}

# Fields of Cura's Machine Settings dialog (MachineSettingsPrinterTab.qml / MachineSettingsExtruderTab.qml).
PRINTER_MACHINE_KEYS = [
    "machine_width", "machine_depth", "machine_height", "machine_shape", "machine_center_is_zero",
    "machine_heated_bed", "machine_heated_build_volume", "machine_gcode_flavor", "machine_start_gcode",
    "machine_end_gcode", "machine_start_gcode_first", "gantry_height", "machine_head_with_fans_polygon",
    "machine_extruder_count", "machine_extruders_share_heater", "machine_time_estimation_factor",
    "machine_use_extruder_offset_to_offset_coords",
]
EXTRUDER_MACHINE_KEYS = [
    "machine_nozzle_size", "material_diameter", "machine_nozzle_offset_x", "machine_nozzle_offset_y",
    "machine_extruder_cooling_fan_number", "machine_extruder_prestart_code", "machine_extruder_start_code",
    "machine_extruder_start_code_duration", "machine_extruder_end_code", "machine_extruder_end_code_duration",
    "machine_extruder_change_duration",
]

# optimize_orientation candidates: (label, [(printer axis, degrees), ...]); the six "which face is down" poses,
# plus 45-degree tilts for the extended search.
ORIENTATIONS_BASIC = [
    ("as is", []), ("x +90", [("x", 90)]), ("x -90", [("x", -90)]), ("x 180", [("x", 180)]),
    ("y +90", [("y", 90)]), ("y -90", [("y", -90)]),
]
ORIENTATIONS_EXTENDED = ORIENTATIONS_BASIC + [
    ("x +45", [("x", 45)]), ("x -45", [("x", -45)]), ("y +45", [("y", 45)]), ("y -45", [("y", -45)]),
]

# --- print monitoring
# Cura's G-code marks each layer with ";LAYER:<n>" and ends it with ";TIME_ELAPSED:<s>"; features with ";TYPE:".
LAYER_RE = re.compile(rb"^;LAYER:(-?\d+)", re.M)
LAYER_Z_RE = re.compile(rb"^G[0-3] [^\n;]*?Z(-?\d+(?:\.\d*)?)", re.M)
EXTRUSION_RE = re.compile(rb"^G[1-3] [^\n;]*?[XY]-?[\d.]+[^\n;]*?E\d", re.M)  # a move that lays down plastic
TIME_ELAPSED_RE = re.compile(rb"^;TIME_ELAPSED:(\d+(?:\.\d*)?)", re.M)
PRINT_TIME_RE = re.compile(rb"^;TIME:(\d+)", re.M)
CONTENT_LENGTH_RE = re.compile(rb"content-length:\s*(\d+)", re.I)
CAMERA_MAX_BYTES = 8 * 1024 * 1024
LAYER_INDEX_CACHE = 3  # G-code files kept indexed (one per print sent recently)
SIZE_TOLERANCE = 0.03  # OctoPrint's copy of a job may differ a little in size (plugins that edit files on upload)
# Klipper objects read for a Moonraker print: file, byte position and size, times, the printer's own layer count,
# whether Klipper is ready, and temperatures (the Moonraker plugin never fills them in Cura).
MOONRAKER_JOB_QUERY = ("printer/objects/query?print_stats&virtual_sdcard&webhooks=state,state_message"
                       "&extruder=temperature,target&heater_bed=temperature,target")
MOONRAKER_CONFIRM_S = 15.0  # how long pause/resume/cancel wait for Klipper to report the new state
# Moonraker job control: (endpoint, Klipper states it is allowed in, states that show it worked).
MOONRAKER_CONTROL = {
    "pause": ("printer/print/pause", ("printing",), ("paused",)),
    "resume": ("printer/print/resume", ("paused",), ("printing",)),
    "cancel": ("printer/print/cancel", ("printing", "paused"), ("cancelled", "standby", "complete", "error")),
}

# Effective values recorded with each print, so later prints can be compared on what mattered.
KEY_SETTINGS = [
    "layer_height", "layer_height_0", "line_width", "wall_line_count", "top_layers", "bottom_layers",
    "infill_sparse_density", "infill_pattern", "material_print_temperature", "material_print_temperature_layer_0",
    "material_bed_temperature", "material_bed_temperature_layer_0", "material_flow", "speed_print",
    "speed_wall_0", "speed_layer_0", "retraction_enable", "retraction_amount", "retraction_speed",
    "retraction_hop_enabled", "cool_fan_enabled", "cool_fan_speed", "support_enable", "support_type",
    "adhesion_type", "z_seam_type", "magic_spiralize",
]

# Per-object mesh types (PerObjectSettingsTool.setMeshType); "normal" means none of them.
MESH_TYPE_KEYS = ["infill_mesh", "cutting_mesh", "support_mesh", "anti_overhang_mesh"]
# Defaults the Per Model Settings tool gives an infill mesh so it adds no walls or skin of its own.
INFILL_MESH_DEFAULTS = {
    "top_bottom_thickness": 0,
    "top_thickness": "=top_bottom_thickness",
    "bottom_thickness": "=top_bottom_thickness",
    "top_layers": "=0 if infill_sparse_density == 100 else math.ceil(round(top_thickness / "
                  "resolveOrValue('layer_height'), 4))",
    "bottom_layers": "=0 if infill_sparse_density == 100 else math.ceil(round(bottom_thickness / "
                     "resolveOrValue('layer_height'), 4))",
    "wall_thickness": 0,
    "wall_line_count": "=max(1, round((wall_thickness - wall_line_width_0) / wall_line_width_x) + 1) if "
                       "wall_thickness != 0 else 0",
}


class _RecenterOperation(Operation):
    """Undoable step that moves a node's bounding-box centre back to ``center`` (scene x/z) and,
    optionally, drops it onto the plate. The offset is computed at redo time, so it can sit in a
    GroupedOperation after a rotate/scale and the whole tool call is a single Ctrl+Z."""

    def __init__(self, node, center, drop=True):
        super().__init__()
        self._node = node
        self._center = center
        self._drop = drop
        self._old_transformation = None

    def redo(self):
        self._old_transformation = self._node.getLocalTransformation()
        bbox = self._node.getBoundingBox()
        if bbox is None:
            return
        now = bbox.center
        delta = Vector(self._center.x - now.x, -bbox.bottom if self._drop else 0.0, self._center.z - now.z)
        if abs(delta.x) > 1e-5 or abs(delta.y) > 1e-5 or abs(delta.z) > 1e-5:
            self._node.translate(delta, CuraSceneNode.TransformSpace.World)

    def undo(self):
        if self._old_transformation is not None:
            self._node.setTransformation(self._old_transformation)

    def mergeWith(self, other):  # noqa: N802 - Uranium API
        return False


class _SliceInterrupted(ToolCallError):
    """The backend reported Error with no reason, e.g. a slice Cura cancelled itself; worth retrying."""


class _ApiError(ToolCallError):
    """The printer's API answered with an HTTP error (status 0: no HTTP answer at all)."""

    def __init__(self, status, message):
        ToolCallError.__init__(self, message)
        self.status = status


class _Raw:
    """Wraps a complete tool result (e.g. with image content) so call() passes it through."""

    def __init__(self, result):
        self.result = result


class _LayerIndex:
    """Where each layer starts in a G-code file, so OctoPrint's file position can be turned into a layer."""

    def __init__(self, data, job_name=None):
        self.data = data
        self.size = len(data)
        self.job_name = job_name
        self.starts, self.numbers, self.z, self.elapsed = [], [], [], []
        for match in LAYER_RE.finditer(data):
            self.starts.append(match.start())
            self.numbers.append(int(match.group(1)))
        # A layer's height is the Z in effect when it starts extruding. The first Z inside the layer can be a
        # Z-hop, and the layer change can sit before the ";LAYER:" line, so follow every Z move in the file.
        z_moves = [(m.start(), float(m.group(1))) for m in LAYER_Z_RE.finditer(data)]
        z_positions = [pos for pos, _ in z_moves]
        for i, start in enumerate(self.starts):
            end = self.starts[i + 1] if i + 1 < len(self.starts) else self.size
            extrusion = EXTRUSION_RE.search(data, start, end)
            k = bisect.bisect_right(z_positions, extrusion.start() if extrusion else end) - 1
            self.z.append(z_moves[k][1] if k >= 0 else None)
            elapsed = TIME_ELAPSED_RE.search(data, start, end)
            self.elapsed.append(float(elapsed.group(1)) if elapsed else None)
        total = PRINT_TIME_RE.search(data, 0, min(self.size, 4096))
        self.print_time = int(total.group(1)) if total else None

    def locate(self, filepos):
        """Layer, height and feature at a byte offset of the file."""
        info = {"layer_count": len(self.starts)}
        if not self.starts:
            return info
        filepos = max(0, min(int(filepos), self.size))
        if filepos < self.starts[0]:
            info.update(phase="start_gcode", layer=0, note="Heating, homing or priming before the first layer.")
            return info
        i = bisect.bisect_right(self.starts, filepos) - 1
        info["layer"] = i + 1  # 1-based, like preview_layers
        info["cura_layer_number"] = self.numbers[i]
        if self.z[i] is not None:
            info["z_mm"] = _r(self.z[i], 3)
        # Cura writes ;TYPE: only when the feature changes, so it may carry over from an earlier layer.
        feature = self.data.rfind(b";TYPE:", self.starts[0], filepos)
        if feature >= 0:
            end = self.data.find(b"\n", feature)
            info["feature"] = self.data[feature + 6:end if end >= 0 else None].decode("ascii", "replace").strip()
        info["phase"] = "printing"
        if i == len(self.starts) - 1:
            last = self.data.rfind(b";TIME_ELAPSED:", self.starts[i])
            if 0 <= last < filepos:
                info["phase"] = "end_gcode"
                info.pop("feature", None)
        before = self.elapsed[i - 1] if i > 0 else 0.0
        if before is not None and self.print_time:
            info["cura_estimate_pct"] = _r(100.0 * before / self.print_time, 1)
        return info


def _redact_url(url):
    """A URL without any user:password part, for showing to clients."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "(invalid URL)"
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = "[%s]" % host
    if parts.port:
        host += ":%d" % parts.port
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def _snapshot_url(stream_url):
    """The single-image URL that goes with an MJPEG stream URL (mjpg-streamer, camera-streamer), or None."""
    parts = urllib.parse.urlsplit(stream_url)
    if "action=stream" in parts.query:
        return urllib.parse.urlunsplit(parts._replace(query=parts.query.replace("action=stream", "action=snapshot")))
    if parts.path.endswith("/stream"):
        return urllib.parse.urlunsplit(parts._replace(path=parts.path[:-len("stream")] + "snapshot"))
    return None


def _first_mjpeg_frame(stream):
    """The first JPEG frame of a multipart MJPEG stream (mjpg-streamer, camera-streamer), or None."""
    buffer = b""
    read = getattr(stream, "read1", None) or stream.read
    while len(buffer) < CAMERA_MAX_BYTES:
        chunk = read(65536)
        if not chunk:
            return None
        buffer += chunk
        start = buffer.find(b"\xff\xd8")
        if start < 0:
            continue
        lengths = CONTENT_LENGTH_RE.findall(buffer[:start])
        if lengths:  # the part header says how long the frame is
            end = start + int(lengths[-1])
            if len(buffer) >= end:
                return buffer[start:end]
            continue
        end = buffer.find(b"\xff\xd9", start + 2)
        if end >= 0:
            return buffer[start:end + 2]
    return None


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _r(value, digits=2):
    return round(float(value), digits) + 0.0  # + 0.0 turns -0.0 into 0.0


def _num(value):
    """Format a limit for messages: 0.32000000000000006 -> "0.32", 100.0 -> "100"."""
    return "%.6g" % float(value)


def _state_name(state):
    """Name of a UM ValidatorState (an Enum), or None."""
    if state is None:
        return None
    return getattr(state, "name", None) or str(state).split(".")[-1]


def _json_default(value):
    if hasattr(value, "__float__"):
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
    if isinstance(value, (set, tuple)):
        return list(value)
    return str(value)


def _format_duration(seconds):
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if days:
        parts.append("%dd" % days)
    if hours or days:
        parts.append("%dh" % hours)
    parts.append("%dm" % minutes)
    if not days and not hours:
        parts.append("%ds" % secs)
    return " ".join(parts)


def _norm_path(path):
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


# --- calibration prints
CALIBRATION_META = "mcp_calibration"  # global stack metadata: JSON record of the calibration on the plate
POST_PROCESSING_META = "post_processing_scripts"  # PostProcessingPlugin's script list on the global stack
CALIBRATION_KINDS = {
    "temperature_tower": ("material_print_temperature", "deg C"),
    "retraction_tower": ("retraction_amount", "mm"),
    "flow": ("material_flow", "%"),
    "first_layer": (None, None),
}
TOWER_BASE_MM = 1.0       # solid base under the first band
TOWER_PILLAR_MM = 8.0     # pillar width (x)
TOWER_DEPTH_MM = 10.0     # tower depth (y)
TOWER_GAP_MM = 18.0       # air gap between the pillars: the bridge span and the stringing gap
TOWER_BRIDGE_MM = 1.0     # thickness of the bridge that tops each band
FLOW_SQUARE_MM = 20.0
FLOW_HEIGHT_MM = 3.0
FLOW_SPACING_MM = 26.0
FIRST_LAYER_SQUARE_MM = 20.0
FIRST_LAYER_EDGE_MM = 25.0  # distance from the plate edge to the corner squares
G_ARG_RE = re.compile(r"([A-Z])(-?\d*\.?\d+)")


def _box_triangles(box):
    """12 outward-facing triangles of an axis-aligned box (x0, y0, z0, x1, y1, z1), printer axes (z up)."""
    x0, y0, z0, x1, y1, z1 = box

    def v(i, j, k):
        return (x1 if i else x0, y1 if j else y0, z1 if k else z0)

    faces = [
        ((0, 0, -1), [v(0, 0, 0), v(0, 1, 0), v(1, 1, 0), v(1, 0, 0)]),
        ((0, 0, 1), [v(0, 0, 1), v(1, 0, 1), v(1, 1, 1), v(0, 1, 1)]),
        ((0, -1, 0), [v(0, 0, 0), v(1, 0, 0), v(1, 0, 1), v(0, 0, 1)]),
        ((0, 1, 0), [v(0, 1, 0), v(0, 1, 1), v(1, 1, 1), v(1, 1, 0)]),
        ((-1, 0, 0), [v(0, 0, 0), v(0, 0, 1), v(0, 1, 1), v(0, 1, 0)]),
        ((1, 0, 0), [v(1, 0, 0), v(1, 1, 0), v(1, 1, 1), v(1, 0, 1)]),
    ]
    for normal, quad in faces:
        yield normal, (quad[0], quad[1], quad[2])
        yield normal, (quad[0], quad[2], quad[3])


def _write_stl(path, boxes):
    """Binary STL made of boxes that touch but don't overlap (STL units are mm, z up)."""
    triangles = [t for box in boxes for t in _box_triangles(box)]
    with open(path, "wb") as handle:
        handle.write(b"cura-mcp calibration model".ljust(80, b" "))
        handle.write(struct.pack("<I", len(triangles)))
        for normal, corners in triangles:
            handle.write(struct.pack("<12fH", *(list(normal) + [c for corner in corners for c in corner] + [0])))


def _tower_boxes(bands, band_height):
    """Base slab, then per band two pillars topped by a bridge. Bands are stacked from z = TOWER_BASE_MM."""
    width = 2 * TOWER_PILLAR_MM + TOWER_GAP_MM
    boxes = [(0.0, 0.0, 0.0, width, TOWER_DEPTH_MM, TOWER_BASE_MM)]
    for i in range(bands):
        z0 = TOWER_BASE_MM + i * band_height
        z_bridge = z0 + band_height - TOWER_BRIDGE_MM
        boxes.append((0.0, 0.0, z0, TOWER_PILLAR_MM, TOWER_DEPTH_MM, z_bridge))
        boxes.append((width - TOWER_PILLAR_MM, 0.0, z0, width, TOWER_DEPTH_MM, z_bridge))
        boxes.append((0.0, 0.0, z_bridge, width, TOWER_DEPTH_MM, z0 + band_height))
    return boxes


def _script_entry(section, settings):
    """One post-processing script as PostProcessingPlugin.writeScriptsToStack stores it."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.add_section(section)
    for key, value in settings.items():
        parser[section][key] = str(value)
    stream = io.StringIO()
    parser.write(stream)
    return stream.getvalue().replace("\\\\", r"\\\\").replace("\n", r"\\\n")


def _parse_script_entry(entry):
    """(section, settings) of one stored script, like PostProcessingPlugin._restoreScriptInforFromMetadata."""
    text = entry.replace(r"\\\n", "\n").replace(r"\\\\", "\\\\")
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    try:
        parser.read_string(text)
    except configparser.Error:
        return None, {}
    for section in parser.sections():
        return section, dict(parser[section])
    return None, {}


def _same_value(a, b):
    if a is None or b is None:
        return False
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()


def _gcode_layers(text):
    """Per layer of Cura G-code (absolute extrusion): number, z, temperature and retractions.

    z is the Z in effect at the layer's first extrusion; temperature is the last M104/M109 S before it;
    retractions are (length mm, speed mm/s) of E-only moves that pull filament back.
    """
    layers = []
    layer = None
    z = None
    e = 0.0
    relative = False
    temperature = None
    for raw in text.splitlines():
        if raw.startswith(";LAYER:"):
            try:
                number = int(raw[7:].strip())
            except ValueError:
                continue
            layer = {"layer": number, "z": None, "temperature": None, "retractions": []}
            layers.append(layer)
            continue
        line = raw.split(";", 1)[0].strip().upper()
        if not line:
            continue
        command = line.split(None, 1)[0]
        args = dict(G_ARG_RE.findall(line[len(command):]))
        if command in ("M104", "M109") and "S" in args and args.get("T", "0") == "0":
            temperature = float(args["S"])
        elif command == "M82":
            relative = False
        elif command == "M83":
            relative = True
        elif command == "G92" and "E" in args:
            e = float(args["E"])
        elif command in ("G0", "G1", "G2", "G3"):
            if "Z" in args:
                z = float(args["Z"])
            if "E" not in args:
                continue
            value = float(args["E"])
            new_e = e + value if relative else value
            moves_xy = "X" in args or "Y" in args
            if layer is not None:
                if moves_xy and new_e > e and layer["z"] is None:
                    layer["z"] = z
                    layer["temperature"] = temperature
                elif not moves_xy and new_e < e - 1e-6:
                    speed = float(args["F"]) / 60.0 if "F" in args else None
                    layer["retractions"].append((round(e - new_e, 5), speed))
            e = new_e
    return [entry for entry in layers if entry["z"] is not None]


def _median(values):
    values = sorted(values)
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2.0


def _check_bands(layers, record):
    """Compare the post-processed G-code with the tower's bands. Returns {"ok", "bands", "problems"}."""
    kind = record["kind"]
    parameter = record.get("parameter")
    report = []
    problems = []
    for band in record["bands"]:
        value = band["value"]
        # ChangeAtZ switches at the first layer whose Z reaches a band's start, so a layer ending exactly at
        # z_to already belongs to the next band. Skip the first half millimetre to stay clear of the switch.
        inside = [layer for layer in layers if band["z_from_mm"] + 0.5 < layer["z"] < band["z_to_mm"] - 1e-6]
        row = {"value": value, "z_from_mm": band["z_from_mm"], "z_to_mm": band["z_to_mm"], "layers": len(inside)}
        if not inside:
            row["ok"] = False
            problems.append("No layers found between z %.1f and %.1f mm." % (band["z_from_mm"], band["z_to_mm"]))
        elif kind == "temperature_tower":
            seen = sorted({layer["temperature"] for layer in inside if layer["temperature"] is not None})
            row["measured"] = seen
            row["ok"] = seen == [float(value)]
        else:
            pulls = [r for layer in inside for r in layer["retractions"]]
            index = 1 if parameter == "speed" else 0
            measured = _median([r[index] for r in pulls if r[index] is not None])
            row["retractions"] = len(pulls)
            if measured is None:
                row["ok"] = not pulls and parameter != "speed" and float(value) == 0.0
            else:
                row["measured"] = _r(measured, 3)
                row["ok"] = abs(measured - float(value)) <= (0.5 if parameter == "speed" else 0.02)
        if inside and not row["ok"]:
            problems.append("Band at z %.1f-%.1f mm should use %s but the G-code has %s." % (
                band["z_from_mm"], band["z_to_mm"], _num(value), row.get("measured", "no retractions")))
        report.append(row)
    return {"ok": not problems, "bands": report, "problems": problems}


class CuraTools:
    def __init__(self, main, server_url=lambda: ""):
        """
        :param main: MainThreadDispatcher.
        :param server_url: callable returning the MCP URL, reported by get_status.
        """
        self._main = main
        self._server_url = server_url
        self._handlers = {tool["name"]: getattr(self, "_tool_" + tool["name"]) for tool in TOOLS}

        self._ids_lock = threading.Lock()
        self._next_id = 1
        self._id_owner = {}  # mcp id -> id(node) of the node that owns it

        self._cond = threading.Condition()
        self._state_seq = 0
        self._state_events = []  # [(seq, state_int)]
        self._file_seq = 0
        self._file_events = []  # [(seq, normalised path)]
        self._hooked_backend = None
        self._hooked_files = False

        self._index_lock = threading.Lock()
        self._layer_indexes = []  # recent _LayerIndex objects, newest last
        self._index_checked_seq = None  # backend state sequence when the current slice was last indexed
        self._history_lock = threading.Lock()
        self._quality_model = None
        self._current_index = None  # layer index of Cura's current slice, for get_print_progress
        self._moonraker_known = {}  # (device id, server URL) -> whether the OctoPrint connection is Moonraker

    # =========================================================== entry point
    def call(self, name, arguments):
        handler = self._handlers.get(name)
        if handler is None:
            raise ToolCallError("Unknown tool %s" % name)
        result = handler(arguments)
        if isinstance(result, _Raw):
            return result.result
        text = json.dumps(result, indent=2, ensure_ascii=False, default=_json_default)
        return {"content": [{"type": "text", "text": text}], "isError": False}

    # ========================================================= signal hooks
    def _ensure_hooks(self):
        """Connect to backend/file signals. Must run on the main thread."""
        app = CuraApplication.getInstance()
        backend = app.getBackend()
        if backend is not None and backend is not self._hooked_backend:
            backend.backendStateChange.connect(self._on_backend_state)
            self._hooked_backend = backend
        if not self._hooked_files:
            app.fileCompleted.connect(self._on_file_completed)
            self._hooked_files = True

    def _on_backend_state(self, state, *args):
        with self._cond:
            self._state_seq += 1
            self._state_events.append((self._state_seq, int(state)))
            del self._state_events[:-100]
            self._cond.notify_all()

    def _on_file_completed(self, file_name, *args):
        with self._cond:
            self._file_seq += 1
            self._file_events.append((self._file_seq, _norm_path(str(file_name))))
            del self._file_events[:-100]
            self._cond.notify_all()

    def _wait_for(self, predicate, timeout):
        """Wait (on the worker thread) until predicate() is truthy under the lock; returns its value or None."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                value = predicate()
                if value:
                    return value
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(min(remaining, 0.5))

    # ======================================================== Cura helpers
    # (all of these run on the main thread)
    @staticmethod
    def _app():
        return CuraApplication.getInstance()

    def _global_stack(self, required=True):
        stack = self._app().getGlobalContainerStack()
        if stack is None and required:
            raise ToolCallError("No printer is configured in Cura. Add a printer in Cura first.")
        return stack

    def _backend_state(self):
        backend = self._app().getBackend()
        state = getattr(backend, "_backend_state", None)
        return int(state) if state is not None else 0

    def _top_level_nodes(self):
        """Objects on the plate: sliceable meshes and groups directly under the scene root."""
        app = self._app()
        root = app.getController().getScene().getRoot()
        active_plate = app.getMultiBuildPlateModel().activeBuildPlate
        nodes = []
        for node in root.getChildren():
            if not (node.callDecoration("isSliceable") or node.callDecoration("isGroup")):
                continue
            plate = node.callDecoration("getBuildPlateNumber")
            if plate is not None and plate >= 0 and plate != active_plate:
                continue
            nodes.append(node)
        attachments = [child for node in nodes for child in self._attachments(node)]
        self._assign_ids(nodes + attachments)
        return nodes

    @staticmethod
    def _attachments(node):
        """Support blockers / modifier meshes parented to a (non-group) object, as Cura's tools create them."""
        if node.callDecoration("isGroup"):
            return []
        return [child for child in node.getChildren() if child.callDecoration("isSliceable")]

    @staticmethod
    def _mesh_type(node):
        stack = node.callDecoration("getStack")
        if not stack:
            return "normal"
        top = stack.getTop()
        for key in MESH_TYPE_KEYS:
            if top.getInstance(key) is not None and top.getProperty(key, "value"):
                return key
        return "normal"

    def _assign_ids(self, nodes):
        with self._ids_lock:
            seen = set()
            for node in nodes:
                mcp_id = getattr(node, "_mcp_id", None)
                owner = self._id_owner.get(mcp_id)
                if not isinstance(mcp_id, int) or mcp_id in seen or (owner is not None and owner != id(node)):
                    # New node, or a copy that inherited another node's id.
                    mcp_id = self._next_id
                    self._next_id += 1
                    node._mcp_id = mcp_id
                self._id_owner[mcp_id] = id(node)
                seen.add(mcp_id)

    def _find_node(self, obj_id, allow_attachments=False):
        for node in self._top_level_nodes():
            if node._mcp_id == obj_id:
                return node
            for child in self._attachments(node):
                if child._mcp_id == obj_id:
                    if allow_attachments:
                        return child
                    raise ToolCallError("Object %s is a support blocker/modifier attached to object %s; this tool "
                                        "works on whole objects." % (obj_id, node._mcp_id))
        raise ToolCallError("No object with id %s. Call list_objects to see the current ids." % obj_id)

    def _update_bounds(self):
        try:
            self._app().getBuildVolume().updateNodeBoundaryCheck()
        except Exception:
            Logger.logException("w", "MCP: updateNodeBoundaryCheck failed")

    def _describe(self, node, brief=False):
        info = {"id": node._mcp_id, "name": node.getName()}
        bbox = node.getBoundingBox()  # world space, so attachments report absolute printer coordinates too
        if bbox is not None and (not hasattr(bbox, "isValid") or bbox.isValid()):
            center = bbox.center
            info["position"] = {"x": _r(center.x), "y": _r(-center.z), "z": _r(bbox.bottom)}
            info["size"] = {"x": _r(bbox.width), "y": _r(bbox.depth), "z": _r(bbox.height)}
            info["bounds"] = {
                "min": {"x": _r(bbox.left), "y": _r(-bbox.front), "z": _r(bbox.bottom)},
                "max": {"x": _r(bbox.right), "y": _r(-bbox.back), "z": _r(bbox.top)},
            }
        scale = node.getScale()
        info["scale"] = {"x": _r(scale.x, 4), "y": _r(scale.z, 4), "z": _r(scale.y, 4)}
        outside = getattr(node, "isOutsideBuildArea", None)
        if outside is not None:
            info["outside_build_area"] = bool(outside())
        position = node.callDecoration("getActiveExtruderPosition")
        if position is not None:
            try:
                info["extruder"] = int(position)
            except (TypeError, ValueError):
                info["extruder"] = position
        if node.callDecoration("isGroup"):
            info["group"] = True
            info["children"] = len(node.getChildren())
        mesh_type = self._mesh_type(node)
        if mesh_type != "normal":
            info["mesh_type"] = mesh_type
        overrides = self._object_overrides(node)
        if overrides:
            info["per_object_settings"] = sorted(overrides)
        if not brief:
            mesh = node.getMeshData()
            file_name = mesh.getFileName() if mesh is not None and hasattr(mesh, "getFileName") else None
            if file_name:
                info["file"] = file_name
            attached = [self._describe(child, brief=True) for child in self._attachments(node)]
            if attached:
                info["attachments"] = attached
        return info

    @staticmethod
    def _object_overrides(node):
        """Per-object setting overrides {key: raw value}, excluding the mesh-type flags."""
        stack = node.callDecoration("getStack")
        if not stack:
            return {}
        top = stack.getTop()
        result = {}
        for instance in top.findInstances():
            key = instance.definition.key
            if key in MESH_TYPE_KEYS:
                continue
            result[key] = top.getProperty(key, "value")
        return result

    # ============================================================ read-only
    def _tool_get_status(self, args):
        return self._main.run(self._status)

    def _status(self):
        app = self._app()
        self._ensure_hooks()
        status = {
            "cura_version": app.getVersion(),
            "plugin_version": SERVER_VERSION,
            "server_url": self._server_url(),
        }
        stack = self._global_stack(required=False)
        if stack is None:
            status["printer"] = None
        else:
            machine_manager = app.getMachineManager()
            status["printer"] = {
                "id": stack.getId(),
                "name": stack.getName(),
                "definition_id": stack.definition.getId(),
                "definition_name": stack.definition.getName(),
                "build_volume_mm": {
                    "x": stack.getProperty("machine_width", "value"),
                    "y": stack.getProperty("machine_depth", "value"),
                    "z": stack.getProperty("machine_height", "value"),
                },
                "build_plate_shape": stack.getProperty("machine_shape", "value"),
                "origin_at_center": stack.getProperty("machine_center_is_zero", "value"),
                "gcode_flavor": stack.getProperty("machine_gcode_flavor", "value"),
            }
            status["extruders"] = [self._describe_extruder(ext) for ext in stack.extruderList]
            status["active_extruder"] = ExtruderManager.getInstance().activeExtruderIndex
            quality = {
                "quality_type": machine_manager.activeQualityType,
                "name": machine_manager.activeQualityOrQualityChangesName,
                "intent": machine_manager.activeIntentCategory,
                "supported": machine_manager.isActiveQualitySupported,
            }
            # activeQualityLayerHeight skips the user-changes container, so it is the profile's value;
            # report the effective one too, or a user override looks like it isn't applied.
            quality["layer_height"] = stack.getProperty("layer_height", "value")
            try:
                quality["profile_layer_height"] = machine_manager.activeQualityLayerHeight
            except Exception:
                pass
            if stack.qualityChanges.getId() != "empty_quality_changes":
                quality["custom_profile"] = stack.qualityChanges.getName()
            status["quality"] = quality
            changed = len(stack.userChanges.getAllKeys())
            for ext in stack.extruderList:
                changed += len(ext.userChanges.getAllKeys())
            status["user_changed_settings"] = changed
            scripts = [_parse_script_entry(entry)[0] for entry in
                       (stack.getMetaDataEntry(POST_PROCESSING_META) or "").split("\n") if entry]
            if scripts:
                status["post_processing_scripts"] = scripts
            calibration = self._calibration_status()
            if calibration:
                record = calibration["record"]
                status["calibration"] = {"kind": record["kind"], "values": record.get("values"),
                                         "scripts_active": calibration["scripts_active"],
                                         "objects_on_plate": calibration["on_plate"]}
        status["object_count"] = len(self._top_level_nodes())
        status["slice_state"] = STATE_NAMES.get(self._backend_state(), "unknown")
        prefs = app.getPreferences()
        status["auto_slice"] = bool(prefs.getValue("general/auto_slice"))
        status["auto_drop_to_plate"] = bool(prefs.getValue("physics/automatic_drop_down"))
        return status

    @staticmethod
    def _describe_extruder(ext):
        material = ext.material
        info = {
            "position": int(ext.getMetaDataEntry("position", 0)),
            "enabled": bool(ext.isEnabled),
            "material": material.getName(),
            "material_brand": material.getMetaDataEntry("brand"),
            "material_type": material.getMetaDataEntry("material"),
            "material_color": material.getMetaDataEntry("color_code"),
            "nozzle": ext.variant.getName(),
        }
        try:
            info["nozzle_diameter_mm"] = ext.getProperty("machine_nozzle_size", "value")
            info["filament_diameter_mm"] = ext.getProperty("material_diameter", "value")
        except Exception:
            pass
        return info

    def _tool_list_objects(self, args):
        def run():
            self._update_bounds()
            return {"objects": [self._describe(node) for node in self._top_level_nodes()]}
        return self._main.run(run)

    # -------------------------------------------------------------- settings
    def _definition(self, stack, key):
        definitions = stack.definition.findDefinitions(key=key)
        if not definitions:
            raise ToolCallError(
                "Unknown setting key '%s'. Use search_settings to find the right key." % key)
        return definitions[0]

    def _stacks_for(self, stack, key, extruder):
        """Stacks to read/write for a setting, mirroring Cura's settings panel."""
        extruders = stack.extruderList
        if not stack.getProperty(key, "settable_per_extruder") or not extruders:
            return [("global", stack)]
        if extruder == "all":
            return [(str(i), ext) for i, ext in enumerate(extruders)]
        if extruder is None:
            limit = stack.getProperty(key, "limit_to_extruder")
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                limit = -1
            index = limit if 0 <= limit < len(extruders) else ExtruderManager.getInstance().activeExtruderIndex
        else:
            if isinstance(extruder, bool) or not isinstance(extruder, int):
                raise ToolCallError("extruder must be an integer index or \"all\"")
            index = extruder
        if not 0 <= index < len(extruders):
            raise ToolCallError("Extruder %s does not exist; this printer has %d extruder(s)." % (index, len(extruders)))
        return [(str(index), extruders[index])]

    def _setting_info(self, stack, key, extruder):
        definition = self._definition(stack, key)
        info = {
            "key": key,
            "label": definition.label,
            "type": definition.type,
            "unit": definition.unit or None,
            "settable_per_extruder": bool(stack.getProperty(key, "settable_per_extruder")),
        }
        if definition.type == "enum":
            info["options"] = dict(definition.options)
        targets = self._stacks_for(stack, key, extruder)
        per_stack = {}
        for label, target in targets:
            per_stack[label] = {
                "value": target.getProperty(key, "value"),
                "enabled": bool(target.getProperty(key, "enabled")),
                "user_changed": key in target.userChanges.getAllKeys(),
            }
        if len(per_stack) == 1:
            label, data = next(iter(per_stack.items()))
            info.update(data)
            if label != "global":
                info["extruder"] = int(label)
        else:
            info["per_extruder"] = per_stack
        return info

    def _tool_get_settings(self, args):
        keys = args.get("keys")
        extruder = args.get("extruder")
        if keys is not None and (not isinstance(keys, list) or not all(isinstance(k, str) for k in keys)):
            raise ToolCallError("keys must be a list of setting keys")

        def run():
            stack = self._global_stack()
            if not keys:
                changed = []
                stacks = [("global", stack)] + [(str(i), e) for i, e in enumerate(stack.extruderList)]
                for label, target in stacks:
                    for key in sorted(target.userChanges.getAllKeys()):
                        definitions = stack.definition.findDefinitions(key=key)
                        entry = {
                            "key": key,
                            "label": definitions[0].label if definitions else key,
                            "value": target.getProperty(key, "value"),
                            "unit": (definitions[0].unit or None) if definitions else None,
                        }
                        if label != "global":
                            entry["extruder"] = int(label)
                        changed.append(entry)
                return {"user_changed_settings": changed}
            results = []
            for key in keys:
                try:
                    results.append(self._setting_info(stack, key, extruder))
                except ToolCallError as exc:
                    results.append({"key": key, "error": str(exc)})
            return {"settings": results}
        return self._main.run(run)

    def _tool_search_settings(self, args):
        query = str(args.get("query", "")).strip().lower()
        if not query:
            raise ToolCallError("query must not be empty")
        limit = int(args.get("limit", 20))
        include_disabled = bool(args.get("include_disabled", True))
        tokens = query.replace("_", " ").split()

        underscored = "_".join(tokens)
        spaced = " ".join(tokens)

        def score(definition):
            key = definition.key.lower()
            key_words = key.replace("_", " ")
            label = str(definition.label).lower()
            label_words = label.replace("/", " ").replace("-", " ").split()
            description = str(definition.description).lower()
            if key == underscored:
                return 100
            if label == spaced:
                return 95
            if key.startswith(underscored):
                return 80
            if label.startswith(spaced):
                return 75
            if len(tokens) == 1 and (tokens[0] in key_words.split() or tokens[0] in label_words):
                return 70
            if underscored in key:
                return 60
            if spaced in label:
                return 55
            if all(t in key_words for t in tokens):
                return 50
            if all(t in label for t in tokens):
                return 45
            if definition.type == "enum" and any(
                    spaced in str(k).lower() or spaced in str(v).lower() for k, v in dict(definition.options).items()):
                return 40  # e.g. "brim" finds adhesion_type, whose options include Brim
            if spaced in description:
                return 30
            if all(t in description for t in tokens):
                return 20
            hits = sum(1 for t in tokens if t in key_words or t in label)
            return 5 * hits if hits else 0

        def run():
            stack = self._global_stack()
            scored = []
            for definition in stack.definition.findDefinitions():
                if definition.type == "category":
                    continue
                s = score(definition)
                if s:
                    key = definition.key
                    target = self._stacks_for(stack, key, None)[0][1]
                    enabled = bool(target.getProperty(key, "enabled"))
                    # Best score first; among equals, enabled settings and shorter (more general) keys first.
                    scored.append(((-s, not enabled, len(key), key), definition, target, enabled))
            scored.sort(key=lambda item: item[0])
            results = []
            for _order, definition, target, enabled in scored:
                key = definition.key
                if not enabled and not include_disabled:
                    continue
                description = str(definition.description)
                entry = {
                    "key": key,
                    "label": definition.label,
                    "value": target.getProperty(key, "value"),
                    "unit": definition.unit or None,
                    "type": definition.type,
                    "enabled": enabled,
                    "settable_per_extruder": bool(stack.getProperty(key, "settable_per_extruder")),
                    "description": description if len(description) <= 240 else description[:237] + "...",
                }
                if definition.type == "enum":
                    entry["options"] = dict(definition.options)
                results.append(entry)
                if len(results) >= limit:
                    break
            return {"query": query, "results": results, "total_matches": len(scored)}
        return self._main.run(run)

    def _convert_value(self, stack, target, key, definition, raw):
        """Validate and convert a raw JSON value for a setting. Returns (value, warnings)."""
        setting_type = definition.type
        warnings = []

        def as_number(value, integer):
            if isinstance(value, bool):
                raise ToolCallError("%s expects a number, got %r" % (key, value))
            if isinstance(value, str):
                try:
                    value = float(value.strip())
                except ValueError:
                    raise ToolCallError("%s expects a number, got %r" % (key, value))
            if not isinstance(value, (int, float)) or math.isnan(value) or math.isinf(value):
                raise ToolCallError("%s expects a number, got %r" % (key, value))
            if integer:
                if float(value) != int(value):
                    raise ToolCallError("%s expects an integer, got %r" % (key, value))
                return int(value)
            return float(value)

        if setting_type == "float":
            value = as_number(raw, integer=False)
        elif setting_type == "int":
            value = as_number(raw, integer=True)
        elif setting_type == "bool":
            if isinstance(raw, bool):
                value = raw
            elif isinstance(raw, (int, float)) and raw in (0, 1):
                value = bool(raw)
            elif isinstance(raw, str) and raw.strip().lower() in ("true", "false", "1", "0", "yes", "no", "on", "off"):
                value = raw.strip().lower() in ("true", "1", "yes", "on")
            else:
                raise ToolCallError("%s expects true or false, got %r" % (key, raw))
        elif setting_type == "enum":
            options = dict(definition.options)
            text = str(raw)
            if text in options:
                value = text
            else:
                matches = [k for k, label in options.items()
                           if str(label).lower() == text.lower() or k.lower() == text.lower()]
                if not matches:
                    raise ToolCallError("%s must be one of %s, got %r" % (
                        key, ", ".join("%s (%s)" % (k, label) for k, label in options.items()), raw))
                value = matches[0]
        elif setting_type in ("extruder", "optional_extruder"):
            index = as_number(raw, integer=True)
            count = len(stack.extruderList)
            low = -1 if setting_type == "optional_extruder" else 0
            if not low <= index < count:
                raise ToolCallError("%s must be an extruder index between %d and %d" % (key, low, count - 1))
            value = str(index)
        elif setting_type == "[int]":
            items = raw
            if isinstance(raw, str):
                try:
                    items = json.loads(raw)
                except ValueError:
                    raise ToolCallError("%s expects a list of integers like [0, 90]" % key)
            if not isinstance(items, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in items):
                raise ToolCallError("%s expects a list of integers like [0, 90]" % key)
            value = "[" + ", ".join(str(i) for i in items) + "]"
        elif setting_type in ("polygon", "polygons"):
            value = raw if isinstance(raw, str) else json.dumps(raw)
        else:  # str and anything else
            if isinstance(raw, (dict, list)):
                raise ToolCallError("%s expects a text value" % key)
            value = raw if isinstance(raw, str) else str(raw)
            if value.startswith("="):
                raise ToolCallError("%s: values starting with '=' (formulas) are not supported" % key)

        if setting_type in ("float", "int"):
            # Hard limits are checked up front for a clear message; Cura's own validator runs after applying.
            for prop in ("minimum_value", "maximum_value"):
                limit = self._limit(target, key, prop)
                if limit is None:
                    continue
                if (prop == "minimum_value" and value < limit) or (prop == "maximum_value" and value > limit):
                    raise ToolCallError("%s = %s is %s the allowed %s of %s" % (
                        key, value, "below" if prop == "minimum_value" else "above",
                        "minimum" if prop == "minimum_value" else "maximum", _num(limit)))
        return value, warnings

    @staticmethod
    def _limit(target, key, prop):
        limit = target.getProperty(key, prop)
        if limit is None or isinstance(limit, bool):
            return None
        try:
            return float(limit)
        except (TypeError, ValueError):
            return None

    def _validation_message(self, target, key, state_name):
        """Human-readable text for a Cura ValidatorState that isn't Valid."""
        value = target.getProperty(key, "value")
        limits = {
            "MinimumError": ("below the allowed minimum", "minimum_value"),
            "MaximumError": ("above the allowed maximum", "maximum_value"),
            "MinimumWarning": ("below the recommended minimum", "minimum_value_warning"),
            "MaximumWarning": ("above the recommended maximum", "maximum_value_warning"),
        }
        if state_name in limits:
            text, prop = limits[state_name]
            limit = self._limit(target, key, prop)
            return "%s = %s is %s%s" % (key, value, text, "" if limit is None else " of %s" % _num(limit))
        if state_name == "Invalid":
            return "%s = %r is not a valid value" % (key, value)
        return "Cura flags %s = %r (%s)" % (key, value, state_name)

    def _tool_set_settings(self, args):
        settings = args.get("settings")
        if not isinstance(settings, dict) or not settings:
            raise ToolCallError("settings must be a non-empty object mapping setting keys to values")
        extruder = args.get("extruder")

        def run():
            stack = self._global_stack()
            planned = []
            warnings = []
            for key, raw in settings.items():
                definition = self._definition(stack, key)
                if definition.type == "category":
                    raise ToolCallError("%s is a category, not a setting" % key)
                for label, target in self._stacks_for(stack, key, extruder):
                    value, value_warnings = self._convert_value(stack, target, key, definition, raw)
                    warnings.extend(value_warnings)
                    planned.append((key, label, target, value))
                if key.startswith("machine_"):
                    warnings.append("%s is a machine setting; Cura normally changes it in Preferences > Printers > "
                                    "Machine Settings. It was set as a user change for this print." % key)
            previous = []
            for key, _label, target, _value in planned:
                user = target.userChanges
                had = key in user.getAllKeys()
                previous.append((target, key, had, user.getProperty(key, "value") if had else None))
            for key, _label, target, value in planned:
                target.userChanges.setProperty(key, "value", value)

            # Let Cura's own validator judge the result (it knows formulas, error_value, cross-setting limits).
            errors = []
            for key, _label, target, _value in planned:
                state = _state_name(target.getProperty(key, "validationState"))
                if state in ("MinimumError", "MaximumError", "Invalid", "Exception"):
                    errors.append(self._validation_message(target, key, state))
                elif state in ("MinimumWarning", "MaximumWarning"):
                    warnings.append(self._validation_message(target, key, state))
            if errors:
                for target, key, had, old in reversed(previous):
                    if had:
                        target.userChanges.setProperty(key, "value", old)
                    else:
                        target.userChanges.removeInstance(key)
                raise ToolCallError("Nothing was changed. " + " ".join(errors))

            applied = []
            for key, label, target, value in planned:
                effective = target.getProperty(key, "value")
                entry = {"key": key, "value": effective}
                if label != "global":
                    entry["extruder"] = int(label)
                if not target.getProperty(key, "enabled"):
                    warnings.append("%s is currently disabled (greyed out in Cura) so it has no effect with the "
                                    "current settings." % key)
                if str(effective) != str(value) and not (
                        isinstance(effective, (int, float)) and isinstance(value, (int, float))
                        and abs(float(effective) - float(value)) < 1e-9):
                    warnings.append("%s was set to %r but its effective value is %r (another setting or extruder "
                                    "overrides it)." % (key, value, effective))
                applied.append(entry)
            result = {"applied": applied}
            if warnings:
                result["warnings"] = warnings
            return result
        return self._main.run(run)

    def _tool_reset_settings(self, args):
        keys = args.get("keys") or []
        reset_all = bool(args.get("all", False))
        extruder = args.get("extruder")
        if not keys and not reset_all:
            raise ToolCallError("Give keys to reset, or all=true to clear every user change.")

        def run():
            stack = self._global_stack()
            stacks = [("global", stack)] + [(str(i), e) for i, e in enumerate(stack.extruderList)]
            if extruder is not None:
                if extruder == "all":
                    pass
                elif isinstance(extruder, int) and not isinstance(extruder, bool) and 0 <= extruder < len(stack.extruderList):
                    stacks = [("global", stack), (str(extruder), stack.extruderList[extruder])]
                else:
                    raise ToolCallError("extruder must be a valid extruder index or \"all\"")
            removed = []
            for label, target in stacks:
                user_keys = set(target.userChanges.getAllKeys())
                for key in (sorted(user_keys) if reset_all else keys):
                    if key in user_keys:
                        target.userChanges.removeInstance(key)
                        removed.append({"key": key, "stack": label})
            unknown = [k for k in keys if not stack.definition.findDefinitions(key=k)]
            result = {"reset": removed}
            if unknown:
                result["unknown_keys"] = unknown
            if not removed:
                result["note"] = "Nothing to reset: those settings had no user changes."
            return result
        return self._main.run(run)

    # --------------------------------------------------------------- quality
    def _tool_list_quality_profiles(self, args):
        def run():
            from cura.Machines.Models.MachineModelUtils import fetchLayerHeight
            stack = self._global_stack()
            machine_manager = self._app().getMachineManager()
            active_type = machine_manager.activeQualityType
            groups = ContainerTree.getInstance().getCurrentQualityGroups()
            intents = {}
            try:
                for category, quality_type in IntentManager.getInstance().getCurrentAvailableIntents():
                    intents.setdefault(quality_type, set()).add(category)
            except Exception:
                Logger.logException("w", "MCP: could not list intents")
            profiles = []
            for quality_type, group in groups.items():
                try:
                    layer_height = fetchLayerHeight(group)
                except Exception:
                    layer_height = None
                profiles.append({
                    "quality_type": quality_type,
                    "name": group.name,
                    "layer_height_mm": layer_height,
                    "available": bool(group.is_available),
                    "experimental": bool(getattr(group, "is_experimental", False)),
                    "intents": sorted(intents.get(quality_type, set()) | {"default"}),
                    "active": quality_type == active_type,
                })
            profiles.sort(key=lambda p: (p["layer_height_mm"] is None, p["layer_height_mm"] or 0, p["quality_type"]))
            custom = []
            active_custom = None
            if stack.qualityChanges.getId() != "empty_quality_changes":
                active_custom = stack.qualityChanges.getName()
            for group in ContainerTree.getInstance().getCurrentQualityChangesGroups():
                custom.append({
                    "name": group.name,
                    "quality_type": group.quality_type,
                    "intent": getattr(group, "intent_category", None),
                    "available": bool(group.is_available),
                    "active": group.name == active_custom,
                })
            return {
                "active": {"quality_type": active_type, "intent": machine_manager.activeIntentCategory,
                           "custom_profile": active_custom},
                "quality_profiles": profiles,
                "custom_profiles": custom,
            }
        return self._main.run(run)

    def _apply_intent(self, stack, intent_category, quality_type):
        """IntentManager.selectIntent without the keep/discard dialog."""
        registry = self._app().getContainerRegistry()
        machine_node = ContainerTree.getInstance().machines[stack.definition.getId()]
        intent_manager = IntentManager.getInstance()
        old_category = intent_manager.currentIntentCategory
        for ext in stack.extruderList:
            nozzle = ext.variant.getMetaDataEntry("name")
            material = ext.material.getMetaDataEntry("base_file")
            try:
                material_node = machine_node.variants[nozzle].materials[material]
            except KeyError:
                continue
            quality_node = None
            for node in material_node.qualities.values():
                if node.quality_type == quality_type:
                    quality_node = node
            if quality_node is None:
                continue
            intent_id = None
            for node_id, intent_node in quality_node.intents.items():
                if intent_node.intent_category == intent_category:
                    intent_id = node_id
            found = registry.findContainers(id=intent_id) if intent_id else []
            ext.intent = found[0] if found else intent_manager.getDefaultIntent()
        groups = ContainerTree.getInstance().getCurrentQualityGroups()
        self._app().getMachineManager().setQualityGroup(groups[quality_type], no_dialog=True)
        if old_category != intent_category:
            intent_manager.intentCategoryChanged.emit()
            signal = getattr(intent_manager, "intentCategoryChangedSignal", None)
            if signal is not None:
                signal.emit()

    def _tool_set_quality_profile(self, args):
        quality_type = args.get("quality_type")
        intent = args.get("intent")
        custom = args.get("custom_profile")
        keep = bool(args.get("keep_user_changes", True))
        if not (quality_type or intent or custom):
            raise ToolCallError("Give quality_type, intent, or custom_profile.")
        if custom and (quality_type or intent):
            raise ToolCallError("custom_profile can't be combined with quality_type or intent.")

        def run():
            stack = self._global_stack()
            machine_manager = self._app().getMachineManager()
            if custom:
                groups = ContainerTree.getInstance().getCurrentQualityChangesGroups()
                match = [g for g in groups if g.name == custom] or [g for g in groups if g.name.lower() == custom.lower()]
                if not match:
                    raise ToolCallError("No custom profile named %r. Available: %s" % (
                        custom, ", ".join(g.name for g in groups) or "none"))
                if not match[0].is_available:
                    raise ToolCallError("Custom profile %r is not available for the current material/nozzle." % custom)
                machine_manager.setQualityChangesGroup(match[0], no_dialog=True)
            else:
                groups = ContainerTree.getInstance().getCurrentQualityGroups()
                target_type = quality_type or machine_manager.activeQualityType
                if target_type not in groups:
                    raise ToolCallError("Unknown quality_type %r. Available: %s" % (target_type, ", ".join(sorted(groups))))
                if not groups[target_type].is_available:
                    raise ToolCallError("Quality %r is not available for the current material/nozzle." % target_type)
                target_intent = intent or machine_manager.activeIntentCategory or "default"
                if target_intent != "default":
                    available = {(c, q) for c, q in IntentManager.getInstance().getCurrentAvailableIntents()}
                    if (target_intent, target_type) not in available:
                        options = sorted({c for c, q in available if q == target_type} | {"default"})
                        if intent:
                            raise ToolCallError("Intent %r is not available with quality %r. Available: %s" % (
                                target_intent, target_type, ", ".join(options)))
                        target_intent = "default"
                self._apply_intent(stack, target_intent, target_type)
            if not keep:
                for target in [stack] + list(stack.extruderList):
                    target.userChanges.clear()
            return {
                "quality_type": machine_manager.activeQualityType,
                "name": machine_manager.activeQualityOrQualityChangesName,
                "intent": machine_manager.activeIntentCategory,
                "layer_height": stack.getProperty("layer_height", "value"),
                "user_changes_kept": keep,
            }
        return self._main.run(run)

    # -------------------------------------------------------------- printers
    def _tool_list_printers(self, args):
        def run():
            active = self._global_stack(required=False)
            active_id = active.getId() if active is not None else None
            printers = []
            for stack in ContainerRegistry.getInstance().findContainerStacks(type="machine"):
                printers.append({
                    "id": stack.getId(),
                    "name": stack.getName(),
                    "definition": stack.definition.getName() if stack.definition else None,
                    "active": stack.getId() == active_id,
                })
            printers.sort(key=lambda p: p["name"].lower())
            return {"printers": printers}
        return self._main.run(run)

    def _tool_set_active_printer(self, args):
        wanted = str(args.get("printer", "")).strip()
        if not wanted:
            raise ToolCallError("printer must not be empty")

        def run():
            stacks = ContainerRegistry.getInstance().findContainerStacks(type="machine")
            match = [s for s in stacks if s.getId() == wanted] or [s for s in stacks if s.getName() == wanted] \
                or [s for s in stacks if s.getName().lower() == wanted.lower()]
            if not match:
                raise ToolCallError("No printer %r. Available: %s" % (wanted, ", ".join(s.getName() for s in stacks)))
            self._app().getMachineManager().setActiveMachine(match[0].getId())
            stack = self._global_stack()
            return {"active_printer": {"id": stack.getId(), "name": stack.getName(),
                                       "definition": stack.definition.getName()}}
        # Switching rebuilds the material, nozzle and quality models and can take over 30 s in a real Cura.
        return self._main.run(run, timeout=120)

    # ============================================================== changes
    def _tool_load_model(self, args):
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ToolCallError("path must be an absolute file path")
        path = os.path.expanduser(path.strip().strip('"'))
        if not os.path.isabs(path):
            raise ToolCallError("path must be absolute: %s" % path)
        if not os.path.isfile(path):
            raise ToolCallError("File not found: %s" % path)
        timeout = float(args.get("timeout_s", 120))
        target = _norm_path(path)

        def start():
            self._ensure_hooks()
            app = self._app()
            self._global_stack()
            extension = os.path.splitext(path)[1].lower()
            if extension in getattr(app, "_non_sliceable_extensions", []):
                raise ToolCallError("%s files can't be loaded as models (G-code files replace the build plate). "
                                    "Open them in Cura directly." % extension)
            handler = app.getMeshFileHandler()
            if handler.getReaderForFile(path) is None:
                supported = sorted(handler.getSupportedFileTypesRead().keys())
                raise ToolCallError("Cura has no reader for %s files. Supported: %s" % (extension, ", ".join(supported)))
            before = {id(node) for node in self._top_level_nodes()}
            with self._cond:
                seq = self._file_seq
            app.readLocalFile(QUrl.fromLocalFile(path), "open_as_model")
            return before, seq

        before, seq = self._main.run(start)
        finished = self._wait_for(
            lambda: any(s > seq and p == target for s, p in self._file_events), timeout)

        def collect():
            self._update_bounds()
            return [self._describe(node) for node in self._top_level_nodes() if id(node) not in before]

        new_objects = self._main.run(collect)
        if not finished and not new_objects:
            raise ToolCallError(
                "Loading %s did not finish within %.0f s. The file may be invalid, very large, or Cura may be "
                "showing a dialog. Check the Cura window." % (path, timeout))
        result = {"loaded": os.path.basename(path), "objects": new_objects}
        if not finished:
            result["warning"] = "Cura had not reported the load as complete when this result was taken."
        outside = [o["id"] for o in new_objects if o.get("outside_build_area")]
        if outside:
            result["warning_outside_build_area"] = outside
        return result

    def _tool_clear_build_plate(self, args):
        def run():
            count = len(self._top_level_nodes())
            self._app().deleteAll()
            return {"removed_objects": count}
        return self._main.run(run)

    def _tool_delete_object(self, args):
        obj_id = args.get("id")

        def run():
            node = self._find_node(obj_id, allow_attachments=True)
            name = node.getName()
            if Selection.isSelected(node):
                Selection.remove(node)
            RemoveSceneNodeOperation(node).push()
            return {"deleted": {"id": obj_id, "name": name}}
        return self._main.run(run)

    def _tool_move_object(self, args):
        obj_id = args.get("id")
        x, y, z = args.get("x"), args.get("y"), args.get("z")
        relative = bool(args.get("relative", False))
        if x is None and y is None and z is None:
            raise ToolCallError("Give at least one of x, y, z.")

        def run():
            node = self._find_node(obj_id, allow_attachments=True)
            is_attachment = node.getParent() is not self._app().getController().getScene().getRoot()
            bbox = node.getBoundingBox()
            if bbox is None:
                raise ToolCallError("Object %s has no bounding box yet; try again." % obj_id)
            if relative:
                delta = Vector(x or 0.0, z or 0.0, -(y or 0.0))
            else:
                center = bbox.center
                delta = Vector(
                    (x - center.x) if x is not None else 0.0,
                    (z - bbox.bottom) if z is not None else 0.0,
                    (-y - center.z) if y is not None else 0.0,
                )
            TranslateOperation(node, delta).push()
            self._update_bounds()
            target_z = (bbox.bottom + (z or 0.0)) if relative else z
            lifted = bool(not is_attachment and target_z and target_z > 1e-3
                          and self._app().getPreferences().getValue("physics/automatic_drop_down"))
            return self._describe(node), lifted

        described, lifted = self._main.run(run)
        result = {"object": described}
        if lifted:
            # Cura's PlatformPhysics drops objects inside the build volume ~100 ms after a scene change.
            time.sleep(0.5)
            result["object"] = self._main.run(lambda: self._describe(self._find_node(obj_id)))
            if result["object"].get("position", {}).get("z", 0) < 1e-3:
                result["note"] = ("Cura dropped the object back onto the plate because its 'Automatically drop "
                                  "models to the build plate' preference is on.")
        return result

    def _tool_rotate_object(self, args):
        obj_id = args.get("id")
        angles = [(axis, args.get(axis)) for axis in ("x", "y", "z") if args.get(axis)]
        drop = bool(args.get("drop_to_plate", True))
        if not angles:
            raise ToolCallError("Give at least one non-zero angle (x, y or z, in degrees).")

        def run():
            node = self._find_node(obj_id)
            bbox = node.getBoundingBox()
            operation = GroupedOperation()  # one Ctrl+Z undoes the whole call
            for axis, degrees in angles:
                rotation = Quaternion.fromAngleAxis(math.radians(float(degrees)), ROTATION_AXES[axis])
                operation.addOperation(RotateOperation(node, rotation, rotate_around_point=node.getPosition()))
            if bbox is not None:
                operation.addOperation(_RecenterOperation(node, bbox.center, drop=drop))  # rotate in place
            operation.push()
            self._update_bounds()
            return {"object": self._describe(node)}
        return self._main.run(run)

    def _tool_scale_object(self, args):
        obj_id = args.get("id")
        factor, scale, size = args.get("factor"), args.get("scale"), args.get("size")
        uniform = bool(args.get("uniform", True))
        given = [name for name, value in (("factor", factor), ("scale", scale), ("size", size)) if value]
        if len(given) != 1:
            raise ToolCallError("Give exactly one of factor, scale or size.")

        def positive(value, name):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 or math.isinf(value):
                raise ToolCallError("%s must be a positive number" % name)
            return float(value)

        def run():
            node = self._find_node(obj_id)
            original_bbox = node.getBoundingBox()
            current = node.getScale()
            sign = lambda v: -1.0 if v < 0 else 1.0  # noqa: E731 - keep mirroring
            if factor:
                f = positive(factor, "factor")
                new = Vector(f * sign(current.x), f * sign(current.y), f * sign(current.z))
            elif scale:
                sx = positive(scale["x"], "scale.x") * sign(current.x) if "x" in scale else current.x
                sy = positive(scale["y"], "scale.y") * sign(current.z) if "y" in scale else current.z
                sz = positive(scale["z"], "scale.z") * sign(current.y) if "z" in scale else current.y
                new = Vector(sx, sz, sy)
            else:
                bbox = node.getBoundingBox()
                if bbox is None:
                    raise ToolCallError("Object %s has no bounding box yet; try again." % obj_id)
                extents = {"x": bbox.width, "y": bbox.depth, "z": bbox.height}
                ratios = {}
                for axis in ("x", "y", "z"):
                    if axis in size:
                        if extents[axis] <= 0:
                            raise ToolCallError("Object has zero size along %s" % axis)
                        ratios[axis] = positive(size[axis], "size." + axis) / extents[axis]
                if not ratios:
                    raise ToolCallError("size needs at least one of x, y, z")
                if uniform:
                    r = ratios[next(a for a in ("x", "y", "z") if a in ratios)]
                    ratios = {"x": r, "y": r, "z": r}
                new = Vector(current.x * ratios.get("x", 1.0), current.y * ratios.get("z", 1.0),
                             current.z * ratios.get("y", 1.0))
            operation = GroupedOperation()  # one Ctrl+Z undoes the whole call
            operation.addOperation(ScaleOperation(node, new, set_scale=True))
            # setScale in world space also scales the node's position; keep the object where it was.
            center = original_bbox.center if original_bbox is not None else node.getPosition()
            operation.addOperation(_RecenterOperation(node, center, drop=True))
            operation.push()
            self._update_bounds()
            return {"object": self._describe(node)}
        return self._main.run(run)

    def _tool_arrange_all(self, args):
        def run():
            self._app().arrangeAll()
            self._update_bounds()
            return {"objects": [self._describe(node) for node in self._top_level_nodes()]}
        return self._main.run(run, timeout=120)

    # ===================================================== undo / redo
    def _undo_redo(self, args, redo):
        steps = int(args.get("steps", 1))

        def run():
            stack = self._app().getOperationStack()
            done = 0
            for _ in range(steps):
                if not (stack.canRedo() if redo else stack.canUndo()):
                    break
                stack.redo() if redo else stack.undo()
                done += 1
            self._update_bounds()
            result = {"redone" if redo else "undone": done,
                      "objects": [self._describe(node) for node in self._top_level_nodes()]}
            if done < steps:
                result["note"] = "Nothing more to %s." % ("redo" if redo else "undo")
            return result
        return self._main.run(run)

    def _tool_undo(self, args):
        return self._undo_redo(args, redo=False)

    def _tool_redo(self, args):
        return self._undo_redo(args, redo=True)

    # ============================================== materials and nozzles
    def _extruder(self, stack, extruder):
        extruders = stack.extruderList
        if extruder is None:
            index = ExtruderManager.getInstance().activeExtruderIndex
        elif isinstance(extruder, bool) or not isinstance(extruder, int):
            raise ToolCallError("extruder must be an integer index")
        else:
            index = extruder
        if not 0 <= index < len(extruders):
            raise ToolCallError("Extruder %s does not exist; this printer has %d extruder(s)." % (index, len(extruders)))
        return index, extruders[index]

    def _machine_node(self, stack):
        try:
            return ContainerTree.getInstance().machines[stack.definition.getId()]
        except KeyError:
            raise ToolCallError("Cura has not finished loading the profiles for this printer; try again shortly.")

    def _materials_for(self, stack, ext):
        """[(base_file, MaterialNode, metadata)] Cura offers for this extruder's nozzle and filament diameter."""
        variant_node = self._machine_node(stack).variants.get(ext.variant.getName())
        if variant_node is None:
            raise ToolCallError("No material list for nozzle %r." % ext.variant.getName())
        try:
            diameter = int(round(float(ext.getApproximateMaterialDiameter())))
        except Exception:
            diameter = None
        registry = ContainerRegistry.getInstance()
        result = []
        for base_file, node in variant_node.materials.items():
            if base_file == "empty_material":
                continue
            found = registry.findInstanceContainersMetadata(id=node.container_id)
            if not found:
                continue
            meta = found[0]
            try:
                if diameter is not None and int(round(float(meta.get("approximate_diameter", diameter)))) != diameter:
                    continue
            except (TypeError, ValueError):
                pass
            result.append((base_file, node, meta))
        return result

    @staticmethod
    def _material_info(base_file, meta, active_base_file):
        info = {
            "id": base_file,
            "name": meta.get("name", base_file),
            "brand": meta.get("brand"),
            "type": meta.get("material"),
            "color": meta.get("color_name"),
        }
        if base_file == active_base_file:
            info["active"] = True
        return info

    def _tool_list_materials(self, args):
        query = str(args.get("query") or "").lower().split()
        brand = str(args.get("brand") or "").lower()
        mat_type = str(args.get("type") or "").lower()
        limit = int(args.get("limit", 40))

        def run():
            stack = self._global_stack()
            index, ext = self._extruder(stack, args.get("extruder"))
            active = ext.material.getMetaDataEntry("base_file")
            matches = []
            for base_file, _node, meta in self._materials_for(stack, ext):
                haystack = " ".join(str(meta.get(k, "")) for k in ("name", "brand", "material", "color_name")).lower()
                haystack += " " + base_file.lower()
                if brand and brand != str(meta.get("brand", "")).lower():
                    continue
                if mat_type and mat_type != str(meta.get("material", "")).lower():
                    continue
                if query and not all(token in haystack for token in query):
                    continue
                matches.append(self._material_info(base_file, meta, active))
            matches.sort(key=lambda m: (not m.get("active", False), str(m["brand"]).lower(), str(m["name"]).lower()))
            machine_node = self._machine_node(stack)
            return {
                "extruder": index,
                "nozzle": ext.variant.getName(),
                "available_nozzles": sorted(machine_node.variants) if machine_node.has_variants else [],
                "active_material": {"id": active, "name": ext.material.getName()},
                "materials": matches[:limit],
                "total_matches": len(matches),
            }
        return self._main.run(run)

    def _apply_without_dialog(self, apply_private, apply_public):
        """Run MachineManager's internals like its public setters, minus the keep/discard dialog."""
        machine_manager = self._app().getMachineManager()
        try:
            signals = machine_manager._getContainerChangedSignals()
        except AttributeError:
            signals = None
        if signals is None:
            apply_public(machine_manager)
            return
        machine_manager.blurSettings.emit()
        with postponeSignals(*signals, compress=CompressTechnique.CompressPerParameterValue):
            apply_private(machine_manager)

    def _quality_summary(self, stack):
        machine_manager = self._app().getMachineManager()
        return {"quality_type": machine_manager.activeQualityType,
                "name": machine_manager.activeQualityOrQualityChangesName,
                "supported": machine_manager.isActiveQualitySupported,
                "layer_height": stack.getProperty("layer_height", "value")}

    def _tool_set_material(self, args):
        wanted = str(args.get("material", "")).strip()
        if not wanted:
            raise ToolCallError("material must not be empty")

        def run():
            stack = self._global_stack()
            index, ext = self._extruder(stack, args.get("extruder"))
            candidates = self._materials_for(stack, ext)
            low = wanted.lower()
            match = [c for c in candidates if c[0] == wanted or c[1].container_id == wanted]
            if not match:
                match = [c for c in candidates if str(c[2].get("name", "")).lower() == low
                         or ("%s %s" % (c[2].get("brand", ""), c[2].get("name", ""))).lower() == low]
            if not match:
                tokens = low.split()
                match = [c for c in candidates if all(
                    t in " ".join([c[0], str(c[2].get("name", "")), str(c[2].get("brand", ""))]).lower()
                    for t in tokens)]
            if not match:
                raise ToolCallError("No material matching %r for nozzle %s. Use list_materials to see the options."
                                    % (wanted, ext.variant.getName()))
            if len(match) > 1:
                names = ["%s (%s %s)" % (c[0], c[2].get("brand", ""), c[2].get("name", "")) for c in match[:10]]
                raise ToolCallError("%r matches %d materials; use one of these ids: %s" % (
                    wanted, len(match), ", ".join(names)))
            base_file, node, meta = match[0]
            position = str(index)

            def private(mm):
                mm._setMaterial(position, node)
                mm._updateQualityWithMaterial()

            self._apply_without_dialog(private, lambda mm: mm.setMaterial(position, node))
            return {
                "extruder": index,
                "material": self._material_info(base_file, meta, ext.material.getMetaDataEntry("base_file")),
                "quality": self._quality_summary(stack),
            }
        return self._main.run(run)

    def _tool_set_nozzle(self, args):
        wanted = str(args.get("nozzle", "")).strip()
        if not wanted:
            raise ToolCallError("nozzle must not be empty")

        def run():
            stack = self._global_stack()
            index, ext = self._extruder(stack, args.get("extruder"))
            machine_node = self._machine_node(stack)
            if not machine_node.has_variants:
                raise ToolCallError("This printer has no selectable nozzles in Cura.")
            names = sorted(machine_node.variants)
            match = [n for n in names if n.lower() == wanted.lower()] or \
                [n for n in names if wanted.lower().replace("mm", "").strip() in n.lower()]
            if len(match) != 1:
                raise ToolCallError("%s nozzle %r. Available: %s" % (
                    "Ambiguous" if match else "Unknown", wanted, ", ".join(names)))
            variant_node = machine_node.variants[match[0]]
            position = str(index)

            def private(mm):
                mm._setVariantNode(position, variant_node)
                mm.updateMaterialWithVariant(position)
                mm._updateQualityWithMaterial()

            self._apply_without_dialog(private, lambda mm: mm.setVariant(position, variant_node))
            return {
                "extruder": index,
                "nozzle": ext.variant.getName(),
                "material": {"id": ext.material.getMetaDataEntry("base_file"), "name": ext.material.getName()},
                "quality": self._quality_summary(stack),
            }
        return self._main.run(run)

    # ================================================= per-object settings
    @staticmethod
    def _add_instance(stack, top, key, value, reset_state=False):
        """Create a SettingInstance in a per-object container, like Cura's Per Model Settings panel."""
        definition = stack.getSettingDefinition(key)
        if definition is None:
            raise ToolCallError("Cura has no definition for setting %s." % key)
        instance = SettingInstance(definition, top)
        instance.setProperty("value", value)
        if reset_state:
            instance.resetState()  # not shown as a user change
        top.addInstance(instance)

    def _object_stack(self, node):
        stack = node.callDecoration("getStack")
        if not stack:
            node.addDecorator(SettingOverrideDecorator())
            stack = node.callDecoration("getStack")
        return stack, stack.getTop()

    def _set_mesh_type(self, node, mesh_type):
        """PerObjectSettingsTool.setMeshType for a given node."""
        old = self._mesh_type(node)
        if old == mesh_type:
            return False
        stack, top = self._object_stack(node)
        for key in MESH_TYPE_KEYS:
            if key != mesh_type:
                if top.getInstance(key) is not None:
                    top.removeInstance(key)
            elif not (top.getInstance(key) is not None and top.getProperty(key, "value")):
                self._add_instance(stack, top, key, True, reset_state=True)
        for key, value in INFILL_MESH_DEFAULTS.items():
            if mesh_type == "infill_mesh":
                if top.getInstance(key) is None:
                    self._add_instance(stack, top, key, value, reset_state=True)
            elif old == "infill_mesh" and top.getInstance(key) is not None:
                top.removeInstance(key)
        return True

    def _object_settings(self, node):
        stack = self._global_stack()
        info = {"id": node._mcp_id, "name": node.getName(), "mesh_type": self._mesh_type(node)}
        position = node.callDecoration("getActiveExtruderPosition")
        if position is not None:
            try:
                info["extruder"] = int(position)
            except (TypeError, ValueError):
                info["extruder"] = position
        overrides = {}
        for key, raw in sorted(self._object_overrides(node).items()):
            definitions = stack.definition.findDefinitions(key=key)
            entry = {"value": raw if not callable(raw) else str(raw)}
            object_stack = node.callDecoration("getStack")
            if object_stack is not None:
                entry["effective"] = object_stack.getProperty(key, "value")
            if definitions:
                entry["label"] = definitions[0].label
                if definitions[0].unit:
                    entry["unit"] = definitions[0].unit
            overrides[key] = entry
        info["overrides"] = overrides
        attached = [self._describe(child, brief=True) for child in self._attachments(node)]
        if attached:
            info["attachments"] = attached
        return info

    def _tool_get_object_settings(self, args):
        obj_id = args.get("id")
        return self._main.run(lambda: self._object_settings(self._find_node(obj_id, allow_attachments=True)))

    def _tool_set_object_settings(self, args):
        obj_id = args.get("id")
        settings = args.get("settings") or {}
        mesh_type = args.get("mesh_type")
        extruder = args.get("extruder")
        reset = args.get("reset")
        if not isinstance(settings, dict):
            raise ToolCallError("settings must be an object mapping setting keys to values")
        if not (settings or mesh_type or extruder is not None or reset):
            raise ToolCallError("Give settings, mesh_type, extruder or reset.")
        if mesh_type is not None and mesh_type not in ["normal"] + MESH_TYPE_KEYS:
            raise ToolCallError("mesh_type must be one of normal, %s" % ", ".join(MESH_TYPE_KEYS))
        if reset is not None and reset != "all" and not (isinstance(reset, list) and all(isinstance(k, str) for k in reset)):
            raise ToolCallError("reset must be a list of setting keys or \"all\"")

        def run():
            stack = self._global_stack()
            node = self._find_node(obj_id, allow_attachments=True)
            object_stack, top = self._object_stack(node)
            warnings = []

            # Validate everything before changing anything.
            ext_index = None
            if extruder is not None:
                ext_index, _ext = self._extruder(stack, extruder)
            planned = []
            for key, raw in settings.items():
                if key in MESH_TYPE_KEYS:
                    raise ToolCallError("Use mesh_type=%r instead of setting %s directly." % (key, key))
                definition = self._definition(stack, key)
                if definition.type == "category":
                    raise ToolCallError("%s is a category, not a setting" % key)
                if stack.getProperty(key, "settable_per_mesh") is False:
                    raise ToolCallError("%s can't be set per object in Cura; use set_settings to change it for the "
                                        "whole print." % key)
                value, value_warnings = self._convert_value(stack, object_stack, key, definition, raw)
                warnings.extend(value_warnings)
                planned.append((key, value))

            if reset == "all":
                for key in list(self._object_overrides(node)):
                    top.removeInstance(key)
            elif reset:
                for key in reset:
                    if top.getInstance(key) is not None and key not in MESH_TYPE_KEYS:
                        top.removeInstance(key)
            if mesh_type is not None:
                self._set_mesh_type(node, mesh_type)
            if ext_index is not None:
                node.callDecoration("setActiveExtruder", stack.extruderList[ext_index].getId())

            previous = [(key, top.getInstance(key) is not None, top.getProperty(key, "value")) for key, _v in planned]
            for key, value in planned:
                if top.getInstance(key) is None:
                    self._add_instance(object_stack, top, key, value)
                else:
                    top.setProperty(key, "value", value)
            errors = []
            for key, _value in planned:
                state = _state_name(object_stack.getProperty(key, "validationState"))
                if state in ("MinimumError", "MaximumError", "Invalid", "Exception"):
                    errors.append(self._validation_message(object_stack, key, state))
                elif state in ("MinimumWarning", "MaximumWarning"):
                    warnings.append(self._validation_message(object_stack, key, state))
            if errors:
                for key, had, old in reversed(previous):
                    if had:
                        top.setProperty(key, "value", old)
                    else:
                        top.removeInstance(key)
                raise ToolCallError("The setting values were not changed. " + " ".join(errors))
            for key, _value in planned:
                if not object_stack.getProperty(key, "enabled"):
                    warnings.append("%s is currently disabled for this object, so it has no effect." % key)

            self._app().getController().getScene().sceneChanged.emit(node)
            self._update_bounds()
            result = self._object_settings(node)
            if warnings:
                result["warnings"] = warnings
            return result
        return self._main.run(run)

    @staticmethod
    def _box_mesh(width, height, depth):
        """Box mesh centred on the origin with per-face normals (scene axes), like SupportEraser._createCube."""
        x, y, z = width / 2.0, height / 2.0, depth / 2.0
        verts = [
            [-x, -y, z], [-x, y, z], [x, y, z], [x, -y, z],
            [-x, y, -z], [-x, -y, -z], [x, -y, -z], [x, y, -z],
            [x, -y, -z], [-x, -y, -z], [-x, -y, z], [x, -y, z],
            [-x, y, -z], [x, y, -z], [x, y, z], [-x, y, z],
            [-x, -y, z], [-x, -y, -z], [-x, y, -z], [-x, y, z],
            [x, -y, -z], [x, -y, z], [x, y, z], [x, y, -z],
        ]
        indices = []
        for i in range(0, 24, 4):
            indices.append([i, i + 2, i + 1])
            indices.append([i, i + 3, i + 2])
        try:
            import numpy
            verts = numpy.asarray(verts, dtype=numpy.float32)
            indices = numpy.asarray(indices, dtype=numpy.int32)
        except ImportError:  # only in the offline tests; Cura always ships numpy
            pass
        mesh = MeshBuilder()
        mesh.setVertices(verts)
        mesh.setIndices(indices)
        mesh.calculateNormals()
        return mesh

    def _tool_add_support_blocker(self, args):
        obj_id = args.get("id")
        size = args.get("size", 10)
        if isinstance(size, dict):
            dims = [size.get(axis, 10) for axis in ("x", "y", "z")]
        else:
            dims = [size] * 3
        for value in dims:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ToolCallError("size must be a positive number or {x, y, z} of positive numbers")
        sx, sy, sz = (float(v) for v in dims)

        def run():
            app = self._app()
            parent = self._find_node(obj_id)
            bbox = parent.getBoundingBox()
            if bbox is None:
                raise ToolCallError("Object %s has no bounding box yet; try again." % obj_id)
            cx = float(args["x"]) if args.get("x") is not None else bbox.center.x
            cy = float(args["y"]) if args.get("y") is not None else -bbox.center.z
            bottom = float(args["z"]) if args.get("z") is not None else 0.0

            node = CuraSceneNode()
            node.setName("Support blocker")
            node.setSelectable(True)
            node.setCalculateBoundingBox(True)
            node.setMeshData(self._box_mesh(sx, sz, sy).build())  # scene: width=x, height=printer z, depth=printer y
            node.calculateBoundingBoxMesh()
            node.addDecorator(BuildPlateDecorator(app.getMultiBuildPlateModel().activeBuildPlate))
            node.addDecorator(SliceableObjectDecorator())
            stack, top = self._object_stack(node)
            self._add_instance(stack, top, "anti_overhang_mesh", True, reset_state=True)

            root = app.getController().getScene().getRoot()
            operation = GroupedOperation()  # one Ctrl+Z removes it again
            operation.addOperation(AddSceneNodeOperation(node, root))
            operation.addOperation(SetParentOperation(node, parent))
            operation.addOperation(TranslateOperation(node, Vector(cx, bottom + sz / 2.0, -cy), set_position=True))
            operation.push()
            app.getController().getScene().sceneChanged.emit(node)
            self._top_level_nodes()  # assigns the blocker an id
            result = {"object_id": obj_id, "blocker": self._describe(node, brief=True)}
            overlaps = (cx + sx / 2 > bbox.left and cx - sx / 2 < bbox.right and
                        -cy + sy / 2 > bbox.back and -cy - sy / 2 < bbox.front and
                        bottom < bbox.top and bottom + sz > bbox.bottom)
            if not overlaps:
                result["warning"] = ("The blocker doesn't overlap object %s, so it won't block any of its support."
                                     % obj_id)
            return result
        return self._main.run(run)

    # ==================================================== printer devices
    # Everything goes through Cura's output devices, so the printer plugin (e.g. OctoPrint Connection)
    # handles connections and authentication. Credentials such as the OctoPrint API key are never read.

    def _printer_devices(self):
        manager = self._app().getOutputDeviceManager()
        return [d for d in manager.getOutputDevices() if isinstance(d, PrinterOutputDevice)]

    @staticmethod
    def _is_octoprint(device):
        return "octoprint" in type(device).__name__.lower()

    @staticmethod
    def _is_moonraker_plugin(device):
        """A device of the Klipper/Moonraker Connection plugin, which talks to Moonraker's own API. It only uploads:
        it keeps no connection (Cura shows it as closed) and never fills in temperatures or the job."""
        return type(device).__name__ == "MoonrakerOutputDevice"

    def _is_job_device(self, device):
        """A connection whose job we can read and control: OctoPrint (or Moonraker behind it) or the Moonraker plugin."""
        return self._is_octoprint(device) or self._is_moonraker_plugin(device)

    @staticmethod
    def _connection_state(device):
        state = getattr(device, "connectionState", None)
        try:
            return ConnectionState(int(state)).name.lower()
        except (TypeError, ValueError):
            return str(state)

    @staticmethod
    def _describe_printer_model(printer):
        info = {"name": printer.name, "state": printer.state or "unknown"}
        info["bed_c"] = {"actual": _r(printer.bedTemperature, 1), "target": _r(printer.targetBedTemperature, 1)}
        info["hotends_c"] = [{"extruder": index, "actual": _r(ext.hotendTemperature, 1),
                              "target": _r(ext.targetHotendTemperature, 1)}
                             for index, ext in enumerate(printer.extruders)]
        job = printer.activePrintJob
        if job is not None:
            elapsed, total = int(job.timeElapsed), int(job.timeTotal)
            info["job"] = {
                "name": job.name,
                "state": job.state,
                "progress_pct": _r(job.progress * 100, 1),
                "elapsed": _format_duration(elapsed),
                "remaining": _format_duration(max(total - elapsed, 0)),
                "elapsed_s": elapsed,
                "total_s": total,
            }
        return info

    def _describe_device(self, device):
        info = {
            "id": device.getId(),
            "name": device.getName(),
            "type": "octoprint" if self._is_octoprint(device) else
                    "moonraker" if self._is_moonraker_plugin(device) else type(device).__name__,
            "connection": self._connection_state(device),
        }
        text = getattr(device, "connectionText", None)
        if text:
            info["connection_text"] = text
        address = getattr(device, "address", None)
        if address:
            info["address"] = address
        if self._is_octoprint(device):
            octo = {}
            for key, attr in (("version", "octoPrintVersion"), ("printer_profile", "printerName")):
                value = getattr(device, attr, None)
                if value:
                    octo[key] = value
            # Read the plugin's per-printer options where it reads them when a job is sent. The device's
            # _upload_options only hold them after a send, so reading those first reported a stale default.
            octo["starts_print_after_upload"] = self._octoprint_auto_print()
            octo["connects_printer_automatically"] = self._octoprint_flag("octoprint_auto_connect", False)
            confirm = getattr(device, "confirmUploadOptions", None)
            if confirm is not None:
                octo["asks_for_upload_options"] = bool(confirm)
            if self._moonraker_known.get((device.getId(), getattr(device, "_base_url", None))):
                octo["server"] = "moonraker"  # Klipper; progress and job control use Moonraker's own API
            info["octoprint"] = octo
        if self._is_moonraker_plugin(device):
            # The plugin's upload options (never its key). It keeps no connection, so Cura's state means nothing.
            info["connection"] = "not kept (the Moonraker plugin connects only to upload)"
            moon = {"starts_print_after_upload": bool(getattr(device, "_uploadStartPrintJob", False)),
                    "asks_for_upload_options": bool(getattr(device, "_uploadDialog", True))}
            if getattr(device, "_uploadPath", ""):
                moon["upload_folder"] = device._uploadPath
            info["moonraker"] = moon
        info["printers"] = [self._describe_printer_model(p) for p in (device.printers or [])]
        return info

    def _octoprint_flag(self, key, default):
        """A boolean option the OctoPrint plugin stores in the printer's metadata (never credentials)."""
        stack = self._global_stack(required=False)
        value = stack.getMetaDataEntry(key, default) if stack is not None else default
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "on")
        return bool(value)

    def _octoprint_auto_print(self):
        # UploadOptions.configure: parseBool(getMetaDataEntry("octoprint_auto_print", True))
        return self._octoprint_flag("octoprint_auto_print", True)

    def _active_job(self, wanted):
        """(device, printer, job) for the print job pause/resume/cancel act on."""
        devices = self._printer_devices()
        if wanted:
            devices = [d for d in devices if d.getId() == wanted]
            if not devices:
                raise ToolCallError("No printer device %r." % wanted)
        for device in devices:
            printer = device.activePrinter
            if printer is not None and printer.activePrintJob is not None:
                return device, printer, printer.activePrintJob
        raise ToolCallError("No print job is running on %s." % (
            ", ".join(d.getName() for d in self._printer_devices()) or "any connected printer"))

    def _control_print(self, args, state, allowed_states, verb):
        wanted = args.get("device")
        moonraker = self._moonraker_target(wanted, verb)
        if moonraker:
            return self._moonraker_control(moonraker, verb)

        def run():
            device, printer, job = self._active_job(wanted)
            if job.state not in allowed_states:
                raise ToolCallError("Can't %s: the job %r is %s." % (verb, job.name, job.state))
            job.setState(state)  # same call as Cura's Monitor buttons; the device's controller does the rest
            return device

        device = self._main.run(run)
        time.sleep(1.0)  # give the connection a moment to report the new state
        return {"action": verb, "printer": self._main.run(lambda: self._describe_device(device))}

    def _moonraker_target(self, wanted, verb):
        """The id of the Moonraker connection pause/resume/cancel should act on, or None for the OctoPrint path.

        Moonraker accepts OctoPrint's job commands without acting on them, so a connection whose kind can't be
        told is an error rather than a guess.
        """
        def candidates():
            devices = [d for d in self._printer_devices() if self._is_job_device(d)]
            if wanted:
                if not any(d.getId() == wanted for d in self._printer_devices()):
                    raise ToolCallError("No printer device %r." % wanted)
                devices = [d for d in devices if d.getId() == wanted]
            return [(d.getId(), d.activePrinter is not None and d.activePrinter.activePrintJob is not None)
                    for d in devices]

        found = self._main.run(candidates)
        moonraker, others_busy = [], False
        for device_id, cura_job in found:
            kind = self._moonraker(device_id)
            if kind is None:
                raise ToolCallError("Couldn't reach %s to check whether it's OctoPrint or Moonraker, so nothing was "
                                    "sent. Check the connection and try again." % device_id)
            if kind:
                moonraker.append(device_id)
            elif cura_job:
                others_busy = True
        if not moonraker:
            return None
        if wanted:
            return moonraker[0]
        allowed = MOONRAKER_CONTROL[verb][1]
        busy = [i for i in moonraker
                if self._moonraker_job(self._octoprint_api(i, MOONRAKER_JOB_QUERY, 10.0, native=True))["public"]
                .get("state") in allowed]
        if len(busy) + (1 if others_busy else 0) > 1:
            raise ToolCallError("More than one printer could %s. Name it with device (see get_printer_status)." % verb)
        if busy:
            return busy[0]
        return None if others_busy else moonraker[0]  # the Moonraker check below explains why nothing can be done

    def _moonraker_control(self, device_id, verb):
        """Pause, resume or cancel through Moonraker's own API, then check that the printer's state changed."""
        endpoint, allowed, done = MOONRAKER_CONTROL[verb]
        query = lambda: self._moonraker_job(self._octoprint_api(device_id, MOONRAKER_JOB_QUERY, 10.0, native=True))
        before = query()
        state, name = before["public"].get("state"), before["name"]
        if state not in allowed:
            raise ToolCallError("Can't %s: the printer is %s%s." % (
                verb, state or "in an unknown state", " (file %s)" % name if name else ""))
        result = {"action": verb, "device": device_id, "file": name, "state_before": state}
        try:
            # Moonraker answers once Klipper has run the PAUSE/RESUME/CANCEL_PRINT macro, which can take a while.
            self._octoprint_api(device_id, endpoint, 60.0, native=True, method="POST")
        except _ApiError as exc:
            raise ToolCallError("Moonraker refused to %s the print: %s" % (verb, exc))
        except ToolCallError as exc:
            result["note"] = "%s The printer may still be acting on it." % exc
        now, deadline = state, time.time() + MOONRAKER_CONFIRM_S
        while True:
            try:
                now = query()["public"].get("state")
            except ToolCallError:
                pass
            if now in done or time.time() >= deadline:
                break
            time.sleep(1.0)
        result["state_now"] = now
        result["confirmed"] = now in done
        if not result["confirmed"]:
            result["warning"] = ("The printer still reports %r, not %s. Check it (get_print_progress or the printer's "
                                 "screen) before trying again." % (now, " or ".join(repr(d) for d in done)))
        result["printer"] = self._main.run(
            lambda: self._describe_device(next(d for d in self._printer_devices() if d.getId() == device_id)))
        return result

    def _tool_pause_print(self, args):
        return self._control_print(args, "pause", ("printing",), "pause")

    def _tool_resume_print(self, args):
        return self._control_print(args, "print", ("paused", "pausing"), "resume")

    def _tool_cancel_print(self, args):
        if args.get("confirm") is not True:
            raise ToolCallError("cancel_print aborts the running print and can't be undone. Ask the user, then "
                                "call it again with confirm=true.")
        return self._control_print(args, "abort", ("printing", "paused", "pausing", "pre_print", "resuming"),
                                   "cancel")

    def _tool_get_printer_status(self, args):
        ids = self._main.run(lambda: [d.getId() for d in self._printer_devices() if self._is_job_device(d)])
        live = {}
        for device_id in ids:
            # Remembered per connection, so this asks each server once. Cura's view of a Moonraker printer is
            # empty or missing (no job; with the Moonraker plugin no temperatures either), so ask Klipper.
            if self._moonraker(device_id, 3.0):
                try:
                    live[device_id] = self._moonraker_job(
                        self._octoprint_api(device_id, MOONRAKER_JOB_QUERY, 4.0, native=True))
                except ToolCallError as exc:
                    live[device_id] = {"error": str(exc)}

        def run():
            devices = [self._describe_device(d) for d in self._printer_devices()]
            for info in devices:
                job = live.get(info["id"])
                if job is not None:
                    self._merge_klipper_status(info, job)
            result = {"devices": devices}
            if not devices:
                result["note"] = ("Cura has no printer connection for the active printer. For OctoPrint, install the "
                                  "'OctoPrint Connection' plugin from the Marketplace and link the printer under "
                                  "Preferences > Printers > Connect OctoPrint.")
            return result
        return self._main.run(run)

    @staticmethod
    def _merge_klipper_status(info, job):
        """Put Klipper's state, temperatures and job into a get_printer_status device entry."""
        moon = info.setdefault("moonraker", {})
        if "error" in job:
            moon["note"] = "Couldn't read the printer from Moonraker: %s" % job["error"]
            return
        live = job["live"]
        if "klipper" in live:
            moon["klipper"] = live["klipper"]
            if "klipper_message" in live:
                moon["klipper_message"] = live["klipper_message"]
        moon["job"] = job["public"]
        for printer in info.get("printers") or []:
            printer.pop("job", None)
            printer["state"] = job["public"].get("state") or printer.get("state")
            if "bed_c" in live:
                printer["bed_c"] = live["bed_c"]
            if "hotend_c" in live:
                printer["hotends_c"] = [dict(extruder=0, **live["hotend_c"])]
            break  # Moonraker drives one printer

    def _tool_send_to_printer(self, args):
        if args.get("confirm") is not True:
            raise ToolCallError("send_to_printer starts a real print. Ask the user to confirm, then call it again "
                                "with confirm=true.")
        calibration = self._main.run(self._calibration_status)
        self._check_calibration_scripts(calibration)
        context = self._main.run(self._print_context)
        result = self._send_to_printer(args)
        # Journal the print and index its layers. The G-code is read after the send because the device's
        # writeStarted signal is what runs Cura's post-processing scripts on it.
        try:
            text = self._main.run(self._write_gcode_text, timeout=120)
            index = self._remember_layer_index(text.encode("utf-8"), result.get("job_name"))
            entry = self._history_add(context, source="send_to_printer", job_name=result.get("job_name"),
                                      file_size_bytes=index.size, device=result.get("device"))
            result["history_id"] = entry["id"]
            result["history_note"] = ("Recorded as print #%d. When it's done, ask the user how it turned out and "
                                      "record that with log_print(id=%d, ...)." % (entry["id"], entry["id"]))
        except Exception as exc:  # the print was sent; don't turn a journaling problem into a failure
            Logger.logException("w", "MCP: could not record the print in the history")
            result["history_note"] = "The print was sent but couldn't be recorded in the history: %s" % exc
        if calibration and calibration["on_plate"]:
            # The scripts are baked into the uploaded G-code now; leaving them would change later prints.
            removed = self._main.run(lambda: self._remove_calibration(self._global_stack()))
            result["calibration_note"] = (
                "This is the %s.%s Afterwards ask which %s came out best and record it with log_print(id=..., "
                "best_value=...)." % (calibration["record"]["kind"].replace("_", " "),
                                      " Its %d ChangeAtZ scripts were removed from Cura, so later prints aren't "
                                      "changed." % removed if removed else "",
                                      "band" if "tower" in calibration["record"]["kind"] else "square"))
        return result

    def _send_device(self, wanted):
        """The device send_to_printer uses (main thread)."""
        devices = self._printer_devices()
        if wanted:
            matches = [d for d in devices if d.getId() == wanted]
            if not matches:
                raise ToolCallError("No printer device %r. Available: %s" % (
                    wanted, ", ".join(d.getId() for d in devices) or "none"))
            return matches[0]
        octo = [d for d in devices if self._is_job_device(d)]
        if len(octo) == 1 or len(devices) == 1:
            return (octo or devices)[0]
        if not devices:
            raise ToolCallError("Cura has no printer connection for the active printer (see get_printer_status).")
        raise ToolCallError("Several printer devices; pass device: %s" % ", ".join(d.getId() for d in devices))

    def _send_to_printer(self, args):
        wanted = args.get("device")
        timeout = float(args.get("timeout_s", 120))

        # The Moonraker plugin keeps no connection, so ask Klipper whether it's ready before handing it the job.
        plugin_id = self._main.run(lambda: (lambda d: d.getId() if self._is_moonraker_plugin(d) else None)(
            self._send_device(wanted)))
        if plugin_id:
            try:
                info = self._octoprint_api(plugin_id, "server/info", 8.0, native=True)
            except ToolCallError as exc:
                raise ToolCallError("Couldn't reach the printer through the Moonraker plugin, so nothing was sent: %s"
                                    % exc)
            klippy = (info.get("result") or {}).get("klippy_state")
            if klippy != "ready":
                raise ToolCallError("Klipper is %s, not ready, so nothing was sent. Check the printer." % klippy)
        upload = {}

        def start():
            if self._backend_state() != int(BackendState.Done):
                raise ToolCallError("No completed slice (slice state: %s). Call slice first."
                                    % STATE_NAMES.get(self._backend_state()))
            device = self._send_device(wanted)
            moonraker_plugin = self._is_moonraker_plugin(device)
            if not moonraker_plugin and int(getattr(device, "connectionState", -1)) not in (
                    int(ConnectionState.Connected), int(ConnectionState.Busy)):
                raise ToolCallError("%s is not connected (%s)." % (
                    device.getName(), getattr(device, "connectionText", "") or self._connection_state(device)))
            if device.activePrinter is None:
                raise ToolCallError("%s has no printer attached." % device.getName())

            app = self._app()
            stack = self._global_stack()
            job_name = app.getPrintInformation().jobName
            old_error = getattr(device, "_error_message", None)
            root = app.getController().getScene().getRoot()
            if moonraker_plugin:
                # The plugin reports the end of its upload with the output device's write signals.
                def succeeded(*_):
                    upload.setdefault("result", "success")

                def failed(*_):
                    upload.setdefault("result", "error")

                upload["slots"] = (device, succeeded, failed)
                device.writeSuccess.connect(succeeded)
                device.writeError.connect(failed)
            try:
                # Same call as Cura's print button (OutputDeviceManagerProxy._writeToDevice).
                device.requestWrite([root], job_name, None, app.getMeshFileHandler(), filter_by_machine=True,
                                    preferred_mimetypes=stack.getMetaDataEntry("preferred_output_file_formats"))
            except OutputDeviceError.UserCanceledError:
                raise ToolCallError("The print was cancelled in Cura.")
            except OutputDeviceError.DeviceBusyError:
                raise ToolCallError("%s is busy." % device.getName())
            except OutputDeviceError.WriteRequestFailedError as exc:
                raise ToolCallError("%s refused the job: %s" % (device.getName(), exc))
            options = getattr(device, "_upload_options", None)
            auto_print = getattr(options, "autoPrint", None)  # configured by requestWrite just now
            if auto_print is None and self._is_octoprint(device):
                auto_print = self._octoprint_auto_print()
            asks = bool(getattr(device, "confirmUploadOptions", False))
            if moonraker_plugin:
                auto_print = bool(getattr(device, "_uploadStartPrintJob", False))
                asks = bool(getattr(device, "_uploadDialog", True))
            return device.getId(), job_name, old_error, auto_print, asks, self._is_octoprint(device), moonraker_plugin

        def release():
            slots = upload.pop("slots", None)
            if slots:
                device, succeeded, failed = slots
                for signal, slot in ((device.writeSuccess, succeeded), (device.writeError, failed)):
                    try:
                        signal.disconnect(slot)
                    except Exception:
                        pass

        try:
            device_id, job_name, old_error, auto_print, asks, octoprint, moonraker_plugin = self._main.run(start)
        except Exception:
            self._main.run(release)
            raise
        result = {"device": device_id, "job_name": job_name}
        if auto_print is not None:
            result["starts_print_after_upload"] = bool(auto_print)
            result["will_start_printing"] = bool(auto_print)
            if auto_print:
                result["warning"] = ("This job WILL START PRINTING on the printer once it is uploaded and the printer "
                                     "is ready. Stop it with cancel_print (or Abort in Cura / OctoPrint).")

        def device_now():
            for device in self._printer_devices():
                if device.getId() == device_id:
                    return device
            return None

        if octoprint and asks:
            result["status"] = "waiting_for_confirmation"
            result["note"] = ("Cura is showing the OctoPrint upload options dialog. The job is sent once the user "
                              "confirms it in Cura.")
            return result

        if moonraker_plugin:
            if asks:
                self._main.run(release)
                result["status"] = "waiting_for_confirmation"
                result["note"] = ("Cura is showing the Moonraker plugin's upload dialog. The job is sent once the user "
                                  "confirms it in Cura; its 'start print' box there decides whether it prints.")
                result.pop("will_start_printing", None)
                result.pop("warning", None)
                return result
            done = self._wait_for(lambda: "result" in upload, timeout)
            self._main.run(release)
            if done and upload["result"] == "error":
                raise ToolCallError("The Moonraker plugin couldn't upload the job; Cura shows its error message.")
            result["status"] = ("print_started" if auto_print else "uploaded") if done else "uploading"
            if not done:
                result["note"] = "The upload is still running; check get_print_progress shortly."
            elif not auto_print:
                result["note"] = "The file is on the printer but not printing (the plugin is set to upload only)."
        elif octoprint:
            # Follow the plugin's own state: it shows a progress message while uploading and clears it when
            # OctoPrint has stored the file. A failed upload hides that message and shows its error in the same
            # callback, so an error that appears while the message is still up comes from the plugin's status
            # polling (e.g. a brief /api/job error): the upload carries on, and reporting a failure then could make
            # a client send the job again and start a second print.
            def poll():
                device = device_now()
                if device is None:
                    return "gone", None, None
                error = getattr(device, "_error_message", None)
                uploading = getattr(device, "_progress_message", None) is not None
                if error is not None and error is not old_error and error not in transient:
                    try:
                        text = error.getText()
                    except Exception:
                        text = "OctoPrint reported an error (see the Cura window)."
                    if uploading:
                        transient.append(error)
                        return "uploading", None, text
                    return "error", text, None
                if getattr(device, "_waiting_for_printer", False):
                    return "waiting_for_printer", None, None
                if getattr(device, "_waiting_for_analysis", False):
                    return "waiting_for_analysis", None, None
                return ("uploading" if uploading else "idle"), None, None

            transient = []
            deadline = time.monotonic() + timeout
            seen_upload = False
            status = "requested"
            while time.monotonic() < deadline:
                state, detail, passing = self._main.run(poll)
                if passing:
                    result.setdefault("warnings", []).append(
                        "OctoPrint reported %r during the upload; the upload carried on." % passing)
                if state == "error":
                    raise ToolCallError("OctoPrint: %s%s Check get_printer_status before sending again: the job may "
                                        "still have reached OctoPrint." % (
                                            detail, " Cura offers to queue the job instead; see the Cura window."
                                            if "busy" in (detail or "").lower() or "offline" in (detail or "").lower()
                                            else ""))
                if state in ("waiting_for_printer", "waiting_for_analysis", "gone"):
                    status = state
                    break
                if state == "uploading":
                    seen_upload = True
                elif seen_upload:
                    status = "print_started" if auto_print else "uploaded"
                    break
                time.sleep(0.5)
            else:
                status = "uploading" if seen_upload else "requested"
            result["status"] = status
            notes = {
                "uploading": "The upload is still running; check get_printer_status shortly.",
                "requested": "Cura accepted the job but the upload hasn't started yet; check the Cura window.",
                "waiting_for_printer": "OctoPrint is connecting to (or powering on) the printer. The job is uploaded "
                                       "and starts printing as soon as the printer is ready. Cura shows a "
                                       "message with Queue/Cancel options; Cancel there stops it.",
                "waiting_for_analysis": "OctoPrint is analysing the file before printing.",
                "gone": "The printer device disappeared from Cura during the upload.",
                "uploaded": "The file is on OctoPrint but not printing (the plugin is set to upload only).",
            }
            if status in notes:
                result["note"] = notes[status]
        else:
            result["status"] = "sent"
            result["note"] = "Cura handed the job to the device; use get_printer_status to follow it."

        time.sleep(0.5)
        device = self._main.run(device_now)
        if device is not None:
            result["printer"] = self._main.run(lambda: self._describe_device(device))
        return result

    # ================================ printer definitions and machine settings
    @staticmethod
    def _machine_definitions():
        """Printer definitions Cura offers in its Add Printer list (visible machine definitions)."""
        found = ContainerRegistry.getInstance().findDefinitionContainersMetadata(type="machine")
        return [m for m in found if str(m.get("visible", False)).lower() == "true"]

    @staticmethod
    def _plain(value):
        """A JSON-friendly setting value; formulas (SettingFunction) become their text."""
        if callable(value):
            return str(value)
        return value

    def _tool_search_printer_definitions(self, args):
        tokens = str(args.get("query") or "").lower().replace("-", " ").split()
        manufacturer = str(args.get("manufacturer") or "").lower()
        limit = int(args.get("limit", 20))

        def run():
            scored = []
            for meta in self._machine_definitions():
                name = str(meta.get("name", meta["id"]))
                maker = str(meta.get("manufacturer", ""))
                # Names and ids only: matching the manufacturer too made "3" hit "Creality3D".
                haystack = " ".join([name, meta["id"]]).lower().replace("-", " ").replace("_", " ")
                if manufacturer and manufacturer not in maker.lower():
                    continue
                if tokens and not all(t in haystack for t in tokens):
                    continue
                low = name.lower().replace("-", " ")
                query = " ".join(tokens)
                rank = 0 if low == query else 1 if low.startswith(query) else 2
                scored.append((rank, name.lower(), meta))
            scored.sort(key=lambda item: (item[0], item[1]))
            registry = ContainerRegistry.getInstance()
            results = []
            for _rank, _name, meta in scored[:limit]:
                entry = {"definition": meta["id"], "name": meta.get("name"), "manufacturer": meta.get("manufacturer")}
                trains = meta.get("machine_extruder_trains") or {}
                entry["max_extruders"] = len(trains) if isinstance(trains, dict) else None
                definitions = registry.findDefinitionContainers(id=meta["id"])
                if definitions:
                    volume = {axis: self._plain(definitions[0].getProperty(key, "value"))
                              for axis, key in (("x", "machine_width"), ("y", "machine_depth"), ("z", "machine_height"))}
                    entry["build_volume_mm"] = volume
                results.append(entry)
            result = {"results": results, "total_matches": len(scored)}
            if not scored:
                result["note"] = ("Cura has no matching printer profile. Use add_printer without a definition (Custom "
                                  "FFF printer) and give the printer's specs.")
            return result
        return self._main.run(run)

    def _resolve_definition(self, wanted):
        definitions = self._machine_definitions()
        low = wanted.strip().lower()
        match = [m for m in definitions if m["id"] == wanted] or \
            [m for m in definitions if str(m.get("name", "")).lower() == low]
        if not match:
            tokens = low.replace("-", " ").split()
            match = [m for m in definitions if all(
                t in (str(m.get("name", "")) + " " + str(m.get("manufacturer", ""))).lower().replace("-", " ")
                for t in tokens)]
        if not match:
            raise ToolCallError("No printer definition matches %r. Use search_printer_definitions, or add a Custom "
                                "FFF printer by giving specs without a definition." % wanted)
        if len(match) > 1:
            raise ToolCallError("%r matches %d printers; use one of these definition ids: %s" % (
                wanted, len(match), ", ".join("%s (%s)" % (m["id"], m.get("name")) for m in match[:12])))
        return match[0]

    @staticmethod
    def _definition_changes(stack):
        """The stack's definition_changes container, created like MachineSettingsAction does if missing."""
        from cura.Settings.CuraStackBuilder import CuraStackBuilder
        from cura.Settings.cura_empty_instance_containers import isEmptyContainer
        container = stack.definitionChanges
        if isEmptyContainer(container.getId()):
            container = CuraStackBuilder.createDefinitionChangesContainer(stack, stack.getId() + "_settings")
        return container

    def _machine_settings(self, stack):
        printer = {}
        for key in PRINTER_MACHINE_KEYS:
            if stack.definition.findDefinitions(key=key):
                printer[key] = self._plain(stack.getProperty(key, "value"))
        extruders = []
        for index, ext in enumerate(stack.extruderList):
            entry = {"extruder": index}
            for key in EXTRUDER_MACHINE_KEYS:
                if stack.definition.findDefinitions(key=key):
                    entry[key] = self._plain(ext.getProperty(key, "value"))
            entry["changed_from_definition"] = sorted(ext.definitionChanges.getAllKeys())
            extruders.append(entry)
        return {
            "printer": {"id": stack.getId(), "name": stack.getName(), "definition": stack.definition.getId()},
            "machine": printer,
            "changed_from_definition": sorted(stack.definitionChanges.getAllKeys()),
            "extruders": extruders,
        }

    def _apply_machine_settings(self, stack, settings, extruder):
        """Validate then write machine settings where Cura's Machine Settings dialog writes them."""
        if not isinstance(settings, dict) or not settings:
            raise ToolCallError("settings must be a non-empty object of machine settings")
        extruders = stack.extruderList
        planned_global, planned_extruder, warnings = [], [], []
        extruder_count = None
        for key, raw in settings.items():
            if key == "machine_extruder_count":
                trains = stack.definition.getMetaDataEntry("machine_extruder_trains") or {}
                maximum = max(1, len(trains))
                if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= maximum:
                    raise ToolCallError("machine_extruder_count must be an integer from 1 to %d for this printer"
                                        % maximum)
                extruder_count = raw
            elif key in PRINTER_MACHINE_KEYS:
                definition = self._definition(stack, key)
                value, value_warnings = self._convert_value(stack, stack, key, definition, raw)
                warnings.extend(value_warnings)
                planned_global.append((key, value))
            elif key in EXTRUDER_MACHINE_KEYS:
                definition = self._definition(stack, key)
                if extruder == "all":
                    indexes = list(range(len(extruders)))
                elif extruder is None:
                    if len(extruders) != 1:
                        raise ToolCallError("%s is per extruder and this printer has %d extruders; pass extruder "
                                            "(an index or \"all\")." % (key, len(extruders)))
                    indexes = [0]
                else:
                    indexes = [self._extruder(stack, extruder)[0]]
                for index in indexes:
                    value, value_warnings = self._convert_value(stack, extruders[index], key, definition, raw)
                    warnings.extend(value_warnings)
                    planned_extruder.append((index, key, value))
            else:
                raise ToolCallError("%s is not a Machine Settings field. Printer fields: %s. Extruder fields: %s. "
                                    "Use set_settings for print settings." % (
                                        key, ", ".join(PRINTER_MACHINE_KEYS), ", ".join(EXTRUDER_MACHINE_KEYS)))

        machine_manager = self._app().getMachineManager()
        if extruder_count is not None and extruder_count != stack.getProperty("machine_extruder_count", "value"):
            machine_manager.setActiveMachineExtruderCount(extruder_count)
        if planned_global:
            container = self._definition_changes(stack)
            for key, value in planned_global:
                container.setProperty(key, "value", value)
        for index, key, value in planned_extruder:
            self._definition_changes(extruders[index]).setProperty(key, "value", value)
            if key == "material_diameter":
                machine_manager.updateMaterialWithVariant(str(index))  # as the dialog does
        for key in settings:
            targets = [stack] + list(stack.extruderList)
            if any(key in target.userChanges.getAllKeys() for target in targets):
                warnings.append("%s also has a print-setting override (set earlier with set_settings) that takes "
                                "precedence; remove it with reset_settings." % key)
        # MachineSettingsAction.forceUpdate: rebuild the build volume and re-evaluate settings.
        machine_manager.globalContainerChanged.emit()
        if hasattr(machine_manager, "forceUpdateAllSettings"):
            machine_manager.forceUpdateAllSettings()
        return warnings

    def _tool_get_machine_settings(self, args):
        return self._main.run(lambda: self._machine_settings(self._global_stack()))

    def _tool_set_machine_settings(self, args):
        settings = args.get("settings")
        extruder = args.get("extruder")

        def run():
            stack = self._global_stack()
            warnings = self._apply_machine_settings(stack, settings, extruder)
            result = self._machine_settings(stack)
            if warnings:
                result["warnings"] = warnings
            return result
        return self._main.run(run)

    def _tool_add_printer(self, args):
        wanted = args.get("definition")
        name = args.get("name")
        specs = args.get("specs") or {}
        if not wanted and not specs:
            raise ToolCallError("Give a definition (from search_printer_definitions) or the printer's specs for a "
                                "Custom FFF printer.")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise ToolCallError("name must be a non-empty string")

        def run():
            machine_manager = self._app().getMachineManager()
            previous = self._global_stack(required=False)
            previous_id = previous.getId() if previous is not None else None
            definition_id = self._resolve_definition(wanted)["id"] if wanted else "custom"
            if not machine_manager.addMachine(definition_id, name.strip() if name else None):
                raise ToolCallError("Cura could not create a printer from definition %s." % definition_id)
            stack = self._global_stack()
            if stack.getId() == previous_id:
                raise ToolCallError("Cura did not switch to the new printer.")
            warnings = []
            if specs:
                try:
                    warnings = self._apply_machine_settings(stack, specs, "all")
                except ToolCallError:
                    # All or nothing: don't leave a half-configured printer behind.
                    machine_manager.removeMachine(stack.getId())
                    if previous_id:
                        machine_manager.setActiveMachine(previous_id)
                    raise
            result = self._machine_settings(stack)
            result["note"] = ("The new printer is now active in Cura%s. Use set_active_printer to switch back."
                              % (" (previously %s)" % previous.getName() if previous is not None else ""))
            if definition_id == "custom" and not specs:
                result["note"] += " It's a Custom FFF printer with default specs; set them with set_machine_settings."
            if warnings:
                result["warnings"] = warnings
            return result
        return self._main.run(run, timeout=120)

    def _tool_remove_printer(self, args):
        if args.get("confirm") is not True:
            raise ToolCallError("remove_printer deletes the printer and its profiles from Cura. Ask the user, then "
                                "call it again with confirm=true.")
        wanted = str(args.get("printer", "")).strip()

        def run():
            stacks = ContainerRegistry.getInstance().findContainerStacks(type="machine")
            match = [s for s in stacks if s.getId() == wanted] or [s for s in stacks if s.getName() == wanted]
            if not match:
                raise ToolCallError("No printer %r. Available: %s" % (wanted, ", ".join(s.getName() for s in stacks)))
            if len(stacks) == 1:
                raise ToolCallError("That's the only printer in Cura; add another one before removing it.")
            removed = match[0].getName()
            self._app().getMachineManager().removeMachine(match[0].getId())
            active = self._global_stack(required=False)
            return {"removed": removed, "active_printer": active.getName() if active is not None else None}
        return self._main.run(run, timeout=120)

    # ======================================================== optimisation
    @staticmethod
    def _estimate_row(estimate):
        support = sum(v for k, v in estimate["time_by_feature_s"].items() if "support" in k.lower())
        cost = sum(m.get("cost", 0) for m in estimate["materials"])
        row = {"print_time": estimate["print_time"], "print_time_s": estimate["print_time_s"],
               "weight_g": estimate["total_weight_g"], "length_m": estimate["total_length_m"],
               "support_time_s": support}
        if cost:
            row["cost"] = _r(cost, 2)
        return row

    def _apply_user_settings(self, settings):
        """Temporarily apply print settings; returns an undo list for _restore_user_settings. Main thread."""
        if not isinstance(settings, dict) or not settings:
            raise ToolCallError("each variant needs a non-empty settings object")
        stack = self._global_stack()
        planned = []
        for key, raw in settings.items():
            definition = self._definition(stack, key)
            if definition.type == "category":
                raise ToolCallError("%s is a category, not a setting" % key)
            for _label, target in self._stacks_for(stack, key, None):
                value, _warnings = self._convert_value(stack, target, key, definition, raw)
                planned.append((target, key, value))
        undo = []
        for target, key, _value in planned:
            had = key in target.userChanges.getAllKeys()
            undo.append((target, key, had, target.userChanges.getProperty(key, "value") if had else None))
        for target, key, value in planned:
            target.userChanges.setProperty(key, "value", value)
        errors = []
        for target, key, _value in planned:
            state = _state_name(target.getProperty(key, "validationState"))
            if state in ("MinimumError", "MaximumError", "Invalid", "Exception"):
                errors.append(self._validation_message(target, key, state))
        if errors:
            self._restore_user_settings(undo)
            raise ToolCallError(" ".join(errors))
        return undo

    @staticmethod
    def _restore_user_settings(undo):
        for target, key, had, old in reversed(undo):
            if had:
                target.userChanges.setProperty(key, "value", old)
            else:
                target.userChanges.removeInstance(key)

    def _tool_compare_variants(self, args):
        variants = args.get("variants")
        include_current = bool(args.get("include_current", True))
        timeout = float(args.get("timeout_s", 300))
        if not isinstance(variants, list) or not 1 <= len(variants) <= 8:
            raise ToolCallError("variants must be a list of 1 to 8 {name, settings} objects")

        def label(variant, index):
            if isinstance(variant, dict) and variant.get("name"):
                return str(variant["name"])
            settings = variant.get("settings") if isinstance(variant, dict) else None
            if isinstance(settings, dict):
                return ", ".join("%s=%s" % item for item in settings.items())
            return "variant %d" % (index + 1)

        def require_objects():
            if not self._top_level_nodes():
                raise ToolCallError("The build plate is empty. Load a model first.")

        self._main.run(require_objects)
        rows = []
        for index, variant in enumerate(variants):
            settings = variant.get("settings") if isinstance(variant, dict) else None
            row = {"name": label(variant, index), "settings": settings}
            try:
                undo = self._main.run(lambda: self._apply_user_settings(settings))
            except ToolCallError as exc:
                row["error"] = str(exc)
                rows.append(row)
                continue
            try:
                row.update(self._estimate_row(self._slice_and_wait(timeout)["estimate"]))
            except ToolCallError as exc:
                row["error"] = str(exc)
            finally:
                self._main.run(lambda: self._restore_user_settings(undo))
            rows.append(row)

        result = {"variants": rows}
        if include_current:
            # Sliced last so Cura ends up sliced with the user's own settings again.
            try:
                current = dict(name="current settings", **self._estimate_row(self._slice_and_wait(timeout)["estimate"]))
            except ToolCallError as exc:
                current = {"name": "current settings", "error": str(exc)}
            result["current"] = current
            if "print_time_s" in current:
                for row in rows:
                    if "print_time_s" in row:
                        row["time_vs_current_pct"] = _r(100.0 * (row["print_time_s"] - current["print_time_s"])
                                                        / max(current["print_time_s"], 1), 1)
                        if current.get("weight_g"):
                            row["weight_vs_current_pct"] = _r(100.0 * (row["weight_g"] - current["weight_g"])
                                                              / current["weight_g"], 1)
        else:
            result["note"] = "Your settings are restored; slice again before exporting."
        ok = [row for row in rows if "print_time_s" in row]
        if ok:
            result["fastest"] = min(ok, key=lambda r: r["print_time_s"])["name"]
            result["least_material"] = min(ok, key=lambda r: r["weight_g"])["name"]
        return result

    def _tool_optimize_orientation(self, args):
        obj_id = args.get("id")
        goal = args.get("goal", "least_support")
        search = args.get("search", "basic")
        apply = bool(args.get("apply", True))
        evaluate_support = bool(args.get("evaluate_with_support", True))
        timeout = float(args.get("timeout_s", 300))
        if goal not in ("least_support", "fastest", "lowest_height", "least_material"):
            raise ToolCallError("goal must be least_support, fastest, lowest_height or least_material")
        candidates = ORIENTATIONS_EXTENDED if search == "extended" else ORIENTATIONS_BASIC

        def setup():
            self._find_node(obj_id)
            stack = self._global_stack()
            if goal == "least_support" and not stack.getProperty("support_enable", "value"):
                if not evaluate_support:
                    raise ToolCallError("Support is turned off, so every orientation needs no support. Enable "
                                        "support_enable or pass evaluate_with_support=true.")
                return self._apply_user_settings({"support_enable": True})
            return []

        def place(rotations):
            node = self._find_node(obj_id)
            bbox = node.getBoundingBox()
            operation = GroupedOperation()
            for axis, degrees in rotations:
                rotation = Quaternion.fromAngleAxis(math.radians(degrees), ROTATION_AXES[axis])
                operation.addOperation(RotateOperation(node, rotation, rotate_around_point=node.getPosition()))
            operation.addOperation(_RecenterOperation(node, bbox.center, drop=True))
            return operation

        def trial(rotations):
            operation = place(rotations)
            operation.redo()  # applied directly, not on Cura's undo stack: it's undone after measuring
            self._update_bounds()
            node = self._find_node(obj_id)
            bbox = node.getBoundingBox()
            return operation, _r(bbox.height), bool(node.isOutsideBuildArea())

        def untrial(operation):
            operation.undo()
            self._update_bounds()

        support_undo = self._main.run(setup)
        rows = []
        try:
            for name, rotations in candidates:
                row = {"orientation": name, "rotations": [{"axis": a, "degrees": d} for a, d in rotations]}
                operation, height, outside = self._main.run(lambda: trial(rotations))
                try:
                    row["height_mm"] = height
                    if outside:
                        row["error"] = "doesn't fit the build volume in this orientation"
                    else:
                        row.update(self._estimate_row(self._slice_and_wait(timeout)["estimate"]))
                except ToolCallError as exc:
                    row["error"] = str(exc)
                finally:
                    self._main.run(lambda: untrial(operation))
                rows.append(row)
        finally:
            if support_undo:
                self._main.run(lambda: self._restore_user_settings(support_undo))

        ok = [row for row in rows if "print_time_s" in row]
        if not ok:
            raise ToolCallError("No orientation could be sliced: %s" % "; ".join(
                "%s: %s" % (r["orientation"], r.get("error")) for r in rows))
        keys = {
            "least_support": lambda r: (r["support_time_s"], r["print_time_s"]),
            "fastest": lambda r: (r["print_time_s"], r["weight_g"]),
            "lowest_height": lambda r: (r["height_mm"], r["print_time_s"]),
            "least_material": lambda r: (r["weight_g"], r["print_time_s"]),
        }
        best = min(ok, key=keys[goal])
        result = {"goal": goal, "candidates": rows, "best": best["orientation"]}
        if support_undo:
            result["note_support"] = "Support was turned on only while comparing orientations; it's off again."
        rotations = [(r["axis"], r["degrees"]) for r in best["rotations"]]
        if apply and rotations:
            def commit():
                place(rotations).push()  # one Ctrl+Z restores the original orientation
                self._update_bounds()
                return self._describe(self._find_node(obj_id))
            result["object"] = self._main.run(commit)
            result["applied"] = True
            result["note"] = "The object is now in the best orientation. Slice again for its final estimate."
        else:
            result["applied"] = False
            if not rotations:
                result["note"] = "The current orientation is already the best for this goal."
        return result

    # ============================================================ preview
    def _set_camera(self, camera):
        if not camera:
            return
        if camera not in CAMERA_PRESETS:
            raise ToolCallError("camera must be one of %s" % ", ".join(CAMERA_PRESETS))
        coordinate, angle = CAMERA_PRESETS[camera]
        self._app().getController().setCameraRotation(coordinate, angle)

    def _tool_preview_layers(self, args):
        layer = args.get("layer")
        camera = args.get("camera")
        size = max(64, min(2048, int(args.get("size", 1024))))
        stay = bool(args.get("stay_in_preview", False))
        timeout = float(args.get("timeout_s", 60))
        if camera is not None and camera not in CAMERA_PRESETS:
            raise ToolCallError("camera must be one of %s" % ", ".join(CAMERA_PRESETS))

        def start():
            if self._backend_state() != int(BackendState.Done):
                raise ToolCallError("No completed slice (slice state: %s). Call slice first."
                                    % STATE_NAMES.get(self._backend_state()))
            if self._app().getMainWindow() is None:
                raise ToolCallError("The Cura window is not available yet.")
            controller = self._app().getController()
            stage = controller.getActiveStage()
            previous = stage.getPluginId() if stage is not None else None
            controller.setActiveStage("PreviewStage")
            self._set_camera(camera)
            return previous

        def poll():
            view = self._app().getController().getActiveView()
            if view is None or view.getPluginId() != "SimulationView":
                return None
            busy = getattr(self._app().getBackend(), "_process_layers_job", None) is not None
            max_layers = view.getMaxLayers()
            return None if busy or max_layers <= 0 else max_layers

        def restore(previous):
            if not stay and previous and previous != "PreviewStage":
                self._app().getController().setActiveStage(previous)

        previous = self._main.run(start)
        deadline = time.monotonic() + timeout
        max_layers = None
        while time.monotonic() < deadline:
            max_layers = self._main.run(poll)
            if max_layers:
                break
            time.sleep(0.25)
        if not max_layers:
            self._main.run(lambda: restore(previous))
            raise ToolCallError("Cura did not finish preparing the layer view within %.0f s." % timeout)

        count = max_layers + 1
        shown = count if layer is None else max(1, min(int(layer), count))

        def show():
            view = self._app().getController().getActiveView()
            view.setLayer(shown - 1)
            if hasattr(view, "setMinimumLayer"):
                view.setMinimumLayer(0)

        self._main.run(show)
        time.sleep(0.6)  # let SimulationView rebuild the visible layers and Qt render a frame

        def capture():
            view = self._app().getController().getActiveView()
            height = None
            if hasattr(view, "getCurrentLayerHeight"):
                try:
                    height = float(view.getCurrentLayerHeight()) or None
                except Exception:
                    height = None
            image = self._grab_window(self._app().getMainWindow())
            if image is None or image.isNull():
                restore(previous)
                raise ToolCallError("Could not capture the Cura window (is it minimised?).")
            if image.width() > size:
                image = image.scaledToWidth(size, Qt.TransformationMode.SmoothTransformation)
            blank = self._is_blank(image)
            data = self._png(image)
            restore(previous)
            return data, image.width(), image.height(), height, blank

        data, width, height_px, layer_z, blank = self._main.run(capture, timeout=60)
        summary = {"layer": shown, "layer_count": count, "width": width, "height": height_px,
                   "view": "preview" if stay else "returned to %s" % (previous or "previous view")}
        if layer_z:
            summary["layer_z_mm"] = _r(layer_z, 3)
        if blank:
            summary["note"] = "The capture came out blank; Cura may be minimised or hidden behind another window."
        return _Raw({
            "content": [
                {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"},
                {"type": "text", "text": json.dumps(summary)},
            ],
            "isError": False,
        })

    # =============================================================== slicing
    def _estimate(self):
        info = self._app().getPrintInformation()
        seconds = int(info.currentPrintTime)
        features = {}
        for feature, duration in info.printTimes().items():
            value = int(duration)
            if value:
                features[feature] = value
        lengths = list(info.materialLengths or [])
        weights = list(info.materialWeights or [])
        costs = list(info.materialCosts or [])
        names = list(info.materialNames or [])
        materials = []
        for index, length in enumerate(lengths):
            if not length:
                continue
            entry = {"extruder": index, "length_m": _r(length, 3)}
            if index < len(weights):
                entry["weight_g"] = _r(weights[index], 1)
            if index < len(costs) and costs[index]:
                entry["cost"] = _r(costs[index], 2)
            if index < len(names) and names[index]:
                entry["material"] = names[index]
            materials.append(entry)
        return {
            "job_name": info.jobName,
            "print_time_s": seconds,
            "print_time": _format_duration(seconds),
            "time_by_feature_s": features,
            "materials": materials,
            "total_weight_g": _r(sum(weights), 1) if weights else 0,
            "total_length_m": _r(sum(lengths), 3) if lengths else 0,
        }

    def _tool_get_print_estimate(self, args):
        def run():
            state = self._backend_state()
            if state != int(BackendState.Done):
                raise ToolCallError("No completed slice (slice state: %s). Call slice first."
                                    % STATE_NAMES.get(state, state))
            return self._estimate()
        return self._main.run(run)

    def _tool_slice(self, args):
        return self._slice_and_wait(float(args.get("timeout_s", 600)))

    def _slice_once(self, timeout):
        """One slice attempt (worker thread). Raises _SliceInterrupted for an unexplained Error state."""

        def start():
            self._ensure_hooks()
            stack = self._global_stack()
            nodes = self._top_level_nodes()
            if not nodes:
                raise ToolCallError("The build plate is empty. Load a model first.")
            self._update_bounds()
            outside = [n for n in nodes if getattr(n, "isOutsideBuildArea", lambda: False)()]
            if len(outside) == len(nodes):
                raise ToolCallError(
                    "Every object is outside the printable area, so there is nothing to slice: %s. Move, scale or "
                    "arrange them first." % ", ".join("%s (id %s)" % (n.getName(), n._mcp_id) for n in outside))
            backend = self._app().getBackend()
            error_message = getattr(backend, "_error_message", None)
            with self._cond:
                seq = self._state_seq
            backend.forceSlice()
            return seq, error_message, [{"id": n._mcp_id, "name": n.getName()} for n in outside]

        started = time.monotonic()
        seq, old_error_message, outside = self._main.run(start)

        def latest_terminal():
            final = None
            for event_seq, state in self._state_events:
                if event_seq > seq and state in TERMINAL_STATES:
                    final = state
            return final

        state = self._wait_for(latest_terminal, timeout)
        elapsed = time.monotonic() - started
        if state is None:
            raise ToolCallError("Slicing did not finish within %.0f s (state: %s). It may still be running; check "
                                "the Cura window, then call get_print_estimate or slice again."
                                % (timeout, self._main.run(lambda: STATE_NAMES.get(self._backend_state()))))

        def finish():
            if state == int(BackendState.Done):
                result = {"state": "done", "slice_seconds": _r(elapsed, 1), "estimate": self._estimate()}
                if outside:
                    result["warning_not_printed_outside_build_area"] = outside
                return result
            if state == int(BackendState.Disabled):
                raise ToolCallError("Slicing is disabled. This happens when a G-code file is loaded; clear the "
                                    "build plate and load a model.")
            backend = self._app().getBackend()
            reasons = []
            message = getattr(backend, "_error_message", None)
            if message is not None and message is not old_error_message:
                try:
                    reasons.append(message.getText())
                except Exception:
                    pass
            stack = self._global_stack()
            error_keys = set()
            for target in [stack] + list(stack.extruderList):
                try:
                    error_keys.update(target.getErrorKeys())
                except Exception:
                    pass
            text = "Slicing failed."
            if reasons:
                text += " Cura says: " + " ".join(r.replace("<html>", "").replace("</html>", "") for r in reasons)
            if error_keys:
                text += " Settings with errors: %s." % ", ".join(sorted(error_keys))
            if outside:
                text += " Objects outside the build area: %s." % ", ".join(
                    "%s (id %s)" % (o["name"], o["id"]) for o in outside)
            if not reasons and not error_keys:
                # No message and no bad settings: typically a slice Cura cancelled itself (e.g. its settings
                # check restarted slicing after a change). The caller retries these.
                raise _SliceInterrupted(text + " See the Cura window or cura.log for details.")
            raise ToolCallError(text)

        return self._main.run(finish)

    def _wait_for_error_check(self, timeout):
        """Wait until Cura's MachineErrorChecker is idle; it restarts slicing when it finishes."""
        def busy():
            getter = getattr(self._app(), "getMachineErrorChecker", None)
            checker = getter() if getter else None
            if checker is None:
                return False
            value = getattr(checker, "needToWaitForResult", False)
            return bool(value() if callable(value) else value)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self._main.run(busy):
            time.sleep(0.2)

    def _slice_and_wait(self, timeout):
        """Slice the plate and wait. Returns {"state": "done", "estimate": ...} or raises ToolCallError."""
        deadline = time.monotonic() + timeout
        last = None
        for _attempt in range(3):
            remaining = deadline - time.monotonic()
            if remaining <= 1:
                break
            self._wait_for_error_check(min(15.0, remaining))
            try:
                return self._slice_once(max(5.0, deadline - time.monotonic()))
            except _SliceInterrupted as exc:
                last = exc
                time.sleep(1.0)
        raise ToolCallError(str(last) if last else "Slicing did not finish within %.0f s." % timeout)

    def _write_gcode_text(self):
        """The G-code as Cura's writer produces it for a file or a printer upload (main thread)."""
        registry = PluginRegistry.getInstance()
        stream = io.StringIO()
        writer = None
        try:
            writer = registry.getPluginObject("GCodeWriter")
        except Exception:
            Logger.logException("w", "MCP: GCodeWriter plugin not available, using raw gcode_dict")
        if writer is not None:
            if not writer.write(stream, [], MeshWriter.OutputMode.TextMode):
                info = writer.getInformation() if hasattr(writer, "getInformation") else ""
                raise ToolCallError("Cura's G-code writer failed: %s" % (info or "no G-code available"))
        else:
            app = self._app()
            scene = app.getController().getScene()
            plate = app.getMultiBuildPlateModel().activeBuildPlate
            gcode = getattr(scene, "gcode_dict", {}).get(plate)
            if not gcode:
                raise ToolCallError("No G-code available. Slice first.")
            stream.write("".join(gcode))
        return stream.getvalue()

    def _tool_export_gcode(self, args):
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ToolCallError("path must be an absolute file or directory path")
        path = os.path.expanduser(path.strip().strip('"'))
        if not os.path.isabs(path):
            raise ToolCallError("path must be absolute: %s" % path)
        overwrite = bool(args.get("overwrite", False))
        post_process = bool(args.get("post_process", True))

        def produce():
            state = self._backend_state()
            if state != int(BackendState.Done):
                raise ToolCallError("No completed slice to export (slice state: %s). Call slice first."
                                    % STATE_NAMES.get(state, state))
            if post_process:
                self._check_calibration_scripts(self._calibration_status())
            registry = PluginRegistry.getInstance()
            scripts = 0
            if post_process:
                try:
                    plugin = registry.getPluginObject("PostProcessingPlugin")
                except Exception:
                    plugin = None
                if plugin is not None:
                    scripts = len(getattr(plugin, "_script_list", []) or [])
                    if scripts:
                        plugin.execute(None)
            info = self._app().getPrintInformation()
            return self._write_gcode_text(), info.jobName, int(info.currentPrintTime), scripts

        gcode, job_name, seconds, scripts = self._main.run(produce, timeout=120)

        if os.path.isdir(path):
            safe = "".join(c for c in (job_name or "print") if c not in '<>:"/\\|?*').strip() or "print"
            path = os.path.join(path, safe + ".gcode")
        path = os.path.normpath(path)
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            raise ToolCallError("Folder does not exist: %s" % parent)
        if os.path.exists(path) and not overwrite:
            raise ToolCallError("%s already exists. Pass overwrite=true to replace it." % path)
        data = gcode.encode("utf-8")
        with open(path, "wb") as handle:
            handle.write(data)
        result = {
            "path": path,
            "bytes": len(data),
            "lines": gcode.count("\n"),
            "print_time": _format_duration(seconds),
            "post_processing_scripts_applied": scripts,
        }
        if not path.lower().endswith((".gcode", ".gco", ".g")):
            result["note"] = "The file name doesn't end in .gcode; some printers only list .gcode files."
        return result

    # ============================================================== snapshot
    @staticmethod
    def _png(image):
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        data = bytes(buffer.data())
        buffer.close()
        return data

    @staticmethod
    def _is_blank(image):
        """True if a 7x7 grid of sample pixels all have the same colour."""
        try:
            w, h = image.width(), image.height()
            samples = {image.pixel(int(w * (i + 0.5) / 7), int(h * (j + 0.5) / 7)) for i in range(7) for j in range(7)}
            return len(samples) <= 1
        except Exception:
            return False

    def _grab_window(self, window):
        """Capture the Cura window as shown on screen.

        QQuickWindow.grabWindow() re-renders the Qt Quick scene offscreen and misses Cura's OpenGL
        viewport (it comes out blank), so read the window's pixels from its screen instead.
        """
        image = None
        try:
            screen = window.screen()
            if screen is not None:
                image = screen.grabWindow(int(window.winId())).toImage()
        except Exception:
            Logger.logException("w", "MCP: QScreen.grabWindow failed")
        if image is None or image.isNull() or self._is_blank(image):
            fallback = window.grabWindow()
            if fallback is not None and not fallback.isNull() and (image is None or image.isNull()
                                                                     or not self._is_blank(fallback)):
                image = fallback
        return image

    def _tool_get_snapshot(self, args):
        mode = args.get("mode", "model")
        size = int(args.get("size", 768))
        if mode not in ("model", "window"):
            raise ToolCallError("mode must be \"model\" or \"window\"")
        size = max(64, min(2048, size))
        camera = args.get("camera")
        if camera is not None and camera not in CAMERA_PRESETS:
            raise ToolCallError("camera must be one of %s" % ", ".join(CAMERA_PRESETS))
        if camera:
            self._main.run(lambda: self._set_camera(camera))
            time.sleep(0.4)  # let Qt render a frame from the new camera before capturing

        def run():
            app = self._app()
            notes = []
            if camera and mode == "model":
                notes.append("The model snapshot uses its own isometric camera; Cura's view was still moved to %s."
                             % camera)
            image = None
            used = mode
            if mode == "model":
                if not self._top_level_nodes():
                    notes.append("The build plate is empty; captured the Cura window instead.")
                    used = "window"
                else:
                    try:
                        image = Snapshot.snapshot(width=size, height=size)
                    except Exception:
                        Logger.logException("w", "MCP: Snapshot.snapshot failed, trying isometricSnapshot")
                    if image is None:
                        try:
                            image = Snapshot.isometricSnapshot(width=size, height=size)
                        except Exception:
                            Logger.logException("w", "MCP: isometricSnapshot failed")
                    if image is None:
                        notes.append("Rendering the model snapshot failed; captured the Cura window instead.")
                        used = "window"
            if image is None:
                window = app.getMainWindow()
                if window is None:
                    raise ToolCallError("The Cura window is not available yet.")
                image = self._grab_window(window)
                if image is None or image.isNull():
                    raise ToolCallError("Could not capture the Cura window (is it minimised?).")
                if self._is_blank(image):
                    notes.append("The window capture came out blank; Cura may be minimised or hidden.")
                if image.width() > size:
                    image = image.scaledToWidth(size, Qt.TransformationMode.SmoothTransformation)
            data = self._png(image)
            return data, image.width(), image.height(), used, notes

        data, width, height, used, notes = self._main.run(run, timeout=60)
        summary = {"mode": used, "width": width, "height": height, "bytes": len(data)}
        if notes:
            summary["notes"] = notes
        return _Raw({
            "content": [
                {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"},
                {"type": "text", "text": json.dumps(summary)},
            ],
            "isError": False,
        })

    # ======================================================= print monitoring
    # Requests to OctoPrint go through the OctoPrint plugin's own connection (device.get), which adds the API
    # key itself; the key is never read here. Camera images come from the webcam URL the plugin shows in
    # Cura's Monitor tab.

    def _pick_device(self, wanted):
        devices = self._printer_devices()
        if wanted:
            matches = [d for d in devices if d.getId() == wanted]
            if not matches:
                raise ToolCallError("No printer device %r. Available: %s" % (
                    wanted, ", ".join(d.getId() for d in devices) or "none"))
            return matches[0]
        if not devices:
            raise ToolCallError("Cura has no printer connection for the active printer (see get_printer_status).")
        busy = [d for d in devices if d.activePrinter is not None and d.activePrinter.activePrintJob is not None]
        return (busy or [d for d in devices if self._is_job_device(d)] or devices)[0]

    def _octoprint_api(self, device_id, target, timeout, native=False, method="GET"):
        """Call the printer's API through the OctoPrint plugin's connection; returns the parsed JSON.

        target is an OctoPrint API path ("job"), or with native=True a path from the server's root, for Moonraker's
        own API ("printer/objects/query?..."). Either way the plugin builds the request and adds its own key and
        login headers, which are never read here.
        """
        from PyQt6.QtNetwork import QNetworkReply, QNetworkRequest

        server = "Moonraker" if native else "OctoPrint"
        box = {}

        def on_finished(reply):  # main thread
            try:
                status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
                box["status"] = int(status) if status is not None else 0
                if reply.error() != QNetworkReply.NetworkError.NoError:
                    box["error"] = reply.errorString()
                box["body"] = bytes(reply.readAll())
            except Exception as exc:
                box["error"] = str(exc)
            with self._cond:
                box["done"] = True
                self._cond.notify_all()

        def start():
            device = next((d for d in self._printer_devices() if d.getId() == device_id), None)
            if device is None:
                raise ToolCallError("%s is gone from Cura." % device_id)
            if native and self._is_moonraker_plugin(device):
                self._send_with_moonraker_plugin(device, target, method, on_finished)
                return
            if native:
                box["reply"] = self._send_native(device, target, method, on_finished)
                return
            if not callable(getattr(device, "get", None)):
                raise ToolCallError("%s can't be queried." % device_id)
            # The device files completion callbacks by URL, so a request for plain "job" would replace the
            # plugin's own polling callback. A query string of our own keeps the two apart.
            device.get(target + ("&" if "?" in target else "?") + "source=cura-mcp", on_finished)

        self._main.run(start)
        if not self._wait_for(lambda: box.get("done"), timeout):
            raise ToolCallError("%s didn't answer within %.0f s." % (server, timeout))
        try:
            data = json.loads(box.get("body", b"").decode("utf-8"))
        except ValueError:
            data = None
        if box.get("status") != 200:
            detail = box.get("error")
            if isinstance(data, dict) and isinstance(data.get("error"), dict) and data["error"].get("message"):
                detail = str(data["error"]["message"])[:300]  # Moonraker's message, without its traceback
            raise _ApiError(box.get("status") or 0, "%s answered %s%s." % (
                server, "HTTP %s" % box.get("status") if box.get("status") else "with an error",
                ": %s" % detail if detail else ""))
        if data is None:
            raise ToolCallError("%s sent a response that isn't JSON." % server)
        return data

    def _moonraker(self, device_id, timeout=8.0):
        """Whether a connection is Moonraker: the Moonraker plugin's devices always are, and an OctoPrint
        connection can be Moonraker's OctoPrint emulation (Klipper printers such as the Creality K2). True/False,
        or None when the server didn't answer either way. Remembered per connection.

        Moonraker only emulates part of OctoPrint: its /api/job is always empty and it has no job control, so
        progress and pause/resume/cancel go to its own API instead.
        """
        def key():
            device = next((d for d in self._printer_devices() if d.getId() == device_id), None)
            if device is not None and self._is_moonraker_plugin(device):
                return None
            return device_id, getattr(device, "_base_url", None)

        cache_key = self._main.run(key)
        if cache_key is None:
            return True
        if cache_key in self._moonraker_known:
            return self._moonraker_known[cache_key]
        try:
            info = self._octoprint_api(device_id, "server/info", min(timeout, 8.0), native=True)
            known = isinstance(info.get("result"), dict) and "klippy_state" in info["result"]
        except _ApiError as exc:
            if exc.status not in (403, 404, 405):  # OctoPrint itself: 404 (or 403 without a login)
                return None
            known = False
        except ToolCallError:
            return None
        self._moonraker_known[cache_key] = known
        return known

    @staticmethod
    def _send_with_moonraker_plugin(device, path, method, on_finished):
        """Send a Moonraker API request through the Moonraker plugin's own request helper, which adds its key."""
        send = getattr(device, "_sendRequest", None)
        if not callable(send):
            raise ToolCallError("This version of the Moonraker plugin doesn't let its connection be used for requests.")

        def failed(reply, error=None):
            on_finished(reply)

        if method == "POST":
            send(path, data=b"{}", dataIsJSON=True, on_success=on_finished, on_error=failed)
        else:
            send(path, on_success=on_finished, on_error=failed)

    @staticmethod
    def _send_native(device, path, method, on_finished):
        """Send a request outside OctoPrint's api/ prefix (Moonraker's own API) over the plugin's connection.

        The device only builds URLs under api/, so build the request with its own request builder, which adds the
        plugin's key and login headers (never read here), and point it at path under the server's root.
        """
        from PyQt6.QtCore import QUrl

        build = getattr(device, "_createEmptyRequest", None)
        base = getattr(device, "_base_url", None)
        validate = getattr(device, "_validateManager", None)
        if not (callable(build) and callable(validate) and isinstance(base, str) and base):
            raise ToolCallError("This version of the OctoPrint Connection plugin doesn't let Moonraker's own API be "
                                "reached through its connection.")
        validate()
        manager = getattr(device, "_manager", None)
        if manager is None:
            raise ToolCallError("The OctoPrint Connection plugin has no network connection for %s." % device.getId())
        request = build(path)
        request.setUrl(QUrl(base + path))
        reply = manager.post(request, b"{}") if method == "POST" else manager.get(request)
        # Not registered with the device: its callbacks are filed by URL, and this answer is ours alone.
        reply.finished.connect(lambda: on_finished(reply))
        return reply

    # ---------------------------------------------------------- layer tracking
    def _remember_layer_index(self, data, job_name):
        index = _LayerIndex(data, job_name)
        with self._index_lock:
            kept = [i for i in self._layer_indexes if i.size != index.size]
            self._layer_indexes = kept[-(LAYER_INDEX_CACHE - 1):] + [index]
        return index

    def _gcode_signature(self):
        """Changes whenever Cura's G-code does: a new slice, or post-processing applied in place (main thread)."""
        app = self._app()
        gcode = getattr(app.getController().getScene(), "gcode_dict", {}).get(
            app.getMultiBuildPlateModel().activeBuildPlate) or []
        with self._cond:
            seq = self._state_seq
        return seq, len(gcode), len(gcode[0]) if gcode else 0, id(gcode)

    def _layer_index_for(self, size, file_name=None):
        """(layer index, exact) for the file OctoPrint is printing: G-code sent from here or Cura's current slice.

        exact is False when only the job name matches and the sizes are close: OctoPrint plugins can change a file
        on upload (e.g. add a display message per layer), so its copy isn't always byte-identical to Cura's.
        """
        with self._index_lock:
            for index in reversed(self._layer_indexes):
                if index.size == size:
                    return index, True

        def current():
            self._ensure_hooks()
            if self._backend_state() != int(BackendState.Done):
                return None, None, None
            signature = self._gcode_signature()
            if signature == self._index_checked_seq:
                return None, signature, None  # already indexed this G-code
            return self._write_gcode_text(), signature, self._app().getPrintInformation().jobName

        text, signature, job_name = self._main.run(current, timeout=120)
        if text is not None:
            self._index_checked_seq = signature
            self._current_index = _LayerIndex(text.encode("utf-8"), job_name)
            if self._current_index.size == size:
                return self._remember_layer_index(self._current_index.data, job_name), True
        stem = os.path.splitext(os.path.basename(file_name or ""))[0].lower()
        if stem:
            with self._index_lock:
                candidates = list(reversed(self._layer_indexes))
            if self._current_index is not None:
                candidates.append(self._current_index)
            for index in candidates:
                if (index.job_name or "").lower() == stem and abs(size - index.size) <= SIZE_TOLERANCE * index.size:
                    return index, False
        return None, False

    def _print_progress(self, wanted, timeout=10.0):
        def find():
            self._ensure_hooks()
            device = self._pick_device(wanted)
            return device.getId(), self._is_job_device(device), self._describe_device(device)

        device_id, octoprint, info = self._main.run(find)
        printers = info.get("printers") or []
        printer = printers[0] if printers else {}
        result = {"device": device_id, "connection": info.get("connection"), "printer_state": printer.get("state")}
        for key in ("bed_c", "hotends_c", "job"):
            if printer.get(key):
                result[key] = printer[key]
        if not octoprint:
            result["note"] = "Layer tracking needs an OctoPrint (or Moonraker) connection."
            return result
        moonraker = self._moonraker(device_id, timeout)
        try:
            if moonraker:
                job = self._moonraker_job(self._octoprint_api(device_id, MOONRAKER_JOB_QUERY, timeout, native=True))
            else:
                job = self._octoprint_job(self._octoprint_api(device_id, "job", timeout))
        except ToolCallError as exc:
            result["note"] = "Couldn't read the job from %s: %s" % ("Moonraker" if moonraker else "OctoPrint", exc)
            return result
        if moonraker:
            # Cura's model only has Moonraker's empty /api/job (or nothing, with the Moonraker plugin): use Klipper's.
            result.pop("job", None)
            live = job["live"]
            result["printer_state"] = job["public"].get("state") or result.get("printer_state")
            if "klipper" in live:
                result["klipper"] = live["klipper"]
                if "klipper_message" in live:
                    result["klipper_message"] = live["klipper_message"]
            if "bed_c" in live:
                result["bed_c"] = live["bed_c"]
            if "hotend_c" in live:
                result["hotends_c"] = [dict(extruder=0, **live["hotend_c"])]
        elif moonraker is None:
            result["note"] = ("Couldn't tell whether %s is OctoPrint or Moonraker (no answer from it), so this is the "
                              "OctoPrint view, which is empty on Moonraker." % device_id)
        result[job["server"]] = job["public"]
        size, filepos, file_name = job["size"], job["filepos"], job["name"]
        if size and filepos is not None:
            index, exact = self._layer_index_for(int(size), file_name)
            if index is not None and exact:
                layer = index.locate(filepos)
                layer["source"] = "the printing file matches G-code sliced in this Cura"
                result["layer"] = layer
            elif index is not None:
                # Same job, slightly different size: map the position proportionally.
                layer = index.locate(int(filepos) * index.size / float(size))
                layer["approximate"] = True
                layer["source"] = (
                    "The printer's copy of %s is %d bytes %s than the G-code Cura sliced (something such as an "
                    "OctoPrint plugin probably changed it on upload), so the layer is estimated from the position in "
                    "the file and may be off by a layer or two." % (file_name, abs(int(size) - index.size),
                                                                    "larger" if int(size) > index.size else "smaller"))
                result["layer"] = layer
            else:
                result["layer_note"] = ("The file being printed wasn't sliced in this Cura session (or the plate was "
                                        "re-sliced since), so its layer can't be worked out.")

        entry = self._history_find(size, file_name) if size else None
        if entry is not None:
            result["history_id"] = entry["id"]
            result["history_outcome"] = entry.get("outcome")
            if entry.get("outcome") == "sent" and job["ended"]:
                result["next_step"] = ("This print has %s. Ask the user how it turned out and record it with "
                                       "log_print(id=%d, ...)." % (job["ended"], entry["id"]))
        return result

    @staticmethod
    def _octoprint_job(data):
        """The job from OctoPrint's /api/job, in the form _print_progress uses."""
        file_info = (data.get("job") or {}).get("file") or {}
        progress = data.get("progress") or {}
        octo = {"state": data.get("state"), "file": file_info.get("name")}
        if file_info.get("size") is not None:
            octo["file_size_bytes"] = file_info["size"]
        completion = progress.get("completion")
        if completion is not None:
            octo["completion_pct"] = _r(completion, 1)
        for key, name in (("printTime", "print_time_s"), ("printTimeLeft", "print_time_left_s")):
            if progress.get(key) is not None:
                octo[name] = int(progress[key])
                octo[name[:-2]] = _format_duration(progress[key])
        if progress.get("printTimeLeftOrigin"):
            octo["time_left_estimate"] = progress["printTimeLeftOrigin"]
        state = (data.get("state") or "").lower()
        ended = completion is not None and completion >= 100 \
            and not state.startswith(("printing", "paused", "pausing", "finishing"))
        return {"server": "octoprint", "public": octo, "name": file_info.get("name"), "size": file_info.get("size"),
                "filepos": progress.get("filepos"), "ended": "finished" if ended else None}

    @staticmethod
    def _moonraker_job(data):
        """The job from Klipper's print_stats and virtual_sdcard (through Moonraker), in the same form."""
        status = (data.get("result") or {}).get("status") or {}
        stats = status.get("print_stats") or {}
        card = status.get("virtual_sdcard") or {}
        state = stats.get("state")
        name = stats.get("filename") or None
        size = card.get("file_size") or None
        idle = state in (None, "standby") and not name
        public = {"state": state, "file": name}
        if not idle:
            if size:
                public["file_size_bytes"] = size
            progress = card.get("progress")
            if isinstance(progress, (int, float)):
                public["completion_pct"] = _r(progress * 100, 1)
            printing = stats.get("print_duration")
            if isinstance(printing, (int, float)):
                public["print_time_s"] = int(printing)
                public["print_time"] = _format_duration(printing)
                if state in ("printing", "paused") and isinstance(progress, (int, float)) and 0.02 <= progress < 1:
                    left = printing / progress - printing
                    public["print_time_left_s"] = int(left)
                    public["print_time_left"] = _format_duration(left)
                    public["time_left_estimate"] = "from the position in the file (Klipper has no slicer estimate)"
            info = stats.get("info") or {}
            if info.get("total_layer"):
                public["printer_layer"] = {"current": info.get("current_layer"), "total": info.get("total_layer")}
            if stats.get("message"):
                public["message"] = stats["message"]
        ended = {"complete": "finished", "cancelled": "been cancelled", "error": "stopped with an error"}.get(state)
        live = {}
        webhooks = status.get("webhooks") or {}
        if webhooks.get("state"):
            live["klipper"] = webhooks["state"]  # ready, startup, shutdown or error
            if webhooks["state"] != "ready" and webhooks.get("state_message"):
                live["klipper_message"] = str(webhooks["state_message"])[:300]
        for key, name in (("heater_bed", "bed_c"), ("extruder", "hotend_c")):
            heater = status.get(key) or {}
            if isinstance(heater.get("temperature"), (int, float)):
                live[name] = {"actual": _r(heater["temperature"], 1), "target": _r(heater.get("target"), 1)}
        return {"server": "moonraker", "public": public, "name": name, "size": size,
                "filepos": card.get("file_position") if not idle else None, "ended": ended, "live": live}

    def _tool_get_print_progress(self, args):
        return self._print_progress(args.get("device"), float(args.get("timeout_s", 10)))

    # ------------------------------------------------------------------ camera
    @staticmethod
    def _webcams(device):
        if type(device).__name__ == "MoonrakerOutputDevice":
            # The Moonraker plugin keeps one camera URL (its "Camera URL" setting) on the printer model.
            printer = getattr(device, "activePrinter", None)
            url = getattr(printer, "cameraUrl", None)
            text = url.toString() if url is not None and hasattr(url, "toString") else str(url or "")
            if not text:
                return []
            try:
                rotation = int(float(getattr(printer, "cameraImageRotation", 0) or 0))
            except (TypeError, ValueError):
                rotation = 0
            return [{"name": "_default", "stream_url": text, "rotation": rotation,
                     "mirror": bool(getattr(printer, "cameraImageMirror", False))}]
        model = getattr(device, "webcamsModel", None)
        items = getattr(model, "items", None) if model is not None else None
        if callable(items):
            items = items()
        return [dict(item) for item in (items or []) if item.get("stream_url")]

    @staticmethod
    def _camera_name(camera):
        name = camera.get("name") or "_default"
        return "default" if name == "_default" else name

    def _find_camera(self, wanted, camera):
        """(device id, camera dict, all camera names) on the main thread."""
        devices = [d for d in self._printer_devices() if not wanted or d.getId() == wanted]
        if wanted and not devices:
            raise ToolCallError("No printer device %r." % wanted)
        cameras = [(d, c) for d in devices for c in self._webcams(d)]
        if not cameras:
            raise ToolCallError("No camera is set up%s. Cura gets cameras from OctoPrint's webcam settings (they "
                                "show in Cura's Monitor tab) or from the Moonraker plugin's Camera URL setting."
                                % (" for %s" % wanted if wanted else ""))
        names = [self._camera_name(c) for _, c in cameras]
        if camera is None:
            chosen = cameras[0]
        elif isinstance(camera, int) and not isinstance(camera, bool):
            if not 0 <= camera < len(cameras):
                raise ToolCallError("camera must be 0..%d" % (len(cameras) - 1))
            chosen = cameras[camera]
        else:
            matches = [pair for pair, name in zip(cameras, names) if name.lower() == str(camera).strip().lower()]
            if not matches:
                raise ToolCallError("No camera %r. Cameras: %s" % (camera, ", ".join(names)))
            chosen = matches[0]
        return chosen[0].getId(), dict(chosen[1]), names

    def _fetch_camera_image(self, stream_url, timeout):
        """JPEG/PNG bytes from a webcam: its snapshot URL if it has one, else the first frame of the stream."""
        headers = {"User-Agent": "%s/%s" % (SERVER_NAME, SERVER_VERSION)}
        auth = None
        parts = urllib.parse.urlsplit(stream_url)
        if parts.username is not None:
            # The plugin puts OctoPrint's HTTP basic-auth login into the URL when one is configured. Send it the
            # way the plugin's camera view does (never to a redirect target), and never show it.
            login = "%s:%s" % (urllib.parse.unquote(parts.username), urllib.parse.unquote(parts.password or ""))
            auth = "Basic " + base64.b64encode(login.encode("utf-8")).decode("ascii")
            stream_url = _redact_url(stream_url)
        candidates = [url for url in (_snapshot_url(stream_url), stream_url) if url]
        errors = []
        for url in candidates:
            request = urllib.request.Request(url, headers=headers)
            if auth:
                request.add_unredirected_header("Authorization", auth)
            try:
                data = self._read_camera(request, timeout)
            except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
                errors.append("%s: %s" % (url, getattr(exc, "reason", None) or exc))
                continue
            if data:
                return data, url
            errors.append("%s: no image in the response" % url)
        raise ToolCallError("Couldn't get an image from the camera. %s" % "; ".join(errors))

    @staticmethod
    def _read_camera(request, timeout):
        # Cameras sit on the local network: go there directly, not through a system proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if content_type.startswith("multipart/"):
                return _first_mjpeg_frame(response)
            data = response.read(CAMERA_MAX_BYTES + 1)
        if len(data) > CAMERA_MAX_BYTES:
            raise ValueError("the image is larger than 8 MB")
        return data if data.startswith((b"\xff\xd8", b"\x89PNG")) else None

    @staticmethod
    def _prepare_image(data, rotation=0, mirror=False, max_size=1280):
        """Turn the image like Cura's Monitor tab shows it and fit it in max_size; returns (bytes, mime, w, h)."""
        from PyQt6.QtGui import QImage, QTransform

        mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
        image = QImage.fromData(data)
        if image is None or image.isNull():
            return data, mime, None, None
        changed = False
        if mirror:
            image = image.mirrored(False, True)  # NetworkMJPGImage paints QImage.mirrored(), a vertical flip
            changed = True
        if rotation % 360:
            image = image.transformed(QTransform().rotate(rotation))
            changed = True
        if max(image.width(), image.height()) > max_size:
            image = image.scaled(max_size, max_size, Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
            changed = True
        if not changed:
            return data, mime, image.width(), image.height()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "JPG", 85)
        encoded = bytes(buffer.data())
        buffer.close()
        return encoded, "image/jpeg", image.width(), image.height()

    def _grab_camera(self, wanted, camera, max_size, timeout):
        device_id, cam, names = self._main.run(lambda: self._find_camera(wanted, camera))
        data, url = self._fetch_camera_image(cam["stream_url"], timeout)
        rotation, mirror = int(cam.get("rotation") or 0), bool(cam.get("mirror"))
        image, mime, width, height = self._prepare_image(data, rotation, mirror, max_size)
        info = {"device": device_id, "camera": self._camera_name(cam), "captured_at": _now_iso(),
                "source": _redact_url(url)}
        if len(names) > 1:
            info["cameras"] = names
        if width:
            info["width"], info["height"] = width, height
        if rotation % 360 or mirror:
            info["orientation"] = "turned as in Cura's Monitor tab (rotation %d, mirrored %s)" % (rotation, mirror)
        return image, mime, info

    def _tool_get_webcam_snapshot(self, args):
        max_size = max(160, min(4096, int(args.get("max_size", 1280))))
        timeout = float(args.get("timeout_s", 15))
        image, mime, info = self._grab_camera(args.get("device"), args.get("camera"), max_size, timeout)
        if args.get("include_status", True):
            try:
                info["print"] = self._print_progress(info["device"], timeout=min(timeout, 8.0))
            except ToolCallError as exc:
                info["print"] = {"note": str(exc)}
        return _Raw({
            "content": [
                {"type": "text", "text": json.dumps(info, indent=2, ensure_ascii=False, default=_json_default)},
                {"type": "image", "data": base64.b64encode(image).decode("ascii"), "mimeType": mime},
            ],
            "isError": False,
        })

    # ------------------------------------------------------------ print history
    @staticmethod
    def _history_dir():
        override = os.environ.get("CURA_MCP_HISTORY_DIR")
        if override:
            return override
        from UM.Resources import Resources
        # Next to Cura's per-version folders (e.g. %APPDATA%\cura), so the history survives Cura upgrades.
        return os.path.join(os.path.dirname(os.path.normpath(Resources.getDataStoragePath())), "mcp_print_history")

    def _history_path(self):
        return os.path.join(self._history_dir(), "history.json")

    def _history_load(self):
        path = self._history_path()
        if not os.path.exists(path):
            return {"version": 1, "prints": []}
        try:
            with open(path, encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ToolCallError("Can't read the print history %s: %s" % (path, exc))
        if not isinstance(doc, dict) or not isinstance(doc.get("prints"), list):
            raise ToolCallError("%s isn't a print history file." % path)
        return doc

    def _history_save(self, doc):
        os.makedirs(self._history_dir(), exist_ok=True)
        path = self._history_path()
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=1, ensure_ascii=False, default=_json_default)
        os.replace(temp, path)

    def _history_find(self, size, file_name=None):
        """The recorded print of a file: same size, else same job name and a size within SIZE_TOLERANCE."""
        try:
            with self._history_lock:
                prints = self._history_load()["prints"]
        except ToolCallError:
            return None
        for entry in reversed(prints):
            if entry.get("file_size_bytes") == size:
                return entry
        stem = os.path.splitext(os.path.basename(file_name or ""))[0].lower()
        for entry in reversed(prints):
            recorded = entry.get("file_size_bytes")
            close = recorded and abs(size - recorded) <= SIZE_TOLERANCE * recorded
            if stem and close and (entry.get("job_name") or "").lower() == stem:
                return entry
        return None

    def _print_context(self):
        """What is being printed and how: printer, materials, quality, key settings, changes (main thread)."""
        app = self._app()
        stack = self._global_stack()
        machine_manager = app.getMachineManager()
        extruders = [e for e in stack.extruderList if e.isEnabled] or list(stack.extruderList)
        quality = {"quality_type": machine_manager.activeQualityType, "intent": machine_manager.activeIntentCategory}
        if stack.qualityChanges.getId() != "empty_quality_changes":
            quality["custom_profile"] = stack.qualityChanges.getName()
        main = extruders[0] if extruders else stack
        settings = {}
        for key in KEY_SETTINGS:
            try:
                value = main.getProperty(key, "value")
            except Exception:
                value = None
            if value is not None:
                settings[key] = value
        changes = {}
        for label, container_stack in [("global", stack)] + [
                ("extruder_%d" % i, e) for i, e in enumerate(stack.extruderList)]:
            keys = sorted(container_stack.userChanges.getAllKeys())
            if keys:
                changes[label] = {key: container_stack.getProperty(key, "value") for key in keys}
        context = {
            "printer": {"name": stack.getName(), "definition": stack.definition.getId()},
            "extruders": [self._describe_extruder(e) for e in extruders],
            "quality": quality,
            "settings": settings,
            "user_changes": changes,
            "objects": [{"name": d["name"], "size_mm": d.get("size")}
                        for d in (self._describe(n, brief=True) for n in self._top_level_nodes())],
        }
        record = self._calibration_record(stack)
        if record is not None and self._calibration_on_plate(record):
            context["calibration"] = self._calibration_public(record)
        if self._backend_state() == int(BackendState.Done):
            info = app.getPrintInformation()
            context["estimate"] = {
                "print_time_s": int(info.currentPrintTime),
                "print_time": _format_duration(int(info.currentPrintTime)),
                "weight_g": _r(sum(float(w) for w in (info.materialWeights or [])), 1),
            }
        return context

    def _history_add(self, context, source, **fields):
        with self._history_lock:
            doc = self._history_load()
            entry = {"id": max([p.get("id", 0) for p in doc["prints"]] + [0]) + 1, "created": _now_iso(),
                     "source": source, "outcome": "sent"}
            entry.update(fields)
            entry.update(context)
            doc["prints"].append(entry)
            self._history_save(doc)
        return entry

    @staticmethod
    def _history_row(entry):
        """Short form of a history entry for listings."""
        row = {key: entry.get(key) for key in ("id", "created", "job_name", "outcome", "rating", "defects", "notes",
                                               "lessons") if entry.get(key) not in (None, [], "")}
        row["printer"] = (entry.get("printer") or {}).get("name")
        row["materials"] = ["%s %s" % (e.get("material_brand") or "", e.get("material") or "")
                            for e in entry.get("extruders") or []]
        row["materials"] = [m.strip() for m in row["materials"]]
        nozzles = [e.get("nozzle") for e in entry.get("extruders") or [] if e.get("nozzle")]
        if nozzles:
            row["nozzles"] = nozzles
        quality = entry.get("quality") or {}
        row["quality"] = quality.get("custom_profile") or quality.get("quality_type")
        if entry.get("user_changes"):
            row["user_changes"] = entry["user_changes"]
        estimate = entry.get("estimate") or {}
        if estimate.get("print_time"):
            row["estimated_time"] = estimate["print_time"]
        if entry.get("photos"):
            row["photos"] = len(entry["photos"])
        calibration = entry.get("calibration")
        if isinstance(calibration, dict):
            row["calibration"] = {key: calibration.get(key) for key in ("kind", "setting", "values", "best_value")
                                  if calibration.get(key) is not None}
        return row

    def _tool_log_print(self, args):
        entry_id = args.get("id")
        outcome = args.get("outcome")
        if outcome is not None and outcome not in PRINT_OUTCOMES[1:]:
            raise ToolCallError("outcome must be one of %s" % ", ".join(PRINT_OUTCOMES[1:]))
        if entry_id is None and outcome is None:
            raise ToolCallError("Give the outcome of the print (or the id of a recorded print to update).")
        rating = args.get("rating")
        if rating is not None and (isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5):
            raise ToolCallError("rating must be a whole number from 1 to 5")
        defects = args.get("defects")
        if defects is not None:
            if not isinstance(defects, list) or any(d not in PRINT_DEFECTS for d in defects):
                raise ToolCallError("defects must be a list of: %s" % ", ".join(PRINT_DEFECTS))
        texts = {}
        for key in ("notes", "lesson", "job_name"):
            value = args.get(key)
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise ToolCallError("%s must be a non-empty string" % key)
                texts[key] = value.strip()
        best_value = args.get("best_value")
        if best_value is not None and (isinstance(best_value, bool) or not isinstance(best_value, (int, float))):
            raise ToolCallError("best_value must be a number")
        photos = args.get("photos") or []
        for path in photos:
            if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isfile(path):
                raise ToolCallError("Photo not found (give absolute paths): %s" % path)
            if not path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".heic")):
                raise ToolCallError("Photos must be JPEG, PNG, WebP or HEIC files: %s" % path)

        warnings = []
        camera = None
        if args.get("attach_webcam_snapshot"):
            try:
                image, mime, info = self._grab_camera(args.get("device"), None, 1920, 15.0)
                camera = (image, ".png" if mime == "image/png" else ".jpg")
            except ToolCallError as exc:
                warnings.append("No webcam photo: %s" % exc)
        context = self._main.run(self._print_context) if entry_id is None else None

        with self._history_lock:
            doc = self._history_load()
            if entry_id is None:
                entry = {"id": max([p.get("id", 0) for p in doc["prints"]] + [0]) + 1, "created": _now_iso(),
                         "source": "log_print",
                         "note": "Printer, material and settings are as Cura had them when this was logged."}
                entry.update(context)
                doc["prints"].append(entry)
            else:
                entry = next((p for p in doc["prints"] if p.get("id") == entry_id), None)
                if entry is None:
                    raise ToolCallError("No recorded print #%s. get_print_history lists them." % entry_id)
            if best_value is not None:
                calibration = entry.get("calibration")
                if not isinstance(calibration, dict):
                    raise ToolCallError("best_value is for calibration prints, and print #%s isn't one." % entry["id"])
                if calibration.get("values") and not any(_same_value(best_value, v) for v in calibration["values"]):
                    warnings.append("%s isn't one of the tested values (%s)." % (
                        _num(best_value), ", ".join(_num(v) for v in calibration["values"])))
                calibration["best_value"] = best_value
            if outcome is not None:
                entry["outcome"] = outcome
            if rating is not None:
                entry["rating"] = rating
            if defects is not None:
                entry["defects"] = defects
            if "job_name" in texts:
                entry["job_name"] = texts["job_name"]
            for key, field in (("notes", "notes"), ("lesson", "lessons")):
                if key in texts:
                    existing = entry.get(field) or []
                    if isinstance(existing, str):
                        existing = [existing]
                    if texts[key] not in existing:
                        existing.append(texts[key])
                    entry[field] = existing
            folder = os.path.join(self._history_dir(), "photos")
            stored = entry.setdefault("photos", [])
            sources = [(None, path) for path in photos] + ([camera] if camera else [])
            if sources:
                os.makedirs(folder, exist_ok=True)
            for item in sources:
                name = "print-%d-%d" % (entry["id"], len(stored) + 1)
                if item[0] is None:
                    name += os.path.splitext(item[1])[1].lower()
                    shutil.copyfile(item[1], os.path.join(folder, name))
                else:
                    name += item[1]
                    with open(os.path.join(folder, name), "wb") as handle:
                        handle.write(item[0])
                stored.append("photos/" + name)
            if not stored:
                entry.pop("photos", None)
            entry["updated"] = _now_iso()
            self._history_save(doc)

        result = {"recorded": self._history_row(entry), "history_file": self._history_path()}
        if warnings:
            result["warnings"] = warnings
        return result

    def _tool_get_print_history(self, args):
        entry_id = args.get("id")
        with self._history_lock:
            prints = self._history_load()["prints"]
        if entry_id is not None:
            entry = next((p for p in prints if p.get("id") == entry_id), None)
            if entry is None:
                raise ToolCallError("No recorded print #%s." % entry_id)
            if not args.get("include_photos") or not entry.get("photos"):
                return dict(entry, history_file=self._history_path())
            content = [{"type": "text", "text": json.dumps(entry, indent=2, ensure_ascii=False,
                                                            default=_json_default)}]
            for relative in entry["photos"][-4:]:
                path = os.path.join(self._history_dir(), relative)
                try:
                    with open(path, "rb") as handle:
                        data = handle.read()
                except OSError:
                    continue
                if not data.startswith((b"\xff\xd8", b"\x89PNG")):
                    continue  # WebP/HEIC are kept on disk but not sent as images
                image, mime, _, _ = self._prepare_image(data, max_size=1024)
                content.append({"type": "image", "data": base64.b64encode(image).decode("ascii"), "mimeType": mime})
            return _Raw({"content": content, "isError": False})

        def matches(entry):
            if args.get("outcome") and entry.get("outcome") != args["outcome"]:
                return False
            if args.get("defect") and args["defect"] not in (entry.get("defects") or []):
                return False
            if args.get("printer") and args["printer"].lower() not in (
                    (entry.get("printer") or {}).get("name") or "").lower():
                return False
            if args.get("material"):
                wanted = args["material"].lower()
                text = " ".join("%s %s %s" % (e.get("material_brand"), e.get("material"), e.get("material_type"))
                                for e in entry.get("extruders") or []).lower()
                if wanted not in text:
                    return False
            if args.get("query"):
                wanted = args["query"].lower()
                text = " ".join([entry.get("job_name") or "", (entry.get("calibration") or {}).get("kind") or ""]
                                + list(entry.get("notes") or [])
                                + list(entry.get("lessons") or [])
                                + [o.get("name") or "" for o in entry.get("objects") or []]).lower()
                if wanted not in text:
                    return False
            return True

        selected = [entry for entry in prints if matches(entry)]
        limit = max(1, min(100, int(args.get("limit", 20))))
        outcomes, defects = {}, {}
        for entry in selected:
            outcomes[entry.get("outcome") or "unknown"] = outcomes.get(entry.get("outcome") or "unknown", 0) + 1
            for defect in entry.get("defects") or []:
                defects[defect] = defects.get(defect, 0) + 1
        return {
            "history_file": self._history_path(),
            "summary": {
                "prints": len(selected),
                "by_outcome": outcomes,
                "defects": dict(sorted(defects.items(), key=lambda item: -item[1])),
            },
            "prints": [self._history_row(entry) for entry in reversed(selected)][:limit],
        }

    # ========================================================= custom profiles
    def _quality_management_model(self):
        """Cura's QualityManagementModel (the Manage Profiles dialog's model), which creates and deletes profiles."""
        getter = getattr(self._app(), "getQualityManagementModel", None)
        if getter is not None:
            return getter()
        if self._quality_model is None:
            from cura.Machines.Models.QualityManagementModel import QualityManagementModel
            self._quality_model = QualityManagementModel()
        return self._quality_model

    @staticmethod
    def _custom_profile_groups(name=None):
        groups = list(ContainerTree.getInstance().getCurrentQualityChangesGroups())
        if name is None:
            return groups
        return [g for g in groups if g.name == name] or [g for g in groups if g.name.lower() == name.lower()]

    @staticmethod
    def _active_custom_profile(stack):
        container = stack.qualityChanges
        return None if container.getId() == "empty_quality_changes" else container.getName()

    @staticmethod
    def _stacks_by_label(stack):
        return [("global", stack)] + [("extruder_%d" % i, e) for i, e in enumerate(stack.extruderList)]

    def _custom_profile_settings(self, stack):
        """Settings stored in the active custom profile, per stack, with their effective values."""
        stored = {}
        for label, target in self._stacks_by_label(stack):
            container = target.qualityChanges
            if container.getId() == "empty_quality_changes":
                continue
            keys = sorted(container.getAllKeys())
            if keys:
                stored[label] = {key: target.getProperty(key, "value") for key in keys}
        return stored

    def _tool_save_custom_profile(self, args):
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolCallError("name must be a non-empty profile name")
        name = name.strip()

        def run():
            stack = self._global_stack()
            machine_manager = self._app().getMachineManager()
            active = self._active_custom_profile(stack)
            moved = {}
            for label, target in self._stacks_by_label(stack):
                keys = sorted(target.userChanges.getAllKeys())
                if keys:
                    moved[label] = {key: target.getProperty(key, "value") for key in keys}
            result = {}
            if active is not None and active.lower() == name.lower():
                from cura.Settings.ContainerManager import ContainerManager
                if not ContainerManager.getInstance().updateQualityChanges():
                    raise ToolCallError("Cura could not update the custom profile %r (see cura.log)." % active)
                result["updated"] = active
            else:
                if self._custom_profile_groups(name):
                    raise ToolCallError(
                        "A custom profile named %r already exists. Pick another name, or activate it with "
                        "set_quality_profile(custom_profile=...) and save again to update it." % name)
                before = {g.name for g in self._custom_profile_groups()}
                self._quality_management_model().createQualityChanges(name, False)
                created = [g for g in self._custom_profile_groups() if g.name not in before]
                if not created:
                    raise ToolCallError("Cura did not create the profile (see cura.log).")
                machine_manager.setQualityChangesGroup(created[0], no_dialog=True)
                result["created"] = created[0].name
                if created[0].name != name:
                    result["note"] = "Cura named it %r because %r is already used." % (created[0].name, name)
            result["active_profile"] = machine_manager.activeQualityOrQualityChangesName
            result["based_on_quality"] = machine_manager.activeQualityType
            result["moved_from_user_changes"] = moved
            result["profile_settings"] = self._custom_profile_settings(stack)
            if not moved:
                result.setdefault("note", "There were no setting changes to move into the profile.")
            return result
        return self._main.run(run)

    def _tool_delete_custom_profile(self, args):
        if args.get("confirm") is not True:
            raise ToolCallError("delete_custom_profile deletes the profile permanently. Ask the user, then call it "
                                "again with confirm=true.")
        name = (args.get("name") or "").strip()
        if not name:
            raise ToolCallError("name must be the custom profile's name")

        def run():
            stack = self._global_stack()
            match = self._custom_profile_groups(name)
            if not match:
                raise ToolCallError("No custom profile named %r. Available: %s" % (
                    name, ", ".join(g.name for g in self._custom_profile_groups()) or "none"))
            group = match[0]
            was_active = self._active_custom_profile(stack) == group.name
            self._quality_management_model().removeQualityChangesGroup(group)
            machine_manager = self._app().getMachineManager()
            result = {"deleted": group.name, "was_active": was_active,
                      "active_profile": machine_manager.activeQualityOrQualityChangesName}
            if was_active:
                result["note"] = ("It was the active profile, so the printer now uses the built-in %s profile "
                                  "without its settings." % machine_manager.activeQualityOrQualityChangesName)
            return result
        return self._main.run(run)

    # ============================================================ calibration
    def _calibration_record(self, stack):
        raw = stack.getMetaDataEntry(CALIBRATION_META) if stack is not None else None
        if not raw:
            return None
        try:
            record = json.loads(raw)
        except ValueError:
            return None
        return record if isinstance(record, dict) and record.get("kind") else None

    def _calibration_on_plate(self, record):
        """True if every object on the plate is one of the calibration's objects."""
        wanted = {(o.get("id"), o.get("name")) for o in record.get("objects") or []}
        nodes = self._top_level_nodes()
        return bool(nodes) and all((node._mcp_id, node.getName()) in wanted for node in nodes)

    @staticmethod
    def _calibration_public(record):
        keys = ("kind", "setting", "unit", "parameter", "current", "values", "bands", "objects", "squares",
                "how_to_read", "created", "best_value")
        return {key: record[key] for key in keys if record.get(key) is not None}

    def _calibration_script_entries(self, stack, record):
        """(all stored post-processing entries, indexes of the ones this calibration added)."""
        entries = [entry for entry in (stack.getMetaDataEntry(POST_PROCESSING_META) or "").split("\n") if entry]
        remaining = list(record.get("scripts") or [])
        matched = []
        for index, entry in enumerate(entries):
            section, settings = _parse_script_entry(entry)
            for signature in remaining:
                if section == signature["section"] and all(
                        _same_value(settings.get(key), value) for key, value in signature["settings"].items()):
                    matched.append(index)
                    remaining.remove(signature)
                    break
        return entries, matched

    def _calibration_status(self):
        """The calibration set up on the active printer, if any (main thread)."""
        stack = self._global_stack(required=False)
        record = self._calibration_record(stack)
        if record is None:
            return None
        _entries, matched = self._calibration_script_entries(stack, record)
        return {"record": record, "scripts_active": len(matched), "on_plate": self._calibration_on_plate(record)}

    def _check_calibration_scripts(self, status):
        if status and status["scripts_active"] and not status["on_plate"]:
            raise ToolCallError(
                "The %s's ChangeAtZ post-processing scripts are still active (they change %s at set heights), but "
                "the build plate has other objects. Call clear_calibration first, or prepare_calibration_print "
                "again." % (status["record"]["kind"].replace("_", " "), status["record"].get("setting")))

    def _remove_calibration(self, stack):
        """Remove this calibration's scripts and its record. Returns the number of scripts removed (main thread)."""
        record = self._calibration_record(stack)
        removed = 0
        if record is not None:
            entries, matched = self._calibration_script_entries(stack, record)
            if matched:
                stack.setMetaDataEntry(POST_PROCESSING_META,
                                       "\n".join(entry for i, entry in enumerate(entries) if i not in matched))
                removed = len(matched)
        if stack.getMetaDataEntry(CALIBRATION_META):
            stack.setMetaDataEntry(CALIBRATION_META, "")
        return removed

    def _delete_nodes(self, ids):
        nodes = [node for node in self._top_level_nodes() if node._mcp_id in ids]
        if nodes:
            operation = GroupedOperation()
            for node in nodes:
                if Selection.isSelected(node):
                    Selection.remove(node)
                operation.addOperation(RemoveSceneNodeOperation(node))
            operation.push()
        return nodes

    @staticmethod
    def _calibration_values(kind, parameter, values, current):
        """Validated values to test, defaulting to a range around the current setting."""
        if kind == "temperature_tower":
            limits, digits = (150.0, 300.0), 0
            centre = 5 * round(float(current) / 5.0)
            default = [centre + 15 - 5 * i for i in range(7)]
        elif kind == "retraction_tower" and parameter == "speed":
            limits, digits = (5.0, 100.0), 1
            step = 10.0 if current >= 20 else 5.0
            default = [max(5.0, float(current) + step * (i - 2)) for i in range(5)]
            default = sorted(set(default))
        elif kind == "retraction_tower":
            limits, digits = (0.0, 10.0), 2
            step = 0.2 if current <= 2 else 1.0
            start = max(0.0, float(current) - 3 * step)
            default = [start + step * i for i in range(6)]
        else:  # flow
            limits, digits = (50.0, 150.0), 1
            default = [float(current) + 5 * (i - 2) for i in range(5)]
        chosen = default if values is None else values
        if not isinstance(chosen, list) or not 2 <= len(chosen) <= 10 or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) for v in chosen):
            raise ToolCallError("values must be a list of 2 to 10 numbers")
        out = []
        for value in chosen:
            if not limits[0] <= value <= limits[1]:
                raise ToolCallError("%s is outside the range allowed for this test (%s to %s)." % (
                    _num(value), _num(limits[0]), _num(limits[1])))
            value = round(float(value), digits)
            out.append(int(value) if digits == 0 or value == int(value) else value)
        return out

    def _calibration_plan(self, kind, parameter, values, band_height, replace):
        """Validate, work out the geometry and values, and clear the way (main thread)."""
        stack = self._global_stack()
        ext = stack.extruderList[0] if stack.extruderList else stack
        setting, unit = CALIBRATION_KINDS[kind]
        warnings = []
        if kind == "retraction_tower":
            if parameter == "speed":
                setting, unit = "retraction_speed", "mm/s"
            if not ext.getProperty("retraction_enable", "value"):
                raise ToolCallError("Retraction is off (retraction_enable). Turn it on with set_settings first.")
            if stack.getProperty("relative_extrusion", "value"):
                raise ToolCallError("The retraction tower needs absolute extrusion: ChangeAtZ can't change "
                                    "retractions when relative_extrusion is on.")
            if stack.getProperty("machine_firmware_retract", "value"):
                raise ToolCallError("This printer uses firmware retraction (G10/G11), which ChangeAtZ's linear mode "
                                    "can't change.")
        plan = {"kind": kind, "setting": setting, "unit": unit, "warnings": warnings, "files": []}
        if kind == "retraction_tower":
            plan["parameter"] = parameter
        width = stack.getProperty("machine_width", "value")
        depth = stack.getProperty("machine_depth", "value")
        height = stack.getProperty("machine_height", "value")

        if kind == "first_layer":
            if values is not None:
                warnings.append("values are ignored for the first-layer test.")
            layer = float(stack.getProperty("layer_height_0", "value"))
            half = FIRST_LAYER_SQUARE_MM / 2.0
            if stack.getProperty("machine_shape", "value") == "elliptic":
                radius = min(width, depth) / 2.0 - FIRST_LAYER_EDGE_MM - half
                dx = dy = radius / math.sqrt(2.0)
            else:
                dx = width / 2.0 - FIRST_LAYER_EDGE_MM - half
                dy = depth / 2.0 - FIRST_LAYER_EDGE_MM - half
            if dx < FIRST_LAYER_SQUARE_MM or dy < FIRST_LAYER_SQUARE_MM:
                raise ToolCallError("The build plate is too small for the first-layer test.")
            spots = [("front left", -dx, -dy), ("front right", dx, -dy), ("centre", 0.0, 0.0),
                     ("back left", -dx, dy), ("back right", dx, dy)]
            boxes = [(x - half, y - half, 0.0, x + half, y + half, layer) for _n, x, y in spots]
            plan["files"].append({"file": "first_layer_test.stl", "boxes": boxes, "x": 0.0, "y": 0.0})
            plan["squares"] = [{"where": n, "x_mm": _r(x, 1), "y_mm": _r(y, 1)} for n, x, y in spots]
            plan["how_to_read"] = (
                "Five one-layer squares (%s mm thick): front left, front right, centre, back left, back right. "
                "Good: lines squished into a smooth, closed surface. Gaps between lines or round, loose lines: the "
                "nozzle is too high there. Rough, ploughed or see-through ridges: too low. Adjust the bed screws "
                "(or Z offset) where the squares differ, then print it again." % _num(layer))
            return self._clear_for_calibration(stack, plan, replace)

        current = ext.getProperty(setting, "value")
        plan["current"] = current
        plan["values"] = self._calibration_values(kind, parameter, values, current)
        if kind == "flow":
            count = len(plan["values"])
            columns = min(5, count)
            rows = int(math.ceil(count / float(columns)))
            if columns * FLOW_SPACING_MM > width - 10 or rows * FLOW_SPACING_MM > depth - 10:
                raise ToolCallError("The flow squares don't fit on this build plate; test fewer values.")
            half = FLOW_SQUARE_MM / 2.0
            for i, value in enumerate(plan["values"]):
                row, column = divmod(i, columns)
                in_row = min(columns, count - row * columns)
                plan["files"].append({
                    "file": "flow_%s.stl" % _num(value), "value": value,
                    "boxes": [(-half, -half, 0.0, half, half, FLOW_HEIGHT_MM)],
                    "x": (column - (in_row - 1) / 2.0) * FLOW_SPACING_MM,
                    "y": (row - (rows - 1) / 2.0) * FLOW_SPACING_MM,
                    "object_settings": {"material_flow": value},
                })
            plan["how_to_read"] = (
                "One square per flow rate, front row left to right, then the next row back (%s %%). Look at the top "
                "surfaces: gaps between lines mean under-extrusion, ridges or a rough, raised surface mean "
                "over-extrusion. Pick the smoothest closed surface and set material_flow to it."
                % ", ".join(_num(v) for v in plan["values"]))
            return self._clear_for_calibration(stack, plan, replace)

        # Towers.
        count = len(plan["values"])
        total = TOWER_BASE_MM + count * band_height
        if total > height - 1:
            raise ToolCallError("A %d-band tower is %.0f mm tall, more than this printer's %.0f mm. Use fewer values "
                                "or a lower band_height_mm." % (count, total, height))
        plan["bands"] = [{"value": value, "z_from_mm": _r(TOWER_BASE_MM + i * band_height, 3),
                          "z_to_mm": _r(TOWER_BASE_MM + (i + 1) * band_height, 3)}
                         for i, value in enumerate(plan["values"])]
        plan["files"].append({"file": kind + ".stl", "boxes": _tower_boxes(count, band_height), "x": 0.0, "y": 0.0})
        scripts = []
        for band in plan["bands"]:
            settings = {"caz_enabled": True, "a_trigger": "height", "b_targetZ": band["z_from_mm"],
                        "c_behavior": "keep_value", "caz_output_to_display": True}
            if kind == "temperature_tower":
                settings.update({"i1_Change_extruderOne": True, "i2_extruderOne": band["value"]})
            elif parameter == "speed":
                settings.update({"caz_change_retract": True, "caz_retractstyle": "linear",
                                 "caz_change_retractfeedrate": True, "caz_retractfeedrate": band["value"]})
            else:
                settings.update({"caz_change_retract": True, "caz_retractstyle": "linear",
                                 "caz_change_retractlength": True, "caz_retractlength": band["value"]})
            scripts.append({"section": "ChangeAtZ", "settings": settings})
        plan["scripts"] = scripts
        bands_text = "; ".join("%s %s at z %s-%s mm" % (_num(b["value"]), unit, _num(b["z_from_mm"]),
                                                       _num(b["z_to_mm"])) for b in plan["bands"])
        if kind == "temperature_tower":
            plan["how_to_read"] = (
                "Bands from the bottom: %s. Each band ends in a bridge between the two pillars. Pick the band with "
                "the least stringing between the pillars, a clean bridge and a smooth surface; hotter bands string "
                "more, colder ones bond worse (try snapping the tower: weak bands break). Then set "
                "material_print_temperature to it. The printer's display shows the band's value." % bands_text)
        else:
            plan["how_to_read"] = (
                "Bands from the bottom: %s. Look at the strings between the two pillars: pick the lowest value "
                "with no (or only wispy) strings. Too much retraction can grind the filament or leave gaps. Then "
                "set %s to it." % (bands_text, setting))
        return self._clear_for_calibration(stack, plan, replace)

    def _clear_for_calibration(self, stack, plan, replace):
        nodes = self._top_level_nodes()
        if nodes and not replace:
            raise ToolCallError("The build plate has %d object(s). Pass replace_objects=true to clear it (undoable "
                                "with undo), or clear it yourself first." % len(nodes))
        removed = self._remove_calibration(stack)
        if removed:
            plan["warnings"].append("Removed the %d scripts of the previous calibration." % removed)
        if nodes:
            self._app().deleteAll()
        return plan

    def _install_calibration(self, record):
        """Store the record and add the tower's ChangeAtZ scripts to Cura's post-processing list (main thread)."""
        stack = self._global_stack()
        stack.setMetaDataEntry(CALIBRATION_META, json.dumps(record, default=_json_default))
        if record.get("scripts"):
            entries = [e for e in (stack.getMetaDataEntry(POST_PROCESSING_META) or "").split("\n") if e]
            entries += [_script_entry(s["section"], s["settings"]) for s in record["scripts"]]
            stack.setMetaDataEntry(POST_PROCESSING_META, "\n".join(entries))

    def _verify_calibration(self, record):
        """Run the post-processing scripts on a copy of the sliced G-code and check each band (main thread)."""
        app = self._app()
        scene = app.getController().getScene()
        plate = app.getMultiBuildPlateModel().activeBuildPlate
        gcode = (getattr(scene, "gcode_dict", None) or {}).get(plate)
        if not gcode:
            return {"ok": False, "problems": ["There is no sliced G-code to check."]}
        data = list(gcode)
        if ";POSTPROCESSED" not in data[0]:
            plugin = PluginRegistry.getInstance().getPluginObject("PostProcessingPlugin")
            for script in list(getattr(plugin, "_script_list", None) or []):
                data = script.execute(data)
        return _check_bands(_gcode_layers("".join(data)), record)

    def _tool_prepare_calibration_print(self, args):
        kind = args.get("kind")
        if kind not in CALIBRATION_KINDS:
            raise ToolCallError("kind must be one of %s" % ", ".join(CALIBRATION_KINDS))
        parameter = args.get("parameter") or "distance"
        if parameter not in ("distance", "speed"):
            raise ToolCallError("parameter must be distance or speed")
        band_height = float(args.get("band_height_mm", 8))
        if not 3 <= band_height <= 20:
            raise ToolCallError("band_height_mm must be between 3 and 20")
        replace = bool(args.get("replace_objects", False))
        timeout = float(args.get("timeout_s", 600))

        plan = self._main.run(lambda: self._calibration_plan(kind, parameter, args.get("values"), band_height,
                                                             replace))
        folder = os.path.join(self._history_dir(), "calibration_models")
        os.makedirs(folder, exist_ok=True)
        objects = []
        try:
            for item in plan["files"]:
                path = os.path.join(folder, item["file"])
                _write_stl(path, item["boxes"])
                loaded = self._tool_load_model({"path": path, "timeout_s": 60})
                if not loaded["objects"]:
                    raise ToolCallError("Cura did not load %s." % path)
                obj = loaded["objects"][0]
                objects.append({"id": obj["id"], "name": obj["name"]})
                moved = self._tool_move_object({"id": obj["id"], "x": item["x"], "y": item["y"]})["object"]
                if item.get("value") is not None:
                    objects[-1]["value"] = item["value"]
                    objects[-1]["position_mm"] = {k: moved.get("position", {}).get(k) for k in ("x", "y")}
                if item.get("object_settings"):
                    self._tool_set_object_settings({"id": obj["id"], "settings": item["object_settings"]})
        except Exception:
            ids = [o["id"] for o in objects]
            self._main.run(lambda: self._delete_nodes(ids))
            raise

        record = {key: plan[key] for key in ("kind", "setting", "unit", "parameter", "values", "current", "bands",
                                             "squares", "how_to_read", "scripts") if plan.get(key) is not None}
        record["objects"] = objects
        record["created"] = _now_iso()
        self._main.run(lambda: self._install_calibration(record))

        result = self._calibration_public(record)
        result["post_processing_scripts_added"] = len(record.get("scripts") or [])
        warnings = list(plan["warnings"])
        if args.get("slice", True):
            sliced = self._slice_and_wait(timeout)
            result["estimate"] = sliced.get("estimate")
            if record.get("scripts"):
                check = self._main.run(lambda: self._verify_calibration(record), timeout=120)
                result["gcode_check"] = check
                if not check["ok"]:
                    warnings.append("The G-code check failed, so the bands may not use the planned values: %s "
                                    "Don't print it; call clear_calibration." % " ".join(check["problems"]))
        else:
            result["note"] = "Not sliced yet: call slice before sending it."
        if record.get("scripts"):
            result["scripts_note"] = (
                "The ChangeAtZ scripts stay in Cura's post-processing list (Extensions > Post Processing) until the "
                "print is sent with send_to_printer, which removes them, or clear_calibration is called. If it's "
                "printed another way (SD card, Cura's own Print button), call clear_calibration afterwards.")
        result["next"] = ("Show the user the slice (preview_layers or get_snapshot) and send it only with their OK. "
                          "Afterwards, ask which %s came out best and record it with log_print(best_value=...)."
                          % ("square" if kind in ("flow", "first_layer") else "band"))
        if warnings:
            result["warnings"] = warnings
        return result

    def _tool_clear_calibration(self, args):
        remove_objects = bool(args.get("remove_objects", False))

        def run():
            stack = self._global_stack()
            record = self._calibration_record(stack)
            removed_scripts = self._remove_calibration(stack)
            result = {"removed_scripts": removed_scripts}
            if record is None:
                result["note"] = "No calibration was set up on this printer."
                return result
            result["kind"] = record["kind"]
            if remove_objects:
                wanted = {(o.get("id"), o.get("name")) for o in record.get("objects") or []}
                ids = [n._mcp_id for n in self._top_level_nodes() if (n._mcp_id, n.getName()) in wanted]
                result["removed_objects"] = [{"id": n._mcp_id, "name": n.getName()} for n in self._delete_nodes(ids)]
            return result
        return self._main.run(run)
