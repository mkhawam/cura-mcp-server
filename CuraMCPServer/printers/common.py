"""What every printer connection uses: the Connection base class, API errors and number formatting.

A Connection describes one way Cura reaches a printer (one Cura output-device plugin). cura_tools asks the
connection of a device for everything that depends on the plugin: how to send an API request over the plugin's
own connection (so the plugin adds its key, which is never read here), how to read the job, how an upload ends,
and which cameras there are. Accessories (e.g. a filament system) plug into the connection that can read them.

Methods marked "main thread" are called through MainThreadDispatcher.run; the others run on the HTTP worker
thread and may wait for the network.
"""

from ..mcp_protocol import ToolCallError


def r(value, digits=2):
    return round(float(value), digits) + 0.0  # + 0.0 turns -0.0 into 0.0


def format_duration(seconds):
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


class ApiError(ToolCallError):
    """The printer's API answered with an HTTP error (status 0: no HTTP answer at all)."""

    def __init__(self, status, message):
        ToolCallError.__init__(self, message)
        self.status = status


class Connection:
    """A printer connection Cura has through one of its output-device plugins. This base is the fallback for
    devices nothing else claims (USB, UltiMaker network printers): Cura's own view is all there is."""

    kind = None  # short name shown as the device "type"; None shows the device's class name
    job_control = False  # the job can be read and paused/resumed/cancelled through it
    server = None  # name of the server API (for messages)

    def matches(self, device):
        return False

    def describe(self, tools, device, info):
        """Add connection details to a get_printer_status entry (main thread)."""

    def request(self, tools, device, path, method, native, on_finished):
        """Send an API request over the plugin's connection; on_finished(reply) gets the QNetworkReply (main thread).

        native=False: a path of the server's own API as the connection knows it (OctoPrint: under api/).
        native=True: a path from the server's root (Moonraker's own API).
        """
        raise ToolCallError("%s can't be queried." % device.getId())

    def is_moonraker(self, tools, device_id, timeout):
        """True/False whether the server is Moonraker (Klipper), None when it can't be told."""
        return False

    def check_ready(self, tools, device_id):
        """Raise ToolCallError if the printer can't take a job now. Called before anything is sent."""

    def requires_connection(self):
        """Whether send_to_printer needs Cura to show the device as connected."""
        return True

    def before_write(self, tools, device, upload):
        """Called right before requestWrite (main thread). upload is a dict this connection may use."""

    def upload_options(self, tools, device):
        """(starts printing after upload or None if unknown, waits for the user in an upload dialog). Main thread,
        right after requestWrite."""
        return None, False

    def follow_upload(self, tools, sent, result):
        """Wait for the upload to finish and fill in result["status"] (and a note). sent has device_id, old_error,
        auto_print, asks, timeout, upload and device_now (a main-thread callable returning the device or None)."""
        result["status"] = "sent"
        result["note"] = "Cura handed the job to the device; use get_printer_status to follow it."

    def release(self, tools, upload):
        """Undo what before_write set up (main thread)."""

    def cameras(self, device):
        """The cameras set up in the plugin: [{name, stream_url, rotation, mirror}] (main thread). A camera may
        also have snapshot_url and flip_horizontal."""
        return []

    def base_url(self, device):
        """The server's root URL as the plugin has it (never with credentials), or None (main thread)."""
        return None

    def discover_cameras(self, tools, device_id, base_url, timeout):
        """Cameras the server itself lists, beyond the plugin's own (same form as cameras())."""
        return []

    def camera_hint(self, tools, device_id, base_url, timeout):
        """Why no camera picture could be taken and how to fix it, when the connection can tell; else None."""
        return None
