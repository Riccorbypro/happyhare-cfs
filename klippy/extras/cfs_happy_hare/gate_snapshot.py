# SPDX-License-Identifier: GPL-3.0-only
"""Single pinned, read-only gate snapshot under the controller's exclusive lock."""

from .driver import Driver
from .protocol import CfsError, LinkError
from .read_first import CONNECTIONS, INITIAL_QUIET, ONLINE, VERSION, valid_uid, valid_version
from .rewind_check import BUFFER, INLET, WHEEL, _RewindCheckSerial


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


def read_gates(cfs):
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
            cfs.transport = _RewindCheckSerial(cfs.path, cfs.clock, cfs.opener)
            snapshot = _read_snapshot(cfs)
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
