# SPDX-License-Identifier: GPL-3.0-only
"""One-shot slot 3 reverse observer for offline integration fixtures.

The caller supplies an isolated transport and an independently bounded cutoff.
This module has no device opener or printer command entry point.
"""

from dataclasses import dataclass
from math import isfinite

from klippy.extras.cfs_happy_hare.driver import Command, Driver
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, LinkError, Session
from klippy.extras.cfs_happy_hare.read_first import ADDRESS, INITIAL_QUIET, ONLINE, VERSION


REVERSE = Frame(ADDRESS, 0xFF, Command.CONNECTION_MOTOR, b"\x02")
BRAKE = Frame(ADDRESS, 0xFF, Command.CONNECTION_MOTOR, b"\x00")
INLET = Frame(ADDRESS, 0xFF, Command.FILAMENT_SENSORS, b"\x00")
HUB = Frame(ADDRESS, 0xFF, Command.FILAMENT_SENSORS, b"\x01")
WHEEL = Frame(ADDRESS, 0xFF, Command.MEASURING_WHEEL, b"\x01")
BUFFER = Frame(ADDRESS, 0xFF, Command.BUFFER_STATE)
READS = frozenset(frame.encode() for frame in (ONLINE, VERSION, INLET, HUB, WHEEL, BUFFER))
SLOT_3 = 0x04
DWELL = 1.0


@dataclass(frozen=True)
class PulseLimits:
    drive_seconds: float
    brake_wheel_mm: float
    max_wheel_mm: float
    reply_seconds: float
    settle_seconds: float

    def __post_init__(self):
        values = (self.drive_seconds, self.brake_wheel_mm, self.max_wheel_mm,
                  self.reply_seconds, self.settle_seconds)
        if (not all(isfinite(value) for value in values)
                or not 0 < self.reply_seconds < self.drive_seconds
                or self.reply_seconds > 0.35 or not 0 < self.brake_wheel_mm < self.max_wheel_mm
                or self.settle_seconds <= DWELL):
            raise ValueError("A pulse needs validated time, brake, travel and settling limits")


class Slot3ReversePulse:
    """Observe one slot 3 reverse pulse using an injected, isolated endpoint.

    arm_cutoff must establish the independent hard power limit before returning
    True. cut_power must trip that cutoff on any failed or interrupted pulse.
    interlock checks physical readiness, normal motion lock and PC14 continuity.
    """

    def __init__(self, transport, clock, identity, limits, interlock, arm_cutoff, cut_power):
        self.transport = transport
        self.epoch = transport.epoch
        self.clock = clock
        self.limits = limits
        self.interlock = interlock
        self.arm_cutoff = arm_cutoff
        self.cut_power = cut_power
        self.session = Session(clock, ADDRESS, *identity)
        self.trace = []
        self._used = False
        self._armed = False
        self._reverse_deadline = None
        self._motion = None

    def write(self, wire):
        self._require_interlock()
        if wire == REVERSE.encode() and self._armed and self._motion is None:
            if self.clock.now() >= self._reverse_deadline:
                raise LinkError("Reverse dispatch missed the pulse deadline")
            self._motion = "reverse"
            self._record("reverse_write")
        elif wire == BRAKE.encode() and self._motion == "reverse":
            self._motion = "brake"
            self._record("brake_write")
        elif wire not in READS:
            raise LinkError("Frame outside the slot 3 reverse observation allowlist")
        self.transport.write(wire)

    def read_until(self, deadline):
        return self.transport.read_until(deadline)

    def run(self):
        if self._used:
            raise CfsError("The slot 3 pulse is single-use")
        self._used = True
        try:
            self._require_interlock()
            if self.read_until(self.clock.now() + INITIAL_QUIET) is not None:
                raise LinkError("CFS bus was not quiet before the reverse observation")
            self.session.reconcile(self, self.limits.reply_seconds)
            inlet_before = self._mask(INLET)
            if (inlet_before & SLOT_3 == 0 or self._mask(HUB) != SLOT_3
                    or self._request(BUFFER) != b"\x00"):
                raise CfsError("Slot 3 is not the single occupied hub path with a neutral buffer")
            origin = self._wheel()
            if self._wheel() != origin:
                raise CfsError("The filament wheel is already moving")

            self._armed = self.arm_cutoff() is True
            if not self._armed:
                raise CfsError("The independent CFS cutoff is unavailable")
            self._reverse_deadline = self.clock.now() + self.limits.drive_seconds
            self._command(REVERSE, deadline=self._reverse_deadline)
            hub = SLOT_3
            position = origin
            while self.clock.now() + self.limits.reply_seconds < self._reverse_deadline:
                position = self._observe_wheel(origin, position)
                if position - origin >= self.limits.brake_wheel_mm:
                    break
                if self.clock.now() + self.limits.reply_seconds < self._reverse_deadline:
                    hub = self._observe_hub(hub)
                    if hub == 0:
                        break
                # Keep polling load bounded even with instantaneous serial replies.
                self.clock.sleep(min(0.02, max(0, self._reverse_deadline - self.clock.now())))

            self._command(BRAKE)
            final_deadline = self.clock.now() + self.limits.settle_seconds
            settled_since = None
            previous_time = None
            while self.clock.now() < final_deadline:
                current = self._observe_wheel(origin, position, deadline=final_deadline)
                sampled = self.clock.now()
                if previous_time is not None and sampled - previous_time > 0.35:
                    raise CfsError("Gap in post-brake wheel observations")
                if settled_since is None or current != position:
                    settled_since = sampled
                position, previous_time = current, sampled
                hub = self._observe_hub(hub, deadline=final_deadline)
                if sampled - settled_since >= DWELL:
                    if position <= origin:
                        raise CfsError("No measurable reverse filament travel")
                    if self._mask(INLET, deadline=final_deadline) != inlet_before:
                        raise CfsError("An inlet changed during the reverse observation")
                    buffer = self._request(BUFFER, deadline=final_deadline)
                    if buffer not in (b"\x00", b"\x01", b"\x02"):
                        raise CfsError("Invalid final buffer state")
                    if (self._observe_wheel(origin, position, deadline=final_deadline) != position
                            or self.clock.now() - sampled > 0.35):
                        raise CfsError("Filament stillness was lost during final checks")
                    self._require_interlock()
                    return {"reverse_wheel_mm": position - origin, "wheel_settled": True,
                            "hub_clear": hub == 0, "inlet_mask": inlet_before,
                            "buffer_state": buffer[0], "spool_takeup": "review operator observation"}
                self.clock.sleep(min(0.1, max(0, final_deadline - self.clock.now())))
            raise CfsError("The filament wheel did not settle before the deadline")
        except BaseException:
            if self._armed:
                self.cut_power()
            raise
        finally:
            self.session.disconnect()
            self.transport.close()

    def _require_interlock(self):
        if self.interlock() is not True:
            raise CfsError("The slot 3 reverse interlock is unavailable")

    def _request(self, frame, *, deadline=None):
        timeout = self.limits.reply_seconds
        if deadline is not None:
            timeout = min(timeout, deadline - self.clock.now())
            if timeout <= 0:
                raise CfsError("Slot 3 reverse observation deadline elapsed")
        return self.session.request(frame.function, frame.data, timeout)

    def _command(self, frame, *, deadline=None):
        if self._request(frame, deadline=deadline):
            raise CfsError("Unexpected hub command reply payload")
        self._record("reverse_reply" if frame == REVERSE else "brake_reply")

    def _mask(self, frame, *, deadline=None):
        raw = self._request(frame, deadline=deadline)
        if len(raw) != 1 or raw[0] > 0x0F:
            raise CfsError("Invalid CFS filament sensor mask")
        return raw[0]

    def _wheel(self, *, deadline=None):
        raw = self._request(WHEEL, deadline=deadline)
        self._record("wheel_reply", raw=raw.hex())
        position = Driver._decode_wheel(raw)
        self.trace[-1]["wheel_mm"] = position
        return position

    def _observe_wheel(self, origin, previous, *, deadline=None):
        position = self._wheel(deadline=deadline)
        if position < previous:
            raise CfsError("Forward filament movement during the reverse observation")
        if position - origin >= self.limits.max_wheel_mm:
            raise CfsError("Slot 3 reached its absolute observed travel cap")
        return position

    def _observe_hub(self, previous, *, deadline=None):
        mask = self._mask(HUB, deadline=deadline)
        self._record("hub_mask", value=mask)
        if mask not in (0, SLOT_3) or (previous == 0 and mask != 0):
            raise CfsError("Unexpected CFS hub path during the reverse observation")
        return mask

    def _record(self, event, **fields):
        self.trace.append({"event": event, "time": self.clock.now(), **fields})
