"""Tool schemas and server metadata.

Pure data, standard library only, no relative imports: the stdio bridge imports
this module directly without loading the Cura plugin package.
"""

SERVER_NAME = "cura-mcp-server"
SERVER_TITLE = "UltiMaker Cura"
SERVER_VERSION = "0.1.0"

MODERN_VERSIONS = ["2026-07-28"]
LEGACY_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26"]
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
DEFAULT_LEGACY_VERSION = "2025-11-25"
# Requests without an MCP-Protocol-Version header (pre-2025-06-18 clients).
HEADERLESS_LEGACY_VERSION = "2025-03-26"

DEFAULT_PORT = 7789

INSTRUCTIONS = """\
Drives the UltiMaker Cura slicer that is running on this computer (the live GUI).

Coordinates are printer coordinates in millimetres, relative to the centre of the build plate:
x points right, y points toward the back of the printer, z points up. An object's position is
reported as the centre of its bounding box in x/y and its bottom in z (z = 0 means resting on the
plate). Sizes are bounding-box extents along x, y and z.

Typical workflow:
1. get_status to see the printer, build volume, extruders/materials and quality.
2. load_model with an absolute path to an STL/3MF/OBJ file. Cura auto-arranges new models.
3. Optionally move_object / rotate_object / scale_object / arrange_all, and check
   list_objects for objects outside the build area.
4. Optionally change settings: search_settings to find setting keys, then set_settings.
   set_quality_profile switches the base profile (layer height) and intent.
5. slice, which waits for CuraEngine and returns the print time and material estimate.
6. export_gcode to write the result to a file. get_snapshot returns an image of the plate.

Object ids are small integers from list_objects/load_model; they stay stable while Cura runs.
Settings use Cura's internal keys (e.g. layer_height, infill_sparse_density, support_enable,
adhesion_type). Changing settings or objects invalidates the previous slice; slice again before
exporting. Any change made here is visible in the Cura window and can be undone there (Ctrl+Z)
for object transforms.
"""

_EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}

_OBJECT_ID = {"type": "integer", "description": "Object id from list_objects or load_model."}

_EXTRUDER = {
    "description": (
        "Which extruder to use for per-extruder settings: an extruder index (0-based) or \"all\". "
        "Defaults to the active extruder. Ignored for machine-wide settings."
    ),
    "oneOf": [{"type": "integer", "minimum": 0}, {"type": "string", "enum": ["all"]}],
}


def _ann(read_only, destructive=False, idempotent=False, title=None):
    ann = {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": False,
    }
    if title:
        ann["title"] = title
    return ann


TOOLS = [
    # ---------------------------------------------------------------- read-only
    {
        "name": "get_status",
        "title": "Get Cura status",
        "description": (
            "Overview of the running Cura: version, active printer and build volume (mm), extruders with "
            "material and nozzle, active quality/intent profile, number of objects, slicing state, and "
            "whether auto-slicing is on."
        ),
        "inputSchema": _EMPTY,
        "annotations": _ann(True, idempotent=True, title="Get Cura status"),
    },
    {
        "name": "list_objects",
        "title": "List objects",
        "description": (
            "List the objects on the build plate with id, name, position (bounding-box centre x/y, bottom z), "
            "size, scale, extruder, and whether each object is outside the printable area."
        ),
        "inputSchema": _EMPTY,
        "annotations": _ann(True, idempotent=True, title="List objects"),
    },
    {
        "name": "get_settings",
        "title": "Get settings",
        "description": (
            "Read print settings by key. Returns value, unit, type, label, whether the setting is enabled, "
            "and whether the user changed it. Without keys, returns every setting the user has changed "
            "from the profile."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Setting keys, e.g. [\"layer_height\", \"infill_sparse_density\"].",
                },
                "extruder": _EXTRUDER,
            },
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Get settings"),
    },
    {
        "name": "search_settings",
        "title": "Search settings",
        "description": (
            "Find setting keys by keyword (matches key, label and description), e.g. \"brim\", "
            "\"wall thickness\", \"support angle\". Returns current values."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to search for."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "include_disabled": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include settings that are currently disabled (greyed out in Cura).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Search settings"),
    },
    {
        "name": "list_quality_profiles",
        "title": "List quality profiles",
        "description": (
            "List the quality profiles (layer heights) available for the active printer, material and nozzle, "
            "the intents available for each, and saved custom profiles. Marks the active one."
        ),
        "inputSchema": _EMPTY,
        "annotations": _ann(True, idempotent=True, title="List quality profiles"),
    },
    {
        "name": "list_printers",
        "title": "List printers",
        "description": "List the printers configured in Cura and which one is active.",
        "inputSchema": _EMPTY,
        "annotations": _ann(True, idempotent=True, title="List printers"),
    },
    {
        "name": "get_print_estimate",
        "title": "Get print estimate",
        "description": (
            "Print time (total and per feature) and material use (length, weight, cost per extruder) of the "
            "current slice. Requires a completed slice."
        ),
        "inputSchema": _EMPTY,
        "annotations": _ann(True, idempotent=True, title="Get print estimate"),
    },
    {
        "name": "get_snapshot",
        "title": "Get snapshot",
        "description": (
            "PNG image of the build plate. mode \"model\" renders the objects from an isometric angle "
            "(square image); mode \"window\" captures the whole Cura window as currently shown."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["model", "window"], "default": "model"},
                "size": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 2048,
                    "default": 768,
                    "description": "Image width in pixels (model mode is square; window mode keeps aspect ratio).",
                },
            },
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Get snapshot"),
    },
    # ------------------------------------------------------------------ changes
    {
        "name": "load_model",
        "title": "Load model",
        "description": (
            "Load a 3D model file (STL, 3MF, OBJ, ...) from an absolute path onto the build plate. 3MF projects "
            "are imported as models only. Waits until loading finishes and returns the new objects."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to the model file."},
                "timeout_s": {"type": "number", "minimum": 1, "maximum": 1800, "default": 120},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Load model"),
    },
    {
        "name": "clear_build_plate",
        "title": "Clear build plate",
        "description": "Remove every object from the build plate.",
        "inputSchema": _EMPTY,
        "annotations": _ann(False, destructive=True, idempotent=True, title="Clear build plate"),
    },
    {
        "name": "delete_object",
        "title": "Delete object",
        "description": "Remove one object from the build plate.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": _OBJECT_ID},
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, destructive=True, idempotent=True, title="Delete object"),
    },
    {
        "name": "move_object",
        "title": "Move object",
        "description": (
            "Move an object. Absolute by default: x/y set the bounding-box centre and z the bottom height. "
            "With relative=true the values are offsets. Omitted axes are unchanged. Cura may drop objects "
            "back onto the plate if its 'automatically drop models' preference is on."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _OBJECT_ID,
                "x": {"type": "number", "description": "mm, right is positive."},
                "y": {"type": "number", "description": "mm, toward the back is positive."},
                "z": {"type": "number", "description": "mm, up is positive."},
                "relative": {"type": "boolean", "default": False},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Move object"),
    },
    {
        "name": "rotate_object",
        "title": "Rotate object",
        "description": (
            "Rotate an object by the given angles in degrees around the printer x, y and z axes "
            "(applied in that order, right-hand rule: positive z turns counter-clockwise seen from above). "
            "The object is placed back on the plate afterwards unless drop_to_plate is false."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _OBJECT_ID,
                "x": {"type": "number", "description": "Degrees around the x axis."},
                "y": {"type": "number", "description": "Degrees around the y axis."},
                "z": {"type": "number", "description": "Degrees around the z (vertical) axis."},
                "drop_to_plate": {"type": "boolean", "default": True},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Rotate object"),
    },
    {
        "name": "scale_object",
        "title": "Scale object",
        "description": (
            "Scale an object. Give exactly one of: factor (uniform, 1.0 = original size), "
            "scale (per-axis factors {x,y,z}), or size (target size in mm {x,y,z}; with uniform=true, the "
            "first given axis sets one factor applied to all axes). The object is placed back on the plate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _OBJECT_ID,
                "factor": {"type": "number", "exclusiveMinimum": 0},
                "scale": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "exclusiveMinimum": 0},
                        "y": {"type": "number", "exclusiveMinimum": 0},
                        "z": {"type": "number", "exclusiveMinimum": 0},
                    },
                    "additionalProperties": False,
                },
                "size": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "exclusiveMinimum": 0},
                        "y": {"type": "number", "exclusiveMinimum": 0},
                        "z": {"type": "number", "exclusiveMinimum": 0},
                    },
                    "additionalProperties": False,
                },
                "uniform": {"type": "boolean", "default": True},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Scale object"),
    },
    {
        "name": "arrange_all",
        "title": "Arrange all",
        "description": "Let Cura arrange all objects on the build plate so they don't overlap.",
        "inputSchema": _EMPTY,
        "annotations": _ann(False, title="Arrange all"),
    },
    {
        "name": "set_settings",
        "title": "Set settings",
        "description": (
            "Change print settings, like editing them in Cura's custom settings panel. Values are checked "
            "against the setting's type, options and limits; all values are validated before any is applied. "
            "Per-extruder settings go to the active extruder unless extruder is given."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "settings": {
                    "type": "object",
                    "description": "Map of setting key to value, e.g. {\"layer_height\": 0.2, \"support_enable\": true}.",
                    "additionalProperties": True,
                },
                "extruder": _EXTRUDER,
            },
            "required": ["settings"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Set settings"),
    },
    {
        "name": "reset_settings",
        "title": "Reset settings",
        "description": (
            "Revert settings to the profile value by removing the user's changes. Give keys, or all=true to "
            "clear every user change (all extruders)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {"type": "array", "items": {"type": "string"}},
                "all": {"type": "boolean", "default": False},
                "extruder": _EXTRUDER,
            },
            "additionalProperties": False,
        },
        "annotations": _ann(False, destructive=True, idempotent=True, title="Reset settings"),
    },
    {
        "name": "set_quality_profile",
        "title": "Set quality profile",
        "description": (
            "Switch the quality profile by quality_type (from list_quality_profiles), optionally with an intent "
            "(e.g. \"default\", \"visual\", \"engineering\"), or activate a saved custom profile by name. "
            "User setting changes are kept unless keep_user_changes is false."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "quality_type": {"type": "string"},
                "intent": {"type": "string"},
                "custom_profile": {"type": "string"},
                "keep_user_changes": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Set quality profile"),
    },
    {
        "name": "set_active_printer",
        "title": "Set active printer",
        "description": "Switch to another configured printer by id or name (from list_printers).",
        "inputSchema": {
            "type": "object",
            "properties": {"printer": {"type": "string", "description": "Printer id or name."}},
            "required": ["printer"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Set active printer"),
    },
    {
        "name": "slice",
        "title": "Slice",
        "description": (
            "Slice the build plate with CuraEngine and wait for it to finish. Returns the print time and "
            "material estimate, or the reason slicing failed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"timeout_s": {"type": "number", "minimum": 5, "maximum": 3600, "default": 600}},
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Slice"),
    },
    {
        "name": "export_gcode",
        "title": "Export G-code",
        "description": (
            "Write the sliced G-code to a file. path may be a file or an existing directory (then "
            "<job name>.gcode is written inside it). Requires a completed slice. Cura's post-processing "
            "scripts are applied unless post_process is false."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute output file or directory path."},
                "overwrite": {"type": "boolean", "default": False},
                "post_process": {"type": "boolean", "default": True},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Export G-code"),
    },
]

TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}
