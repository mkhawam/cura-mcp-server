"""Creality Filament System (CFS), the multi-material unit of the K2 series, read from Klipper through Moonraker.

Creality's firmware exposes it as Klipper objects:
- box: state, auto_refill, same_material ([[material code, colour, [slots], type name], ...] for what is loaded),
  map (slot -> slot it feeds from, for auto refill), and T1..T4, one per CFS unit. A unit has state ("connect", or
  "None" when not connected), temperature, dry_and_humidity, and four-slot (A-D) lists: material_type (a code such
  as "001001", "-1" when empty), color_value ("0ffffff": a leading digit, then RGB hex; "-1" when empty), vender,
  remain_len ("-1" unknown) and change_color_num.
- filament_rack: the external spool holder: vender, color_value, material_type ("-1" when empty).

Slicers address the slots as tools T0-T15: T0 = 1A, T1 = 1B, ... T4 = 2A (the firmware's M8200 macro maps an
index the same way: unit index / 4 + 1, slot letter index % 4).
"""

OBJECTS = ("box", "filament_rack")
LETTERS = "ABCD"
EMPTY = ("-1", "", "None", None)


def _at(values, index):
    try:
        return values[index]
    except (IndexError, KeyError, TypeError):
        return None


def _colour(value):
    """"0ffffff" -> "#ffffff"; None when empty or not a colour."""
    text = str(value or "").strip()
    if text in EMPTY:
        return None
    if len(text) == 7:
        text = text[1:]
    if len(text) != 6:
        return None
    try:
        int(text, 16)
    except ValueError:
        return None
    return "#" + text.lower()


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number == int(number) else number


def _vendor(value):
    text = str(value or "").strip()
    return None if text.lower() in ("-1", "", "none", "unknown") else text


def _material(code, names):
    if str(code) in EMPTY:
        return None
    return names.get(str(code)) or "unknown (code %s)" % code


def read(status):
    """The CFS as {"accessory": "cfs", ...}, or None when this printer has no CFS."""
    box = status.get("box")
    if not isinstance(box, dict) or not box:
        return None
    names = {}
    for entry in box.get("same_material") or []:
        if isinstance(entry, (list, tuple)) and len(entry) >= 4:
            names[str(entry[0])] = str(entry[3])
    remap = box.get("map") or {}
    units = []
    for number in range(1, 5):
        unit = box.get("T%d" % number)
        if not isinstance(unit, dict) or str(unit.get("state")) in EMPTY:
            continue
        slots = []
        for index, letter in enumerate(LETTERS):
            name = "%d%s" % (number, letter)
            code = _at(unit.get("material_type"), index)
            slot = {"slot": name, "tool": "T%d" % ((number - 1) * 4 + index)}
            material = _material(code, names)
            if material is None:
                slot["loaded"] = False
            else:
                slot["loaded"] = True
                slot["material"] = material
                slot["material_code"] = str(code)
                colour = _colour(_at(unit.get("color_value"), index))
                if colour:
                    slot["colour"] = colour
                vendor = _vendor(_at(unit.get("vender"), index))
                if vendor:
                    slot["vendor"] = vendor
                remaining = _number(_at(unit.get("remain_len"), index))
                if remaining is not None and remaining >= 0:
                    slot["remaining_reported"] = remaining  # as the CFS reports it (RFID spools)
            source = remap.get("T" + name)
            if source and source != "T" + name:
                slot["feeds_from"] = source[1:]  # auto refill switched this slot to another spool
            slots.append(slot)
        info = {"unit": number, "state": unit.get("state"), "slots": slots}
        for key, label in (("temperature", "temperature_c"), ("dry_and_humidity", "humidity_pct")):
            value = _number(unit.get(key))
            if value is not None:
                info[label] = value
        units.append(info)
    result = {"accessory": "cfs", "name": "Creality Filament System (CFS)", "state": box.get("state"),
              "auto_refill": bool(_number(box.get("auto_refill"))), "units": units}
    rack = status.get("filament_rack")
    if isinstance(rack, dict):
        material = _material(rack.get("material_type"), names)
        spool = {"loaded": material is not None}
        if material is not None:
            spool["material"] = material
            colour = _colour(rack.get("color_value"))
            if colour:
                spool["colour"] = colour
            vendor = _vendor(rack.get("vender"))
            if vendor:
                spool["vendor"] = vendor
        result["external_spool"] = spool
    loaded = [s for u in units for s in u["slots"] if s["loaded"]]
    result["loaded_slots"] = len(loaded)
    return result
