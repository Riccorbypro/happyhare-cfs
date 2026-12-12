# SPDX-License-Identifier: GPL-3.0-only
"""Original four-slot CFS command candidates for offline simulation."""

from dataclasses import dataclass
from enum import IntEnum
from math import isfinite
from struct import unpack

from .protocol import CfsError, Session, slot_mask


class Command(IntEnum):
    BOX_MODE = 0x04
    BUFFER_STATE = 0x05
    CONNECTION_MOTOR = 0x07
    FILAMENT_SENSORS = 0x08
    BOX_STATE = 0x0A
    PRELOADING = 0x0D
    MEASURING_WHEEL = 0x0E
    TIGHTEN = 0x0F
    FEED = 0x10
    RETRACT = 0x11


class Feed(IntEnum):
    START = 0
    PREPARE = 4
    ADVANCE = 5
    CAPTURE = 6
    FINISH = 7


class Retract(IntEnum):
    START = 0
    FINISH = 1


@dataclass(frozen=True)
class WireProfile:
    reply_timeout: float
    motor_timeout: float
    feed_args: tuple[int, int, int, int, int]  # In Feed declaration order.
    feed_start_timeout: float | None = None

    def __post_init__(self):
        if any(not isfinite(t) or t <= 0 for t in (self.reply_timeout, self.motor_timeout)):
            raise ValueError("Reply and motor deadlines must be positive and finite")
        if self.feed_start_timeout is not None and (
                not isfinite(self.feed_start_timeout) or self.feed_start_timeout <= 0):
            raise ValueError("Feed START deadline must be positive and finite")
        if len(self.feed_args) != len(Feed) or any(
            type(arg) is not int or not 0 <= arg <= 255 for arg in self.feed_args
        ):
            raise ValueError("A byte argument is required for every feed stage")


class Driver:
    def __init__(self, session: Session, profile: WireProfile):
        self.session = session
        self.profile = profile

    def _request(self, command, data=b"", *, motor=False, deadline=None):
        timeout = self.profile.motor_timeout if motor else self.profile.reply_timeout
        if (command == Command.FEED and len(data) > 1 and data[1] == Feed.START
                and self.profile.feed_start_timeout is not None):
            timeout = self.profile.feed_start_timeout
        if deadline is not None:
            timeout = min(timeout, deadline - self.session.clock.now())
            if timeout <= 0:
                raise CfsError(f"Deadline elapsed before {command.name}")
        return self.session.request(command, data, timeout)

    def disable_preloading(self):
        self._request(Command.PRELOADING, b"\x0f\x00")

    def idle(self):
        if self._request(Command.BOX_MODE, b"\x00\x01"):
            raise CfsError("Unexpected CFS idle reply payload")

    def enable_print(self, gate):
        self._request(Command.BOX_MODE, bytes((slot_mask(gate), 0)))

    def verify_print(self, gate):
        status = self._request(Command.BOX_STATE)
        if len(status) < 4 or status[3] != 0x02 or self.connection_mask() != slot_mask(gate):
            raise CfsError("CFS print mode or active slot was not confirmed")

    def _sensor_mask(self, bank):
        result = self._request(Command.FILAMENT_SENSORS, bank)
        if len(result) != 1 or result[0] > 0x0F:
            raise CfsError("Invalid CFS filament sensor mask")
        return result[0]

    def inlet_mask(self):
        return self._sensor_mask(b"\x00")

    def connection_mask(self):
        return self._sensor_mask(b"\x01")

    def buffer_state(self):
        result = self._request(Command.BUFFER_STATE)
        if len(result) != 1 or result[0] > 2:
            raise CfsError("Invalid CFS buffer state")
        return result[0]

    def wheel_position(self):
        return self._decode_wheel(self._request(Command.MEASURING_WHEEL, b"\x01"))

    def stop_connection_motor(self):
        self._request(Command.CONNECTION_MOTOR, b"\x00")

    def tighten(self, enabled):
        self._request(Command.TIGHTEN, bytes((int(enabled),)))

    def feed(self, gate, stage: Feed, deadline=None):
        arg = self.profile.feed_args[list(Feed).index(stage)]
        result = self._request(
            Command.FEED, bytes((slot_mask(gate), stage, arg)),
            motor=stage != Feed.ADVANCE, deadline=deadline,
        )
        if stage == Feed.ADVANCE:
            return self._decode_wheel(result)
        return None

    @staticmethod
    def _decode_wheel(result):
        if len(result) != 4:
            raise CfsError("Missing CFS wheel reading")
        wheel, = unpack(">f", result)
        if not isfinite(wheel):
            raise CfsError("Nonfinite CFS wheel reading")
        return wheel

    def retract(self, gate, stage: Retract, deadline=None):
        return self._request(Command.RETRACT, bytes((slot_mask(gate), stage)), motor=True, deadline=deadline)
