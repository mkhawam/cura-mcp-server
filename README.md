# Cura MCP Server

A plugin for [UltiMaker Cura](https://ultimaker.com/software/ultimaker-cura/) 5.x that runs a
[Model Context Protocol](https://modelcontextprotocol.io/) server **inside the running Cura**. AI clients
(Claude Code, Claude Desktop, VS Code, anything that speaks MCP) can then drive the live Cura window:
load models, arrange and transform them, read and change settings, materials and per-object
overrides, slice, compare setting variants and orientations, inspect the layers, export G-code, add
printers (including ones Cura doesn't know), send, pause or cancel prints on a connected printer, watch
a print through its webcam layer by layer, keep a print history to learn from, run calibration prints
and save what works as custom profiles.

- Standalone and in-process: no relay service and no headless CuraEngine wrapper.
- Standard library only, so nothing needs installing into Cura's bundled Python.
- Listens on `http://127.0.0.1:7789/mcp` (Streamable HTTP, JSON responses).
- Serves both MCP eras on one endpoint: the stateless **2026-07-28** protocol and the legacy
  `initialize`-based versions **2025-11-25 / 2025-06-18 / 2025-03-26**.

## Install

Requires Cura 5.x (plugin SDK 8). Tested against Cura 5.14 on Windows.

Start the Cura version you want once first, so its settings folder exists. Then install from this
folder and restart Cura. **Extensions → MCP Server → Show connection info** confirms the server is
running; search the log for `MCP` if it isn't.

**Windows** (plugin goes to `%APPDATA%\cura\<version>\plugins`, log at `%APPDATA%\cura\<version>\cura.log`):

```powershell
.\install.ps1                      # newest Cura version found
.\install.ps1 -CuraVersion 5.14    # or a specific one
.\install.ps1 -CuraVersion 5.14 -Uninstall
```

**Linux and macOS**:

```bash
./install.sh                       # newest Cura version found
./install.sh --version 5.14        # or a specific one
./install.sh --flatpak             # only the Flatpak install
./install.sh --version 5.14 --uninstall
```

| Install | Plugin folder (log is `cura.log` in the `<version>` folder) |
| --- | --- |
| Linux AppImage or package | `${XDG_DATA_HOME:-~/.local/share}/cura/<version>/plugins` |
| Linux Flatpak | `~/.var/app/com.ultimaker.cura/data/cura/<version>/plugins` |
| macOS | `~/Library/Application Support/cura/<version>/plugins` |

When both a native and a Flatpak Cura exist, the script picks the newest version and prefers the
native one on a tie. A Flatpak Cura can only open models in folders its sandbox can see (normally
your home folder).

## Connect a client

**Claude Code**

```powershell
claude mcp add --scope user --transport http cura http://127.0.0.1:7789/mcp
```

`--scope user` makes it available in every project; leave it out to add it to the current project only.

**VS Code**, in `.vscode/mcp.json`:

```json
{ "servers": { "cura": { "type": "http", "url": "http://127.0.0.1:7789/mcp" } } }
```

**Claude Desktop** only launches stdio servers, so use the bridge that ships in the plugin folder. It
needs any Python 3.8+ on the PATH (`python3` on macOS/Linux, with the plugin folder path from the table
above). In `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "cura": {
      "command": "python",
      "args": ["C:\\Users\\<you>\\AppData\\Roaming\\cura\\5.14\\plugins\\CuraMCPServer\\cura_mcp_bridge.py"]
    }
  }
}
```

The bridge answers `initialize`, `server/discover` and `tools/list` itself, so Claude Desktop connects
even while Cura is closed; tool calls then return "Open Cura and make sure the MCP Server plugin is
loaded." The Node alternative is `npx mcp-remote http://127.0.0.1:7789/mcp`.

## Tools

51 tools. Read-only ones are marked as such to clients; destructive ones (`clear_build_plate`,
`delete_object`, `reset_settings`, `remove_printer`, `delete_custom_profile`, `send_to_printer`,
`cancel_print`) carry the destructive hint, and the ones that can't be undone require `confirm: true`.

**Inspect**

| Tool | What it does |
| --- | --- |
| `get_status` | Cura version, printer, build volume, extruders and materials, quality/intent, effective layer height, object count, slice state |
| `list_objects` | Objects with id, name, position, size, scale, extruder, outside-build-area flag |
| `get_settings` | Settings by key (value, unit, type, enabled, user-changed); without keys, every user change |
| `search_settings` | Find setting keys by keyword ("brim", "wall thickness") |
| `list_quality_profiles` | Quality profiles with layer heights, available intents, custom profiles |
| `list_materials` | Materials for an extruder's nozzle and filament diameter, plus the available nozzles |
| `get_object_settings` | One object's mesh type, extruder, per-object overrides and attached support blockers |
| `get_snapshot` | PNG of the models (isometric) or of the whole Cura window, optionally from a camera preset |

**Build plate**

| Tool | What it does |
| --- | --- |
| `load_model` | Load an STL/3MF/OBJ/... by absolute path and wait for it |
| `clear_build_plate`, `delete_object` | Remove objects (or a support blocker) |
| `move_object`, `rotate_object`, `scale_object` | Transform an object; each call is a single Ctrl+Z in Cura |
| `arrange_all` | Cura's auto-arrange |
| `undo`, `redo` | Cura's undo stack for build-plate changes (setting changes aren't on it) |

**Settings**

| Tool | What it does |
| --- | --- |
| `set_settings`, `reset_settings` | Change or revert settings, checked by type, options and Cura's own validator |
| `set_quality_profile` | Switch quality type and intent, or a custom profile, without Cura's keep/discard dialog |
| `save_custom_profile` | Save the current settings as a custom profile (or update the active one), like Cura's "Create profile from current settings" |
| `delete_custom_profile` | Delete a custom profile (needs `confirm: true`) |
| `set_material`, `set_nozzle` | Change an extruder's material or nozzle, without the keep/discard dialog |
| `set_object_settings` | Per-object overrides, mesh type (infill/cutting/support mesh, blocker) and extruder |
| `add_support_blocker` | Attach a box where Cura generates no support |

**Slice and optimise**

| Tool | What it does |
| --- | --- |
| `slice` | Slice and wait; returns the estimate or the reason slicing failed |
| `get_print_estimate` | Print time (total and per feature) and material length/weight/cost of the current slice |
| `preview_layers` | Opens Cura's Preview at a given layer and camera preset and returns a PNG, layer count and layer height |
| `compare_variants` | Slices up to 8 setting combinations and compares time, weight, length, cost and support time against the current settings |
| `optimize_orientation` | Slices an object in 6 (or 10) orientations and rotates it to the best for least support, fastest, lowest height or least material |
| `export_gcode` | Write the G-code (post-processing scripts applied) to a file or folder |

**Printers**

| Tool | What it does |
| --- | --- |
| `list_printers`, `set_active_printer` | Configured printers; switch between them |
| `search_printer_definitions` | Search the printer profiles that ship with Cura ("ender 3 v3", "prusa mk4") |
| `add_printer` | Add a printer from a Cura profile, or a Custom FFF printer from its specs |
| `get_machine_settings`, `set_machine_settings` | Read or change Machine Settings: build volume, heated bed, G-code flavor, start/end G-code, nozzle, filament diameter |
| `remove_printer` | Delete a printer and its profiles (needs `confirm: true`) |

**Printing** (see [Printing through OctoPrint](#printing-through-octoprint) and [Klipper printers (Moonraker)](#klipper-printers-moonraker))

| Tool | What it does |
| --- | --- |
| `get_printer_status` | Connected printers (e.g. OctoPrint or Moonraker): connection, temperatures, current job and progress, auto-print setting |
| `send_to_printer` | **Sends the job to the printer, which normally starts printing right away** (needs `confirm: true`) |
| `pause_print`, `resume_print` | Pause or resume the running job, like Cura's Monitor tab (on Moonraker, checked afterwards) |
| `cancel_print` | Abort the running job (needs `confirm: true`) |

**Watch and learn** (see [Watching prints and the print history](#watching-prints-and-the-print-history))

| Tool | What it does |
| --- | --- |
| `get_print_progress` | The layer being printed, its height and feature (wall, infill, support), temperatures and time left |
| `get_loaded_materials` | The filament loaded in the printer (e.g. each slot of a Creality CFS) next to Cura's extruder materials |
| `get_webcam_snapshot` | A photo from the printer's webcam, plus the progress at that moment |
| `log_print` | Record how a print turned out: outcome, rating, defects, notes, a lesson for next time, photos |
| `get_print_history` | Past prints with their printer, material, settings and outcome; filter by defect, material, printer |
| `prepare_calibration_print` | Set up a temperature tower, retraction tower, flow test or first-layer test, slice it and check the G-code |
| `clear_calibration` | Remove the calibration's post-processing scripts (and optionally its objects) |

**Coordinates** are printer millimetres relative to the centre of the build plate: x right, y toward
the back, z up. An object's position is its bounding-box centre in x/y and its bottom in z.

A typical session: *"Load C:\\models\\bracket.stl, rotate it 90° around x, use 0.2 mm layers with 15 %
infill and a brim, slice it and tell me the print time, then export the G-code to my Desktop."*

## Printers and optimisation

**Adding a printer.** Ask for it by model: the client searches Cura's built-in profiles with
`search_printer_definitions` and adds the match with `add_printer`. For a machine Cura doesn't know,
give its specs and `add_printer` creates a Custom FFF printer, for example *"add my printer: 235 × 235 ×
250 mm, heated bed, Marlin, 0.4 mm nozzle, 1.75 mm filament"*. Specs are Cura's Machine Settings fields
(`machine_width`, `machine_depth`, `machine_height`, `machine_heated_bed`, `machine_center_is_zero`,
`machine_gcode_flavor`, `machine_start_gcode`, `machine_end_gcode`, `machine_extruder_count`,
`machine_nozzle_size`, `material_diameter`, nozzle offsets and extruder G-code). They're stored with
the printer, exactly as the Machine Settings dialog stores them. If any spec is invalid, no printer is
added. The new printer becomes the active one; `set_active_printer` switches back.

**Comparing settings.** `compare_variants` slices the plate once per variant (each applied on top of
your settings and removed again) and once with your current settings, and returns a table with time
and material differences in percent: *"compare 0.28 mm draft against 4 walls with 40 % infill"*. Your
settings are unchanged afterwards and Cura is left sliced with them.

**Orientation.** `optimize_orientation` lays the object on each face (plus 45° tilts with
`search: "extended"`), slices every candidate, and rotates the object to the winner for the chosen goal.
For `least_support` with support turned off, support is switched on only for the comparison. The
final rotation is a single Ctrl+Z in Cura; pass `apply: false` to only get the table.

Both tools slice several times, so they take a minute or more on large models.

## Printing through OctoPrint

If the [OctoPrint Connection](https://marketplace.ultimaker.com/app/cura/plugins/fieldOfView/OctoPrintPlugin)
plugin is installed and the printer is linked to OctoPrint (Preferences → Printers → Connect OctoPrint),
`get_printer_status` reports OctoPrint's connection, temperatures and job progress, `send_to_printer`
sends the sliced job, and `pause_print`, `resume_print` and `cancel_print` work like the buttons in
Cura's Monitor tab. Other printer connections Cura supports (USB, UltiMaker network printers) appear
the same way.

- Everything goes through Cura's output devices, so the OctoPrint plugin handles the connection and the
  API key. The MCP server never reads or returns credentials.
- **`send_to_printer` normally starts a physical print.** The OctoPrint plugin's "start print job after
  uploading" option is on by default, so the printer starts as soon as the upload finishes; with
  "connect to printer automatically" it even connects an offline printer first. `get_printer_status`
  shows both options (`starts_print_after_upload`, `connects_printer_automatically`), and the
  `send_to_printer` result says `will_start_printing`. Untick the option in the Connect OctoPrint
  dialog if you only want uploads.
- `send_to_printer` and `cancel_print` refuse to run unless called with `confirm: true`, and their
  descriptions tell AI clients to ask you first. If the plugin is set to show its upload options
  dialog, the job waits for you to confirm it in Cura.
- If OctoPrint is busy or the printer is offline, the tool reports the plugin's error; Cura's own message
  offers to queue the job instead.

## Klipper printers (Moonraker)

Klipper printers such as the Creality K2 series run Moonraker. Cura can reach them two ways, and the
MCP server works with both:

- **The Klipper/Moonraker Connection plugin** (by emtrax, in Cura's Marketplace; set it up under
  Preferences → Printers → Connect Moonraker). It talks to Moonraker's own API but only
  uploads: it keeps no connection (Cura shows it as closed) and never fills in temperatures or the job.
- **The OctoPrint Connection plugin against Moonraker's OctoPrint emulation** (`octoprint_compat`):
  Connect OctoPrint with the printer's address and port 7125. The emulation's job endpoint is always
  empty and it ignores OctoPrint's pause, resume and cancel commands. The MCP server recognises it by
  asking the server's own `server/info` once per connection.

Either way the MCP server fills the gaps from Moonraker's own API, over the plugin's connection so the
plugin still adds its key (the MCP server never reads it):

- `get_printer_status` and `get_print_progress` read Klipper's state (`"klipper": "ready"`),
  temperatures, `print_stats` and `virtual_sdcard`: file, exact size and byte position, so the layer
  readout and history matching work as with OctoPrint, plus the layer the printer itself reports.
  Klipper has no slicer estimate, so the time left is estimated from the file position.
- `pause_print`, `resume_print` and `cancel_print` call `printer/print/pause`, `resume` and `cancel`,
  then wait up to 15 s for Klipper to report the new state. The result says whether it was `confirmed`.
  If the server can't be reached to tell what it is, nothing is sent.
- `send_to_printer` with the Moonraker plugin first checks that Klipper is ready, then uses the plugin's
  upload. The plugin's own options decide what happens: with its upload dialog on, the job waits for you
  in Cura; with "start print job" on, it starts printing (`get_printer_status` shows both under
  `moonraker`).
- Cameras: `get_webcam_snapshot` tries the Moonraker plugin's Camera URL setting first, then the webcams
  configured in Moonraker (`[webcam]` sections, which Mainsail and Fluidd also edit). It uses the first
  camera that gives a picture and reports any it skipped. Relative webcam URLs go to the printer's web
  frontend on port 80.
- The K2's camera only streams over WebRTC (port 8000) and has no snapshot or MJPEG address. Cura has no
  WebRTC or H.264 decoder, so the server can't take a picture from it directly. It recognises this camera
  and says so instead of just failing. To get pictures, run a relay such as go2rtc (with ffmpeg) with the
  source `webrtc:http://<printer>:8000/call/webrtc_local#format=creality`, and enter the relay's JPEG
  address as the printer's camera (the plugin's Camera URL, or a webcam in Moonraker).
- `get_loaded_materials` reads the Creality Filament System (CFS) of K2 printers: every connected unit
  and slot (1A-4D) with material, colour and vendor, the external spool, and the tool number slicers use
  for each slot (T0 = 1A, T1 = 1B, ...). It compares each loaded slot with the Cura extruder of that
  number. Cura's built-in profiles for these printers have one extruder, so only T0 (slot 1A) is used
  unless the Cura printer has one extruder per slot.
- Cura only creates the connection for the active printer, so make the Klipper printer active in Cura
  to watch or control it.

## Watching prints and the print history

**Progress by layer.** `get_print_progress` asks OctoPrint where it is in the file, through the OctoPrint
plugin's own connection, and matches that to the G-code Cura produced. You get the layer (numbered like
`preview_layers`), its height, and what's being printed (outer wall, infill, support, ...). This works
for jobs sent with `send_to_printer` or Cura's print button, as long as the file was sliced in the
running Cura. Some OctoPrint plugins edit a file on upload (for example to add a display message per
layer), so OctoPrint's copy can be slightly larger; then the layer is estimated from the position in the
file and marked `approximate`. For other files you get OctoPrint's percentage and time left only.

**Camera.** `get_webcam_snapshot` grabs a frame from the webcam that OctoPrint reports and Cura shows in
its Monitor tab (the snapshot URL if there is one, otherwise the first frame of the stream). Klipper
printers are covered in the section above. The image
is rotated and mirrored the way Cura shows it, and comes with the current layer and temperatures. An AI
client can compare it with `preview_layers` at the same layer, and check the first layers, spaghetti,
warping or layer shifts. If OctoPrint uses an HTTP login, it's used for the camera but never shown.

**History.** Every print sent with `send_to_printer` is recorded with the printer, material, nozzle,
quality profile, the key settings (layer height, temperatures, speeds, retraction, cooling, support,
adhesion), your changes from the profile, the objects and Cura's estimate. Afterwards, `log_print` adds
how it went: outcome, a 1–5 rating, defects from a fixed list (stringing, warping, layer_shift, ...),
notes, a lesson for next time, and photos from the webcam or your phone. `get_print_history` lists past
prints with counts by outcome and defect, so an AI client can look up what worked on this printer and
material before preparing the next print. Prints made another way can be logged too; they're recorded
with the settings Cura has when you log them.

The history lives in `mcp_print_history/history.json` next to Cura's per-version settings folders
(`%APPDATA%\cura` on Windows, `~/.local/share/cura` on Linux, `~/Library/Application Support/cura` on
macOS), with photos in `mcp_print_history/photos`. It's shared by all Cura versions; set
`CURA_MCP_HISTORY_DIR` to keep it elsewhere.

An AI client only checks when asked or on a schedule (for example Claude Code's `/loop`), so it notices a
failure within minutes, not seconds. For instant failure detection, use a dedicated OctoPrint plugin
such as Obico alongside it. Clients are told to pause a print only when you asked them to watch it, and
never to cancel without your OK.

## Calibration prints and custom profiles

`prepare_calibration_print` puts a test print on an empty build plate, sets it up and slices it:

| Kind | What it tests | How the values are applied |
| --- | --- | --- |
| `temperature_tower` | Nozzle temperature: stringing, bridging, layer bonding | One band per temperature (two pillars and a bridge), hottest at the bottom; a ChangeAtZ script per band |
| `retraction_tower` | Retraction distance (or speed, with `parameter: "speed"`): stringing | Same tower; ChangeAtZ changes the retraction moves per band (needs absolute extrusion, no firmware retraction) |
| `flow` | Flow rate: over- or under-extrusion on top surfaces | One square per value, `material_flow` set per object |
| `first_layer` | Bed levelling and first-layer squish | One-layer squares in the four corners and the centre |

Without `values`, it tests a range around the current setting (for example 225 to 195 °C in 5 °C
steps for PLA at 210 °C). Values are bounded (150–300 °C, 0–10 mm, 5–100 mm/s, 50–150 %). After
slicing, it runs the post-processing scripts on a copy of the G-code and checks that each band really
gets its value, so a script that didn't apply is caught before anything is printed. The result maps each
band or square to its value and says how to read the print. The generated models are saved in
`mcp_print_history/calibration_models`.

The towers' ChangeAtZ scripts are ordinary Cura post-processing scripts (visible under Extensions > Post
Processing). They stay until the print is sent with `send_to_printer`, which removes them once they're in
the uploaded G-code, or until `clear_calibration`. Other scripts you have are left alone. While they're
active, `send_to_printer` and `export_gcode` refuse to process a build plate with other objects, so a
temperature change meant for a tower can't end up in a real print.

The print is recorded in the history with the band or square values. Once you've looked at it,
`log_print(best_value=...)` stores which one was best; `set_settings` applies it and
`save_custom_profile` keeps the tuned settings as a custom profile (it moves your setting changes into
the profile and makes it active, like Cura's "Create profile from current settings").

## Configuration

| Preference (`cura.cfg`, section `[mcp_server]`) | Environment variable | Default |
| --- | --- | --- |
| `port` | `CURA_MCP_PORT` | `7789` |
| `token` (bearer token; empty = off) | `CURA_MCP_TOKEN` | empty |
| — (print history folder) | `CURA_MCP_HISTORY_DIR` | `mcp_print_history` next to Cura's settings folders |

Environment variables take precedence. With a token set, clients must send
`Authorization: Bearer <token>`. For Claude Code use `--header "Authorization: Bearer <token>"`; for the
bridge, set `CURA_MCP_TOKEN` in its `env`. The bridge also honours `CURA_MCP_URL` and `CURA_MCP_PORT`.

## Security

The server binds to `127.0.0.1` only. It rejects requests whose `Host` isn't the loopback address on
its port, and whose `Origin`, if present, isn't localhost, which blocks DNS-rebinding attacks from web
pages. Any local process can still talk to it (it can load files and write G-code wherever your user
account can), so set a token if that matters on your machine.

## How it works

```
CuraMCPServer/
  plugin.json, __init__.py   Cura plugin entry point (an Extension)
  extension.py               preferences, Extensions menu, server start/stop
  http_transport.py          http.server based Streamable HTTP endpoint
  mcp_protocol.py            JSON-RPC/MCP dispatcher for both protocol eras (no Cura imports)
  tool_defs.py               tool schemas and server instructions (pure data)
  cura_tools.py              tool handlers; all Cura API calls live here
  printers/                  one module per printer connection plugin, plus accessories:
    common.py                the Connection interface every connection implements
    octoprint.py             OctoPrint Connection plugin (and detecting Moonraker behind it)
    moonraker.py             Klipper through Moonraker: job, status, job control, the Moonraker plugin
    cfs.py                   Creality Filament System, read from Klipper's box and filament_rack objects
  main_thread.py             runs calls on Qt's main thread via Application.callLater
  cura_mcp_bridge.py         stdio-to-HTTP bridge for stdio-only clients
```

What depends on the printer's Cura plugin (how to send it an API request, read its job, follow an
upload, find its camera) is behind `printers.connection_for(device)`. To support another printer plugin,
add a `Connection` subclass and list it in `printers.CONNECTIONS`; to support another Klipper accessory,
add a module with `OBJECTS` and `read(status)` and list it in `printers/moonraker.py`'s `ACCESSORIES`.
A connection can add cameras the server lists (`discover_cameras`) and explain a camera it can't read
(`camera_hint`; `printers/creality.py` recognises Creality's WebRTC camera).

HTTP requests are handled on worker threads; every scene, settings or backend call is marshalled onto
Cura's Qt main thread. Slicing and file loading are awaited from the worker thread by listening to
Cura's `backendStateChange` and `fileCompleted` signals, so the GUI never freezes while a client waits.

## Development

The tests stub the `UM`, `cura` and `PyQt6` modules, so they run with plain Python 3.8+:

```powershell
python -m unittest discover -s tests -t .
```

They cover both protocol eras, header validation, Origin/Host/token checks, every tool against a
fake scene, backend, printer registry, OctoPrint and Moonraker devices (with a filament system) and
webcam server, and the stdio bridge run as a subprocess.
