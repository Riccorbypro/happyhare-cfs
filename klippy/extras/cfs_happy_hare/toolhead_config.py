# SPDX-License-Identifier: GPL-3.0-only
"""User-owned pin assignments and guarded travel to CFS toolhead positions."""

from collections import deque
from dataclasses import dataclass
from math import isfinite

from .protocol import CfsError
from .unit import Action


K1_MINIMUM_SAFE_Z = 40.0
PIN_OPTIONS = ("toolhead_runout_pin", "cutter_pin", "bypass_runout_pin")
POSITION_OPTIONS = ("cut_start_position", "cut_position", "purge_position")


@dataclass(frozen=True)
class ToolheadConfig:
    toolhead_runout_pin: str | None
    cutter_pin: str | None
    bypass_runout_pin: str | None
    cut_start_position: tuple | None
    cut_position: tuple | None
    purge_position: tuple | None
    safe_z: float | None
    safe_y: float | None
    k1_purge_bucket: bool

    @classmethod
    def read(cls, config):
        pins = []
        for option in PIN_OPTIONS:
            value = config.get(option, None)
            if value is not None and (not value.strip() or value.strip().startswith("REPLACE_")):
                raise config.error(f"Set {option} to a Klipper pin with the correct polarity")
            pins.append(value.strip() if value is not None else None)

        positions = []
        for option in POSITION_OPTIONS:
            position = config.getfloatlist(option, None)
            if position is not None and (len(position) not in (2, 3) or not all(map(isfinite, position))):
                raise config.error(f"{option} requires finite X,Y or X,Y,Z coordinates")
            positions.append(tuple(position) if position is not None else None)

        bucket = config.getboolean("k1_purge_bucket", False)
        minimum = K1_MINIMUM_SAFE_Z if bucket else None
        safe_z = config.getfloat("safe_z", minimum)
        if safe_z is not None and (not isfinite(safe_z) or (bucket and safe_z < K1_MINIMUM_SAFE_Z)):
            raise config.error("safe_z must be finite and at least 40 mm for the K1 purge bucket")
        safe_y = config.getfloat("safe_y", None)
        if safe_y is not None and not isfinite(safe_y):
            raise config.error("safe_y must be a finite machine Y coordinate")
        if any(position is not None for position in positions):
            if safe_z is None or pins[0] is None:
                raise config.error("CFS positions require safe_z and toolhead_runout_pin")
            for option, position in zip(POSITION_OPTIONS, positions):
                if position is not None and len(position) == 3 and position[2] < safe_z:
                    raise config.error(f"{option} Z is below safe_z")
        cut_start, cut, _ = positions
        if cut_start is not None and (cut is None or cut_start[:2] == cut[:2]):
            raise config.error("cut_start_position requires a distinct cut_position in XY")
        return cls(*pins, *positions, safe_z, safe_y, bucket)

    def register_inputs(self, config, *, reused=()):
        pins = {name: getattr(self, name) for name in PIN_OPTIONS
                if name not in reused and getattr(self, name) is not None}
        if not pins:
            return {}
        printer = config.get_printer()
        buttons = printer.load_object(config, "buttons")
        inputs = {}
        for name, pin in pins.items():
            switch = inputs[name] = ConfiguredSwitch()
            buttons.register_buttons([pin], switch.observe)
            for event in ("klippy:disconnect", "klippy:shutdown", "gcode:request_restart"):
                printer.register_event_handler(event, switch.disconnect)
        return inputs

    def move_to(self, toolhead, eventtime, target, *, xy_speed, z_speed, direct_xy=False):
        """Move to a configured point using pinned Klippy machine coordinates."""
        if target not in POSITION_OPTIONS:
            raise CfsError("Unknown CFS toolhead position")
        point = getattr(self, target)
        if point is None:
            raise CfsError(f"Configure safe_z and {target} before moving the toolhead")
        self.move_to_point(toolhead, eventtime, point, xy_speed=xy_speed, z_speed=z_speed, direct_xy=direct_xy)

    def require_bucket_route(self, status):
        """Validate both approach and escape before entering the K1 service strip."""
        if self.safe_z is None or not isfinite(self.safe_z) or self.safe_z < K1_MINIMUM_SAFE_Z:
            raise CfsError("K1 purge bucket requires safe_z of at least 40 mm")
        if self.safe_y is None or not isfinite(self.safe_y) or self.purge_position is None:
            raise CfsError("K1 purge bucket requires safe_y and purge_position")
        if self.safe_y >= self.purge_position[1]:
            raise CfsError("K1 safe_y must be in front of the purge position")
        lower, upper = status["axis_minimum"], status["axis_maximum"]
        if (not lower[1] <= self.safe_y <= upper[1] or not lower[2] <= self.safe_z <= upper[2]
                or not all(lo <= v <= hi for lo, v, hi in zip(lower, self.purge_position, upper))):
            raise CfsError("K1 purge bucket route is outside the homed axis limits")

    def move_to_point(self, toolhead, eventtime, point, *, xy_speed, z_speed,
                      restore=False, direct_xy=False, before_move=None):
        if self.safe_z is None:
            raise CfsError("Set safe_z before moving the CFS toolhead")
        status = toolhead.get_status(eventtime)
        if not set("xyz").issubset(status["homed_axes"]):
            raise CfsError("Home X, Y and Z before CFS toolhead travel")
        if self.k1_purge_bucket:
            self.require_bucket_route(status)
        x, y, current_z = toolhead.get_position()[:3]
        target_z = point[2] if len(point) == 3 else max(current_z, self.safe_z)
        if target_z < self.safe_z and not restore:
            raise CfsError("A CFS service position is below safe_z")
        target_x, target_y = point[:2]
        if restore and target_z < self.safe_z and self.safe_y is not None and target_y > self.safe_y:
            raise CfsError("Leave the rear CFS service area before restoring below safe_z")
        crossing_z = max(current_z, target_z, self.safe_z)
        if self.k1_purge_bucket and not restore:
            # An explicit K1 service Z is a minimum, never a command to
            # bring the bed up under the chute or an already taller print.
            target_z = crossing_z
        lower, upper = status["axis_minimum"], status["axis_maximum"]
        xy_path = []
        if (not direct_xy and self.safe_y is not None and x != target_x
                and (max(y, target_y) > self.safe_y or (self.k1_purge_bucket and y == self.safe_y))):
            crossing_y = min(y, self.safe_y)
            if crossing_y != y:
                xy_path.append((x, crossing_y))
            if crossing_y != target_y:
                xy_path.append((target_x, crossing_y))
        if (x, y) != (target_x, target_y):
            xy_path.append((target_x, target_y))
        for position in ((x, y, current_z), (x, y, crossing_z),
                         *((px, py, crossing_z) for px, py in xy_path), (target_x, target_y, target_z)):
            if not all(isfinite(value) and lo <= value <= hi for value, lo, hi in zip(position, lower, upper)):
                raise CfsError("CFS target or clearance is outside the homed axis limits")
        if not all(isfinite(speed) and speed > 0 for speed in (xy_speed, z_speed)):
            raise CfsError("CFS toolhead travel speeds must be finite and positive")
        def move(coordinates, speed):
            if before_move is not None:
                before_move()
            if self.k1_purge_bucket and not set("xyz").issubset(toolhead.get_status(eventtime)["homed_axes"]):
                raise CfsError("Home X, Y and Z before CFS toolhead travel")
            toolhead.manual_move(coordinates, speed)
        if crossing_z > current_z:
            move([None, None, crossing_z], z_speed)
            if self.k1_purge_bucket and xy_path:
                toolhead.wait_moves()
        for path_x, path_y in xy_path:
            move([path_x, path_y, None], xy_speed)
        if target_z != crossing_z:
            if self.k1_purge_bucket and xy_path:
                toolhead.wait_moves()
            move([None, None, target_z], z_speed)
        toolhead.wait_moves()

    def bind_actions(self, toolhead, clock, execute, *, xy_speed, z_speed):
        """Use these positions at the external unit's guarded action boundaries."""
        if not all(isinstance(speed, (int, float)) and isfinite(speed) and speed > 0
                   for speed in (xy_speed, z_speed)):
            raise CfsError("The motion backend must supply finite XY and Z travel speeds")

        def place(target, deadline, *, direct_xy=False):
            if deadline is not None and clock() >= deadline:
                raise CfsError(f"Toolhead deadline elapsed before moving to {target}")
            self.move_to(toolhead, clock(), target, xy_speed=xy_speed, z_speed=z_speed, direct_xy=direct_xy)

        def run(action, extrusion, deadline):
            if action is Action.CUT_ADVANCE and self.cut_position is not None:
                if self.cut_start_position is not None:
                    place("cut_start_position", deadline)
                    place("cut_position", deadline, direct_xy=True)
                    return
                place("cut_position", deadline)
            elif action is Action.CUT_WITHDRAW and self.cut_start_position is not None:
                place("cut_start_position", deadline, direct_xy=True)
                return
            elif action is Action.PURGE and self.purge_position is not None:
                place("purge_position", deadline)
            execute(action, extrusion, deadline)

        return run


class ConfiguredSwitch:
    def __init__(self):
        self.level = None
        self._edges = deque(maxlen=32)
        self._count = 0
        self._connected = True

    def observe(self, eventtime, state):
        if self._connected and self.level is not bool(state):
            self.level = bool(state)
            self._edges.append((eventtime, self.level))
            self._count += 1

    def checkpoint(self):
        return self._count

    def edges_after(self, checkpoint):
        first = self._count - len(self._edges)
        if not self._connected or not first <= checkpoint <= self._count:
            raise CfsError("Configured CFS switch edge history is unavailable")
        return tuple(self._edges)[checkpoint - first:]

    def disconnect(self, *_args):
        self._connected = False
        self.level = None
