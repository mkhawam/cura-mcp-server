"""Cura Extension: owns the MCP HTTP server, its preferences and the Extensions menu."""

import os

from PyQt6.QtGui import QGuiApplication

from UM.Extension import Extension
from UM.Logger import Logger
from UM.Message import Message

from cura.CuraApplication import CuraApplication

from . import tool_defs
from .cura_tools import CuraTools
from .http_transport import MCPServerRunner
from .main_thread import MainThreadDispatcher
from .mcp_protocol import Dispatcher

PREF_PORT = "mcp_server/port"
PREF_TOKEN = "mcp_server/token"
ENV_PORT = "CURA_MCP_PORT"
ENV_TOKEN = "CURA_MCP_TOKEN"


def _log(level, message):
    Logger.log(level, message)


class CuraMCPExtension(Extension):
    def __init__(self):
        super().__init__()
        self._app = CuraApplication.getInstance()
        preferences = self._app.getPreferences()
        preferences.addPreference(PREF_PORT, tool_defs.DEFAULT_PORT)
        preferences.addPreference(PREF_TOKEN, "")

        self.setMenuName("MCP Server")
        self.addMenuItem("Show connection info", self._show_info)
        self.addMenuItem("Copy server URL", self._copy_url)
        self.addMenuItem("Restart server", self._restart)

        self._runner = None
        self._start_error = None
        self._main = MainThreadDispatcher(self._app.callLater)
        self._tools = CuraTools(self._main, server_url=self._url)
        self._dispatcher = Dispatcher(
            tools=tool_defs.TOOLS,
            call_tool=self._tools.call,
            server_info={"name": tool_defs.SERVER_NAME, "title": tool_defs.SERVER_TITLE,
                         "version": tool_defs.SERVER_VERSION},
            instructions=tool_defs.INSTRUCTIONS,
            modern_versions=tool_defs.MODERN_VERSIONS,
            legacy_versions=tool_defs.LEGACY_VERSIONS,
            default_legacy_version=tool_defs.DEFAULT_LEGACY_VERSION,
            headerless_legacy_version=tool_defs.HEADERLESS_LEGACY_VERSION,
            logger=_log,
        )

        self._start()
        self._app.applicationShuttingDown.connect(self._stop)

    # ------------------------------------------------------------ config
    def _config(self):
        preferences = self._app.getPreferences()
        port_value = os.environ.get(ENV_PORT) or preferences.getValue(PREF_PORT)
        try:
            port = int(port_value)
            if not 0 < port < 65536:
                raise ValueError
        except (TypeError, ValueError):
            Logger.log("w", "MCP: invalid port %r, using %d", port_value, tool_defs.DEFAULT_PORT)
            port = tool_defs.DEFAULT_PORT
        token = os.environ.get(ENV_TOKEN)
        if token is None:
            token = preferences.getValue(PREF_TOKEN) or ""
        return port, str(token).strip()

    def _url(self):
        if self._runner is not None and self._runner.running:
            return self._runner.url
        return ""

    # --------------------------------------------------------- lifecycle
    def _start(self):
        port, token = self._config()
        runner = MCPServerRunner(self._dispatcher, port, token=token or None, logger=_log)
        try:
            runner.start()
        except OSError as exc:
            self._runner = None
            self._start_error = "Could not listen on 127.0.0.1:%d (%s)." % (port, exc)
            Logger.log("e", "MCP: %s", self._start_error)
            self._show_message(
                "The MCP server could not start: port %d is already in use or blocked. Another Cura instance may "
                "be running it. Close the other instance and use Extensions > MCP Server > Restart server, or set "
                "a different port with the %s environment variable or the %s preference in cura.cfg."
                % (port, ENV_PORT, PREF_PORT),
                Message.MessageType.ERROR)
            return False
        self._runner = runner
        self._start_error = None
        Logger.log("i", "MCP: server running at %s (token %s)", runner.url, "required" if token else "off")
        return True

    def _stop(self):
        runner, self._runner = self._runner, None
        if runner is not None:
            try:
                runner.stop()
            except Exception:
                Logger.logException("w", "MCP: error while stopping the server")

    # -------------------------------------------------------------- menu
    def _show_message(self, text, message_type=None, lifetime=0):
        kwargs = {"title": "MCP Server", "lifetime": lifetime}
        if message_type is not None:
            kwargs["message_type"] = message_type
        # Messages created before the UI exists are queued by Uranium; callLater keeps us off any worker thread.
        self._app.callLater(lambda: Message(text, **kwargs).show())

    def _show_info(self):
        if self._runner is None:
            self._show_message("The MCP server is not running. %s" % (self._start_error or ""),
                               Message.MessageType.WARNING)
            return
        _port, token = self._config()
        lines = [
            "MCP endpoint: %s" % self._runner.url,
            "Bearer token: %s" % ("required" if token else "off"),
            "",
            "Claude Code: claude mcp add --transport http cura %s" % self._runner.url,
            "VS Code (.vscode/mcp.json): {\"servers\": {\"cura\": {\"type\": \"http\", \"url\": \"%s\"}}}"
            % self._runner.url,
            "Claude Desktop: run cura_mcp_bridge.py from this plugin's folder with Python.",
        ]
        self._show_message("\n".join(lines), Message.MessageType.NEUTRAL, lifetime=60)

    def _copy_url(self):
        url = self._url()
        if not url:
            self._show_message("The MCP server is not running.", Message.MessageType.WARNING, lifetime=10)
            return
        QGuiApplication.clipboard().setText(url)
        self._show_message("Copied %s to the clipboard." % url, Message.MessageType.POSITIVE, lifetime=5)

    def _restart(self):
        self._stop()
        if self._start():
            self._show_message("MCP server restarted at %s" % self._runner.url, Message.MessageType.POSITIVE,
                               lifetime=10)
