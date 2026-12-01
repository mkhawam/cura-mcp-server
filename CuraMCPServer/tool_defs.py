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
   set_quality_profile switches the base profile (layer height) and intent; list_materials and
   set_material / set_nozzle change what's loaded. set_object_settings overrides settings for one
   object (or makes it an infill/cutting/support mesh); add_support_blocker stops support in a box.
5. slice, which waits for CuraEngine and returns the print time and material estimate.
6. preview_layers to look at the sliced layers (supports, first layer) before printing.
7. export_gcode to write the result to a file. get_snapshot returns an image of the plate.
   If Cura is connected to a printer (e.g. OctoPrint), get_printer_status shows temperatures and
   job progress, and send_to_printer starts a real print, so only use it after the user agreed.
undo / redo revert changes to objects, like Ctrl+Z in Cura.

Watching a print and learning from it:
- get_print_progress gives the layer being printed, its height and the feature (wall, infill,
  support) when the file was sliced in this Cura; get_webcam_snapshot returns the printer's camera
  image with the same status. Compare the photo with preview_layers at that layer.
- The first layers matter most: check them closely (adhesion, squish, gaps). Look for spaghetti,
  a part knocked loose, layer shifts, warping corners and blobs.
- If the user asked you to watch a print and it is clearly failing, pause_print and tell them what
  you saw. Never cancel_print without the user's OK.
- Every print sent with send_to_printer is recorded in the print history. When a print ends, ask
  the user how it went and record it with log_print (outcome, defects, notes, a lesson for next time,
  optionally a webcam or phone photo). Before preparing a print, check get_print_history for this
  printer and material and reuse what worked; say which past prints your choices come from.

Calibrating (when the user wants better prints with a material, or the history shows repeated defects):
- prepare_calibration_print sets up a temperature tower, retraction tower, flow test or first-layer
  test with values around the current settings. Do temperature first, then retraction, then flow.
  Show the user the slice (preview_layers / get_snapshot) and send it only with their OK.
- After it prints, ask the user (or look with get_webcam_snapshot) which band or square looks best,
  record it with log_print(best_value=...), apply it with set_settings, and offer to keep the result
  with save_custom_profile. clear_calibration removes the tower scripts if the print isn't sent.

Printers: search_printer_definitions finds Cura's built-in profiles; add_printer adds one, or a Custom
FFF printer from specs when Cura doesn't know the machine; get/set_machine_settings edit build volume,
nozzle, G-code flavor and start/end G-code. Optimising: compare_variants slices several setting
combinations side by side; optimize_orientation finds the orientation with least support (or fastest,
lowest, least material).

Object ids are small integers from list_objects/load_model; they stay stable while Cura runs.
Settings use Cura's internal keys (e.g. layer_height, infill_sparse_density, support_enable,
adhesion_type). Changing settings or objects invalidates the previous slice; slice again before
exporting. Any change made here is visible in the Cura window and can be undone there (Ctrl+Z)
for object transforms.
"""

_EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}

PRINT_OUTCOMES = ["sent", "success", "partial", "failed", "cancelled"]
PRINT_DEFECTS = [
    "stringing", "warping", "poor_bed_adhesion", "first_layer_issues", "elephant_foot", "layer_shift",
    "under_extrusion", "over_extrusion", "z_seam", "blobs", "ghosting", "sagging_overhangs", "poor_bridging",
    "support_hard_to_remove", "support_failed", "spaghetti", "clogged_nozzle", "layer_separation",
    "dimensional_inaccuracy", "rough_top_surface", "other",
]

_DEVICE = {"type": "string", "description": "Output device id from get_printer_status. Default: the printer that "
                                            "is printing, or the OctoPrint one."}

_OBJECT_ID = {"type": "integer", "description": "Object id from list_objects or load_model."}

_CAMERA = {
    "type": "string",
    "enum": ["3d", "front", "top", "bottom", "left", "right"],
    "description": "Move Cura's camera to this preset view first (same as Cura's View menu). Default: leave it.",
}

MESH_TYPES = ["normal", "infill_mesh", "cutting_mesh", "support_mesh", "anti_overhang_mesh"]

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
            "(square image); mode \"window\" captures the whole Cura window as currently shown, optionally "
            "after moving the camera to a preset view."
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
                "camera": _CAMERA,
            },
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Get snapshot"),
    },
    {
        "name": "list_materials",
        "title": "List materials",
        "description": (
            "List the materials Cura offers for an extruder (matching its nozzle and filament diameter), with id, "
            "name, brand, type and colour, plus the nozzle sizes the printer supports. Filter with query, brand "
            "or type."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "extruder": {"type": "integer", "minimum": 0, "description": "Defaults to the active extruder."},
                "query": {"type": "string", "description": "Words to match in name, brand, type or colour."},
                "brand": {"type": "string"},
                "type": {"type": "string", "description": "Material type, e.g. PLA, PETG, ABS, TPU."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 40},
            },
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="List materials"),
    },
    {
        "name": "get_object_settings",
        "title": "Get object settings",
        "description": (
            "Per-object setup of one object: its mesh type (normal model, infill mesh, cutting mesh, support "
            "mesh or support blocker), its extruder, the settings overridden for just this object, and any "
            "support blockers or modifier meshes attached to it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"id": _OBJECT_ID},
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Get object settings"),
    },
    {
        "name": "preview_layers",
        "title": "Preview sliced layers",
        "description": (
            "Inspect the sliced result: opens Cura's Preview, shows the print up to a given layer (1 = first "
            "layer, default = top layer) from a camera preset, and returns a PNG of the window with the layer "
            "count and the layer's height. Use it to check supports, first layer and overhangs. Requires a "
            "completed slice. Cura returns to the previous view afterwards unless stay_in_preview is true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": {"type": "integer", "minimum": 1},
                "camera": _CAMERA,
                "size": {"type": "integer", "minimum": 64, "maximum": 2048, "default": 1024},
                "stay_in_preview": {"type": "boolean", "default": False},
                "timeout_s": {"type": "number", "minimum": 5, "maximum": 600, "default": 60},
            },
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Preview sliced layers"),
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
        "name": "save_custom_profile",
        "title": "Save custom profile",
        "description": (
            "Save the current settings as a custom profile, like Cura's 'Create profile from current settings'. "
            "The user's setting changes move into the profile and it becomes the active profile, so the effective "
            "settings don't change. If name is the active custom profile, that profile is updated with the current "
            "changes instead. Use it to keep settings that worked (e.g. after a calibration print) so they can be "
            "reused with set_quality_profile(custom_profile=...)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 80,
                         "description": "Profile name, e.g. 'Inland PLA tuned'."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Save custom profile"),
    },
    {
        "name": "delete_custom_profile",
        "title": "Delete custom profile",
        "description": (
            "Delete a custom profile permanently. If it is active, the printer falls back to the built-in quality "
            "profile without those settings. Ask the user first and pass confirm=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "confirm": {"type": "boolean", "const": True},
            },
            "required": ["name", "confirm"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, destructive=True, title="Delete custom profile"),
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
        "name": "set_material",
        "title": "Set material",
        "description": (
            "Load a material into an extruder (default: the active one), by id or name from list_materials. "
            "Cura may switch the quality profile if the current one isn't available for the new material; the "
            "result says which quality is active."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "material": {"type": "string", "description": "Material id (e.g. generic_petg) or its name."},
                "extruder": {"type": "integer", "minimum": 0},
            },
            "required": ["material"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Set material"),
    },
    {
        "name": "set_nozzle",
        "title": "Set nozzle",
        "description": (
            "Switch an extruder's nozzle (variant), e.g. \"0.6mm Nozzle\", for printers that offer several "
            "(list_materials shows them). Cura may change the material or quality to match."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "nozzle": {"type": "string"},
                "extruder": {"type": "integer", "minimum": 0},
            },
            "required": ["nozzle"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Set nozzle"),
    },
    {
        "name": "set_object_settings",
        "title": "Set object settings",
        "description": (
            "Change settings for one object only (Cura's Per Model Settings): override settings such as "
            "infill_sparse_density or wall_line_count, change the object's mesh type, assign it to an extruder, "
            "or remove overrides. mesh_type turns the object into an infill_mesh (changes infill where it "
            "overlaps other models), cutting_mesh, support_mesh, anti_overhang_mesh (support blocker) or back to "
            "normal. Only settings that Cura allows per object are accepted."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _OBJECT_ID,
                "settings": {
                    "type": "object",
                    "description": "Map of setting key to value for this object only.",
                    "additionalProperties": True,
                },
                "mesh_type": {"type": "string", "enum": MESH_TYPES},
                "extruder": {"type": "integer", "minimum": 0},
                "reset": {
                    "description": "Setting keys whose per-object override to remove, or \"all\".",
                    "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string", "enum": ["all"]}],
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Set object settings"),
    },
    {
        "name": "add_support_blocker",
        "title": "Add support blocker",
        "description": (
            "Attach a support blocker (a box where Cura generates no support) to an object, like Cura's Support "
            "Blocker tool. x/y give the box centre and z its bottom, in printer coordinates; they default to the "
            "object's centre on the plate. The blocker moves with the object and can be removed with "
            "delete_object using the returned id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _OBJECT_ID,
                "x": {"type": "number"},
                "y": {"type": "number"},
                "z": {"type": "number", "description": "Bottom of the box in mm (default 0)."},
                "size": {
                    "description": "Edge length in mm (default 10), or {x, y, z} for a box.",
                    "oneOf": [
                        {"type": "number", "exclusiveMinimum": 0},
                        {
                            "type": "object",
                            "properties": {
                                "x": {"type": "number", "exclusiveMinimum": 0},
                                "y": {"type": "number", "exclusiveMinimum": 0},
                                "z": {"type": "number", "exclusiveMinimum": 0},
                            },
                            "additionalProperties": False,
                        },
                    ],
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Add support blocker"),
    },
    {
        "name": "undo",
        "title": "Undo",
        "description": (
            "Undo the last change(s) to objects on the build plate (load, move, rotate, scale, delete, "
            "arrange, blockers), like Ctrl+Z in Cura. This includes changes the user made in Cura. Setting "
            "changes are not on Cura's undo stack; use reset_settings or set_settings for those."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"steps": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1}},
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Undo"),
    },
    {
        "name": "redo",
        "title": "Redo",
        "description": "Redo build-plate changes that were undone, like Ctrl+Y in Cura.",
        "inputSchema": {
            "type": "object",
            "properties": {"steps": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1}},
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Redo"),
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
        "name": "get_printer_status",
        "title": "Get printer status",
        "description": (
            "Live status of the printers Cura is connected to (OctoPrint via the OctoPrint Connection plugin, "
            "Klipper via the Moonraker plugin or Moonraker's OctoPrint emulation, USB, or network printers): "
            "connection state, printer state, hotend and bed temperatures "
            "(actual/target), and the current print job with progress and time. Returns an empty list with a "
            "hint when no printer connection is set up."
        ),
        "inputSchema": _EMPTY,
        "annotations": dict(_ann(True, idempotent=True, title="Get printer status"), openWorldHint=True),
    },
    {
        "name": "send_to_printer",
        "title": "Send to printer",
        "description": (
            "STARTS A PHYSICAL PRINT. Sends the sliced job to a connected printer, e.g. through OctoPrint or the "
            "Moonraker plugin, exactly like Cura's print button. If get_printer_status shows "
            "starts_print_after_upload (the OctoPrint plugin's default; an option of the Moonraker plugin), the "
            "printer starts printing as soon as the upload finishes; with "
            "connects_printer_automatically it even connects an offline printer first. Only call this after the "
            "user has explicitly agreed to start this print (and the bed is clear), and pass confirm=true. "
            "Requires a completed slice. Check get_printer_status first; stop a print with cancel_print."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm": {
                    "type": "boolean",
                    "const": True,
                    "description": "Must be true: the user has confirmed they want to start this print now.",
                },
                "device": {"type": "string", "description": "Output device id from get_printer_status. "
                                                           "Default: the OctoPrint device, or the only printer."},
                "timeout_s": {"type": "number", "minimum": 5, "maximum": 600, "default": 120,
                              "description": "How long to follow the upload before returning."},
            },
            "required": ["confirm"],
            "additionalProperties": False,
        },
        "annotations": dict(_ann(False, destructive=True, idempotent=False, title="Send to printer"),
                            openWorldHint=True),
    },
    {
        "name": "search_printer_definitions",
        "title": "Search printer definitions",
        "description": (
            "Search the printer profiles that ship with Cura (hundreds of models) by name or manufacturer, e.g. "
            "\"ender 3 v3\", \"prusa mk4\", \"bambu\". Returns definition ids for add_printer with build volume "
            "and extruder count. If the printer isn't there, add a Custom FFF printer with add_printer + specs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "manufacturer": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Search printer definitions"),
    },
    {
        "name": "add_printer",
        "title": "Add printer",
        "description": (
            "Add a printer to Cura and make it the active printer. Give a definition (id or exact name from "
            "search_printer_definitions) to use Cura's built-in profile, optionally with specs to adjust it; or "
            "give only specs to create a Custom FFF printer for a machine Cura doesn't know. specs are Machine "
            "Settings fields, e.g. {\"machine_width\": 220, \"machine_depth\": 220, \"machine_height\": 250, "
            "\"machine_heated_bed\": true, \"machine_center_is_zero\": false, \"machine_gcode_flavor\": "
            "\"RepRap (Marlin/Sprinter)\", \"machine_nozzle_size\": 0.4, \"material_diameter\": 1.75, "
            "\"machine_start_gcode\": \"...\", \"machine_end_gcode\": \"...\", \"machine_extruder_count\": 1}. "
            "If any spec is invalid nothing is added."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "definition": {"type": "string"},
                "name": {"type": "string", "description": "Name shown in Cura (default: the model name)."},
                "specs": {"type": "object", "additionalProperties": True},
            },
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Add printer"),
    },
    {
        "name": "remove_printer",
        "title": "Remove printer",
        "description": "Delete a printer and its profiles from Cura. Can't be undone; pass confirm=true once the "
                       "user asked for it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "printer": {"type": "string", "description": "Printer id or name from list_printers."},
                "confirm": {"type": "boolean", "const": True},
            },
            "required": ["printer", "confirm"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, destructive=True, idempotent=True, title="Remove printer"),
    },
    {
        "name": "get_machine_settings",
        "title": "Get machine settings",
        "description": (
            "The active printer's Machine Settings (Preferences > Printers > Machine Settings): build volume, "
            "shape, origin, heated bed, G-code flavor, start/end G-code, extruder count, and per extruder the "
            "nozzle size, filament diameter, offsets and extruder G-code."
        ),
        "inputSchema": _EMPTY,
        "annotations": _ann(True, idempotent=True, title="Get machine settings"),
    },
    {
        "name": "set_machine_settings",
        "title": "Set machine settings",
        "description": (
            "Change the active printer's Machine Settings, stored with the printer like Cura's Machine Settings "
            "dialog does (not as print settings). Same fields as add_printer specs. Per-extruder fields "
            "(machine_nozzle_size, material_diameter, offsets, extruder G-code) need extruder when the printer has "
            "several extruders."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "settings": {"type": "object", "additionalProperties": True},
                "extruder": _EXTRUDER,
            },
            "required": ["settings"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Set machine settings"),
    },
    {
        "name": "compare_variants",
        "title": "Compare setting variants",
        "description": (
            "Slice the current build plate with several setting combinations and compare print time, filament "
            "weight/length, cost and support time, e.g. variants [{\"name\": \"draft\", \"settings\": "
            "{\"layer_height\": 0.28}}, {\"name\": \"strong\", \"settings\": {\"wall_line_count\": 4, "
            "\"infill_sparse_density\": 40}}]. Each variant is applied on top of the current settings and removed "
            "again; the user's settings are unchanged afterwards. Takes one slice per variant."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "variants": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 8,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "settings": {"type": "object", "additionalProperties": True},
                        },
                        "required": ["settings"],
                        "additionalProperties": False,
                    },
                },
                "include_current": {"type": "boolean", "default": True,
                                    "description": "Also slice the current settings as the baseline."},
                "timeout_s": {"type": "number", "minimum": 5, "maximum": 3600, "default": 300,
                              "description": "Per slice."},
            },
            "required": ["variants"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Compare setting variants"),
    },
    {
        "name": "optimize_orientation",
        "title": "Optimize orientation",
        "description": (
            "Try an object in several orientations (each face down, or more with search=extended), slice each, "
            "and rotate it to the best one for the goal: least_support (default), fastest, lowest_height or "
            "least_material. Returns a table of all candidates. For least_support with support off, support is "
            "turned on just for the comparison. The final rotation is one Ctrl+Z in Cura."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _OBJECT_ID,
                "goal": {"type": "string", "enum": ["least_support", "fastest", "lowest_height", "least_material"],
                         "default": "least_support"},
                "search": {"type": "string", "enum": ["basic", "extended"], "default": "basic"},
                "apply": {"type": "boolean", "default": True, "description": "Rotate the object to the winner."},
                "evaluate_with_support": {"type": "boolean", "default": True},
                "timeout_s": {"type": "number", "minimum": 5, "maximum": 3600, "default": 300,
                              "description": "Per slice."},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Optimize orientation"),
    },
    {
        "name": "prepare_calibration_print",
        "title": "Prepare calibration print",
        "description": (
            "Put a calibration print on the build plate and set it up in Cura, then slice it and check the G-code. "
            "Kinds:\n"
            "- temperature_tower: a tower of bands, each printed at a different nozzle temperature (hottest at the "
            "bottom). Each band has two pillars joined by a bridge, so stringing, bridging and surface quality can "
            "be compared.\n"
            "- retraction_tower: the same tower with a different retraction distance (or speed) per band; compare "
            "the stringing between the pillars.\n"
            "- flow: one square per flow rate (material_flow set per object); compare top surfaces (gaps = under-"
            "extrusion, ridges = over-extrusion).\n"
            "- first_layer: one-layer squares in the four corners and the centre, to check bed levelling and "
            "first-layer squish.\n"
            "Towers use Cura's ChangeAtZ post-processing script (one per band); they stay in Cura (visible under "
            "Extensions > Post Processing) until clear_calibration, or until the print is sent with "
            "send_to_printer, which removes them. The result maps each band or square to its value; the print is "
            "recorded with that mapping when sent, so log_print(best_value=...) can store which one was best. "
            "Use the current material and quality: the default values are centred on the current settings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["temperature_tower", "retraction_tower", "flow", "first_layer"]},
                "values": {
                    "type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 10,
                    "description": "Values to test, bottom band first (towers) or in object order (flow). "
                                   "Temperatures in deg C, retraction distance in mm, retraction speed in mm/s, flow "
                                   "in %. Default: a range around the current setting.",
                },
                "parameter": {"type": "string", "enum": ["distance", "speed"], "default": "distance",
                              "description": "retraction_tower only: vary the retraction distance or speed."},
                "band_height_mm": {"type": "number", "minimum": 3, "maximum": 20, "default": 8,
                                   "description": "Towers only: height of each band."},
                "replace_objects": {"type": "boolean", "default": False,
                                    "description": "Clear the build plate first if it has objects (undoable)."},
                "slice": {"type": "boolean", "default": True,
                          "description": "Slice and check that the changes are in the G-code."},
                "timeout_s": {"type": "number", "minimum": 10, "maximum": 3600, "default": 600},
            },
            "required": ["kind"],
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Prepare calibration print"),
    },
    {
        "name": "clear_calibration",
        "title": "Clear calibration",
        "description": (
            "Remove the post-processing scripts prepare_calibration_print added, so later prints are not changed by "
            "them. Other post-processing scripts are kept. With remove_objects, also delete the calibration "
            "objects from the build plate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"remove_objects": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
        "annotations": _ann(False, idempotent=True, title="Clear calibration"),
    },
    {
        "name": "pause_print",
        "title": "Pause print",
        "description": ("Pause the running print job (same as Pause in Cura's Monitor tab; on Moonraker printers through "
                        "Moonraker's own API). Checks that the printer reports paused afterwards."),
        "inputSchema": {
            "type": "object",
            "properties": {"device": {"type": "string", "description": "Output device id; default: the one printing."}},
            "additionalProperties": False,
        },
        "annotations": dict(_ann(False, idempotent=True, title="Pause print"), openWorldHint=True),
    },
    {
        "name": "resume_print",
        "title": "Resume print",
        "description": ("Resume a paused print job (same as Resume in Cura's Monitor tab; on Moonraker printers through "
                        "Moonraker's own API). Checks that the printer reports printing afterwards."),
        "inputSchema": {
            "type": "object",
            "properties": {"device": {"type": "string"}},
            "additionalProperties": False,
        },
        "annotations": dict(_ann(False, idempotent=True, title="Resume print"), openWorldHint=True),
    },
    {
        "name": "cancel_print",
        "title": "Cancel print",
        "description": (
            "Abort the running print job (same as Abort in Cura's Monitor tab; on Moonraker printers through "
            "Moonraker's own API, and checked afterwards). This can't be undone; pass confirm=true once the user "
            "has asked for it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm": {"type": "boolean", "const": True},
                "device": {"type": "string"},
            },
            "required": ["confirm"],
            "additionalProperties": False,
        },
        "annotations": dict(_ann(False, destructive=True, idempotent=True, title="Cancel print"), openWorldHint=True),
    },
    {
        "name": "get_print_progress",
        "title": "Get print progress",
        "description": (
            "Where the running print is: the layer being printed (1-based, like preview_layers), its height and "
            "the feature (e.g. WALL-OUTER, FILL, SUPPORT), plus temperatures, completion and time left. Works "
            "with OctoPrint and with Klipper printers that Cura reaches through Moonraker (the Moonraker plugin or "
            "Moonraker's OctoPrint emulation; read from Moonraker's own API). The layer is known when the printing file was sliced in this Cura "
            "(sent with send_to_printer or Cura's print button). Also says which print-history entry the job "
            "belongs to."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _DEVICE,
                "timeout_s": {"type": "number", "minimum": 2, "maximum": 60, "default": 10},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_ann(True, title="Get print progress"), openWorldHint=True),
    },
    {
        "name": "get_loaded_materials",
        "title": "Get loaded materials",
        "description": (
            "Which filaments the printer has loaded, next to the materials Cura's extruders are set to. For a "
            "Creality K2 with its filament system (CFS) this lists every unit and slot (1A-4D): loaded or empty, "
            "material type, colour, vendor, plus the external spool, and the tool number slicers use for each slot "
            "(T0 = 1A, T1 = 1B, ...) with the Cura extruder of that number and whether its material type matches. "
            "Use it before printing to check Cura uses what is loaded, and to plan which slot prints which object "
            "in a multi-material print. Read only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _DEVICE,
                "timeout_s": {"type": "number", "minimum": 2, "maximum": 60, "default": 10},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_ann(True, title="Get loaded materials"), openWorldHint=True),
    },
    {
        "name": "get_webcam_snapshot",
        "title": "Get webcam snapshot",
        "description": (
            "A photo of the printer from its webcam (the camera OctoPrint shows in Cura's Monitor tab), turned "
            "the way Cura shows it, plus the print progress (layer, height, feature, temperatures) at the moment "
            "it was taken. Use it to check how a print is going, e.g. the first layer, spaghetti or warping."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": _DEVICE,
                "camera": {"type": ["string", "integer"],
                           "description": "Camera name or index when OctoPrint has several. Default: the first."},
                "max_size": {"type": "integer", "minimum": 160, "maximum": 4096, "default": 1280,
                             "description": "Longest side of the returned image in pixels."},
                "include_status": {"type": "boolean", "default": True},
                "timeout_s": {"type": "number", "minimum": 2, "maximum": 60, "default": 15},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_ann(True, title="Get webcam snapshot"), openWorldHint=True),
    },
    {
        "name": "log_print",
        "title": "Log print outcome",
        "description": (
            "Record how a print turned out in the print history, so later prints can learn from it. With id, "
            "updates a print recorded by send_to_printer (get_print_progress and get_print_history show the id); "
            "without id, records a new print with the printer, material and settings Cura has now. Store what "
            "the user reports: outcome, rating, defects, notes, and a lesson (what to change next time). Photos "
            "can be attached from the webcam or from image files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "History id of the print to update."},
                "outcome": {"type": "string", "enum": PRINT_OUTCOMES[1:]},
                "rating": {"type": "integer", "minimum": 1, "maximum": 5, "description": "The user's rating."},
                "defects": {"type": "array", "items": {"type": "string", "enum": PRINT_DEFECTS}},
                "notes": {"type": "string", "description": "What happened, in the user's words."},
                "lesson": {"type": "string",
                           "description": "What to do differently next time, e.g. 'retraction 6 mm fixed stringing'."},
                "best_value": {"type": "number",
                               "description": "Calibration prints: the value of the band or square that came out "
                                              "best (e.g. 205 for a temperature tower)."},
                "job_name": {"type": "string"},
                "photos": {"type": "array", "items": {"type": "string"},
                           "description": "Absolute paths of photos of the result (JPEG/PNG/WebP/HEIC) to keep."},
                "attach_webcam_snapshot": {"type": "boolean", "default": False},
                "device": _DEVICE,
            },
            "additionalProperties": False,
        },
        "annotations": _ann(False, title="Log print outcome"),
    },
    {
        "name": "get_print_history",
        "title": "Get print history",
        "description": (
            "Past prints with their printer, material, nozzle, quality, key settings and the user's changes, "
            "outcome, rating, defects, notes and lessons, newest first, plus counts by outcome and defect. "
            "Filter by outcome, defect, printer, material or text. With id, returns one print in full, "
            "optionally with its photos. Check it before preparing a print to reuse what worked."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "include_photos": {"type": "boolean", "default": False, "description": "With id: return photos."},
                "outcome": {"type": "string", "enum": PRINT_OUTCOMES},
                "defect": {"type": "string", "enum": PRINT_DEFECTS},
                "printer": {"type": "string", "description": "Part of the printer name."},
                "material": {"type": "string", "description": "Part of the material name, brand or type."},
                "query": {"type": "string", "description": "Text in the job name, notes, lessons or object names."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
        "annotations": _ann(True, idempotent=True, title="Get print history"),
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
