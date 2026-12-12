# SPDX-License-Identifier: GPL-3.0-only
"""Single pinned, read-only gate snapshot under the controller's exclusive lock."""

from .driver import Command, Driver
from .protocol import CfsError, Frame, LinkError, REQUEST
from .read_first import ADDRESS, CONNECTIONS, INITIAL_QUIET, ONLINE, VERSION, valid_uid, valid_version
from .rewind_check import BUFFER, INLET, WHEEL, _RewindCheckSerial


BOX_STATE = Frame(ADDRESS, REQUEST, Command.BOX_STATE)


class _GateAirSerial(_RewindCheckSerial):
    # Keep discovery, rewind, and the native movement preflight unchanged.
    allowed_frames = _RewindCheckSerial.allowed_frames | {BOX_STATE.encode()}


def _read_snapshot(cfs):
    uid, version = cfs.expected_identity
    cfs._require_quiet(INITIAL_QUIET)
    try:
        cfs._query(ONLINE, lambda data: data == uid)
        cfs._query(VERSION, lambda data: data == version)
    except CfsError as error:
        raise LinkError("The pinned CFS identity did not match during the gate check") from error

    def inlet():
        return cfs._query(INLET, lambda data: len(data) == 1 and data[0] <= 0x0f)[0]

    def hub():
        return cfs._query(CONNECTIONS, lambda data: len(data) == 1 and data[0] in (0, 1, 2, 4, 8))[0]

    inlet_mask, hub_mask = inlet(), hub()
    buffer = cfs._query(BUFFER, lambda data: len(data) == 1 and data[0] <= 2)[0]
    wheel = Driver._decode_wheel(cfs._query(WHEEL, lambda data: len(data) == 4))
    if inlet() != inlet_mask or hub() != hub_mask:
        raise CfsError("CFS inlet or hub changed during the gate check")
    # A strand can remain in the hub after its inlet clears. Report both
    # banks independently without inferring selection, grip or motor idle.
    return dict(inlet_mask=inlet_mask, hub_mask=hub_mask, buffer=buffer, wheel=wheel)


def read_gates(cfs, *, internal_air=False):
    """Open once and always release the adapter. Preserve the separate CFS_READ result."""
    pins = cfs.expected_identity
    if (not pins or len(pins) != 2 or not valid_uid(pins[0]) or not valid_version(pins[1])
            or cfs.state not in ("unread", "matched") or cfs.transport is not None
            or getattr(cfs, "motion_transport", None) is not None):
        raise CfsError("The gate check requires an idle, pinned CFS")
    previous = cfs.state
    cfs.state = "reading"
    try:
        try:
            serial_type = _GateAirSerial if internal_air else _RewindCheckSerial
            cfs.transport = serial_type(cfs.path, cfs.clock, cfs.opener)
            snapshot = _read_snapshot(cfs)
            if internal_air:
                # _query validates address, CRC, function and success status.
                # In particular, 0x30 reports events, not temperature/humidity.
                snapshot["box_state"] = cfs._query(BOX_STATE, lambda data: len(data) == 4 and data[3] == 0)
        finally:
            cfs.close()
        if cfs.state == "stopped":
            raise LinkError("CFS stopped during the gate check")
    except (CfsError, OSError, ImportError) as error:
        cfs.result = None
        if cfs.state != "stopped":
            cfs.state = "failed"
        if isinstance(error, CfsError):
            raise
        raise LinkError("CFS serial unavailable during the gate check") from error
    cfs.state = previous
    return snapshot
