# SPDX-License-Identifier: GPL-3.0-only
"""Klippy-owned CFS hardware binding for the reader and a supervised trial."""

from itertools import count
from math import isfinite
from typing import Protocol

from .arrival_watch import ToolheadArrivalWatch
from .driver import Driver
from .protocol import CfsError, LinkError, Session
from .read_first import ADDRESS, INITIAL_QUIET, MOTION_LOCKED, ReadFirstCfs, SerialIO
from .slot3_trial import QualifiedSlot3Backend
from .toolhead_config import ConfiguredSwitch, ToolheadConfig
from .unit import Action, Boundary, ExternalCfsUnit, Extrusion


class LiveEvidence(Protocol):
    """Independent observations supplied by the qualified hardware supervisor."""

    def safe_to_continue(self) -> bool: ...
    def loaded_path_verified(self) -> bool: ...
    def motion_idle(self) -> bool: ...
    def shared_path_clear(self) -> bool: ...
    def handoff_ready(self, boundary: Boundary) -> bool: ...
    def grip_checkpoint(self) -> int: ...
    def grip_confirmed_after(self, checkpoint: int) -> bool: ...


class KlippyHardwareBackend(ReadFirstCfs):
    """Owns the real reader and the staged toolhead adapter for a pinned unit."""

    def __init__(self, host, clock, unit):
        super().__init__(host, clock, unit.path, unit.expected_identity)
        self.layout = unit.toolhead
        self.inputs = unit.inputs
        self.legacy_inputs = unit.legacy_inputs
        self.toolhead_adapter = None
        self.motion_transport = None

    def connect_toolhead(self, printer):
        if "toolhead_runout_pin" in self.legacy_inputs:
            name = self.legacy_inputs["toolhead_runout_pin"].split(maxsplit=1)[1]
            self.inputs["toolhead_runout_pin"] = ToolheadArrivalWatch(printer, name)
        if "cutter_pin" in self.legacy_inputs:
            button = printer.lookup_object(self.legacy_inputs["cutter_pin"])
            self.inputs["cutter_pin"] = CutterButtonLevel(button, self.clock)
        self.toolhead_adapter = KlippyToolhead(printer.lookup_object("toolhead"), self.clock, self.layout, self.inputs,
                                              permit_motion=lambda: False)

    def change_tool(self, *_args, **_kwargs):
        raise CfsError(MOTION_LOCKED)

    def slot3_provider(self, trial, profile, calibration, evidence: LiveEvidence, *, rewind=None,
                       xy_speed=None, z_speed=None):
        """Bind a qualified supervisor to this printer's port and toolhead."""
        if self.toolhead_adapter is None or self.state == "stopped" or "toolhead_runout_pin" not in self.inputs:
            raise CfsError("The connected CFS backend needs a live toolhead arrival switch")

        def permitted():
            return trial.state == "running" and evidence.safe_to_continue() is True

        def open_transport():
            if not permitted() or self.transport is not None or self.state == "reading":
                raise CfsError("The slot 3 trial cannot open the pinned CFS adapter")
            return MotionSerial(self.path, self.clock, self.opener, permitted)

        mechanism = KlippyMechanism(self.toolhead_adapter.toolhead, self.clock, self.layout, self.inputs,
                                   permit_motion=permitted, xy_speed=xy_speed, z_speed=z_speed, evidence=evidence)
        return QualifiedSlot3Backend(self.clock, profile, calibration, mechanism, open_transport,
                                     evidence.safe_to_continue, evidence.loaded_path_verified, rewind)

    def motion_unit(self, profile, calibration, evidence: LiveEvidence, *, xy_speed, z_speed, purge):
        """Build the normal multi-gate unit. Opening and recovery remain explicit."""
        if self.toolhead_adapter is None or not {"toolhead_runout_pin", "cutter_pin"} <= self.inputs.keys():
            raise CfsError("Normal CFS motion needs live arrival and cutter switches")
        cutter = self.inputs["cutter_pin"]
        if not callable(getattr(cutter, "edges_after", None)) or not callable(getattr(cutter, "checkpoint", None)):
            raise CfsError("Normal CFS motion needs a cutter edge recorder")
        cutter.edges_after(cutter.checkpoint())
        if cutter.level is not False or evidence.safe_to_continue() is not True:
            raise CfsError("Normal CFS motion needs a released cutter and qualified operating conditions")
        if any(point is None for point in (self.layout.cut_start_position, self.layout.cut_position,
                                           self.layout.purge_position)):
            raise CfsError("Normal CFS motion needs cut approach, cut and purge positions")
        if not isinstance(purge, Extrusion) or purge.mm <= 0 or not all(
                isinstance(speed, (int, float)) and isfinite(speed) and speed > 0 for speed in (xy_speed, z_speed)):
            raise CfsError("Normal CFS motion needs calibrated travel speeds and purge extrusion")
        session = Session(self.clock, ADDRESS, *self.expected_identity)
        mechanism = KlippyMechanism(
            self.toolhead_adapter.toolhead, self.clock, self.layout, self.inputs, xy_speed=xy_speed, z_speed=z_speed,
            permit_motion=lambda: session.ready and self.motion_transport is not None and evidence.safe_to_continue() is True,
            purge=purge, evidence=evidence,
        )
        return ExternalCfsUnit(Driver(session, profile), mechanism, self.host, calibration)

    def reconcile_motion(self, unit, evidence: LiveEvidence):
        if self.motion_transport is not None or self.transport is not None or self.state in ("stopped", "reading"):
            raise CfsError("Normal CFS motion requires an isolated, idle adapter")
        if evidence.safe_to_continue() is not True:
            raise CfsError("Qualified CFS operating conditions are unavailable")
        self.motion_transport = MotionSerial(self.path, self.clock, self.opener, evidence.safe_to_continue)
        if self.motion_transport.read_until(self.clock.now() + INITIAL_QUIET) is not None:
            raise LinkError("Unexpected serial bytes before CFS motion identity reconciliation")
        unit.reconnect(self.motion_transport)

    def close_motion(self):
        if self.motion_transport is not None:
            self.motion_transport.close()
            self.motion_transport = None

    def stop(self, *args):
        if self.toolhead_adapter is not None:
            self.toolhead_adapter.discard_saved_position()
        try:
            self.close_motion()
        finally:
            super().stop(*args)


class CutterButtonLevel:
    """Expose an existing cutter button's level for locked diagnostics."""

    def __init__(self, button, clock):
        self.button = button
        self.clock = clock

    @property
    def level(self):
        state = self.button.get_status(self.clock.now())["state"]
        return {"PRESSED": True, "RELEASED": False}.get(state)


class KlippyToolhead:
    """Translate guarded toolhead actions using Klippy's machine coordinates.

    Ordinary commands keep the diagnostic adapter disarmed. The supervised
    adapter checks its live permit before each movement.
    """

    def __init__(self, toolhead, clock, layout: ToolheadConfig, inputs, *, permit_motion,
                 xy_speed=None, z_speed=None, purge: Extrusion | None = None):
        self.toolhead = toolhead
        self.clock = clock
        self.layout = layout
        self.filament = inputs.get("toolhead_runout_pin") or ConfiguredSwitch()
        self.cutter = inputs.get("cutter_pin") or ConfiguredSwitch()
        self.bypass = inputs.get("bypass_runout_pin")
        self.permit_motion = permit_motion
        self.xy_speed = xy_speed
        self.z_speed = z_speed
        self.purge = purge
        self._saved = None

    def discard_saved_position(self):
        self._saved = None

    def _bucket_position(self, deadline):
        self._require_permit(deadline)
        status = self.toolhead.get_status(self.clock.now())
        if not set("xyz").issubset(status["homed_axes"]):
            raise CfsError("Home X, Y and Z before K1 purge bucket travel")
        xyz = tuple(self.toolhead.get_position()[:3])
        self.layout.require_bucket_route(status, xyz)
        if not all(lo <= v <= hi for lo, v, hi in zip(status["axis_minimum"], xyz, status["axis_maximum"])):
            raise CfsError("K1 toolhead position is outside the homed axis limits")
        return xyz

    def _require_parked(self, deadline):
        x, y, z = self._bucket_position(deadline)
        target = self.layout.purge_position
        minimum_z = target[2] if len(target) == 3 else self.layout.clearance_z
        if (x, y) != target[:2] or z < self.layout.clearance_z or z < minimum_z:
            raise CfsError("K1 extrusion requires parking at the purge bucket")

    def park_for_load(self, deadline):
        """Reach the bucket before feed or post-cut retract, even when purge is skipped."""
        if self.layout.k1_purge_bucket:
            self._bucket_position(deadline)
            self._move_to(self.layout.purge_position, deadline)
            self._require_parked(deadline)

    def leave_purge(self, deadline):
        """Release the K1 hopper at clearance height before any return travel."""
        if not self.layout.k1_purge_bucket:
            return
        x, y, z = self._bucket_position(deadline)
        if y <= self.layout.safe_y:
            return
        clear = (x, self.layout.safe_y, max(z, self.layout.clearance_z))
        self._move_to(clear, deadline)
        if self._bucket_position(deadline) != clear:
            raise CfsError("K1 toolhead did not clear the purge bucket")
        # AFC_CFS_LEAVE_PURGE waits one second after the completed Y move
        # for the spring-loaded hopper to return before the bed can rise.
        self.clock.sleep(1.0)
        if self._bucket_position(deadline) != clear:
            raise CfsError("K1 toolhead moved during hopper settling")

    def execute(self, action, extrusion, deadline):
        self._require_permit(deadline)
        if action is Action.PARK:
            if self._saved is not None:
                raise CfsError("Discard or restore the previous CFS toolhead position first")
            original = tuple(self.toolhead.get_position()[:3])
            self._move_to(original[:2], deadline)
            self._saved = original
        elif action is Action.RESTORE:
            if self._saved is None:
                raise CfsError("No CFS toolhead position is saved")
            saved = self._saved
            # Service positions may not be used as a destination below clearance.
            for target in (self.layout.cut_start_position, self.layout.cut_position, self.layout.purge_position):
                if target is not None and saved[:2] == target[:2] and saved[2] < self.layout.clearance_z:
                    raise CfsError("Saved position is below CFS clearance at a service point")
            if self.layout.k1_purge_bucket:
                self._bucket_position(deadline)
                if saved[1] > self.layout.safe_y and saved[2] < self.layout.clearance_z:
                    raise CfsError("Cannot restore below safe_z inside the rear CFS service area")
                self.leave_purge(deadline)
            self._move_to(saved, deadline, restore=True)
            self.discard_saved_position()
        elif action in (Action.CUT_ADVANCE, Action.CUT_WITHDRAW):
            if self.cutter.level is not False and action is Action.CUT_ADVANCE:
                raise CfsError("CFS cutter must indicate released before advance")
            if self.layout.cut_start_position is None or self.layout.cut_position is None:
                raise CfsError("The positional cutter requires a configured approach and stroke endpoint")
            if action is Action.CUT_ADVANCE:
                self._move_to(self.layout.cut_start_position, deadline)
                if self.cutter.level is not False:
                    raise CfsError("CFS cutter did not remain released at the approach point")
                self._move_to(self.layout.cut_position, deadline, direct_xy=True)
            else:
                self._move_to(self.layout.cut_start_position, deadline, direct_xy=True)
        elif action is Action.PURGE:
            if self.layout.purge_position is None:
                raise CfsError("Configure the CFS purge position")
            self._require_extrusion(self.purge, forward=True)
            if not self.layout.k1_purge_bucket:
                self._move_to(self.layout.purge_position, deadline)
            self._extrude(self.purge, deadline, forward=True)
        elif action in (Action.CAPTURE_FIRST, Action.CAPTURE_SECOND, Action.RELEASE):
            self._extrude(extrusion, deadline, forward=action is not Action.RELEASE)
        else:
            raise CfsError(f"Unsupported Klippy CFS action {action}")

    def _require_permit(self, deadline):
        if self.permit_motion() is not True:
            raise CfsError(MOTION_LOCKED)
        if deadline is not None and self.clock.now() >= deadline:
            raise CfsError("CFS toolhead action deadline elapsed")

    def _move_to(self, point, deadline, *, restore=False, direct_xy=False):
        self._require_permit(deadline)
        if not all(isinstance(speed, (int, float)) and isfinite(speed) and speed > 0
                   for speed in (self.xy_speed, self.z_speed)):
            raise CfsError("Klippy CFS needs calibrated XY and Z speeds")
        self.layout.move_to_point(self.toolhead, self.clock.now(), point, xy_speed=self.xy_speed,
                                  z_speed=self.z_speed, restore=restore, direct_xy=direct_xy,
                                  before_move=lambda: self._require_permit(deadline))
        self._require_permit(deadline)

    def _require_extrusion(self, extrusion, *, forward):
        if not isinstance(extrusion, Extrusion) or (extrusion.mm > 0) is not forward:
            raise CfsError("CFS extrusion distance and direction must be calibrated")
        if self.toolhead.get_extruder().get_heater().can_extrude is not True:
            raise CfsError("Klippy extruder is below its minimum extrusion temperature")

    def _extrude(self, extrusion, deadline, *, forward):
        self._require_permit(deadline)
        self._require_extrusion(extrusion, forward=forward)
        if forward and self.layout.k1_purge_bucket:
            self._require_parked(deadline)
        # The pinned K1 toolhead exposes one E axis following XYZ.
        position = self.toolhead.get_position()
        if len(position) != 4 or not isfinite(position[3] + extrusion.mm):
            raise CfsError("Klippy CFS requires a single finite extrusion axis")
        self.toolhead.manual_move([None, None, None, position[3] + extrusion.mm], extrusion.speed)
        self.toolhead.wait_moves()
        self._require_permit(deadline)


class KlippyMechanism(KlippyToolhead):
    def __init__(self, toolhead, clock, layout, inputs, *, permit_motion, xy_speed, z_speed, evidence, purge=None):
        super().__init__(toolhead, clock, layout, inputs, permit_motion=permit_motion,
                         xy_speed=xy_speed, z_speed=z_speed, purge=purge)
        self.evidence = evidence

    def motion_idle(self):
        return self.evidence.motion_idle()

    def shared_path_clear(self):
        return self.evidence.shared_path_clear()

    def handoff_ready(self, boundary):
        return self.evidence.handoff_ready(boundary)

    def grip_checkpoint(self):
        return self.evidence.grip_checkpoint()

    def grip_confirmed_after(self, checkpoint):
        return self.evidence.grip_confirmed_after(checkpoint)


class MotionSerial(SerialIO):
    """One stream for the qualified driver, with the interlock checked during I/O."""

    _epochs = count()

    def __init__(self, path, clock, opener, permitted):
        self.epoch = next(self._epochs)
        self.permitted = permitted
        super().__init__(path, clock, opener)

    def write(self, data):
        self._require_permit()
        super().write(data)

    def read_until(self, deadline):
        self._require_permit()
        while True:
            data = super().read_until(min(deadline, self.clock.now() + 0.05))
            self._require_permit()
            if data is not None or self.clock.now() >= deadline:
                return data

    def _require_permit(self):
        if self.permitted() is not True:
            raise LinkError("Qualified CFS operating conditions were lost")
