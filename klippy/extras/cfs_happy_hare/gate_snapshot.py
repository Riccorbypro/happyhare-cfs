# SPDX-License-Identifier: GPL-3.0-only
"""Single pinned, read-only gate snapshot under the controller's exclusive lock."""

import re

from .driver import Command, Driver
from .protocol import CfsError, Frame, LinkError, REQUEST, slot_mask
from .read_first import ADDRESS, CONNECTIONS, INITIAL_QUIET, ONLINE, VERSION, valid_uid, valid_version
from .rewind_check import BUFFER, INLET, WHEEL, _RewindCheckSerial


BOX_STATE = Frame(ADDRESS, REQUEST, Command.BOX_STATE)


def _inlet_events(snapshot):
    """One completed insertion (3) or pullout (2) matching the sampled inlet."""
    if snapshot["hub_mask"]:
        return ()
    events = []
    for gate in range(4):
        event = bytearray(4)
        event[gate] = 3 if snapshot["inlet_mask"] & slot_mask(gate) else 2
        events.append(bytes(event))
    return tuple(events)


class _GateAirSerial(_RewindCheckSerial):
    # Keep discovery, rewind, and the native movement preflight unchanged.
    allowed_frames = _RewindCheckSerial.allowed_frames | {BOX_STATE.encode()}


class _GateRfidSerial(_RewindCheckSerial):
    """Permit one GET_RFID for the requested gate. Never start preloading."""

    def __init__(self, path, clock, opener, gate):
        self.request = Frame(ADDRESS, REQUEST, 0x02, bytes([slot_mask(gate)]))
        self.allowed_frames = self.allowed_frames | {self.request.encode()}
        super().__init__(path, clock, opener)

    def write(self, data):
        super().write(data)
        if data == self.request.encode():
            self.allowed_frames = _RewindCheckSerial.allowed_frames


def _decode_rfid(gate, payload):
    # Stock 113 returns a letter and a 40-character record or a short
    # status. Do not retain the tag serial, lot or other identifying data.
    if not payload.startswith(bytes([ord("A") + gate]) + b":") or not payload.endswith(b";"):
        raise LinkError("Unexpected CFS RFID slot or delimiter")
    record = payload[2:-1]
    if record in (b"busy", b"none", b"unknown"):
        return dict(gate=gate, state=record.decode("ascii"))
    match = re.fullmatch(rb"[0-9A-Za-z]{11}1([0-9A-Za-z]{5})0([0-9A-Fa-f]{6})[0-9A-Za-z]{16}", record)
    if not match:
        raise LinkError("Unrecognized CFS RFID record")
    return dict(gate=gate, state="cached", material_code=match[1].decode("ascii"),
                color=match[2].decode("ascii").upper())


def _read_snapshot(cfs, rfid_gate):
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
    snapshot = dict(inlet_mask=inlet_mask, hub_mask=hub_mask, buffer=buffer, wheel=wheel)
    if rfid_gate is not None:
        if not inlet_mask & slot_mask(rfid_gate):
            snapshot["rfid"] = dict(gate=rfid_gate, state="empty")
        else:
            data = cfs._query(cfs.transport.request, lambda data: len(data) in (7, 10, 43))
            snapshot["rfid"] = _decode_rfid(rfid_gate, data)
            if inlet() != inlet_mask or hub() != hub_mask:
                raise LinkError("CFS inlet or hub changed during the RFID read")
    return snapshot


def read_gates(cfs, *, internal_air=False, rfid_gate=None):
    """Open once and always release the adapter. Preserve the separate CFS_READ result."""
    if rfid_gate is not None and (internal_air or type(rfid_gate) is not int or rfid_gate not in range(4)):
        raise CfsError("RFID requires a separate read of one gate from 0 to 3")
    pins = cfs.expected_identity
    if (not pins or len(pins) != 2 or not valid_uid(pins[0]) or not valid_version(pins[1])
            or cfs.state not in ("unread", "matched") or cfs.transport is not None
            or getattr(cfs, "motion_transport", None) is not None):
        raise CfsError("The gate check requires an idle, pinned CFS")
    previous = cfs.state
    cfs.state = "reading"
    try:
        try:
            if rfid_gate is not None:
                cfs.transport = _GateRfidSerial(cfs.path, cfs.clock, cfs.opener, rfid_gate)
            else:
                serial_type = _GateAirSerial if internal_air else _RewindCheckSerial
                cfs.transport = serial_type(cfs.path, cfs.clock, cfs.opener)
            snapshot = _read_snapshot(cfs, rfid_gate)
            if internal_air:
                def idle(data):
                    return len(data) == 4 and data[3] == 0

                # An inlet event can occupy one reply. Its slot bytes cannot
                # establish climate or IDLE. Only a fresh normal reply can.
                box = cfs._query(BOX_STATE, idle, inlet_events=_inlet_events(snapshot))
                if box is None:
                    box = cfs._query(BOX_STATE, idle)
                    for frame, mask in ((INLET, snapshot["inlet_mask"]), (CONNECTIONS, 0)):
                        cfs._query(frame, lambda data: data == bytes([mask]))
                snapshot["box_state"] = box
        finally:
            cfs.close()
        if cfs.state == "stopped":
            raise LinkError("CFS stopped during the gate check")
    except (CfsError, OSError, ImportError) as error:
        cfs.result = None
        if cfs.state != "stopped":
            cfs.state = "failed"
        if rfid_gate is not None:
            # A malformed reply or duplicate may still contain a spool serial.
            message = str(error).partition(" (RX=")[0] if isinstance(error, CfsError) else "Serial unavailable"
            raise LinkError("CFS RFID check failed. " + message) from None
        if isinstance(error, CfsError):
            raise
        raise LinkError("CFS serial unavailable during the gate check") from error
    cfs.state = previous
    return snapshot
