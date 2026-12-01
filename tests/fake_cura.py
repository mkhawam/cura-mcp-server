"""Stub UM / cura / PyQt6 modules: just enough of Cura for cura_tools.py to run offline.

``install()`` puts the fake modules into sys.modules and returns a FakeCura
environment with a fake Qt main thread (a worker thread draining a queue that
``callLater`` feeds), a scene, setting stacks and a backend that emits state
changes on a timer.
"""

import configparser
import contextlib
import enum
import io
import json
import math
import os
import queue
import re
import struct
import sys
import tempfile
import threading
import types
import zlib


# ---------------------------------------------------------------- utilities
class Signal:
    def __init__(self):
        self._slots = []

    def connect(self, slot):
        self._slots.append(slot)

    def disconnect(self, slot):
        self._slots.remove(slot)

    def emit(self, *args):
        for slot in list(self._slots):
            slot(*args)


class Vector:
    def __init__(self, x=0.0, y=0.0, z=0.0):
        self.x, self.y, self.z = float(x), float(y), float(z)

    def __add__(self, o):
        return Vector(self.x + o.x, self.y + o.y, self.z + o.z)

    def __sub__(self, o):
        return Vector(self.x - o.x, self.y - o.y, self.z - o.z)

    def __neg__(self):
        return Vector(-self.x, -self.y, -self.z)

    def __mul__(self, s):
        if isinstance(s, Vector):
            return Vector(self.x * s.x, self.y * s.y, self.z * s.z)
        return Vector(self.x * s, self.y * s, self.z * s)

    def __truediv__(self, s):
        return Vector(self.x / s, self.y / s, self.z / s)

    def __repr__(self):
        return "Vector(%.3f, %.3f, %.3f)" % (self.x, self.y, self.z)


class Quaternion:
    def __init__(self, angle=0.0, axis=None):
        self.angle = angle
        self.axis = axis or Vector(0, 1, 0)

    @staticmethod
    def fromAngleAxis(angle, axis):  # noqa: N802
        return Quaternion(angle, axis)

    def matrix(self):
        ax = self.axis
        n = math.sqrt(ax.x ** 2 + ax.y ** 2 + ax.z ** 2)
        x, y, z = ax.x / n, ax.y / n, ax.z / n
        c, s = math.cos(self.angle), math.sin(self.angle)
        t = 1 - c
        return [
            [t * x * x + c, t * x * y - s * z, t * x * z + s * y],
            [t * x * y + s * z, t * y * y + c, t * y * z - s * x],
            [t * x * z - s * y, t * y * z + s * x, t * z * z + c],
        ]


def _matmul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


class AxisAlignedBox:
    def __init__(self, minimum, maximum):
        self._min, self._max = minimum, maximum

    width = property(lambda self: self._max.x - self._min.x)
    height = property(lambda self: self._max.y - self._min.y)
    depth = property(lambda self: self._max.z - self._min.z)
    center = property(lambda self: Vector((self._min.x + self._max.x) / 2, (self._min.y + self._max.y) / 2,
                                          (self._min.z + self._max.z) / 2))
    left = property(lambda self: self._min.x)
    right = property(lambda self: self._max.x)
    bottom = property(lambda self: self._min.y)
    top = property(lambda self: self._max.y)
    back = property(lambda self: self._min.z)
    front = property(lambda self: self._max.z)

    def isValid(self):  # noqa: N802
        return True


# -------------------------------------------------------------------- scene
class MeshData:
    def __init__(self, file_name):
        self._file_name = file_name

    def getFileName(self):  # noqa: N802
        return self._file_name


class SceneNode:
    TransformSpace = types.SimpleNamespace(Local=1, Parent=2, World=3)

    def __init__(self, name="", half_extents=(10, 10, 10), file_name=None, parent=None, sliceable=True):
        self._name = name
        self._half = Vector(*half_extents)  # scene axes (x, y-up, z)
        self._position = Vector()
        self._scale = Vector(1, 1, 1)
        self._orientation = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        self._children = []
        self._parent = None
        self._sliceable = sliceable
        self._mesh = MeshData(file_name) if sliceable else None
        self._outside = False
        self._stack = None  # per-object settings (SettingOverrideDecorator)
        self._extruder_id = None
        if parent is not None:
            parent.addChild(self)

    def addDecorator(self, decorator):  # noqa: N802
        if isinstance(decorator, SettingOverrideDecorator):
            self._stack = PerObjectStack()
        elif isinstance(decorator, SliceableObjectDecorator):
            self._sliceable = True

    def getLocalTransformation(self):  # noqa: N802
        return (self.getPosition(), self.getScale(), [row[:] for row in self._orientation])

    def setTransformation(self, transformation):  # noqa: N802
        position, scale, orientation = transformation
        self._move_children(position - self._position)
        self._position, self._scale = Vector(position.x, position.y, position.z), Vector(scale.x, scale.y, scale.z)
        self._orientation = [row[:] for row in orientation]

    def _move_children(self, delta):
        for child in self._children:  # attachments move with their object
            child._position = child._position + delta
            child._move_children(delta)

    def setPosition(self, position, space=None):  # noqa: N802
        self.translate(position - self._position)

    def addChild(self, child):  # noqa: N802
        child._parent = self
        self._children.append(child)

    def removeChild(self, child):  # noqa: N802
        self._children.remove(child)
        child._parent = None

    def getChildren(self):  # noqa: N802
        return list(self._children)

    def getParent(self):  # noqa: N802
        return self._parent

    def getName(self):  # noqa: N802
        return self._name

    def getMeshData(self):  # noqa: N802
        return self._mesh

    def callDecoration(self, name, *args):  # noqa: N802
        if not self._sliceable:
            return None
        if name == "getStack":
            return self._stack
        if name == "setActiveExtruder":
            self._extruder_id = args[0]
            return None
        if name == "getActiveExtruderPosition":
            ids = [e.getId() for e in _ENV.global_stack.extruderList]
            return str(ids.index(self._extruder_id)) if self._extruder_id in ids else "0"
        return {"isSliceable": True, "isGroup": False, "getBuildPlateNumber": 0}.get(name)

    def isOutsideBuildArea(self):  # noqa: N802
        return self._outside

    def getPosition(self):  # noqa: N802
        return Vector(self._position.x, self._position.y, self._position.z)

    def getScale(self):  # noqa: N802
        return Vector(self._scale.x, self._scale.y, self._scale.z)

    def setScale(self, scale):  # noqa: N802
        # Like Uranium's setScale(..., World): the position is scaled along with the mesh.
        old = self._scale
        self._position = Vector(self._position.x * scale.x / old.x, self._position.y * scale.y / old.y,
                                self._position.z * scale.z / old.z)
        self._scale = Vector(scale.x, scale.y, scale.z)

    def translate(self, delta, space=None):
        self._position = self._position + delta
        self._move_children(delta)

    def rotate(self, quaternion):
        self._orientation = _matmul(quaternion.matrix(), self._orientation)

    def getBoundingBox(self):  # noqa: N802
        if not self._sliceable:
            return None
        h = self._half * self._scale
        xs, ys, zs = [], [], []
        for sx in (-1, 1):
            for sy in (-1, 1):
                for sz in (-1, 1):
                    p = (sx * h.x, sy * h.y, sz * h.z)
                    r = [sum(self._orientation[i][k] * p[k] for k in range(3)) for i in range(3)]
                    xs.append(r[0] + self._position.x)
                    ys.append(r[1] + self._position.y)
                    zs.append(r[2] + self._position.z)
        return AxisAlignedBox(Vector(min(xs), min(ys), min(zs)), Vector(max(xs), max(ys), max(zs)))


def DepthFirstIterator(root):  # noqa: N802
    yield root
    for child in root.getChildren():
        yield from DepthFirstIterator(child)


class Operation:
    def __init__(self):
        self._timestamp = 0
        self._always_merge = False

    def push(self):
        _ENV.app.operation_stack.push(self)


class _NodeOperation(Operation):
    """Records the node's transformation before redo so undo can restore it."""

    def __init__(self, node):
        super().__init__()
        self.node = node
        self._before = None

    def redo(self):
        self._before = self.node.getLocalTransformation()
        self.apply()

    def undo(self):
        self.node.setTransformation(self._before)


class TranslateOperation(_NodeOperation):
    def __init__(self, node, translation, set_position=False):
        super().__init__(node)
        self.translation, self.set_position = translation, set_position

    def apply(self):
        if self.set_position:
            self.node.setPosition(self.translation)
        else:
            self.node.translate(self.translation)


class RotateOperation(_NodeOperation):
    def __init__(self, node, rotation, rotate_around_point=None):
        super().__init__(node)
        self.rotation = rotation

    def apply(self):
        self.node.rotate(self.rotation)


class ScaleOperation(_NodeOperation):
    def __init__(self, node, scale, set_scale=False, **kwargs):
        assert set_scale, "cura_tools should use set_scale=True"
        super().__init__(node)
        self.scale = scale

    def apply(self):
        self.node.setScale(self.scale)


class RemoveSceneNodeOperation(Operation):
    def __init__(self, node):
        super().__init__()
        self.node, self.parent = node, node.getParent()

    def redo(self):
        self.parent.removeChild(self.node)

    def undo(self):
        self.parent.addChild(self.node)


class AddSceneNodeOperation(Operation):
    def __init__(self, node, parent):
        super().__init__()
        self.node, self.parent = node, parent

    def redo(self):
        self.parent.addChild(self.node)

    def undo(self):
        self.node.getParent().removeChild(self.node)


class SetParentOperation(Operation):
    def __init__(self, node, parent):
        super().__init__()
        self.node, self.parent, self.old = node, parent, None

    def redo(self):
        self.old = self.node.getParent()
        self.old.removeChild(self.node)
        self.parent.addChild(self.node)

    def undo(self):
        self.parent.removeChild(self.node)
        self.old.addChild(self.node)


class GroupedOperation(Operation):
    def __init__(self):
        super().__init__()
        self.ops = []

    def addOperation(self, op):  # noqa: N802
        self.ops.append(op)

    def redo(self):
        for op in self.ops:
            op.redo()

    def undo(self):
        for op in reversed(self.ops):
            op.undo()


class OperationStack:
    def __init__(self):
        self.ops = []
        self.index = 0

    def push(self, op):
        del self.ops[self.index:]
        op.redo()
        self.ops.append(op)
        self.index = len(self.ops)

    def canUndo(self):  # noqa: N802
        return self.index > 0

    def canRedo(self):  # noqa: N802
        return self.index < len(self.ops)

    def undo(self):
        self.index -= 1
        self.ops[self.index].undo()

    def redo(self):
        self.ops[self.index].redo()
        self.index += 1


class SettingOverrideDecorator:
    pass


class SliceableObjectDecorator:
    pass


class BuildPlateDecorator:
    def __init__(self, plate=0):
        self.plate = plate


class BuiltMesh:
    def __init__(self, vertices):
        self.vertices = [[float(c) for c in v] for v in vertices]

    def getFileName(self):  # noqa: N802
        return None


class MeshBuilder:
    def setVertices(self, vertices):  # noqa: N802
        self._vertices = vertices

    def setIndices(self, indices):  # noqa: N802
        self._indices = indices

    def calculateNormals(self):  # noqa: N802
        pass

    def build(self):
        return BuiltMesh(self._vertices)


class CuraSceneNode(SceneNode):
    def __init__(self):
        super().__init__("", half_extents=(0, 0, 0))
        self._stack = PerObjectStack()  # CuraSceneNode always gets a SettingOverrideDecorator

    def setName(self, name):  # noqa: N802
        self._name = name

    def setSelectable(self, value):  # noqa: N802
        pass

    def setCalculateBoundingBox(self, value):  # noqa: N802
        pass

    def setMeshData(self, mesh):  # noqa: N802
        self._mesh = mesh
        xs, ys, zs = zip(*mesh.vertices)
        self._half = Vector(max(xs), max(ys), max(zs))

    def calculateBoundingBoxMesh(self):  # noqa: N802
        pass


class Selection:
    selected = set()

    @classmethod
    def isSelected(cls, node):  # noqa: N802
        return id(node) in cls.selected

    @classmethod
    def remove(cls, node):
        cls.selected.discard(id(node))


# ----------------------------------------------------------------- settings
class Definition:
    def __init__(self, key, label, type_, unit="", description="", options=None):
        self.key, self.label, self.type, self.unit = key, label, type_, unit
        self.description = description or label
        self.options = options or {}


SETTINGS = {
    # key: (label, type, unit, default, per_extruder, extra props)
    "layer_height": ("Layer Height", "float", "mm", 0.2, False,
                     {"minimum_value": 0.001, "maximum_value_warning": 0.32, "settable_per_mesh": False}),
    "infill_sparse_density": ("Infill Density", "float", "%", 20.0, True,
                              {"minimum_value": 0, "maximum_value_warning": 100}),
    "wall_line_count": ("Wall Line Count", "int", "", 2, True, {"minimum_value": 0}),
    "support_enable": ("Generate Support", "bool", "", False, False, {}),
    "support_angle": ("Support Overhang Angle", "float", "°", 50.0, True,
                      {"minimum_value": 0, "maximum_value": 90, "enabled": "support_enable"}),
    "adhesion_type": ("Build Plate Adhesion Type", "enum", "", "skirt", False,
                      {"options": {"skirt": "Skirt", "brim": "Brim", "raft": "Raft", "none": "None"}}),
    "brim_width": ("Brim Width", "float", "mm", 8.0, True, {"minimum_value": 0}),
    "magic_spiralize": ("Spiralize Outer Contour", "bool", "", False, False, {"error_when": True}),
    "machine_width": ("Machine Width", "float", "mm", 220.0, False, {}),
    "machine_depth": ("Machine Depth", "float", "mm", 220.0, False, {}),
    "machine_height": ("Machine Height", "float", "mm", 250.0, False, {}),
    "machine_shape": ("Build Plate Shape", "enum", "", "rectangular", False,
                      {"options": {"rectangular": "Rectangular", "elliptic": "Elliptic"}}),
    "machine_center_is_zero": ("Is Center Origin", "bool", "", False, False, {}),
    "machine_gcode_flavor": ("G-code Flavor", "enum", "", "RepRap (Marlin/Sprinter)", False,
                             {"options": {"RepRap (Marlin/Sprinter)": "Marlin"}}),
    "machine_nozzle_size": ("Nozzle Diameter", "float", "mm", 0.4, True, {"minimum_value": 0.001}),
    "machine_heated_bed": ("Has Heated Build Plate", "bool", "", True, False, {}),
    "machine_start_gcode": ("Start G-code", "str", "", "G28 ;Home", False, {}),
    "machine_end_gcode": ("End G-code", "str", "", "M84", False, {}),
    "machine_extruder_count": ("Number of Extruders", "int", "", 1, False, {}),
    "gantry_height": ("Gantry Height", "float", "mm", 25.0, False, {"minimum_value": 0}),
    "material_diameter": ("Diameter", "float", "mm", 1.75, True, {}),
    "support": ("Support", "category", "", None, False, {}),
    "infill_mesh": ("Infill Mesh", "bool", "", False, False, {}),
    "cutting_mesh": ("Cutting Mesh", "bool", "", False, False, {}),
    "support_mesh": ("Support Mesh", "bool", "", False, False, {}),
    "anti_overhang_mesh": ("Anti Overhang Mesh", "bool", "", False, False, {}),
    "top_bottom_thickness": ("Top/Bottom Thickness", "float", "mm", 0.8, True, {}),
    "top_thickness": ("Top Thickness", "float", "mm", 0.8, True, {}),
    "bottom_thickness": ("Bottom Thickness", "float", "mm", 0.8, True, {}),
    "top_layers": ("Top Layers", "int", "", 4, True, {}),
    "bottom_layers": ("Bottom Layers", "int", "", 4, True, {}),
    "wall_thickness": ("Wall Thickness", "float", "mm", 0.8, True, {}),
    "layer_height_0": ("Initial Layer Height", "float", "mm", 0.2, False, {"settable_per_mesh": False}),
    "material_print_temperature": ("Printing Temperature", "float", "C", 210.0, True, {"settable_per_mesh": False}),
    "material_flow": ("Flow", "float", "%", 100.0, True,
                      {"minimum_value": 0.0001, "minimum_value_warning": 50, "maximum_value_warning": 150}),
    "retraction_enable": ("Enable Retraction", "bool", "", True, True, {}),
    "retraction_amount": ("Retraction Distance", "float", "mm", 0.8, True, {}),
    "retraction_speed": ("Retraction Speed", "float", "mm/s", 40.0, True, {}),
    "relative_extrusion": ("Relative Extrusion", "bool", "", False, False, {"settable_per_mesh": False}),
    "machine_firmware_retract": ("Firmware Retraction", "bool", "", False, False, {"settable_per_mesh": False}),
}


def _validate(value, extra):
    if "error_when" in extra and value == extra["error_when"]:
        return ValidatorState.Invalid
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ValidatorState.Valid
    for prop, state, low in (("minimum_value", ValidatorState.MinimumError, True),
                             ("maximum_value", ValidatorState.MaximumError, False),
                             ("minimum_value_warning", ValidatorState.MinimumWarning, True),
                             ("maximum_value_warning", ValidatorState.MaximumWarning, False)):
        limit = extra.get(prop)
        if limit is not None and ((low and value < limit) or (not low and value > limit)):
            return state
    return ValidatorState.Valid


class DefinitionContainer:
    def __init__(self, id_, name, overrides=None, extruder_trains=1):
        self._id, self._name = id_, name
        self._overrides = overrides or {}
        self._trains = {str(i): "%s_extruder_%d" % (id_, i) for i in range(extruder_trains)}
        self._defs = {}
        for key, (label, type_, unit, _d, _p, extra) in SETTINGS.items():
            self._defs[key] = Definition(key, label, type_, unit, options=extra.get("options"))

    def getId(self):  # noqa: N802
        return self._id

    def getName(self):  # noqa: N802
        return self._name

    def getProperty(self, key, prop):  # noqa: N802
        if prop == "value" and key in self._overrides:
            return self._overrides[key]
        return SETTINGS[key][3] if prop == "value" and key in SETTINGS else None

    def getMetaDataEntry(self, key, default=None):  # noqa: N802
        return self._trains if key == "machine_extruder_trains" else default

    def findDefinitions(self, **kwargs):  # noqa: N802
        if "key" in kwargs:
            d = self._defs.get(kwargs["key"])
            return [d] if d else []
        return list(self._defs.values())


class InstanceContainer:
    def __init__(self, id_="user", name="user"):
        self._id, self._name = id_, name
        self.values = {}

    def getId(self):  # noqa: N802
        return self._id

    def getName(self):  # noqa: N802
        return self._name

    def getMetaDataEntry(self, key, default=None):  # noqa: N802
        return default

    def setProperty(self, key, prop, value):  # noqa: N802
        assert prop == "value"
        self.values[key] = value

    def removeInstance(self, key):  # noqa: N802
        self.values.pop(key, None)

    def getProperty(self, key, prop):  # noqa: N802
        return self.values.get(key) if prop == "value" else None

    def getAllKeys(self):  # noqa: N802
        return set(self.values)

    def clear(self):
        self.values.clear()


class SettingInstance:
    def __init__(self, definition, container):
        self.definition, self.container = definition, container
        self.value = None
        self.user_state = True

    def setProperty(self, prop, value):  # noqa: N802
        assert prop == "value"
        self.value = value

    def resetState(self):  # noqa: N802
        self.user_state = False


class PerObjectContainer:
    def __init__(self):
        self.instances = {}

    def getInstance(self, key):  # noqa: N802
        return self.instances.get(key)

    def addInstance(self, instance):  # noqa: N802
        self.instances[instance.definition.key] = instance

    def removeInstance(self, key):  # noqa: N802
        self.instances.pop(key, None)

    def setProperty(self, key, prop, value):  # noqa: N802
        assert prop == "value" and key in self.instances, "setProperty only works on existing instances"
        self.instances[key].value = value

    def getProperty(self, key, prop):  # noqa: N802
        instance = self.instances.get(key)
        return instance.value if instance is not None and prop == "value" else None

    def findInstances(self):  # noqa: N802
        return list(self.instances.values())


class PerObjectStack:
    def __init__(self):
        self.top = PerObjectContainer()
        self._definitions = DefinitionContainer("per_object", "per object")

    def getTop(self):  # noqa: N802
        return self.top

    def getSettingDefinition(self, key):  # noqa: N802
        found = self._definitions.findDefinitions(key=key)
        return found[0] if found else None

    def getProperty(self, key, prop):  # noqa: N802
        if prop == "value" and self.top.getInstance(key) is not None:
            return self.top.getProperty(key, "value")
        if prop == "validationState":
            return _validate(self.getProperty(key, "value"), SETTINGS[key][5])
        return _ENV.global_stack.extruderList[0].getProperty(key, prop)


class MetaContainer(InstanceContainer):
    def __init__(self, id_, name, meta):
        super().__init__(id_, name)
        self._meta = meta

    def getMetaDataEntry(self, key, default=None):  # noqa: N802
        return self._meta.get(key, default)


class Stack:
    def __init__(self, id_, name, definition, global_stack=None, position=None):
        self._id, self._name = id_, name
        self.definition = definition
        self.userChanges = InstanceContainer()
        self.definitionChanges = InstanceContainer("empty_definition_changes", "empty")
        self.qualityChanges = InstanceContainer("empty_quality_changes", "empty")
        self.metadata = {}
        self.metaDataChanged = Signal()
        self._global = global_stack
        self._position = position
        self.extruderList = []
        self.isEnabled = True
        self.material = MetaContainer("generic_pla_175", "Generic PLA",
                                      {"brand": "Generic", "material": "PLA", "color_code": "#ffc924",
                                       "base_file": "generic_pla"})
        self.variant = MetaContainer("v04", "0.4mm Nozzle", {"name": "0.4mm Nozzle"})
        self.intent = None
        self.error_keys = []

    def getId(self):  # noqa: N802
        return self._id

    def getName(self):  # noqa: N802
        return self._name

    def getMetaDataEntry(self, key, default=None):  # noqa: N802
        if key == "position" and self._position is not None:
            return str(self._position)
        return self.metadata.get(key, default)

    def setMetaDataEntry(self, key, value):  # noqa: N802
        self.metadata[key] = value
        self.metaDataChanged.emit(self)

    def _validate(self, key, extra):
        return _validate(self.getProperty(key, "value"), extra)

    def getApproximateMaterialDiameter(self):  # noqa: N802
        return round(self.getProperty("material_diameter", "value"))

    def getErrorKeys(self):  # noqa: N802
        return list(self.error_keys)

    def getProperty(self, key, prop):  # noqa: N802
        if key not in SETTINGS:
            return None
        label, type_, unit, default, per_extruder, extra = SETTINGS[key]
        if prop == "value":
            if key in self.userChanges.values:
                return self.userChanges.values[key]
            if key in self.qualityChanges.values:
                return self.qualityChanges.values[key]
            if self._global is not None and (not per_extruder or key in self._global.userChanges.values):
                return self._global.getProperty(key, "value")
            if key in self.definitionChanges.values:
                return self.definitionChanges.values[key]
            return self.definition.getProperty(key, "value")
        if prop == "settable_per_extruder":
            return per_extruder
        if prop == "type":
            return type_
        if prop == "enabled":
            condition = extra.get("enabled")
            if condition:
                root = self._global or self
                return bool(root.getProperty(condition, "value"))
            return True
        if prop == "limit_to_extruder":
            return "-1"
        if prop == "settable_per_mesh":
            return extra.get("settable_per_mesh", True)
        if prop == "validationState":
            return self._validate(key, extra)
        return extra.get(prop)


class ValidatorState(enum.Enum):
    Exception = "Exception"
    Valid = "Valid"
    Invalid = "Invalid"
    MinimumError = "MinimumError"
    MinimumWarning = "MinimumWarning"
    MaximumError = "MaximumError"
    MaximumWarning = "MaximumWarning"


# ------------------------------------------------------------------ backend
class BackendState(enum.IntEnum):
    NotStarted = 1
    Processing = 2
    Done = 3
    Error = 4
    Disabled = 5


class FakeMessage:
    def __init__(self, text):
        self._text = text

    def getText(self):  # noqa: N802
        return self._text


class Duration:
    def __init__(self, seconds=0):
        self.seconds = int(seconds)

    def __int__(self):
        return self.seconds


class PrintInformation:
    def __init__(self):
        self.currentPrintTime = Duration(0)
        self._features = {}
        self.materialLengths = []
        self.materialWeights = []
        self.materialCosts = []
        self.materialNames = []
        self.jobName = "CFFF_cube"

    def printTimes(self):  # noqa: N802
        return self._features


class Backend:
    def __init__(self, env):
        self._env = env
        self._backend_state = BackendState.NotStarted
        self._error_message = None
        self._process_layers_job = None
        self.backendStateChange = Signal()
        self.force_slice_calls = 0
        self.slice_delay = 0.05
        self.interruptions = 0
        self.realistic_gcode = False

    def setState(self, state):  # noqa: N802
        if state != self._backend_state:
            self._backend_state = state
            self.backendStateChange.emit(state)

    def forceSlice(self):  # noqa: N802
        self.force_slice_calls += 1
        self.setState(BackendState.NotStarted)
        env = self._env

        def processing():
            self.setState(BackendState.Processing)
            threading.Timer(self.slice_delay, lambda: env.app.callLater(finish)).start()

        def finish():
            stack = env.global_stack
            if self.interruptions:
                # Like a StartSliceJob that Cura cancelled: Error with no message and no setting errors.
                self.interruptions -= 1
                self.setState(BackendState.Error)
                return
            if stack.getProperty("layer_height", "value") > 0.3:
                stack.error_keys = ["layer_height"]
                self._error_message = FakeMessage("Unable to slice with the current settings. "
                                                  "The following settings have errors: Layer Height")
                self.setState(BackendState.Error)
                return
            stack.error_keys = []
            info = env.app.print_information
            # Defaults (0.2 mm, 20 % infill, no support) give the numbers the older tests expect.
            ext = stack.extruderList[0]
            scale = 0.2 / stack.getProperty("layer_height", "value")
            infill = ext.getProperty("infill_sparse_density", "value")
            tops = [n.getBoundingBox().top for n in env.app.scene.getRoot().getChildren() if n.getBoundingBox()]
            support = int(20 * max(tops)) if tops and stack.getProperty("support_enable", "value") else 0
            inset, infill_time = int(1000 * scale), int(2725 * scale * (1 + (infill - 20) / 100.0))
            info.currentPrintTime = Duration(inset + infill_time + support)
            info._features = {"inset_0": Duration(inset), "infill": Duration(infill_time), "support": Duration(support)}
            info.materialLengths = [1.234 * (1 + (infill - 20) / 100.0)]
            info.materialWeights = [3.68 * (1 + (infill - 20) / 100.0)]
            info.materialCosts = [0.09]
            info.materialNames = ["PLA"]
            scene = env.app.scene
            if self.realistic_gcode:
                ext = stack.extruderList[0]
                scene.gcode_dict = {0: layered_gcode(
                    max(tops), stack.getProperty("layer_height_0", "value"), stack.getProperty("layer_height", "value"),
                    ext.getProperty("material_print_temperature", "value"), ext.getProperty("retraction_amount", "value"),
                    ext.getProperty("retraction_speed", "value"))}
            else:
                scene.gcode_dict = {0: fake_gcode(layers=3)}
            self.setState(BackendState.Done)

        threading.Timer(self.slice_delay, lambda: env.app.callLater(processing)).start()


def fake_gcode(layers=3):
    """G-code chunks shaped like CuraEngine's: header, start G-code, one chunk per layer, end G-code."""
    chunks = [";FLAVOR:Marlin\n;TIME:3725\n;LAYER_COUNT:%d\n" % layers, "M140 S60\nG28\nG92 E0\n"]
    for i in range(layers):
        chunks.append(";LAYER:%d\n;TYPE:WALL-OUTER\nG0 F6000 X10 Y10 Z%.1f\nG1 X20 Y10 E1.5\n"
                      ";TYPE:FILL\nG1 X30 Y20 E3\nG1 F2700 E-5\n;TIME_ELAPSED:%d\n" % (i, 0.2 * (i + 1), 1000 * (i + 1)))
    chunks.append("M140 S0\nM84\n")
    return chunks


def layered_gcode(top, first_layer, layer_height, temperature, retraction, retraction_speed):
    """Absolute-extrusion G-code up to the model's top: one retraction (and prime) per layer."""
    chunks = [";FLAVOR:Marlin\n;TIME:5000\n", "M104 S%g\nM109 S%g\nG28\nG92 E0\n" % (temperature, temperature)]
    z, e, i = first_layer, 0.0, 0
    feed = int(retraction_speed * 60)
    while z <= top + 1e-6:
        chunks.append(";LAYER:%d\nG0 F6000 X10 Y10 Z%.3f\n;TYPE:WALL-OUTER\nG1 X20 Y10 E%.5f\nG1 F%d E%.5f\n"
                      "G0 F6000 X40 Y10\nG1 F%d E%.5f\nG1 X50 Y10 E%.5f\n;TIME_ELAPSED:%d\n"
                      % (i, z, e + 1, feed, e + 1 - retraction, feed, e + 1, e + 2, 10 * (i + 1)))
        e += 2
        i += 1
        z = round(z + layer_height, 4)
    chunks.append("M104 S0\nM84\n")
    return chunks


class FakeChangeAtZ:
    """Enough of Cura's ChangeAtZ: temperature and linear retraction changes from a height on."""
    RETRACT = re.compile(r"^G1 F(\d+(?:\.\d+)?) E(-?\d+(?:\.\d+)?)$")

    def __init__(self, settings):
        self.settings = settings

    def _value(self, flag, key):
        return float(self.settings[key]) if self.settings.get(flag) == "True" else None

    def execute(self, data):
        target = float(self.settings.get("b_targetZ", 5))
        temperature = self._value("i1_Change_extruderOne", "i2_extruderOne")
        length = self._value("caz_change_retractlength", "caz_retractlength")
        speed = self._value("caz_change_retractfeedrate", "caz_retractfeedrate")
        out, e, active = [], 0.0, False
        for chunk in data:
            layer_z = re.search(r"^G0 [^\n]*Z([\d.]+)", chunk, re.M)
            if chunk.startswith(";LAYER:") and layer_z and not active and float(layer_z.group(1)) >= target - 1e-9:
                active = True
                if temperature is not None:
                    first, rest = chunk.split("\n", 1)
                    chunk = first + "\nM104 S%g\n" % temperature + rest
            lines = []
            for line in chunk.split("\n"):
                match = self.RETRACT.match(line)
                if match:
                    new_e = float(match.group(2))
                    if active and new_e < e:
                        feed = speed * 60 if speed is not None else float(match.group(1))
                        written = e - length if length is not None else new_e
                        line = "G1 F%g E%.5f" % (feed, written)
                    e = new_e
                else:
                    extrude = re.search(r" E(-?\d+(?:\.\d+)?)", line) if line.startswith("G1 ") else None
                    if extrude:
                        e = float(extrude.group(1))
                lines.append(line)
            out.append("\n".join(lines))
        return out


class GCodeWriter:
    def write(self, stream, nodes, mode):
        gcode = getattr(_ENV.app.scene, "gcode_dict", {}).get(0)
        if gcode is None:
            return False
        for line in gcode:
            stream.write(line)
        stream.write(";SETTING_3 {\"global_quality\": \"fake\"}\n")
        return True


class PostProcessingPlugin:
    def __init__(self):
        self._script_list = []
        self.executions = 0
        self.restores = 0

    def restore(self, stack):
        """Like _restoreScriptInforFromMetadata: rebuild the script list from the stack's metadata."""
        self.restores += 1
        scripts = []
        for entry in (stack.getMetaDataEntry("post_processing_scripts") or "").split("\n"):
            if not entry:
                continue
            parser = configparser.ConfigParser(interpolation=None)
            parser.optionxform = str
            parser.read_string(entry.replace(r"\\\n", "\n").replace(r"\\\\", "\\\\"))
            for section in parser.sections():
                scripts.append(FakeChangeAtZ(dict(parser[section])) if section == "ChangeAtZ" else section)
        self._script_list = scripts

    def execute(self, output_device):
        self.executions += 1
        gcode = _ENV.app.scene.gcode_dict[0]
        if ";POSTPROCESSED" not in gcode[0]:
            for script in self._script_list:
                if hasattr(script, "execute"):
                    gcode = script.execute(gcode)
            gcode[0] += ";POSTPROCESSED\n"
            _ENV.app.scene.gcode_dict[0] = gcode


class PluginRegistry:
    _instance = None

    def __init__(self):
        self.plugins = {"GCodeWriter": GCodeWriter(), "PostProcessingPlugin": PostProcessingPlugin()}

    @classmethod
    def getInstance(cls):  # noqa: N802
        if cls._instance is None:
            cls._instance = PluginRegistry()
        return cls._instance

    def getPluginObject(self, plugin_id):  # noqa: N802
        return self.plugins[plugin_id]


# ------------------------------------------------------------- application
class QUrl:
    def __init__(self, path=""):
        self._path = path

    @staticmethod
    def fromLocalFile(path):  # noqa: N802
        return QUrl(path.replace("\\", "/"))

    def toLocalFile(self):  # noqa: N802
        return self._path

    def toString(self):  # noqa: N802
        return self._path


def _png_bytes(width, height):
    raw = b"".join(b"\x00" + b"\x80\x80\x80" * width for _ in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


FAKE_JPEG = b"\xff\xd8\xff\xe0fake-camera-frame\xff\xd9"


class QTransform:
    def __init__(self):
        self.angle = 0

    def rotate(self, angle):
        self.angle += angle
        return self


class QImage:
    def __init__(self, width, height, ops=()):
        self._w, self._h = width, height
        self._null = False
        self.ops = list(ops)

    @staticmethod
    def fromData(data):  # noqa: N802
        if bytes(data).startswith(b"\xff\xd8"):
            return QImage(640, 480)
        image = QImage(0, 0)
        image._null = True
        return image

    def mirrored(self, horizontal=False, vertical=True):
        return QImage(self._w, self._h, self.ops + ["mirror-v" if vertical else "mirror-h"])

    def transformed(self, transform):
        w, h = (self._h, self._w) if transform.angle % 180 else (self._w, self._h)
        return QImage(w, h, self.ops + ["rotate%d" % transform.angle])

    def scaled(self, width, height, aspect=None, mode=None):
        factor = min(width / float(self._w), height / float(self._h))
        return QImage(int(self._w * factor), int(self._h * factor), self.ops + ["scaled"])

    def width(self):
        return self._w

    def height(self):
        return self._h

    def isNull(self):  # noqa: N802
        return self._null

    def pixel(self, x, y):
        return (x * 31 + y * 17) & 0xFFFFFF

    def scaledToWidth(self, width, mode=None):  # noqa: N802
        return QImage(width, max(1, int(self._h * width / self._w)))

    def save(self, buffer, fmt, quality=-1):
        if fmt.upper() in ("JPG", "JPEG"):
            buffer._data = (b"\xff\xd8" + ("%dx%d %s" % (self._w, self._h, ",".join(self.ops))).encode()
                            + b"\xff\xd9")
        else:
            buffer._data = _png_bytes(self._w, self._h)
        return True


class QBuffer:
    def __init__(self):
        self._data = b""

    def open(self, mode):
        return True

    def data(self):
        return self._data

    def close(self):
        pass


class Snapshot:
    calls = []

    @staticmethod
    def snapshot(width=300, height=300):
        Snapshot.calls.append((width, height))
        assert threading.current_thread() is _ENV.main_thread, "snapshot must run on the main thread"
        return QImage(width, height)

    @staticmethod
    def isometricSnapshot(width=300, height=300, node=None):  # noqa: N802
        return QImage(width, height)


class MainWindow:
    def grabWindow(self):  # noqa: N802
        raise AssertionError("cura_tools should grab the window from its screen first")

    def winId(self):  # noqa: N802
        return 1234

    def screen(self):
        return types.SimpleNamespace(
            grabWindow=lambda win_id: types.SimpleNamespace(toImage=lambda: QImage(1600, 900)))


class Preferences:
    def __init__(self):
        self.values = {"general/auto_slice": False, "physics/automatic_drop_down": True}

    def getValue(self, key):  # noqa: N802
        return self.values.get(key)

    def addPreference(self, key, default):  # noqa: N802
        self.values.setdefault(key, default)


class QualityGroup:
    def __init__(self, name, quality_type, layer_height, available=True):
        self.name, self.quality_type = name, quality_type
        self.layer_height = layer_height
        self.is_available = available
        self.is_experimental = False


class MachineManager:
    def __init__(self, env):
        self._env = env
        self.activeQualityType = "normal"
        self.activeIntentCategory = "default"
        self.isActiveQualitySupported = True
        self.set_quality_calls = []
        self.material_calls = []

    @property
    def activeQualityOrQualityChangesName(self):  # noqa: N802
        changes = self._env.global_stack.qualityChanges
        if changes.getId() != "empty_quality_changes":
            return changes.getName()
        return {"normal": "Normal", "draft": "Draft", "fine": "Fine"}[self.activeQualityType]

    @property
    def activeQualityLayerHeight(self):  # noqa: N802
        # Like Cura: the profile's layer height, ignoring the user's override.
        return ContainerTree.getInstance().groups[self.activeQualityType].layer_height

    def setQualityGroup(self, group, no_dialog=False):  # noqa: N802
        assert no_dialog, "must not show the keep/discard dialog"
        self.set_quality_calls.append(group.quality_type)
        self.activeQualityType = group.quality_type

    def setQualityChangesGroup(self, group, no_dialog=False):  # noqa: N802
        assert no_dialog
        containers = self._env.custom_profiles[group.name]["containers"]
        stack = self._env.global_stack
        for target in [stack] + stack.extruderList:
            target.qualityChanges = containers[target.getId()]

    blurSettings = Signal()

    def _getContainerChangedSignals(self):  # noqa: N802
        return []

    def setMaterial(self, position, node):  # noqa: N802
        raise AssertionError("public setMaterial can show the keep/discard dialog")

    def setVariant(self, position, node):  # noqa: N802
        raise AssertionError("public setVariant can show the keep/discard dialog")

    def _setMaterial(self, position, node):  # noqa: N802
        meta = MATERIALS[node.container_id]
        ext = self._env.global_stack.extruderList[int(position)]
        ext.material = MetaContainer(node.container_id, meta["name"], dict(meta))
        self.material_calls.append((position, meta["base_file"]))

    def _updateQualityWithMaterial(self):  # noqa: N802
        pass

    def _setVariantNode(self, position, variant):  # noqa: N802
        ext = self._env.global_stack.extruderList[int(position)]
        ext.variant = MetaContainer(variant.variant_name, variant.variant_name, {"name": variant.variant_name})

    def updateMaterialWithVariant(self, position):  # noqa: N802
        ext = self._env.global_stack.extruderList[int(position)]
        machine = ContainerTree.getInstance().machines.get(self._env.global_stack.definition.getId())
        if machine is None:
            return
        variant = machine.variants[ext.variant.getName()]
        if ext.material.getMetaDataEntry("base_file") not in variant.materials:
            self._setMaterial(position, variant.materials["generic_pla"])

    globalContainerChanged = Signal()

    def forceUpdateAllSettings(self):  # noqa: N802
        pass

    def addMachine(self, definition_id, name=None):  # noqa: N802
        meta = next((m for m in MACHINE_DEFINITIONS if m["id"] == definition_id), None)
        if meta is None:
            return False
        base = name or meta["name"]
        names = {s.getName() for s in self._env.machines}
        unique, n = base, 1
        while unique in names:
            n += 1
            unique = "%s #%d" % (base, n)
        definition = DefinitionContainer(definition_id, meta["name"], meta.get("overrides"),
                                         len(meta["machine_extruder_trains"]))
        stack = Stack(unique, unique, definition)
        stack.extruderList = [Stack(unique + "_ext0", "Extruder 1", definition, stack, 0)]
        self._env.machines.append(stack)
        self.setActiveMachine(stack.getId())
        return True

    def removeMachine(self, machine_id):  # noqa: N802
        self._env.machines = [s for s in self._env.machines if s.getId() != machine_id]
        if self._env.global_stack.getId() == machine_id:
            self._env.global_stack = self._env.machines[0]

    def setActiveMachineExtruderCount(self, count):  # noqa: N802
        stack = self._env.global_stack
        while len(stack.extruderList) < count:
            i = len(stack.extruderList)
            stack.extruderList.append(Stack("%s_ext%d" % (stack.getId(), i), "Extruder %d" % (i + 1),
                                            stack.definition, stack, i))
        del stack.extruderList[count:]
        stack.definitionChanges.values["machine_extruder_count"] = count

    def setActiveMachine(self, stack_id):  # noqa: N802
        for stack in self._env.machines:
            if stack.getId() == stack_id:
                self._env.global_stack = stack


class IntentNode:
    def __init__(self, category):
        self.intent_category = category


class QualityNode:
    def __init__(self, quality_type, intents):
        self.quality_type = quality_type
        self.intents = {"%s_%s" % (quality_type, c): IntentNode(c) for c in intents}


MATERIALS = {
    # container id: metadata (approximate_diameter as Cura stores it)
    "generic_pla_175": {"base_file": "generic_pla", "name": "Generic PLA", "brand": "Generic", "material": "PLA",
                        "color_name": "Generic", "approximate_diameter": "2"},
    "generic_petg_175": {"base_file": "generic_petg", "name": "Generic PETG", "brand": "Generic", "material": "PETG",
                         "color_name": "Generic", "approximate_diameter": "2"},
    "inland_pla_175": {"base_file": "inland_pla", "name": "Inland 3d PLA", "brand": "Custom", "material": "PLA",
                       "color_name": "Yellow", "approximate_diameter": "2"},
    "generic_pla_285": {"base_file": "generic_pla_285", "name": "Generic PLA 2.85", "brand": "Generic",
                        "material": "PLA", "color_name": "Generic", "approximate_diameter": "3"},
}


class MaterialNode:
    def __init__(self, container_id, qualities=None):
        self.container_id = container_id
        self.qualities = qualities or {}


class VariantNode:
    def __init__(self, name, materials):
        self.variant_name = name
        self.materials = materials


class ContainerTree:
    _instance = None

    def __init__(self):
        self.groups = {
            "draft": QualityGroup("Draft", "draft", 0.3),
            "normal": QualityGroup("Normal", "normal", 0.2),
            "fine": QualityGroup("Fine", "fine", 0.1),
        }
        qualities = {"q_draft": QualityNode("draft", ["engineering"]), "q_normal": QualityNode("normal", ["visual"]),
                     "q_fine": QualityNode("fine", [])}
        all_materials = {meta["base_file"]: MaterialNode(cid, qualities if meta["base_file"] == "generic_pla" else None)
                         for cid, meta in MATERIALS.items()}
        small = VariantNode("0.4mm Nozzle", all_materials)
        large = VariantNode("0.6mm Nozzle", {k: v for k, v in all_materials.items() if k != "inland_pla"})
        self.machines = {"fake_printer": types.SimpleNamespace(
            has_variants=True, variants={"0.4mm Nozzle": small, "0.6mm Nozzle": large})}

    @classmethod
    def getInstance(cls):  # noqa: N802
        if cls._instance is None:
            cls._instance = ContainerTree()
        return cls._instance

    def getCurrentQualityGroups(self):  # noqa: N802
        return dict(self.groups)

    def getCurrentQualityChangesGroups(self):  # noqa: N802
        return [profile["group"] for profile in _ENV.custom_profiles.values()]


def fetchLayerHeight(group):  # noqa: N802
    return group.layer_height


class IntentManager:
    _instance = None

    def __init__(self):
        self.intentCategoryChanged = Signal()
        self.intentCategoryChangedSignal = Signal()

    @classmethod
    def getInstance(cls):  # noqa: N802
        if cls._instance is None:
            cls._instance = IntentManager()
        return cls._instance

    @property
    def currentIntentCategory(self):  # noqa: N802
        return _ENV.app.machine_manager.activeIntentCategory

    def getCurrentAvailableIntents(self):  # noqa: N802
        return [("engineering", "draft"), ("visual", "normal")]

    def getDefaultIntent(self):  # noqa: N802
        return "empty_intent"


MACHINE_DEFINITIONS = [
    {"id": "fake_printer", "name": "Fake Printer", "manufacturer": "Fakes Inc", "type": "machine",
     "visible": True, "machine_extruder_trains": {"0": "fake_extruder"}},
    {"id": "creality_ender3v3", "name": "Creality Ender-3 V3", "manufacturer": "Creality3D", "type": "machine",
     "visible": True, "machine_extruder_trains": {"0": "creality_extruder_0"},
     "overrides": {"machine_width": 220.0, "machine_depth": 220.0, "machine_height": 250.0}},
    {"id": "creality_ender3v3se", "name": "Creality Ender-3 V3 SE", "manufacturer": "Creality3D", "type": "machine",
     "visible": True, "machine_extruder_trains": {"0": "creality_extruder_0"}},
    {"id": "creality_base", "name": "Creality Base Printer", "manufacturer": "Creality3D", "type": "machine",
     "visible": False, "machine_extruder_trains": {"0": "creality_extruder_0"}},
    {"id": "custom", "name": "Custom FFF printer", "manufacturer": "Custom", "type": "machine", "visible": True,
     "machine_extruder_trains": {str(i): "custom_extruder_%d" % (i + 1) for i in range(8)}},
]


class ContainerRegistry:
    _instance = None

    @classmethod
    def getInstance(cls):  # noqa: N802
        if cls._instance is None:
            cls._instance = ContainerRegistry()
        return cls._instance

    def findDefinitionContainersMetadata(self, **kwargs):  # noqa: N802
        return [dict(m) for m in MACHINE_DEFINITIONS if all(m.get(k) == v for k, v in kwargs.items())]

    def findDefinitionContainers(self, **kwargs):  # noqa: N802
        meta = next((m for m in MACHINE_DEFINITIONS if m["id"] == kwargs.get("id")), None)
        if meta is None:
            return []
        return [DefinitionContainer(meta["id"], meta["name"], meta.get("overrides"),
                                    len(meta["machine_extruder_trains"]))]

    def findContainerStacks(self, **kwargs):  # noqa: N802
        return list(_ENV.machines)

    def findContainers(self, **kwargs):  # noqa: N802
        return [kwargs.get("id")]

    def findInstanceContainersMetadata(self, **kwargs):  # noqa: N802
        meta = MATERIALS.get(kwargs.get("id"))
        return [dict(meta, id=kwargs["id"])] if meta else []


class ExtruderManager:
    _instance = None
    activeExtruderIndex = 0

    @classmethod
    def getInstance(cls):  # noqa: N802
        if cls._instance is None:
            cls._instance = ExtruderManager()
        return cls._instance


class BuildVolume:
    def updateNodeBoundaryCheck(self):  # noqa: N802
        stack = _ENV.global_stack
        hw = stack.getProperty("machine_width", "value") / 2
        hd = stack.getProperty("machine_depth", "value") / 2
        h = stack.getProperty("machine_height", "value")
        for node in DepthFirstIterator(_ENV.app.scene.getRoot()):
            bbox = node.getBoundingBox()
            if bbox is None:
                continue
            node._outside = (bbox.left < -hw - 1e-6 or bbox.right > hw + 1e-6 or bbox.back < -hd - 1e-6
                             or bbox.front > hd + 1e-6 or bbox.top > h + 1e-6)


class CuraStackBuilder:
    @staticmethod
    def createDefinitionChangesContainer(stack, name):  # noqa: N802
        container = InstanceContainer(name, name)
        stack.definitionChanges = container
        return container


def isEmptyContainer(container_id):  # noqa: N802
    return container_id.startswith("empty")


class Stage:
    def __init__(self, name):
        self.name = name

    def getPluginId(self):  # noqa: N802
        return self.name


class SimulationView:
    def __init__(self):
        self._max_layers = 0
        self.layer = None
        self.minimum = None

    def getPluginId(self):  # noqa: N802
        return "SimulationView"

    def getMaxLayers(self):  # noqa: N802
        return self._max_layers

    def setLayer(self, value):  # noqa: N802
        self.layer = value

    def setMinimumLayer(self, value):  # noqa: N802
        self.minimum = value

    def getCurrentLayerHeight(self):  # noqa: N802
        return 0.2 * (self.layer + 1)


class Controller:
    def __init__(self, app):
        self._app = app
        self.stage = Stage("PrepareStage")
        self.view = types.SimpleNamespace(getPluginId=lambda: "SolidView")
        self.simulation = SimulationView()
        self.camera_calls = []
        self.stage_history = []

    def getScene(self):  # noqa: N802
        return self._app.scene

    def getActiveStage(self):  # noqa: N802
        return self.stage

    def getActiveView(self):  # noqa: N802
        return self.view

    def setActiveStage(self, name):  # noqa: N802
        self.stage_history.append(name)
        self.stage = Stage(name)
        if name == "PreviewStage":
            self.view = self.simulation
            backend = self._app.backend
            backend._process_layers_job = object()  # layers are processed in the background first

            def done():
                self.simulation._max_layers = 49  # 50 layers, 0-based like SimulationView
                backend._process_layers_job = None

            threading.Timer(0.3, lambda: self._app.callLater(done)).start()
        else:
            self.view = types.SimpleNamespace(getPluginId=lambda: "SolidView")

    def setCameraRotation(self, coordinate, angle):  # noqa: N802
        self.camera_calls.append((coordinate, angle))


class ConnectionState(enum.IntEnum):
    Closed = 0
    Connecting = 1
    Connected = 2
    Busy = 3
    Error = 4


class WriteRequestFailedError(Exception):
    pass


class UserCanceledError(WriteRequestFailedError):
    pass


class PermissionDeniedError(WriteRequestFailedError):
    pass


class DeviceBusyError(WriteRequestFailedError):
    pass


class OutputDevice:
    def __init__(self, device_id, name):
        self._id, self._name = device_id, name

    def getId(self):  # noqa: N802
        return self._id

    def getName(self):  # noqa: N802
        return self._name


class PrinterOutputDevice(OutputDevice):
    pass


class LocalFileOutputDevice(OutputDevice):
    """Not a printer: must not show up in get_printer_status."""

    def __init__(self):
        super().__init__("local_file", "Local File")


class FakeReply:
    """Just enough of QNetworkReply for a finished request."""

    def __init__(self, status, body, error=None):
        self._status, self._body, self._error = status, body, error
        self.finished = Signal()

    def attribute(self, attribute):
        return self._status

    def error(self):
        return 1 if self._error else 0

    def errorString(self):  # noqa: N802
        return self._error or ""

    def readAll(self):  # noqa: N802
        return self._body


class FakeRequest:
    """QNetworkRequest as the plugin's _createEmptyRequest builds it: URL plus the plugin's own headers."""

    def __init__(self, url, headers):
        self._url, self.headers = url, headers

    def setUrl(self, url):  # noqa: N802
        self._url = url.toString()

    def url(self):
        return QUrl(self._url)


class FakeNetworkManager:
    """The device's QNetworkAccessManager: answers come from device.native() on the main thread, later."""

    def __init__(self, device):
        self._device = device

    def _send(self, method, request):
        device = self._device
        assert threading.current_thread() is device._env.main_thread
        assert request.headers.get(b"X-Api-Key") == device._api_key  # built by the plugin, so authenticated
        assert request._url.startswith(device._base_url)
        path = request._url[len(device._base_url):]
        device.native_requests.append((method, path))
        status, body = device.native(method, path)
        reply = FakeReply(status, body, None if status else "Connection refused")
        delay = getattr(device, "native_delay", 0.05)
        threading.Timer(delay, lambda: device._env.app.callLater(reply.finished.emit)).start()
        return reply

    def get(self, request):
        return self._send("GET", request)

    def post(self, request, body):
        return self._send("POST", request)


class ExtruderOutputModel:
    def __init__(self):
        self.hotendTemperature = 24.5
        self.targetHotendTemperature = 0.0


class PrintJobOutputModel:
    def __init__(self, name):
        self.name, self.state = name, "printing"
        self.timeElapsed, self.timeTotal = 600, 2400
        self.state_requests = []

    def setState(self, state):  # noqa: N802
        assert threading.current_thread() is _ENV.main_thread
        self.state_requests.append(state)
        self.state = {"pause": "paused", "print": "printing", "abort": "cancelling"}[state]

    @property
    def progress(self):
        return self.timeElapsed / self.timeTotal


class PrinterOutputModel:
    def __init__(self):
        self.name = "Ender"
        self.state = "idle"
        self.bedTemperature, self.targetBedTemperature = 23.0, 0.0
        self.extruders = [ExtruderOutputModel()]
        self.activePrintJob = None


class OctoPrintOutputDevice(PrinterOutputDevice):
    """Mimics the OctoPrint Connection plugin's device: upload progress message, error message, upload options."""

    def __init__(self, env):
        super().__init__("octoprint_ender", "Ender")
        self._env = env
        self._api_key = b"SECRET-API-KEY-1234"  # must never appear in any tool output
        self.connectionState = ConnectionState.Connected
        self.connectionText = "Connected to OctoPrint on ender.home.arpa"
        self.address = "ender.home.arpa"
        self.octoPrintVersion = "1.10.2"
        self.printerName = "Ender-3 S1"
        self.confirmUploadOptions = False
        self._upload_options = types.SimpleNamespace(autoPrint=False)  # stale default until a job is sent
        self._progress_message = None
        self._error_message = None
        self._waiting_for_printer = False
        self.printers = [PrinterOutputModel()]
        self.requests = []
        self.webcamsModel = types.SimpleNamespace(items=[])
        self.uploaded = None  # the G-code bytes the plugin "uploaded"
        self.uploaded_name = None
        self.filepos = 0
        self.job_override = None  # replaces the /api/job answer when set
        self.api_requests = []
        self.api_status = 200
        self._base_url = "http://ender.home.arpa:80/"
        self._api_url = self._base_url + "api/"
        self._manager = None
        self.native_requests = []  # requests outside api/ (Moonraker's own API)
        self.native_status = 404  # real OctoPrint has no Moonraker endpoints
        self.polling_error = None  # error message the plugin's status polling shows during an upload
        self.upload_error = None  # error message a failed upload shows

    def _validateManager(self):  # noqa: N802
        if self._manager is None:
            self._manager = FakeNetworkManager(self)

    def _createEmptyRequest(self, target, content_type="application/json"):  # noqa: N802
        return FakeRequest(self._api_url + target, {b"X-Api-Key": self._api_key, b"User-Agent": b"Cura"})

    def native(self, method, path):
        if not self.native_status:
            return 0, b""
        return self.native_status, json.dumps({"error": "Not found"}).encode("utf-8")

    def get(self, target, on_finished):
        """NetworkedPrinterOutputDevice.get(): the plugin adds the API key; replies arrive on the main thread."""
        assert threading.current_thread() is self._env.main_thread
        self.api_requests.append(target)
        if target.split("?")[0] == "job":
            body = json.dumps(self.job_api()).encode("utf-8")
        else:
            body = b"{}"
        reply = FakeReply(self.api_status, body)
        threading.Timer(0.05, lambda: self._env.app.callLater(lambda: on_finished(reply))).start()

    def job_api(self):
        if self.job_override is not None:
            return self.job_override
        printer = self.activePrinter
        if self.uploaded is None:
            return {"state": "Operational", "job": {"file": {"name": None, "size": None}},
                    "progress": {"completion": None, "filepos": None, "printTime": None, "printTimeLeft": None}}
        size = len(self.uploaded)
        state = {"printing": "Printing", "paused": "Paused"}.get(printer.state, "Operational")
        return {"state": state, "job": {"file": {"name": self.uploaded_name, "size": size, "origin": "local"}},
                "progress": {"completion": 100.0 * self.filepos / size, "filepos": self.filepos,
                             "printTime": 600, "printTimeLeft": 1800, "printTimeLeftOrigin": "estimate"}}

    @property
    def activePrinter(self):  # noqa: N802
        return self.printers[0] if self.printers else None

    def requestWrite(self, nodes, file_name=None, limit_mimetypes=False, file_handler=None, **kwargs):  # noqa: N802
        assert threading.current_thread() is self._env.main_thread
        # Like UploadOptions.configure(): the plugin reads its options from the printer's metadata here.
        auto = self._env.global_stack.getMetaDataEntry("octoprint_auto_print", True)
        self._upload_options.autoPrint = str(auto).lower() in ("true", "1", "yes", "on")
        self.requests.append({"nodes": nodes, "file_name": file_name, "kwargs": kwargs})
        # Like the plugin: writeStarted runs Cura's post-processing, then the G-code writer fills the upload.
        post = PluginRegistry.getInstance().getPluginObject("PostProcessingPlugin")
        if post._script_list:
            post.execute(self)
        stream = io.StringIO()
        PluginRegistry.getInstance().getPluginObject("GCodeWriter").write(stream, None, 1)
        self.uploaded = stream.getvalue().encode("utf-8")
        self.uploaded_name = "%s.gcode" % file_name
        if self.confirmUploadOptions:
            return  # the plugin shows its upload options dialog and waits for the user
        printer = self.activePrinter
        if printer.state not in ("idle", ""):
            self._error_message = FakeMessage("OctoPrint is busy. Unable to start a new job.")
            return
        self._progress_message = object()  # "Sending data to OctoPrint..."

        def polling_error():
            # _onRequestFinished -> _showErrorMessage while the upload's progress message is still up
            if self._progress_message is not None:
                self._error_message = FakeMessage(self.polling_error)

        if self.polling_error:
            threading.Timer(0.1, lambda: self._env.app.callLater(polling_error)).start()

        def finished():
            # Like _onUploadFinished: hide the progress message, then show the upload's error if it failed.
            self._progress_message = None
            if self.upload_error:
                self._error_message = FakeMessage(self.upload_error)
                return
            if self._upload_options.autoPrint:
                printer.state = "printing"
                printer.activePrintJob = PrintJobOutputModel(file_name)

        threading.Timer(0.6 if self.polling_error else 0.3, lambda: self._env.app.callLater(finished)).start()


def cfs_status():
    """box and filament_rack as the K2 Pro reported them: one CFS unit, white PLA in 1A, black PETG in 1C."""
    empty_unit = {"state": "None", "filament": "None", "temperature": "None", "dry_and_humidity": "None",
                  "version": "-1", "sn": "-1", "mode": "-1", "vender": ["-1"] * 4, "remain_len": ["-1"] * 4,
                  "color_value": ["-1"] * 4, "material_type": ["-1"] * 4, "uuid": "None",
                  "change_color_num": [-1] * 4, "type": "None"}
    box = {"filament": 1, "state": "connect", "auto_refill": 1, "enable": 1, "filament_useup": 1,
           "same_material": [["001001", "0ffffff", ["T1A"], "PLA"], ["003001", "0000000", ["T1C"], "PETG"]],
           "map": dict(("T%d%s" % (n, c), "T%d%s" % (n, c)) for n in range(1, 5) for c in "ABCD"),
           "T1": {"state": "connect", "filament": "None", "temperature": "24", "dry_and_humidity": "39",
                  "version": "1.5.3", "sn": "SERIAL-NUMBER", "mode": "0",
                  "vender": ["unknown", "none", "Creality", "none"], "remain_len": ["-1", "0", "212", "0"],
                  "color_value": ["0ffffff", "-1", "0000000", "-1"], "material_type": ["001001", "-1", "003001", "-1"],
                  "uuid": [1, 2, 3], "change_color_num": [-1, -1, -1, -1], "type": "CFS"}}
    for unit in ("T2", "T3", "T4"):
        box[unit] = dict(empty_unit)
    rack = {"vender": "-1", "color_value": "-1", "material_type": "-1", "remain_material_color": "0FFFFFF",
            "remain_material_type": "101001", "remain_material_velocity": 575.0}
    return {"box": box, "filament_rack": rack}


class KlipperAPI:
    """Moonraker's own API for a fake Klipper printer (the K2 Pro): server/info, printer/objects/query and
    printer/print/pause|resume|cancel. Subclasses keep the print state in _klipper_state/_set_klipper_state."""

    def _init_klipper(self):
        self.native_status = 200
        self.klipper_state = None  # overrides the state worked out by _klipper_state
        self.klippy = "ready"
        self.ignore_control = False  # accept job commands without the state changing
        self.control_error = None  # (status, message) Moonraker answers job commands with
        self.layer_info = {"total_layer": 3, "current_layer": 2}
        self.cfs = cfs_status()  # the Klipper objects of a K2's filament system; None for a printer without one
        self.webcams = []  # Moonraker's webcam list (none on a K2)

    def native(self, method, path):
        if not self.native_status:
            return 0, b""
        if method == "GET" and path == "server/info":
            return 200, json.dumps({"result": {"klippy_connected": True, "klippy_state": self.klippy,
                                               "api_version_string": "1.0.5"}}).encode("utf-8")
        if method == "GET" and path == "server/webcams/list":
            return 200, json.dumps({"result": {"webcams": self.webcams}}).encode("utf-8")
        if method == "GET" and path.startswith("printer/objects/query?"):
            state = self.klipper_state or self._klipper_state()
            active = self.uploaded is not None and state != "standby"
            size = len(self.uploaded) if active else 0
            status = {
                "print_stats": {"filename": self.uploaded_name if active else "", "state": state,
                                "print_duration": 600.0 if active else 0.0,
                                "total_duration": 660.0 if active else 0.0, "message": "",
                                "info": dict(self.layer_info) if active else {"total_layer": None,
                                                                              "current_layer": None}},
                "virtual_sdcard": {"file_path": None, "progress": (self.filepos / size) if size else 0.0,
                                   "is_active": state == "printing", "file_position": self.filepos if active else 0,
                                   "file_size": size},
                "webhooks": {"state": self.klippy, "state_message": "Printer is ready"},
                "extruder": {"temperature": 220.4 if state == "printing" else 30.1,
                             "target": 220.0 if state == "printing" else 0.0},
                "heater_bed": {"temperature": 60.2 if state == "printing" else 28.0,
                               "target": 60.0 if state == "printing" else 0.0},
            }
            if self.cfs:
                status.update(json.loads(json.dumps(self.cfs)))
            # Like Klipper: only the objects asked for, and unknown objects are left out.
            wanted = [part.split("=")[0] for part in path.split("?", 1)[1].split("&")]
            status = {name: value for name, value in status.items() if name in wanted}
            return 200, json.dumps({"result": {"eventtime": 1.0, "status": status}}).encode("utf-8")
        if method == "POST" and path.startswith("printer/print/"):
            if self.control_error:
                code, message = self.control_error
                return code, json.dumps({"error": {"code": code, "message": message,
                                                   "traceback": "Traceback ..."}}).encode("utf-8")
            if not self.ignore_control:
                command = path.rsplit("/", 1)[1]
                self.klipper_state = None
                self._set_klipper_state({"pause": "paused", "resume": "printing", "cancel": "cancelled"}[command])
            return 200, json.dumps({"result": "ok"}).encode("utf-8")
        return 404, json.dumps({"error": {"code": 404, "message": "Not Found"}}).encode("utf-8")


class MoonrakerOctoPrintOutputDevice(KlipperAPI, OctoPrintOutputDevice):
    """The OctoPrint plugin's device connected to Moonraker's OctoPrint emulation (a Klipper printer such as a K2).

    Like the real one: /api/job is always empty and OctoPrint job commands do nothing, while Moonraker's own API
    works. The OctoPrint plugin's printer model follows Moonraker's /api/printer, so it holds the print state.
    """

    def __init__(self, env):
        super().__init__(env)
        self._id, self._name = "octoprint_k2", "K2 Pro"
        self.connectionText = "Connected to OctoPrint on 192.168.1.245"
        self.address = "192.168.1.245"
        self.octoPrintVersion = "1.5.0"
        self.printerName = "Default"
        self._base_url = "http://192.168.1.245:7125/"
        self._api_url = self._base_url + "api/"
        self._init_klipper()

    def job_api(self):
        state = {"printing": "Printing", "paused": "Paused"}.get(self.activePrinter.state, "Operational")
        return {"job": {"file": {"name": None}, "estimatedPrintTime": None, "filament": {"length": None},
                        "user": None},
                "progress": {"completion": None, "filepos": None, "printTime": None, "printTimeLeft": None,
                             "printTimeOrigin": None},
                "state": state}

    def requestWrite(self, nodes, file_name=None, limit_mimetypes=False, file_handler=None, **kwargs):  # noqa: N802
        self.klipper_state = None
        super().requestWrite(nodes, file_name, limit_mimetypes, file_handler, **kwargs)

    def _klipper_state(self):
        return {"printing": "printing", "paused": "paused"}.get(self.activePrinter.state, "standby")

    def _set_klipper_state(self, state):
        printer = self.activePrinter
        if state == "cancelled":
            printer.state, printer.activePrintJob, self.klipper_state = "idle", None, "cancelled"
        else:
            printer.state = state


class MoonrakerOutputDevice(KlipperAPI, PrinterOutputDevice):
    """The Klipper/Moonraker Connection plugin's device (emtrax): upload only, through Moonraker's own API.

    Like the real one it keeps no connection (Cura shows it closed), never fills in temperatures or a job, sends
    requests with _sendRequest (adding its own X-API-Key), and ends an upload with writeSuccess or writeError.
    """

    def __init__(self, env):
        super().__init__("MoonrakerOutputDevice@Creality K2 Pro", "Creality K2 Pro")
        self._env = env
        self._url = "http://k2.home.arpa:7125/"
        self._apiKey = "SECRET-API-KEY-1234"  # must never appear in any tool output
        self._uploadDialog = False
        self._uploadStartPrintJob = True
        self._uploadPath = ""
        self._stage = "ready"
        self.connectionState = ConnectionState.Closed
        self.connectionText = "Connected via Moonraker"
        self.address = self._url
        printer = PrinterOutputModel()
        printer.name, printer.state = "Creality K2 Pro", "unknown"
        printer.bedTemperature, printer.targetBedTemperature = -1.0, 0.0
        printer.extruders[0].hotendTemperature = 0.0
        printer.cameraUrl = QUrl("")
        printer.cameraImageRotation, printer.cameraImageMirror = "0", False
        self.printers = [printer]
        self.writeStarted, self.writeSuccess, self.writeError = Signal(), Signal(), Signal()
        self.uploaded = None
        self.uploaded_name = None
        self.upload_fails = False
        self.filepos = 0
        self.print_state = "standby"
        self.native_requests = []
        self.sent_headers = []
        self._init_klipper()

    @property
    def activePrinter(self):  # noqa: N802
        return self.printers[0]

    def _klipper_state(self):
        return self.print_state

    def _set_klipper_state(self, state):
        self.print_state = state

    def _sendRequest(self, path, pathName=None, fileName=None, data=None, dataIsJSON=False,  # noqa: N802
                     on_success=None, on_error=None):
        assert threading.current_thread() is self._env.main_thread
        assert data is None or dataIsJSON  # our requests are JSON; multipart is the plugin's upload
        self.sent_headers.append({"X-API-Key": self._apiKey})
        method = "POST" if data is not None else "GET"
        self.native_requests.append((method, path))
        status, body = self.native(method, path)
        reply = FakeReply(status, body, None if status == 200 else ("Connection refused" if not status else "Error"))
        if status == 200:
            done = lambda: on_success(reply)  # noqa: E731
        else:
            done = lambda: on_error(reply, 1)  # noqa: E731
        threading.Timer(0.05, lambda: self._env.app.callLater(done)).start()

    def requestWrite(self, nodes, file_name=None, limit_mimetypes=False, file_handler=None, **kwargs):  # noqa: N802
        assert threading.current_thread() is self._env.main_thread
        if self._stage != "ready":
            raise DeviceBusyError()
        post = PluginRegistry.getInstance().getPluginObject("PostProcessingPlugin")
        if post._script_list:
            post.execute(self)
        stream = io.StringIO()
        PluginRegistry.getInstance().getPluginObject("GCodeWriter").write(stream, None, 1)
        if self._uploadDialog:
            return  # the plugin shows its upload dialog and waits for the user
        self._stage = "writing"

        def finished():
            self._stage = "ready"
            if self.upload_fails:
                self.writeError.emit(self)
                return
            self.uploaded = stream.getvalue().encode("utf-8")
            self.uploaded_name = "%s.gcode" % file_name
            if self._uploadStartPrintJob:
                self.klipper_state = None
                self.print_state = "printing"
            self.writeSuccess.emit(self)

        threading.Timer(0.3, lambda: self._env.app.callLater(finished)).start()


class OutputDeviceManager:
    def __init__(self, devices):
        self.devices = devices

    def getOutputDevices(self):  # noqa: N802
        return list(self.devices)


class MeshFileHandler:
    def getReaderForFile(self, path):  # noqa: N802
        return object() if path.lower().endswith((".stl", ".obj", ".3mf")) else None

    def getSupportedFileTypesRead(self):  # noqa: N802
        return {"stl": "STL", "obj": "OBJ", "3mf": "3MF"}


class Scene:
    def __init__(self):
        self._root = SceneNode("root", sliceable=False)
        self.sceneChanged = Signal()

    def getRoot(self):  # noqa: N802
        return self._root


class QualityManagementModel:
    """createQualityChanges / removeQualityChangesGroup like Cura's Manage Profiles model."""

    def __init__(self, env):
        self._env = env
        self.created = []

    def createQualityChanges(self, base_name, activate_after_success=False):  # noqa: N802
        env = self._env
        name = base_name
        if name in env.custom_profiles or name in ("Normal", "Draft", "Fine"):
            name = base_name + " #2"
        stack = env.global_stack
        containers = {}
        for target in [stack] + stack.extruderList:
            container = InstanceContainer("%s_%s" % (target.getId(), name.lower().replace(" ", "_")), name)
            container.values.update(target.qualityChanges.values)
            container.values.update(target.userChanges.values)
            target.userChanges.clear()
            containers[target.getId()] = container
        group = types.SimpleNamespace(name=name, quality_type=env.app.machine_manager.activeQualityType,
                                      intent_category="default", is_available=True)
        env.custom_profiles[name] = {"group": group, "containers": containers}
        self.created.append(name)

    def removeQualityChangesGroup(self, group):  # noqa: N802
        profile = self._env.custom_profiles.pop(group.name)
        ids = {c.getId() for c in profile["containers"].values()}
        stack = self._env.global_stack
        for target in [stack] + stack.extruderList:
            if target.qualityChanges.getId() in ids:
                target.qualityChanges = InstanceContainer("empty_quality_changes", "empty")


class ContainerManager:
    _instance = None

    @classmethod
    def getInstance(cls):  # noqa: N802
        if cls._instance is None:
            cls._instance = ContainerManager()
        return cls._instance

    def updateQualityChanges(self):  # noqa: N802
        stack = _ENV.global_stack
        for target in [stack] + stack.extruderList:
            target.qualityChanges.values.update(target.userChanges.values)
            target.userChanges.clear()
        return True


class CuraApplication:
    _instance = None

    def __init__(self, env):
        self._env = env
        self.scene = Scene()
        self.backend = Backend(env)
        self.print_information = PrintInformation()
        self.machine_manager = MachineManager(env)
        self.preferences = Preferences()
        self.fileCompleted = Signal()
        self.build_volume = BuildVolume()
        self._non_sliceable_extensions = [".gcode", ".g", ".gz", ".ufp"]
        self.read_files = []
        self.load_delay = 0.05
        self.operation_stack = OperationStack()
        self.controller = Controller(self)
        self.output_devices = OutputDeviceManager([LocalFileOutputDevice(), OctoPrintOutputDevice(env)])
        self.quality_management_model = QualityManagementModel(env)

    @classmethod
    def getInstance(cls):  # noqa: N802
        return cls._instance

    def callLater(self, func, *args, **kwargs):  # noqa: N802
        self._env.queue.put(lambda: func(*args, **kwargs))

    def getVersion(self):  # noqa: N802
        return "5.14.0"

    def getBackend(self):  # noqa: N802
        return self.backend

    def getController(self):  # noqa: N802
        return self.controller

    def getOperationStack(self):  # noqa: N802
        return self.operation_stack

    def getOutputDeviceManager(self):  # noqa: N802
        return self.output_devices

    def getMultiBuildPlateModel(self):  # noqa: N802
        return types.SimpleNamespace(activeBuildPlate=0)

    def getGlobalContainerStack(self):  # noqa: N802
        return self._env.global_stack

    def getMachineManager(self):  # noqa: N802
        return self.machine_manager

    def getPreferences(self):  # noqa: N802
        return self.preferences

    def getPrintInformation(self):  # noqa: N802
        return self.print_information

    def getMeshFileHandler(self):  # noqa: N802
        return MeshFileHandler()

    def getBuildVolume(self):  # noqa: N802
        return self.build_volume

    def getMainWindow(self):  # noqa: N802
        return MainWindow()

    def getContainerRegistry(self):  # noqa: N802
        return ContainerRegistry.getInstance()

    def getQualityManagementModel(self):  # noqa: N802
        return self.quality_management_model

    def readLocalFile(self, url, project_mode=None, add_to_recent_files=True):  # noqa: N802
        assert threading.current_thread() is self._env.main_thread
        assert project_mode == "open_as_model"
        path = url.toLocalFile()
        self.read_files.append(path)

        def finish():
            base = path.replace("\\", "/").rsplit("/", 1)[-1]
            half = (10, 5, 15)
            bounds = stl_bounds(path) if path.lower().endswith(".stl") else None
            if bounds:  # binary STLs (the calibration models) load with their real size
                (x0, y0, z0), (x1, y1, z1) = bounds
                half = ((x1 - x0) / 2.0, (z1 - z0) / 2.0, (y1 - y0) / 2.0)  # printer z is scene y
            node = SceneNode(base, half_extents=half, file_name=path, parent=self.scene.getRoot())
            node.translate(Vector(0, half[1], 0))  # resting on the plate
            self.fileCompleted.emit(path)

        threading.Timer(self.load_delay, lambda: self.callLater(finish)).start()

    def deleteAll(self, only_selectable=True):  # noqa: N802
        root = self.scene.getRoot()
        for child in root.getChildren():
            if child.callDecoration("isSliceable"):
                root.removeChild(child)

    def arrangeAll(self):  # noqa: N802
        x = -80.0
        for child in self.scene.getRoot().getChildren():
            bbox = child.getBoundingBox()
            child.translate(Vector(x - bbox.left, -bbox.bottom, -bbox.center.z))
            x += bbox.width + 5


# ---------------------------------------------------------------- install
class Logger:
    lines = []

    @classmethod
    def log(cls, level, message, *args):
        cls.lines.append((level, message % args if args else message))

    @classmethod
    def logException(cls, level, message, *args):  # noqa: N802
        cls.log(level, message, *args)


def stl_bounds(path):
    """Min and max corner of a binary STL, or None for an ASCII one."""
    with open(path, "rb") as handle:
        data = handle.read()
    if len(data) < 84 or data.startswith(b"solid"):
        return None
    count = struct.unpack_from("<I", data, 80)[0]
    points = []
    for i in range(count):
        values = struct.unpack_from("<12f", data, 84 + 50 * i)
        points += [values[3 + 3 * j:6 + 3 * j] for j in range(3)]
    return tuple(min(p[k] for p in points) for k in range(3)), tuple(max(p[k] for p in points) for k in range(3))


class FakeCura:
    def __init__(self):
        self.queue = queue.Queue()
        self.main_thread = threading.Thread(target=self._loop, name="fake-qt-main", daemon=True)
        definition = DefinitionContainer("fake_printer", "Fake Printer")
        self.global_stack = Stack("fake_printer_1", "My Fake Printer", definition)
        self.global_stack.extruderList = [Stack("ext0", "Extruder 1", definition, self.global_stack, 0)]
        other = Stack("other_printer_1", "Other Printer", DefinitionContainer("other", "Other"))
        other.extruderList = [Stack("ext0b", "Extruder 1", other.definition, other, 0)]
        self.machines = [self.global_stack, other]
        self.custom_profiles = {}
        for machine in self.machines:
            machine.metaDataChanged.connect(self._metadata_changed)
        self.app = CuraApplication(self)
        CuraApplication._instance = self.app
        self.main_thread.start()

    def _loop(self):
        while True:
            func = self.queue.get()
            if func is None:
                return
            func()

    def _metadata_changed(self, stack):
        # PostProcessingPlugin listens to the active machine's metadata.
        if stack is self.global_stack:
            PluginRegistry.getInstance().getPluginObject("PostProcessingPlugin").restore(stack)

    def is_main_thread(self):
        return threading.current_thread() is self.main_thread

    def stop(self):
        self.queue.put(None)


_ENV = None


@contextlib.contextmanager
def _postpone_signals(*signals, **kwargs):
    yield


def _module(name, **attrs):
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
        if "." in name:
            parent_name, child = name.rsplit(".", 1)
            setattr(_module(parent_name), child, module)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def install():
    """Install the fake modules and create a fresh fake Cura. Returns the FakeCura."""
    global _ENV
    _module("PyQt6.QtCore", QUrl=QUrl, QBuffer=QBuffer,
            QIODevice=types.SimpleNamespace(OpenModeFlag=types.SimpleNamespace(WriteOnly=2)),
            Qt=types.SimpleNamespace(TransformationMode=types.SimpleNamespace(SmoothTransformation=1),
                                     AspectRatioMode=types.SimpleNamespace(KeepAspectRatio=1)))
    _module("PyQt6.QtGui", QGuiApplication=types.SimpleNamespace(clipboard=lambda: None), QImage=QImage,
            QTransform=QTransform)
    _module("PyQt6.QtNetwork",
            QNetworkRequest=types.SimpleNamespace(Attribute=types.SimpleNamespace(HttpStatusCodeAttribute=0)),
            QNetworkReply=types.SimpleNamespace(NetworkError=types.SimpleNamespace(NoError=0)))
    _module("UM.Resources", Resources=types.SimpleNamespace(
        getDataStoragePath=lambda: os.path.join(tempfile.gettempdir(), "fake-cura", "5.14")))
    _module("UM.Backend.Backend", BackendState=BackendState)
    _module("UM.Logger", Logger=Logger)
    _module("UM.Math.Quaternion", Quaternion=Quaternion)
    _module("UM.Math.Vector", Vector=Vector)
    _module("UM.Mesh.MeshBuilder", MeshBuilder=MeshBuilder)
    _module("cura.Settings.CuraStackBuilder", CuraStackBuilder=CuraStackBuilder)
    _module("cura.Settings.cura_empty_instance_containers", isEmptyContainer=isEmptyContainer)
    _module("UM.OutputDevice.OutputDeviceError", WriteRequestFailedError=WriteRequestFailedError,
            UserCanceledError=UserCanceledError, PermissionDeniedError=PermissionDeniedError,
            DeviceBusyError=DeviceBusyError)
    _module("cura.PrinterOutput.PrinterOutputDevice", PrinterOutputDevice=PrinterOutputDevice,
            ConnectionState=ConnectionState)
    _module("UM.Operations.AddSceneNodeOperation", AddSceneNodeOperation=AddSceneNodeOperation)
    _module("UM.Operations.Operation", Operation=Operation)
    _module("UM.Settings.SettingInstance", SettingInstance=SettingInstance)
    _module("UM.Signal", postponeSignals=_postpone_signals,
            CompressTechnique=types.SimpleNamespace(CompressPerParameterValue=1))
    _module("cura.Operations.SetParentOperation", SetParentOperation=SetParentOperation)
    _module("cura.Scene.BuildPlateDecorator", BuildPlateDecorator=BuildPlateDecorator)
    _module("cura.Scene.CuraSceneNode", CuraSceneNode=CuraSceneNode)
    _module("cura.Scene.SliceableObjectDecorator", SliceableObjectDecorator=SliceableObjectDecorator)
    _module("cura.Settings.SettingOverrideDecorator", SettingOverrideDecorator=SettingOverrideDecorator)
    _module("UM.Mesh.MeshWriter", MeshWriter=types.SimpleNamespace(OutputMode=types.SimpleNamespace(TextMode=1)))
    _module("UM.Operations.GroupedOperation", GroupedOperation=GroupedOperation)
    _module("UM.Operations.RemoveSceneNodeOperation", RemoveSceneNodeOperation=RemoveSceneNodeOperation)
    _module("UM.Operations.RotateOperation", RotateOperation=RotateOperation)
    _module("UM.Operations.ScaleOperation", ScaleOperation=ScaleOperation)
    _module("UM.Operations.TranslateOperation", TranslateOperation=TranslateOperation)
    _module("UM.PluginRegistry", PluginRegistry=PluginRegistry)
    _module("cura.Settings.ContainerManager", ContainerManager=ContainerManager)
    _module("UM.Scene.Iterator.DepthFirstIterator", DepthFirstIterator=DepthFirstIterator)
    _module("UM.Scene.Selection", Selection=Selection)
    _module("UM.Settings.ContainerRegistry", ContainerRegistry=ContainerRegistry)
    _module("cura.CuraApplication", CuraApplication=CuraApplication)
    _module("cura.Machines.ContainerTree", ContainerTree=ContainerTree)
    _module("cura.Machines.Models.MachineModelUtils", fetchLayerHeight=fetchLayerHeight)
    _module("cura.Settings.ExtruderManager", ExtruderManager=ExtruderManager)
    _module("cura.Settings.IntentManager", IntentManager=IntentManager)
    _module("cura.Snapshot", Snapshot=Snapshot)

    PluginRegistry._instance = None
    ContainerManager._instance = None
    ContainerTree._instance = None
    IntentManager._instance = None
    if _ENV is not None:
        _ENV.stop()
    _ENV = FakeCura()
    return _ENV
