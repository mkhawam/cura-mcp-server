"""The OctoPrint Connection plugin (fieldOfView). Its device talks to OctoPrint's REST API under api/ and adds the
API key itself. The same plugin can be pointed at Moonraker's OctoPrint emulation; then is_moonraker() is True and
the job is read from Moonraker's own API instead (see moonraker.py)."""

import time

from .common import ApiError, Connection, ToolCallError, format_duration, r


def octoprint_flag(tools, key, default):
    """A boolean option the plugin stores in the printer's metadata (never credentials). Main thread."""
    stack = tools._global_stack(required=False)
    value = stack.getMetaDataEntry(key, default) if stack is not None else default
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


def auto_print(tools):
    # UploadOptions.configure: parseBool(getMetaDataEntry("octoprint_auto_print", True))
    return octoprint_flag(tools, "octoprint_auto_print", True)


def parse_job(data):
    """The job from OctoPrint's /api/job, in the form get_print_progress uses."""
    file_info = (data.get("job") or {}).get("file") or {}
    progress = data.get("progress") or {}
    octo = {"state": data.get("state"), "file": file_info.get("name")}
    if file_info.get("size") is not None:
        octo["file_size_bytes"] = file_info["size"]
    completion = progress.get("completion")
    if completion is not None:
        octo["completion_pct"] = r(completion, 1)
    for key, name in (("printTime", "print_time_s"), ("printTimeLeft", "print_time_left_s")):
        if progress.get(key) is not None:
            octo[name] = int(progress[key])
            octo[name[:-2]] = format_duration(progress[key])
    if progress.get("printTimeLeftOrigin"):
        octo["time_left_estimate"] = progress["printTimeLeftOrigin"]
    state = (data.get("state") or "").lower()
    ended = completion is not None and completion >= 100 \
        and not state.startswith(("printing", "paused", "pausing", "finishing"))
    return {"server": "octoprint", "public": octo, "name": file_info.get("name"), "size": file_info.get("size"),
            "filepos": progress.get("filepos"), "ended": "finished" if ended else None, "live": {}}


class OctoPrintConnection(Connection):
    kind = "octoprint"
    job_control = True
    server = "OctoPrint"
    job_path = "job"

    def matches(self, device):
        return "octoprint" in type(device).__name__.lower()

    def describe(self, tools, device, info):
        octo = {}
        for key, attr in (("version", "octoPrintVersion"), ("printer_profile", "printerName")):
            value = getattr(device, attr, None)
            if value:
                octo[key] = value
        # Read the plugin's per-printer options where it reads them when a job is sent. The device's
        # _upload_options only hold them after a send, so reading those first reported a stale default.
        octo["starts_print_after_upload"] = auto_print(tools)
        octo["connects_printer_automatically"] = octoprint_flag(tools, "octoprint_auto_connect", False)
        confirm = getattr(device, "confirmUploadOptions", None)
        if confirm is not None:
            octo["asks_for_upload_options"] = bool(confirm)
        if tools._moonraker_known.get((device.getId(), getattr(device, "_base_url", None))):
            octo["server"] = "moonraker"  # Klipper; progress and job control use Moonraker's own API
        info["octoprint"] = octo

    def request(self, tools, device, path, method, native, on_finished):
        if native:
            return self._send_native(device, path, method, on_finished)
        if not callable(getattr(device, "get", None)):
            raise ToolCallError("%s can't be queried." % device.getId())
        # The device files completion callbacks by URL, so a request for plain "job" would replace the plugin's
        # own polling callback. A query string of our own keeps the two apart.
        device.get(path + ("&" if "?" in path else "?") + "source=cura-mcp", on_finished)
        return None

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

    def is_moonraker(self, tools, device_id, timeout):
        """Whether this OctoPrint connection is really Moonraker's OctoPrint emulation (Klipper printers such as the
        Creality K2), remembered per connection. Moonraker only emulates part of OctoPrint: its /api/job is always
        empty and it has no job control, so progress and pause/resume/cancel go to its own API instead."""
        def key():
            device = tools._device(device_id)
            return device_id, getattr(device, "_base_url", None)

        cache_key = tools._main.run(key)
        if cache_key in tools._moonraker_known:
            return tools._moonraker_known[cache_key]
        try:
            info = tools._printer_api(device_id, "server/info", min(timeout, 8.0), native=True)
            known = isinstance(info.get("result"), dict) and "klippy_state" in info["result"]
        except ApiError as exc:
            if exc.status not in (403, 404, 405):  # OctoPrint itself: 404 (or 403 without a login)
                return None
            known = False
        except ToolCallError:
            return None
        tools._moonraker_known[cache_key] = known
        return known

    def upload_options(self, tools, device):
        options = getattr(device, "_upload_options", None)
        auto = getattr(options, "autoPrint", None)  # configured by requestWrite just now
        if auto is None:
            auto = auto_print(tools)
        return auto, bool(getattr(device, "confirmUploadOptions", False))

    def follow_upload(self, tools, sent, result):
        if sent["asks"]:
            result["status"] = "waiting_for_confirmation"
            result["note"] = ("Cura is showing the OctoPrint upload options dialog. The job is sent once the user "
                              "confirms it in Cura.")
            return
        old_error, device_now, transient = sent["old_error"], sent["device_now"], []

        # Follow the plugin's own state: it shows a progress message while uploading and clears it when OctoPrint
        # has stored the file. A failed upload hides that message and shows its error in the same callback, so an
        # error that appears while the message is still up comes from the plugin's status polling (e.g. a brief
        # /api/job error): the upload carries on, and reporting a failure then could make a client send the job
        # again and start a second print.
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

        deadline = time.monotonic() + sent["timeout"]
        seen_upload = False
        status = "requested"
        while time.monotonic() < deadline:
            state, detail, passing = tools._main.run(poll)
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
                status = "print_started" if sent["auto_print"] else "uploaded"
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

    def cameras(self, device):
        model = getattr(device, "webcamsModel", None)
        items = getattr(model, "items", None) if model is not None else None
        if callable(items):
            items = items()
        return [dict(item) for item in (items or []) if item.get("stream_url")]

    def base_url(self, device):
        url = getattr(device, "_base_url", None)
        return url if isinstance(url, str) and url else None

    # Moonraker's OctoPrint emulation has no webcam settings of its own; Moonraker's webcam list has them.
    def discover_cameras(self, tools, device_id, base_url, timeout):
        if not self.is_moonraker(tools, device_id, timeout):
            return []
        from . import moonraker
        return moonraker.webcams(tools, device_id, base_url, timeout)

    def camera_hint(self, tools, device_id, base_url, timeout):
        if not self.is_moonraker(tools, device_id, timeout):
            return None
        from . import moonraker
        return moonraker.camera_hint(base_url, timeout)
