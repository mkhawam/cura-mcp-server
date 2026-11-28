# Cura MCP Server

A plugin for [UltiMaker Cura](https://ultimaker.com/software/ultimaker-cura/) 5.x that runs a
[Model Context Protocol](https://modelcontextprotocol.io/) server **inside the running Cura**. AI clients
(Claude Code, Claude Desktop, VS Code, anything that speaks MCP) can then drive the live Cura window:
load models, arrange and transform them, read and change settings, slice, read the estimate, export
G-code and take a snapshot of the build plate.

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
claude mcp add --transport http cura http://127.0.0.1:7789/mcp
```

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

| Tool | What it does |
| --- | --- |
| `get_status` | Cura version, printer, build volume, extruders and materials, quality/intent, object count, slice state |
| `list_objects` | Objects with id, name, position, size, scale, extruder, outside-build-area flag |
| `get_settings` | Settings by key (value, unit, type, enabled, user-changed); without keys, every user change |
| `search_settings` | Find setting keys by keyword ("brim", "wall thickness") |
| `list_quality_profiles` | Quality profiles with layer heights, available intents, custom profiles |
| `list_printers` | Configured printers |
| `get_print_estimate` | Print time (total and per feature) and material length/weight/cost |
| `get_snapshot` | PNG of the models (isometric) or of the whole Cura window |
| `load_model` | Load an STL/3MF/OBJ/... by absolute path and wait for it |
| `clear_build_plate`, `delete_object` | Remove objects |
| `move_object`, `rotate_object`, `scale_object` | Transform an object (undoable in Cura with Ctrl+Z) |
| `arrange_all` | Cura's auto-arrange |
| `set_settings`, `reset_settings` | Change or revert settings, validated against type, options and limits |
| `set_quality_profile` | Switch quality type and intent, or a custom profile, without Cura's keep/discard dialog |
| `set_active_printer` | Switch printers |
| `slice` | Slice and wait; returns the estimate or the reason slicing failed |
| `export_gcode` | Write the G-code (post-processing scripts applied) to a file or folder |

**Coordinates** are printer millimetres relative to the centre of the build plate: x right, y toward
the back, z up. An object's position is its bounding-box centre in x/y and its bottom in z.

A typical session: *"Load C:\\models\\bracket.stl, rotate it 90° around x, use 0.2 mm layers with 15 %
infill and a brim, slice it and tell me the print time, then export the G-code to my Desktop."*

## Configuration

| Preference (`cura.cfg`, section `[mcp_server]`) | Environment variable | Default |
| --- | --- | --- |
| `port` | `CURA_MCP_PORT` | `7789` |
| `token` (bearer token; empty = off) | `CURA_MCP_TOKEN` | empty |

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
  main_thread.py             runs calls on Qt's main thread via Application.callLater
  cura_mcp_bridge.py         stdio-to-HTTP bridge for stdio-only clients
```

HTTP requests are handled on worker threads; every scene, settings or backend call is marshalled onto
Cura's Qt main thread. Slicing and file loading are awaited from the worker thread by listening to
Cura's `backendStateChange` and `fileCompleted` signals, so the GUI never freezes while a client waits.

## Development

The tests stub the `UM`, `cura` and `PyQt6` modules, so they run with plain Python 3.8+:

```powershell
python -m unittest discover -s tests -t .
```

They cover both protocol eras, header validation, Origin/Host/token checks, every tool against a
fake scene and backend, and the stdio bridge run as a subprocess.
