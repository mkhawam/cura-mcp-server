"""Printer connections and accessories.

One module per way Cura reaches a printer (one Cura output-device plugin), each with a Connection subclass, and
one module per accessory. To support another printer plugin, add a Connection subclass and list it in
CONNECTIONS; to support another accessory on Klipper printers, add a module with OBJECTS and read(status) and list
it in moonraker.ACCESSORIES.
"""

from .common import ApiError, Connection, format_duration, r  # noqa: F401
from .moonraker import MoonrakerPluginConnection
from .octoprint import OctoPrintConnection

# First match wins; devices nothing claims get the plain Connection (Cura's own view only).
CONNECTIONS = [MoonrakerPluginConnection(), OctoPrintConnection()]
OTHER = Connection()


def connection_for(device):
    for connection in CONNECTIONS:
        if connection.matches(device):
            return connection
    return OTHER
