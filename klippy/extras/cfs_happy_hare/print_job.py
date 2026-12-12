# SPDX-License-Identifier: GPL-3.0-only
"""Validate and snapshot one bounded, single-tool Kalico virtual SD job."""

from decimal import Decimal
from hashlib import sha256
import io
from math import isfinite
import os
from pathlib import Path
import re
import stat

from .gate_profiles import _target
from .protocol import CfsError


MAX_BYTES = 256 * 1024
MAX_LINE = 256
_WORD = re.compile(r"([XYZEF])([+-]?(?:[0-9]{1,9}(?:\.[0-9]{0,9})?|\.[0-9]{1,9}))")


def _snapshot(path):
    # Share the directory walk used by gate storage. Never open a FIFO or
    # follow a link, and validate the bytes the SD worker will actually read.
    with _target(path) as (name, directory):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise CfsError("Expected a regular SD job of at most 256 KiB")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise CfsError("SD job changed while opening")
            data = stream.read(MAX_BYTES + 1)
            if len(data) != info.st_size:
                raise CfsError("SD job changed size")
            return data


def _limits(layout, geometry):
    bounds = {}
    for index, axis in enumerate("XYZ"):
        lo, hi = geometry["axis_minimum"][index], geometry["axis_maximum"][index]
        if not all(type(v) in (float, int) and isfinite(v) for v in (lo, hi)) or lo >= hi:
            raise CfsError("Invalid SD print geometry")
        if axis == "Y":
            hi = layout.safe_y
            if type(hi) not in (float, int) or not isfinite(hi) or not lo <= hi <= geometry["axis_maximum"][1]:
                raise CfsError("Invalid CFS safe_y for SD print")
        if axis == "Z":
            lo = max(0., lo)
        bounds[axis] = (lo, hi)
    return bounds


def _validate(text, bounds, *, barriers=None):
    """Validate strictly, or collect offsets for missing M400 lines during preparation."""
    if not text.endswith("\n") or "INTERRUPT" in text.upper():
        raise CfsError("SD job requires a final newline and no INTERRUPT")
    header = ["M83", "G90"]
    feed = None
    drained = False
    # Keep budget comparisons exact even across many fractional E moves.
    total = net = peak = forward = reverse = Decimal(0)
    for number, raw in enumerate(text[:-1].split("\n"), 1):
        line = raw.removesuffix("\r")
        if len(line) > MAX_LINE or not line.isprintable():
            raise CfsError(f"Invalid SD line {number}")
        code = line.partition(";")[0].split()
        if not code:
            continue
        if header:
            if code != [header.pop()]:
                raise CfsError("SD job must start with G90 then M83")
            continue
        if code == ["M400"]:
            forward = reverse = Decimal(0)
            drained = True
            continue
        if code[0] not in ("G0", "G1"):
            raise CfsError(f"Unsupported SD command on line {number}")
        drained = False
        words = {}
        for word in code[1:]:
            match = _WORD.fullmatch(word)
            if not match or match[1] in words:
                raise CfsError(f"Invalid or duplicate move word on SD line {number}")
            words[match[1]] = Decimal(match[2])
        feed = words.pop("F", feed)
        if not words or feed is None or not 60 <= feed <= 6000:
            raise CfsError(f"SD move needs axes and F60 through F6000 on line {number}")
        e = words.pop("E", Decimal(0))
        for axis, value in words.items():
            lo, hi = bounds[axis]
            if not lo <= float(value) <= hi:
                raise CfsError(f"SD {axis} outside the print area on line {number}")
        if e > 0:
            total += e
            forward += e
        else:
            reverse -= e
        net += e
        peak = max(peak, net)
        if abs(e) > 2:
            raise CfsError(f"Single move exceeds 2 mm of E on SD line {number}")
        if total > 150 or peak - net > 2:
            raise CfsError(f"SD extrusion limit exceeded on line {number}")
        if forward > 2 or reverse > 2:
            if barriers is None:
                raise CfsError(f"SD extrusion limit exceeded on line {number}")
            # Insert before this move. Neither direction can borrow from
            # the other, and a barrier never resets peak, net or total.
            barriers.append(number - 1)
            forward, reverse = max(e, Decimal(0)), max(-e, Decimal(0))
    if barriers is not None and not drained:
        barriers.append(number)
        drained = True
    if header or not drained or net <= 0:
        raise CfsError("SD job requires positive net extrusion and a final M400")
    if peak != net:
        raise CfsError("SD job ends with an outstanding retraction")
    return float(net)


def prepare_job(source, layout, geometry):
    """Insert only barrier lines, then check the exact result in strict mode."""
    text = _snapshot(Path(source)).decode("ascii")
    bounds = _limits(layout, geometry)
    barriers = []
    _validate(text, bounds, barriers=barriers)
    lines = text.splitlines(keepends=True)
    for index in reversed(barriers):
        neighbor = lines[index] if index < len(lines) else lines[-1]
        lines.insert(index, "M400\r\n" if neighbor.endswith("\r\n") else "M400\n")
    prepared = "".join(lines)
    if len(prepared) > MAX_BYTES:
        raise CfsError("SD job including barriers exceeds 256 KiB")
    return prepared.encode("ascii"), _validate(prepared, bounds), len(barriers)


def validate_filename(filename):
    if (type(filename) is not str or not re.fullmatch(r"/?[A-Za-z0-9_][A-Za-z0-9_. -]{0,254}", filename)
            or filename.endswith((" ", "."))):
        raise CfsError("Expected one file in the SD root")


def load_job(sd, filename, digest, layout, geometry):
    """Return the exact checked ASCII bytes as a seekable virtual SD stream.

    The launcher may pass None for the digest in opt-in standard print mode.
    Both modes validate the same snapshot and report its actual SHA256.
    The launcher owns homing, machine-coordinate origin, speed/flow overrides,
    the starting position on the safe side of the bucket, and live interlocks.
    """
    if digest is not None and (type(digest) is not str or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise CfsError("Expected the lowercase SHA256 digest of the SD job")
    validate_filename(filename)
    try:
        path = Path(sd.sdcard_dirname).absolute() / filename.removeprefix("/")
        data = _snapshot(path)
        actual = sha256(data).hexdigest()
        if digest is not None and actual != digest:
            raise CfsError("SD job digest mismatch")
        text = data.decode("ascii")
        net = _validate(text, _limits(layout, geometry))
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as error:
        raise CfsError("Cannot read the ASCII SD job or print geometry") from error
    # Kalico counts bytes through LF, including any CR. Reopening the original
    # path would let a file replacement change the commands after validation.
    stream = io.StringIO(text, newline="")
    stream.name = str(path)
    stream.size = len(data)
    stream.sha256 = actual
    stream.net_e = net
    return stream
