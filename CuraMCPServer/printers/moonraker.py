"""Klipper printers through Moonraker (e.g. the Creality K2 series).

Cura reaches Moonraker two ways: the Klipper/Moonraker Connection plugin (emtrax), handled by
MoonrakerPluginConnection here, or the OctoPrint Connection plugin against Moonraker's OctoPrint emulation
(octoprint.py detects that). Neither gives Cura the job (the emulation's /api/job is always empty and the
Moonraker plugin only uploads), so both read Klipper's objects through Moonraker's own API, and pause, resume and
cancel go to printer/print/*. Accessories such as a filament system add Klipper objects of their own (see
ACCESSORIES).
"""

import time
import urllib.parse

from . import cfs, creality
from .common import ApiError, Connection, ToolCallError, format_duration, r

# Klipper objects read for a print: file, byte position and size, times, the printer's own layer count, whether
# Klipper is ready, and temperatures (the Moonraker plugin never fills them in Cura).
JOB_QUERY = ("printer/objects/query?print_stats&virtual_sdcard&webhooks=state,state_message"
             "&extruder=temperature,target&heater_bed=temperature,target")
CONFIRM_S = 15.0  # how long pause/resume/cancel wait for Klipper to report the new state
# Job control: (endpoint, Klipper states it is allowed in, states that show it worked).
CONTROL = {
    "pause": ("printer/print/pause", ("printing",), ("paused",)),
    "resume": ("printer/print/resume", ("paused",), ("printing",)),
    "cancel": ("printer/print/cancel", ("printing", "paused"), ("cancelled", "standby", "complete", "error")),
}
# Accessory modules: each has OBJECTS (Klipper objects to query) and read(status) -> dict or None when the
# printer doesn't have it. Add a module here to support another accessory.
ACCESSORIES = [cfs]


def parse_job(data):
    """The job from Klipper's print_stats and virtual_sdcard, in the form get_print_progress uses."""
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
            public["completion_pct"] = r(progress * 100, 1)
        printing = stats.get("print_duration")
        if isinstance(printing, (int, float)):
            public["print_time_s"] = int(printing)
            public["print_time"] = format_duration(printing)
            if state in ("printing", "paused") and isinstance(progress, (int, float)) and 0.02 <= progress < 1:
                left = printing / progress - printing
                public["print_time_left_s"] = int(left)
                public["print_time_left"] = format_duration(left)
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
    for key, label in (("heater_bed", "bed_c"), ("extruder", "hotend_c")):
        heater = status.get(key) or {}
        if isinstance(heater.get("temperature"), (int, float)):
            live[label] = {"actual": r(heater["temperature"], 1), "target": r(heater.get("target"), 1)}
    return {"server": "moonraker", "public": public, "name": name, "size": size,
            "filepos": card.get("file_position") if not idle else None, "ended": ended, "live": live}


def read_job(tools, device_id, timeout):
    return parse_job(tools._printer_api(device_id, JOB_QUERY, timeout, native=True))


def merge_status(info, job):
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


def read_accessories(tools, device_id, timeout):
    """[{accessory...}] for the accessories this printer has, read in one query."""
    objects = []
    for module in ACCESSORIES:
        objects.extend(name for name in module.OBJECTS if name not in objects)
    data = tools._printer_api(device_id, "printer/objects/query?" + "&".join(objects), timeout, native=True)
    status = (data.get("result") or {}).get("status") or {}
    found = []
    for module in ACCESSORIES:
        accessory = module.read(status)
        if accessory:
            found.append(accessory)
    return found


def _absolute(url, base_url):
    """A webcam URL from Moonraker as an absolute URL. Relative ones are paths on the printer's web frontend
    (Mainsail/Fluidd behind nginx on port 80, as Moonraker's webcam docs assume), so they go to the same host."""
    url = str(url or "").strip()
    if not url:
        return None
    if url.lower().startswith(("http://", "https://")):
        return url
    parts = urllib.parse.urlsplit(base_url or "")
    if not parts.hostname:
        return None
    host = "[%s]" % parts.hostname if ":" in parts.hostname else parts.hostname
    return "%s://%s/%s" % (parts.scheme or "http", host, url.lstrip("/"))


def webcams(tools, device_id, base_url, timeout):
    """The webcams configured in Moonraker (server/webcams/list), in the form Connection.cameras() uses."""
    data = tools._printer_api(device_id, "server/webcams/list", timeout, native=True)
    found = []
    for cam in (data.get("result") or {}).get("webcams") or []:
        if not isinstance(cam, dict) or cam.get("enabled") is False:
            continue
        stream, snapshot = _absolute(cam.get("stream_url"), base_url), _absolute(cam.get("snapshot_url"), base_url)
        if not (stream or snapshot):
            continue
        try:
            rotation = int(float(cam.get("rotation") or 0))
        except (TypeError, ValueError):
            rotation = 0
        found.append({"name": str(cam.get("name") or "webcam"), "stream_url": stream or snapshot,
                      "snapshot_url": snapshot, "rotation": rotation, "mirror": bool(cam.get("flip_vertical")),
                      "flip_horizontal": bool(cam.get("flip_horizontal")), "origin": "moonraker"})
    return found


def camera_hint(base_url, timeout):
    """Say why a Klipper printer gave no picture when its camera is Creality's WebRTC-only one."""
    host = urllib.parse.urlsplit(base_url or "").hostname
    if host and creality.probe_webrtc(host, min(timeout, 4.0)):
        return creality.webrtc_hint(host)
    return None


def control(tools, device_id, verb):
    """Pause, resume or cancel through Moonraker's own API, then check that the printer's state changed."""
    endpoint, allowed, done = CONTROL[verb]
    before = read_job(tools, device_id, 10.0)
    state, name = before["public"].get("state"), before["name"]
    if state not in allowed:
        raise ToolCallError("Can't %s: the printer is %s%s." % (
            verb, state or "in an unknown state", " (file %s)" % name if name else ""))
    result = {"action": verb, "device": device_id, "file": name, "state_before": state}
    try:
        # Moonraker answers once Klipper has run the PAUSE/RESUME/CANCEL_PRINT macro, which can take a while.
        tools._printer_api(device_id, endpoint, 60.0, native=True, method="POST")
    except ApiError as exc:
        raise ToolCallError("Moonraker refused to %s the print: %s" % (verb, exc))
    except ToolCallError as exc:
        result["note"] = "%s The printer may still be acting on it." % exc
    now, deadline = state, time.time() + CONFIRM_S
    while True:
        try:
            now = read_job(tools, device_id, 10.0)["public"].get("state")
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
    result["printer"] = tools._main.run(lambda: tools._describe_device(tools._device(device_id)))
    return result


class MoonrakerPluginConnection(Connection):
    """The Klipper/Moonraker Connection plugin (emtrax). It talks to Moonraker's own API but only uploads: it keeps
    no connection (Cura shows it closed), never fills in temperatures or the job, and has no job control."""

    kind = "moonraker"
    job_control = True
    server = "Moonraker"

    def matches(self, device):
        return type(device).__name__ == "MoonrakerOutputDevice"

    def describe(self, tools, device, info):
        # The plugin's upload options (never its key). It keeps no connection, so Cura's state means nothing.
        info["connection"] = "not kept (the Moonraker plugin connects only to upload)"
        moon = {"starts_print_after_upload": bool(getattr(device, "_uploadStartPrintJob", False)),
                "asks_for_upload_options": bool(getattr(device, "_uploadDialog", True))}
        if getattr(device, "_uploadPath", ""):
            moon["upload_folder"] = device._uploadPath
        info["moonraker"] = moon

    def request(self, tools, device, path, method, native, on_finished):
        """Send through the plugin's own request helper (Cura's HttpRequestManager), which adds its key."""
        send = getattr(device, "_sendRequest", None)
        if not callable(send):
            raise ToolCallError("This version of the Moonraker plugin doesn't let its connection be used for requests.")

        def failed(reply, error=None):
            on_finished(reply)

        if method == "POST":
            send(path, data=b"{}", dataIsJSON=True, on_success=on_finished, on_error=failed)
        else:
            send(path, on_success=on_finished, on_error=failed)
        return None

    def is_moonraker(self, tools, device_id, timeout):
        return True

    def check_ready(self, tools, device_id):
        # The plugin keeps no connection, so ask Klipper whether it's ready before handing it the job.
        try:
            info = tools._printer_api(device_id, "server/info", 8.0, native=True)
        except ToolCallError as exc:
            raise ToolCallError("Couldn't reach the printer through the Moonraker plugin, so nothing was sent: %s"
                                % exc)
        klippy = (info.get("result") or {}).get("klippy_state")
        if klippy != "ready":
            raise ToolCallError("Klipper is %s, not ready, so nothing was sent. Check the printer." % klippy)

    def requires_connection(self):
        return False

    def before_write(self, tools, device, upload):
        # The plugin reports the end of its upload with the output device's write signals.
        def succeeded(*_):
            upload.setdefault("result", "success")

        def failed(*_):
            upload.setdefault("result", "error")

        upload["slots"] = (device, succeeded, failed)
        device.writeSuccess.connect(succeeded)
        device.writeError.connect(failed)

    def release(self, tools, upload):
        slots = upload.pop("slots", None)
        if slots:
            device, succeeded, failed = slots
            for signal, slot in ((device.writeSuccess, succeeded), (device.writeError, failed)):
                try:
                    signal.disconnect(slot)
                except Exception:
                    pass

    def upload_options(self, tools, device):
        return bool(getattr(device, "_uploadStartPrintJob", False)), bool(getattr(device, "_uploadDialog", True))

    def follow_upload(self, tools, sent, result):
        upload = sent["upload"]
        if sent["asks"]:
            tools._main.run(lambda: self.release(tools, upload))
            result["status"] = "waiting_for_confirmation"
            result["note"] = ("Cura is showing the Moonraker plugin's upload dialog. The job is sent once the user "
                              "confirms it in Cura; its 'start print' box there decides whether it prints.")
            result.pop("will_start_printing", None)
            result.pop("warning", None)
            return
        done = tools._wait_for(lambda: "result" in upload, sent["timeout"])
        tools._main.run(lambda: self.release(tools, upload))
        if done and upload["result"] == "error":
            raise ToolCallError("The Moonraker plugin couldn't upload the job; Cura shows its error message.")
        result["status"] = ("print_started" if sent["auto_print"] else "uploaded") if done else "uploading"
        if not done:
            result["note"] = "The upload is still running; check get_print_progress shortly."
        elif not sent["auto_print"]:
            result["note"] = "The file is on the printer but not printing (the plugin is set to upload only)."

    def cameras(self, device):
        # The plugin keeps one camera URL (its "Camera URL" setting) on the printer model.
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

    def base_url(self, device):
        url = getattr(device, "_url", None)  # Moonraker's address from the plugin's settings
        return url if isinstance(url, str) and url else None

    def discover_cameras(self, tools, device_id, base_url, timeout):
        return webcams(tools, device_id, base_url, timeout)

    def camera_hint(self, tools, device_id, base_url, timeout):
        return camera_hint(base_url, timeout)
