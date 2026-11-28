"""Tool handlers. All Cura imports live here.

Handlers run on an HTTP worker thread. Anything touching the scene, settings or
backend goes through ``self._main.run(...)`` so it executes on the Qt main
thread; long waits (loading, slicing) poll from the worker thread instead of
blocking the main thread.
"""

import base64
import io
import json
import math
import os
import threading
import time

from PyQt6.QtCore import QBuffer, QIODevice, Qt, QUrl

from UM.Backend.Backend import BackendState
from UM.Logger import Logger
from UM.Math.Quaternion import Quaternion
from UM.Math.Vector import Vector
from UM.Mesh.MeshWriter import MeshWriter
from UM.Operations.GroupedOperation import GroupedOperation
from UM.Operations.RemoveSceneNodeOperation import RemoveSceneNodeOperation
from UM.Operations.RotateOperation import RotateOperation
from UM.Operations.ScaleOperation import ScaleOperation
from UM.Operations.TranslateOperation import TranslateOperation
from UM.PluginRegistry import PluginRegistry
from UM.Scene.Iterator.DepthFirstIterator import DepthFirstIterator
from UM.Scene.Selection import Selection
from UM.Settings.ContainerRegistry import ContainerRegistry

from cura.CuraApplication import CuraApplication
from cura.Machines.ContainerTree import ContainerTree
from cura.Settings.ExtruderManager import ExtruderManager
from cura.Settings.IntentManager import IntentManager
from cura.Snapshot import Snapshot

from .mcp_protocol import ToolCallError
from .tool_defs import SERVER_VERSION, TOOLS

STATE_NAMES = {1: "not_started", 2: "processing", 3: "done", 4: "error", 5: "disabled"}
TERMINAL_STATES = (int(BackendState.Done), int(BackendState.Error), int(BackendState.Disabled))

# Printer axis -> scene (Y-up) axis. printer (x, y, z) == scene (x, -z, y).
ROTATION_AXES = {"x": Vector(1, 0, 0), "y": Vector(0, 0, -1), "z": Vector(0, 1, 0)}


class _Raw:
    """Wraps a complete tool result (e.g. with image content) so call() passes it through."""

    def __init__(self, result):
        self.result = result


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
        app = self._app()
        root = app.getController().getScene().getRoot()
        active_plate = app.getMultiBuildPlateModel().activeBuildPlate
        nodes = []
        for node in DepthFirstIterator(root):
            if not (node.callDecoration("isSliceable") or node.callDecoration("isGroup")):
                continue
            parent = node.getParent()
            if parent is not None and parent.callDecoration("isGroup"):
                continue
            plate = node.callDecoration("getBuildPlateNumber")
            if plate is not None and plate >= 0 and plate != active_plate:
                continue
            nodes.append(node)
        self._assign_ids(nodes)
        return nodes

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

    def _find_node(self, obj_id):
        for node in self._top_level_nodes():
            if node._mcp_id == obj_id:
                return node
        raise ToolCallError("No object with id %s. Call list_objects to see the current ids." % obj_id)

    def _update_bounds(self):
        try:
            self._app().getBuildVolume().updateNodeBoundaryCheck()
        except Exception:
            Logger.logException("w", "MCP: updateNodeBoundaryCheck failed")

    def _describe(self, node):
        info = {"id": node._mcp_id, "name": node.getName()}
        bbox = node.getBoundingBox()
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
        mesh = node.getMeshData()
        file_name = mesh.getFileName() if mesh is not None and hasattr(mesh, "getFileName") else None
        if file_name:
            info["file"] = file_name
        return info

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
            try:
                quality["layer_height"] = machine_manager.activeQualityLayerHeight
            except Exception:
                pass
            if stack.qualityChanges.getId() != "empty_quality_changes":
                quality["custom_profile"] = stack.qualityChanges.getName()
            status["quality"] = quality
            changed = len(stack.userChanges.getAllKeys())
            for ext in stack.extruderList:
                changed += len(ext.userChanges.getAllKeys())
            status["user_changed_settings"] = changed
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
        return self._main.run(run)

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
            node = self._find_node(obj_id)
            name = node.getName()
            if Selection.isSelected(node):
                Selection.remove(node)
            RemoveSceneNodeOperation(node).push()
            return {"deleted": {"id": obj_id, "name": name}}
        return self._main.run(run)

    def _drop_to_plate(self, node):
        bbox = node.getBoundingBox()
        if bbox is not None and abs(bbox.bottom) > 1e-4:
            TranslateOperation(node, Vector(0, -bbox.bottom, 0)).push()

    def _tool_move_object(self, args):
        obj_id = args.get("id")
        x, y, z = args.get("x"), args.get("y"), args.get("z")
        relative = bool(args.get("relative", False))
        if x is None and y is None and z is None:
            raise ToolCallError("Give at least one of x, y, z.")

        def run():
            node = self._find_node(obj_id)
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
            lifted = bool(target_z and target_z > 1e-3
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

    def _recenter(self, node, center):
        """Move node so its bounding-box centre is back at center in x/y (scene x/z), then drop it to the plate."""
        bbox = node.getBoundingBox()
        if bbox is None:
            return
        now = bbox.center
        dx, dz = center.x - now.x, center.z - now.z
        if abs(dx) > 1e-4 or abs(dz) > 1e-4:
            TranslateOperation(node, Vector(dx, 0, dz)).push()
        self._drop_to_plate(node)

    def _tool_rotate_object(self, args):
        obj_id = args.get("id")
        angles = [(axis, args.get(axis)) for axis in ("x", "y", "z") if args.get(axis)]
        drop = bool(args.get("drop_to_plate", True))
        if not angles:
            raise ToolCallError("Give at least one non-zero angle (x, y or z, in degrees).")

        def run():
            node = self._find_node(obj_id)
            bbox = node.getBoundingBox()
            operation = GroupedOperation()
            for axis, degrees in angles:
                rotation = Quaternion.fromAngleAxis(math.radians(float(degrees)), ROTATION_AXES[axis])
                operation.addOperation(RotateOperation(node, rotation, rotate_around_point=node.getPosition()))
            operation.push()
            if drop and bbox is not None:
                self._recenter(node, bbox.center)  # rotate in place, then rest on the plate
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
            ScaleOperation(node, new, set_scale=True).push()
            # setScale in world space also scales the node's position; keep the object where it was.
            if original_bbox is not None:
                self._recenter(node, original_bbox.center)
            else:
                self._drop_to_plate(node)
            self._update_bounds()
            return {"object": self._describe(node)}
        return self._main.run(run)

    def _tool_arrange_all(self, args):
        def run():
            self._app().arrangeAll()
            self._update_bounds()
            return {"objects": [self._describe(node) for node in self._top_level_nodes()]}
        return self._main.run(run, timeout=120)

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
        timeout = float(args.get("timeout_s", 600))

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
                text += " See the Cura window or cura.log for details."
            raise ToolCallError(text)

        return self._main.run(finish)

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
            info = self._app().getPrintInformation()
            return stream.getvalue(), info.jobName, int(info.currentPrintTime), scripts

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

        def run():
            app = self._app()
            notes = []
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
            buffer = QBuffer()
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            image.save(buffer, "PNG")
            data = bytes(buffer.data())
            buffer.close()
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
