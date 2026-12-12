# SPDX-License-Identifier: GPL-3.0-only
"""Fluidd gate labels, tool assignments and gate groups. No printer actions."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import stat

from .protocol import CfsError


_FORMAT = "happyhare-cfs-gate-profiles-v1"
_TOOL_FORMAT = "happyhare-cfs-tool-map-v1"
_MAX_BYTES = 8192
_FIELDS = {"spool_id", "material", "color", "name", "temp", "speed_override"}
# Fluidd sends a dictionary with unquoted gate numbers and flat, single-quoted
# JSON rows. Match each outer entry rather than parsing a Python expression.
_ENTRY = re.compile(r" *([0-3]) *: *(\{[^{}]*\}) *([,}])")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CfsError("Duplicate CFS gate or profile field")
        result[key] = value
    return result


def _json(text, *, tool_map=False):
    # Limit nesting before decoding. Only tool mappings and groups need arrays.
    arrays = 2 if tool_map else 0
    if ("\\" in text or text.count("{") > (1 if tool_map else 6)
            or text.count("[") > arrays or text.count("]") > arrays):
        raise CfsError("Invalid CFS gate profile structure")
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except ValueError as error:
        raise CfsError("Malformed CFS gate profile") from error


def _integer(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise CfsError("Invalid CFS gate profile integer")
    return value


def _label(value, limit):
    if (type(value) is not str or len(value) > limit
            or any(not (ch.isalnum() or ch in " .,_+-/()&") for ch in value)):
        raise CfsError("Invalid CFS gate material or filament name")
    value = value.strip()
    return "" if value.casefold() == "unknown" else value


def _profile(row, *, incoming=False):
    expected = _FIELDS | {"status"} if incoming else _FIELDS
    if type(row) is not dict or row.keys() != expected:
        raise CfsError("Expected a complete CFS gate profile")
    temp = row["temp"]
    if incoming:
        # Status belongs exclusively to the physical sensors.
        _integer(row["status"], -1, 2)
        # Fluidd 1.38.2 can serialize edits from its temperature text field
        # as strings. Only accept whole degrees within that editor's limits.
        if type(temp) is str and re.fullmatch(r"[0-9]{3}", temp):
            temp = _integer(int(temp), 100, 290)
    color = row["color"]
    if type(color) is not str:
        raise CfsError("Invalid CFS gate color")
    if color.casefold() == "unknown":
        color = ""
    if color and not re.fullmatch(r"[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", color):
        raise CfsError("Expected a six- or eight-digit CFS gate color")
    return {
        "spool_id": _integer(row["spool_id"], -1, (1 << 53) - 1),
        "material": _label(row["material"], 64),
        "color": color.lower(),
        "name": _label(row["name"], 128),
        "temp": _integer(temp, -1, 350),
        "speed_override": _integer(row["speed_override"], 10, 200),
    }


def screen_profile(base, color, material, spool_id):
    """Preserve fields not offered by KlipperScreen and normalize its partial edit."""
    return _profile(dict(base, color=color, material=material, spool_id=spool_id))


def parse_map(text):
    """Decode the MAP parameter after Klippy has removed its outer quotes."""
    if (type(text) is not str or not 1 <= len(text) <= 4096 or not text.isprintable()
            or len(text.encode("utf-8")) > 4096):
        raise CfsError("Expected a bounded, single-line CFS gate map")
    text = text.strip()
    if not text.startswith("{"):
        raise CfsError("Expected a CFS gate map")
    rows = {}
    offset = 1
    while True:
        match = _ENTRY.match(text, offset)
        if not match:
            raise CfsError("Expected a flat map of gates 0 through 3")
        gate = int(match[1])
        if gate in rows:
            raise CfsError("Duplicate CFS gate")
        if "'" in match[2] and '"' in match[2]:
            raise CfsError("Inconsistent CFS gate profile quotes")
        rows[gate] = _profile(_json(match[2].replace("'", '"')), incoming=True)
        offset = match.end()
        if match[3] == "}":
            if offset != len(text):
                raise CfsError("Unexpected text after the CFS gate map")
            return rows


@contextmanager
def _target(path):
    """Anchor all POSIX operations to the same directory without following links."""
    if not isinstance(path, Path) or not path.name or ".." in path.parts:
        raise CfsError("Invalid CFS gate profile path")
    path = path.absolute()
    if os.name != "posix":
        for parent in path.parents:
            if parent.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise CfsError("Linked CFS gate profile directory")
        yield path, None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield Path(path.name), directory
    finally:
        os.close(directory)


def _info(name, directory):
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES
            or (os.name == "posix" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600))
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise CfsError("Expected a private, regular CFS gate profile file")
    return info


def _assignments(values):
    if values is None:
        return None
    if type(values) is not list or len(values) != 4 or any(type(g) is not int or not 0 <= g <= 3 for g in values):
        raise CfsError("Expected four integer gate or group assignments in the range 0 through 3")
    return values.copy()


def _read(name, directory, file_format):
    try:
        info = _info(name, directory)
    except FileNotFoundError:
        return None, None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise CfsError("CFS gate profile file changed during open")
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise CfsError("Oversized CFS gate profile file")
    data = _json(raw.decode("utf-8"), tool_map=file_format == _TOOL_FORMAT)
    if type(data) is not dict or data.get("format") != file_format:
        raise CfsError("Unexpected CFS gate data format")
    if file_format == _TOOL_FORMAT:
        if data.keys() != {"format", "mapping", "groups"}:
            raise CfsError("Unrecognized CFS tool map file")
        return (_assignments(data["mapping"]), _assignments(data["groups"])), info
    if (data.keys() != {"format", "gates"} or type(data["gates"]) is not dict
            or not data["gates"].keys() <= {"0", "1", "2", "3"}):
        raise CfsError("Unrecognized CFS gate profile file")
    return {int(gate): _profile(row) for gate, row in data["gates"].items()}, info


def _load(path, file_format):
    try:
        with _target(path) as (name, directory):
            return _read(name, directory, file_format)[0]
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise CfsError("Cannot read CFS gate data") from error


def _save(path, file_format, **content):
    payload = json.dumps({"format": file_format, **content}, ensure_ascii=False, sort_keys=True)
    try:
        with _target(path) as (name, directory):
            _, original = _read(name, directory, file_format)
            temp = name.with_name(".cfs-gates-" + token_hex(12) + ".tmp")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload.encode("utf-8"))
                    stream.flush()
                    os.fsync(stream.fileno())
                if original is None:
                    # An unrelated file appearing since the read must win.
                    os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
                else:
                    current = _info(name, directory)
                    if not os.path.samestat(current, original) or current.st_mtime_ns != original.st_mtime_ns:
                        raise CfsError("CFS gate profile file changed before save")
                    os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
                    temp = None
            finally:
                if temp is not None:
                    os.unlink(temp, dir_fd=directory)
            if directory is not None:
                os.fsync(directory)
    except (OSError, ValueError) as error:
        raise CfsError("Cannot save CFS gate data") from error


def load_profiles(path):
    """Read a private metadata snapshot. Only a missing path means no profiles."""
    return _load(path, _FORMAT) or {}


def save_profiles(path, rows):
    """Install the caller's full snapshot, replacing only a recognized profile file."""
    if type(rows) is not dict or len(rows) > 4:
        raise CfsError("Expected up to four CFS gate profiles")
    gates = {_integer(gate, 0, 3): _profile(row) for gate, row in rows.items()}
    _save(path, _FORMAT, gates=gates)


def load_mapping(path):
    """Return (tool-to-gate assignments, gate groups). Each defaults independently."""
    return _load(path, _TOOL_FORMAT) or (None, None)


def save_mapping(path, mapping, groups):
    """Persist both lists atomically. None uses the current config for that list."""
    _save(path, _TOOL_FORMAT, mapping=_assignments(mapping), groups=_assignments(groups))
