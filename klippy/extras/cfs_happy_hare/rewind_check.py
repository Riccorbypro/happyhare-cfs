# SPDX-License-Identifier: GPL-3.0-only
"""Read-only diagnostics for the live slot 3 rewind."""

from math import isfinite

from .driver import Command, Driver
from .protocol import CfsError, Frame, REQUEST
from .read_first import ADDRESS, CONNECTIONS, INITIAL_QUIET, ONLINE, READ_FRAMES, VERSION, ReadSerial
from .slot3_rewind import MAX_SAMPLE_GAP, POLL_SECONDS, QUIET_SECONDS, SLOT3, STOPPED_SPAN_MM


INLET = Frame(ADDRESS, REQUEST, Command.FILAMENT_SENSORS, b"\x00")
BUFFER = Frame(ADDRESS, REQUEST, Command.BUFFER_STATE)
WHEEL = Frame(ADDRESS, REQUEST, Command.MEASURING_WHEEL, b"\x01")


class _RewindCheckSerial(ReadSerial):
    allowed_frames = READ_FRAMES | {frame.encode() for frame in (INLET, BUFFER, WHEEL)}


def check_rewind_start(cfs, arrival):
    """Observe the live path under the normal read lock, with no state-changing frames."""
    if (cfs.expected_identity is None or cfs.transport is not None or cfs.state in ("reading", "stopped")
            or arrival.level is None):
        raise CfsError("The rewind check needs an idle, pinned CFS and a live arrival switch")
    initial_level = arrival.level
    checkpoint = arrival.checkpoint()

    def unchanged():
        if arrival.level is not initial_level or arrival.edges_after(checkpoint):
            raise CfsError("The toolhead arrival switch changed during the rewind check")

    try:
        cfs.transport = _RewindCheckSerial(cfs.path, cfs.clock, cfs.opener)
        cfs._require_quiet(INITIAL_QUIET)
        try:
            for frame, expected in zip((ONLINE, VERSION), cfs.expected_identity):
                cfs._query(frame, lambda value: value == expected)
        except CfsError as error:
            raise CfsError("The pinned CFS identity did not reconcile during the rewind check") from error
        inlet, hub = [cfs._query(frame, lambda value: len(value) == 1 and value[0] <= 0x0f)[0]
                      for frame in (INLET, CONNECTIONS)]
        buffer = cfs._query(BUFFER, lambda value: len(value) == 1 and value[0] <= 2)[0]
        first = Driver._decode_wheel(cfs._query(WHEEL, lambda value: len(value) == 4))
        low = high = first
        start = previous = cfs.clock.now()
        while previous - start < QUIET_SECONDS:
            unchanged()
            cfs.clock.sleep(POLL_SECONDS)
            position = Driver._decode_wheel(cfs._query(WHEEL, lambda value: len(value) == 4))
            sampled = cfs.clock.now()
            if sampled - previous > MAX_SAMPLE_GAP:
                raise CfsError("Gap in the rewind baseline wheel readings")
            low, high = min(low, position), max(high, position)
            previous = sampled
        unchanged()
        return {"pc14_present": initial_level, "inlet_mask": inlet, "hub_mask": hub, "buffer": buffer,
                "wheel": first, "wheel_span": high - low,
                "slot3_path_present": initial_level and bool(inlet & SLOT3) and hub == SLOT3}
    finally:
        cfs.close()


def verify_parked(cfs, arrival, measurements):
    """Reconcile an acknowledged rewind with fresh reads only after a restart."""
    baseline = measurements["baseline"]
    finish = measurements["finish"]
    if not (measurements["dispatch"]["finish_requested"] is True
            and baseline["hub"] == SLOT3 and baseline["pc14"] is True
            and finish["hub"] == 0 and finish["pc14"] is False and finish["inlet"] & SLOT3
            and baseline["inlet"] == finish["inlet"] and finish["pc14_clear_after_motion_s"] >= 0
            and 0 < finish["reply_seconds"] <= 30.
            and isfinite(baseline["wheel"]) and isfinite(finish["wheel"])
            and finish["wheel_delta"] == finish["wheel"] - baseline["wheel"] > STOPPED_SPAN_MM
            and arrival.level is False):
        raise CfsError("Incomplete slot 3 rewind evidence")
    checkpoint = arrival.checkpoint()
    low = high = finish["wheel"]
    for _ in range(2):
        sample = check_rewind_start(cfs, arrival)
        if (arrival.edges_after(checkpoint) or sample["pc14_present"] is not False
                or sample["hub_mask"] != 0 or sample["inlet_mask"] != finish["inlet"]
                or sample["buffer"] != finish["buffer"]):
            raise CfsError("The parked slot 3 route changed")
        low = min(low, sample["wheel"] - sample["wheel_span"])
        high = max(high, sample["wheel"] + sample["wheel_span"])
        if high - low > STOPPED_SPAN_MM:
            raise CfsError("The parked wheel did not settle")
    return dict(sample, verified_windows=2, total_span_bound=high - low)
