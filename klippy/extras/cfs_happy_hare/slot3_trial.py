# SPDX-License-Identifier: GPL-3.0-only
"""Private, supervised slot 3 operations with the normal MMU dispatcher locked."""

from dataclasses import dataclass
from math import isfinite
from secrets import compare_digest, token_hex
from typing import Callable, Protocol

from .driver import Command, Driver, Feed, Retract, WireProfile
from .protocol import CfsError, Clock, Frame, LinkError, REQUEST, Session, Transport
from .read_first import ADDRESS, INITIAL_QUIET, ONLINE, VERSION
from .slot3_rewind import AttendedRewind, RewindQualification, rewind_from_pc14
from .unit import Calibration, ExternalCfsUnit, Mechanism, Path, Selection


LOAD_STEPS = ("ARRIVAL", "GRIP", "NOZZLE", "CONTINUE", "PRIME", "ROUNDTRIP", "AFTER_PULL")
MMU_STEPS = ("MMU_CYCLE", "AFTER_ARRIVAL")
FLUIDD_STEPS = ("FLUIDD_LOAD", "FLUIDD_UNLOAD")
OPERATIONS = ("UNLOAD", "CYCLE", "REWIND", *LOAD_STEPS)


class TrialTransport(Transport, Protocol):
    def close(self) -> None: ...


@dataclass(frozen=True)
class QualifiedSlot3Backend:
    """Supplied by a qualified supervisor. Checks must not send CFS traffic.

    `safe_to_continue` covers operator supervision, the independent cutoff and
    travel envelope, homing and clearance, and measured extrusion temperature.
    `loaded_path_verified` proves the strand from slot 3 reaches the extruder
    and that the cut-based recovery is appropriate. The mechanism supplies
    the independent motor idle, handoff, grip and clearance evidence.
    """

    clock: Clock
    profile: WireProfile
    calibration: Calibration | None
    mechanism: Mechanism
    open_transport: Callable[[], TrialTransport]
    safe_to_continue: Callable[[], bool]
    loaded_path_verified: Callable[[], bool]
    rewind: RewindQualification | AttendedRewind | None = None


class Slot3Trial:
    def __init__(self, host, identity):
        self.host = host
        self.identity = identity
        self.state = "unavailable"
        self.busy = False
        self.transport_open = False
        self._token = None
        self._rewind_cutoff = None

    def offer(self, operation, backend, deadline):
        following_arrival = (self.state == "complete" and self._operation == "ARRIVAL"
                             and operation == "GRIP" and backend is self._backend)
        # A separate local supervisor and receipt are required for each
        # direction. A failed or cancelled permit can never transition here.
        following_button = (self.state == "complete" and self._operation in FLUIDD_STEPS
                            and operation in FLUIDD_STEPS and self._operation != operation
                            and not self.busy and self._backend is not backend)
        if ((self.state != "unavailable" and not following_arrival and not following_button) or self.identity is None
                or (operation == "GRIP" and not following_arrival)):
            raise CfsError("A slot 3 permit cannot be issued again in this Klippy session")
        # The paired MMU commands have a private, mutex-held entry only.
        if operation not in OPERATIONS + MMU_STEPS + FLUIDD_STEPS:
            raise CfsError("Unknown slot 3 operation")
        if operation in FLUIDD_STEPS and (backend is None or backend is not self.host._fluidd):
            raise CfsError("Fluidd needs its own connected supervisor")
        if operation in LOAD_STEPS + MMU_STEPS and backend is not self.host._attended_load:
            raise CfsError("The load requires the local attended supervisor")
        if operation == "REWIND" and backend.rewind is None:
            raise CfsError("The slot 3 rewind requires qualified PC14-only evidence and an independent cutoff")
        if operation in ("UNLOAD", "CYCLE") and (backend.calibration is None or isinstance(backend.rewind, AttendedRewind)):
            raise CfsError("Only the cold slot 3 rewind is available without toolhead calibration")
        if not isfinite(deadline) or deadline <= backend.clock.now():
            raise CfsError("The slot 3 permit needs a future deadline")
        self._backend = backend
        self._deadline = deadline
        self._operation = operation
        self._token = token_hex(16)
        self.state = "offered"
        return self._token

    def cancel(self):
        if self.state in ("offered", "running") or (self.state == "complete" and self._operation == "ARRIVAL"):
            self._token = None
            self.state = "cancelled"
            self._trip_rewind_cutoff()

    def run(self, operation, token):
        if self.state != "offered":
            raise CfsError("No unused, qualified slot 3 permit is available")
        if self._backend.clock.now() >= self._deadline:
            self._token = None
            self.state = "expired"
            raise CfsError("The slot 3 permit expired")
        if (operation != self._operation or not token.isascii()
                or not compare_digest(token, self._token)):
            raise CfsError("The slot 3 operation or permit does not match")

        # Consume before allowing the opener or any reactor pause to run.
        self._token = None
        self.state = "running"
        self.busy = True
        try:
            self._run_operation()
        except BaseException as error:
            if self.state != "cancelled":
                self.state = "failed"
            try:
                self._trip_rewind_cutoff()
            finally:
                self.host.pause_unknown(str(error))
            raise
        else:
            self.state = "complete"
        finally:
            self.busy = False

    def _arm_rewind_cutoff(self, setup):
        if setup.arm_cutoff() is not True:
            raise CfsError("The independent rewind cutoff did not arm")
        self._rewind_cutoff = setup
        self._check()

    def _trip_rewind_cutoff(self):
        setup, self._rewind_cutoff = self._rewind_cutoff, None
        if setup is not None:
            setup.trip_cutoff()

    def _check(self):
        self._check_deadline()
        if self._backend.safe_to_continue() is not True:
            raise CfsError("Slot 3 supervision or qualified operating conditions were lost")
        self._check_deadline()

    def _check_deadline(self):
        if self.state != "running" or self._backend.clock.now() >= self._deadline:
            raise CfsError("Slot 3 supervision was cancelled or its deadline elapsed")

    def _run_operation(self):
        backend = self._backend
        if self._operation in LOAD_STEPS + MMU_STEPS + FLUIDD_STEPS:
            backend.run(self._operation, self._deadline)
            self._check_deadline()
            return
        self._check()
        tools = [tool for tool, gate in enumerate(self.host.ttg_map) if gate == 2]
        if len(tools) != 1:
            raise CfsError("The trial needs exactly one Happy Hare tool mapped to slot 3")
        tool, = tools
        if self._operation == "REWIND":
            if backend.rewind.arrival_only_verified() is not True:
                raise CfsError("The slot 3 strand at PC14 must be verified clear of the extruder gears")
        else:
            cutter = backend.mechanism.cutter
            if cutter.level is not False:
                raise CfsError("The slot 3 trial needs a released cutter")
            # Query the edge source before changing box mode, parking or cutting.
            if not (callable(getattr(cutter, "checkpoint", None)) and callable(getattr(cutter, "edges_after", None))):
                raise CfsError("The slot 3 trial needs a cutter edge recorder")
            cutter.edges_after(cutter.checkpoint())
        self._check()

        raw = backend.open_transport()
        self.transport_open = True
        try:
            session = Session(backend.clock, ADDRESS, *self.identity, strict=True)
            self._execute_operation(raw, session, tool)
        finally:
            raw.close()
            self.transport_open = False
        self._check()
        if self._operation == "REWIND":
            if not isinstance(backend.rewind, AttendedRewind):
                self._rewind_cutoff.disarm_cutoff()
                self._rewind_cutoff = None
            self.host.commit(Selection(Path.EMPTY, tool, 2))

    def _execute_operation(self, raw, session, tool):
        backend = self._backend
        try:
            transport = _Slot3Wire(raw, self, backend.profile, self._operation)
            if transport.read_until(backend.clock.now() + INITIAL_QUIET) is not None:
                raise LinkError("Unexpected serial bytes before slot 3 identity reconciliation")
            session.reconcile(transport, backend.profile.reply_timeout)
            driver = Driver(session, backend.profile)
            if self._operation == "REWIND":
                rewind_from_pc14(driver, backend.mechanism, backend.clock, backend.rewind, self._arm_rewind_cutoff)
                return

            def execute(action, extrusion, deadline):
                self._check()
                deadline = min(deadline, self._deadline) if deadline is not None else self._deadline
                backend.mechanism.execute(action, extrusion, deadline)
                self._check()

            unit = ExternalCfsUnit(driver, backend.mechanism, self.host, backend.calibration, execute_action=execute)
            if self._operation == "UNLOAD":
                unit.confirm_slot3_loaded(tool, backend.loaded_path_verified)
            else:
                if driver.inlet_mask() & 0x04 == 0 or driver.buffer_state() != 0:
                    raise CfsError("Slot 3 cycle requires a parked strand and neutral buffer")
                unit.confirm_empty()
                unit.load(tool, purge=False, restore=True)
            unit.unload(restore=True)
            self._check()
        finally:
            session.disconnect()


class _Slot3Wire:
    """Reject out-of-scope writes at the supervised transport boundary."""

    def __init__(self, raw, trial, profile, operation):
        self.raw = raw
        self.epoch = raw.epoch
        self.trial = trial

        def wire(function, data=b""):
            return Frame(ADDRESS, REQUEST, function, data).encode()

        self.allowed = {
            ONLINE.encode(), VERSION.encode(),
            wire(Command.FILAMENT_SENSORS, b"\x00"), wire(Command.FILAMENT_SENSORS, b"\x01"),
            wire(Command.BOX_MODE, b"\x00\x01"),
            *(wire(Command.RETRACT, bytes((0x04, stage))) for stage in Retract),
        }
        if operation == "REWIND":
            self.allowed.add(wire(Command.MEASURING_WHEEL, b"\x01"))
            if isinstance(trial._backend.rewind, AttendedRewind):
                self.allowed.add(wire(Command.BUFFER_STATE))
                if trial._backend.rewind.previous_start is not None:
                    self.allowed.remove(wire(Command.RETRACT, b"\x04\x00"))
        else:
            self.allowed.add(wire(Command.PRELOADING, b"\x0f\x00"))
        if operation == "CYCLE":
            self.allowed.update({
                wire(Command.BUFFER_STATE), wire(Command.MEASURING_WHEEL, b"\x01"),
                wire(Command.TIGHTEN, b"\x00"), wire(Command.TIGHTEN, b"\x01"),
                wire(Command.BOX_MODE, b"\x04\x00"), wire(Command.BOX_STATE),
                *(wire(Command.FEED, bytes((0x04, stage, arg)))
                  for stage, arg in zip(Feed, profile.feed_args) if stage is not Feed.FINISH),
            })

    def write(self, wire):
        self.trial._check()
        if wire not in self.allowed:
            raise LinkError("CFS write is outside the supervised slot 3 allowlist")
        self.raw.write(wire)

    def read_until(self, deadline):
        # FINISH can keep the firmware busy for many seconds. Check the local
        # supervisor while awaiting the reply without polling the CFS bus.
        clock = self.trial._backend.clock
        deadline = min(deadline, self.trial._deadline)
        self.trial._check()
        while True:
            data = self.raw.read_until(min(deadline, clock.now() + 0.05))
            self.trial._check()
            if data is not None or clock.now() >= deadline:
                return data
