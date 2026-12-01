"""Creality's own services on its Klipper printers (K1 and K2 series), next to Moonraker.

The K2's camera is served only over WebRTC: a signalling endpoint at http://<printer>:8000/call/webrtc_local
(Creality Print and the printer's web page use it), and no snapshot or MJPEG address. Cura's Python has no WebRTC
stack or H.264 decoder, so a picture needs a relay (e.g. go2rtc with ffmpeg) that turns the stream into JPEG. This
module only recognises that camera, so the camera tools can say why there's no picture and what would fix it.
"""

import json
import urllib.request

WEBRTC_PORT = 8000
WEBRTC_PATH = "/call/webrtc_local"


def probe_webrtc(host, timeout, port=WEBRTC_PORT):
    """Whether host answers Creality's WebRTC signalling endpoint (a GET gives HTTP 200 and a JSON object)."""
    url = "http://%s:%d%s" % (host, port, WEBRTC_PATH)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # local network: no system proxy
    try:
        with opener.open(urllib.request.Request(url), timeout=timeout) as response:
            if response.status != 200:
                return False
            return isinstance(json.loads(response.read(4096) or b"null"), dict)
    except (OSError, ValueError):
        return False


def webrtc_hint(host):
    source = "webrtc:http://%s:%d%s#format=creality" % (host, WEBRTC_PORT, WEBRTC_PATH)
    return ("The printer's camera looks like Creality's WebRTC-only camera (port %d), which has no snapshot or "
            "MJPEG address. Cura has no WebRTC or H.264 decoder, so this server can't take a picture from it "
            "directly. A relay such as go2rtc (with ffmpeg) can: add a stream with the source %s, then enter the "
            "relay's JPEG address (for go2rtc: http://<relay host>:1984/api/frame.jpeg?src=<stream name>) as the "
            "printer's camera, in the Moonraker plugin's Camera URL setting or as a webcam in Moonraker's "
            "configuration." % (WEBRTC_PORT, source))
