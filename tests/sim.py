# SPDX-License-Identifier: GPL-3.0-only
"""Deterministic Johnny-profile simulation. All identity and motion values are synthetic."""

from collections import deque
from dataclasses import dataclass, field
from heapq import heappop, heappush
from itertools import count
from struct import pack

from klippy.extras.cfs_happy_hare.driver import Command, Driver, WireProfile
from klippy.extras.cfs_happy_hare.protocol import Frame, FrameParser, Session
from klippy.extras.cfs_happy_hare.unit import (
    Action, Boundary, Calibration, ExternalCfsUnit, Extrusion, Path, Selection,
)

UID = b"offline-box-uid"
VERSION_SERIAL = b"113;SYNTHETIC"
PROFILE = WireProfile(0.2, 0.4, (0, 0, 0, 0, 2))
CALIBRATION = Calibration(
    feed_timeout=1.0, poll_interval=0.05, wheel_stall_timeout=0.21, wheel_progress_mm=0.5,
    cutter_trigger_timeout=0.2, cutter_release_timeout=0.2, cutter_release_stable=0.06,
    capture_first=Extrusion(2.0, 1.0), capture_second=Extrusion(1.0, 0.5),
    release=Extrusion(-1.5, 1.0), stage_settle=0.01,
)


class SimClock:
    def __init__(self):
        self.time = 0.0
        self.events = []
        self.order = count()

    def now(self):
        return self.time

    def schedule(self, delay, callback):
        heappush(self.events, (self.time + delay, next(self.order), callback))

    def sleep(self, seconds):
        deadline = self.time + seconds
        while self.events and self.events[0][0] <= deadline:
            moment, _, callback = heappop(self.events)
            self.time = max(self.time, moment)
            callback()
        self.time = max(self.time, deadline)


class SimTransport:
    epochs = count()

    def __init__(self, clock, on_frame):
        self.epoch = next(self.epochs)
        self.clock = clock
        self.on_frame = on_frame
        self.parser = FrameParser()
        self.received = deque()
        self.sent = []
        self.delay = 0.01
        self.offline = False

    def enqueue(self, wire, delay=0):
        self.clock.schedule(delay, lambda: self.received.append(wire))

    def write(self, wire):
        if self.offline:
            raise OSError("simulated disconnect")
        frame, = self.parser.feed(wire)
        self.sent.append(frame)
        reply = self.on_frame(frame)
        if reply is not None:
            self.enqueue(reply.encode(), self.delay)

    def read_until(self, deadline):
        while not self.received and self.clock.events and self.clock.events[0][0] <= deadline:
            self.clock.sleep(max(0.0, self.clock.events[0][0] - self.clock.now()))
        if self.offline:
            raise OSError("simulated disconnect")
        if self.received:
            return self.received.popleft()
        self.clock.sleep(max(0.0, deadline - self.clock.now()))
        return None


class SimSwitch:
    def __init__(self, clock, initial=False):
        self.clock = clock
        self.level = initial
        self.edges = []

    def observe(self, level, *, eventtime=None):
        if level is self.level:
            return
        self.level = level
        self.edges.append((self.clock.now() if eventtime is None else eventtime, level))

    def checkpoint(self):
        return len(self.edges)

    def edges_after(self, checkpoint):
        return tuple(self.edges[checkpoint:])


@dataclass
class Faults:
    arrival: str = "fresh"
    wheel_stalled: bool = False
    grip: bool = True
    lose_presence: bool = False
    cutter_trigger: str = "fresh"
    cutter_release: str = "stable"
    release_clears_switch: bool = True
    reel_clears_path: bool = True
    reel_clears_connections: bool = True
    print_mode: bool = True
    motion_error: Action | None = None
    blocked_handoff: Boundary | None = None
    reply_status: dict = field(default_factory=dict)
    omitted_replies: set = field(default_factory=set)


class SimHappyHare:
    def __init__(self, log):
        self.log = log
        self.ttg_map = [2, 0, 3, 1]
        self.selection = Selection(Path.UNKNOWN)
        self.paused = False
        self.is_enabled = True

    def commit(self, selection):
        self.log.append(("commit", selection))
        self.selection = selection

    def pause_unknown(self, reason):
        if not self.paused:
            self.log.append(("pause", reason))
        self.selection = Selection(Path.UNKNOWN)
        self.paused = True


class SimMechanism:
    def __init__(self, clock, log, faults):
        self.clock = clock
        self.log = log
        self.faults = faults
        self.filament = SimSwitch(clock)
        self.cutter = SimSwitch(clock)
        self.motor_idle = True
        self.path_clear = True
        self.grip_count = 0
        self.handoffs = set()
        self.unit = None

    def execute(self, action, extrusion, deadline):
        assert self.unit.permits(action)
        assert not any(self.unit.permits(other) for other in Action if other != action)
        if action in (Action.CUT_ADVANCE, Action.CUT_WITHDRAW):
            assert deadline > self.clock.now()
        self.log.append(("move", action, extrusion))
        if self.faults.motion_error == action:
            raise RuntimeError(f"simulated {action.name} failure")
        self.clock.sleep(0.01)
        if action == Action.CAPTURE_SECOND:
            if self.faults.grip:
                self.grip_count += 1
            if self.faults.lose_presence:
                self.filament.observe(False)
                self.filament.observe(True)
        if action == Action.CUT_ADVANCE:
            if self.faults.cutter_trigger == "fresh":
                self.cutter.observe(True)
            if self.faults.cutter_trigger == "stale":
                self.cutter.observe(True, eventtime=0)
            if self.faults.cutter_trigger == "late":
                self.clock.sleep(0.25)
                self.cutter.observe(True)
        if action == Action.CUT_WITHDRAW:
            if self.faults.cutter_release != "stuck":
                self.cutter.observe(False)
            if self.faults.cutter_release == "bounce":
                self.clock.schedule(0.03, lambda: self.cutter.observe(True))
        if action == Action.RELEASE and self.faults.release_clears_switch:
            self.filament.observe(False)

    def motion_idle(self):
        return self.motor_idle

    def shared_path_clear(self):
        return self.path_clear

    def handoff_ready(self, boundary):
        self.log.append(("handoff", boundary))
        return boundary in self.handoffs and self.faults.blocked_handoff is not boundary

    def grip_checkpoint(self):
        return self.grip_count

    def grip_confirmed_after(self, checkpoint):
        return self.grip_count > checkpoint


class SimBox:
    def __init__(self, mechanism):
        self.m = mechanism
        self.uid = UID
        self.version = VERSION_SERIAL
        self.inlet_mask = 0x0F
        self.connected_mask = 0
        self.buffer_state = 0
        self.wheel_position = 0.0
        self.feed_active = False
        self.print_enabled = False
        self.air = (0, 0)
        self.polls = 0
        self.motor_ownership_checks = 0

    def _no_toolhead_motion(self):
        self.motor_ownership_checks += 1
        assert not any(self.m.unit.permits(action) for action in Action)

    def handle(self, request):
        fn, data = request.function, request.data
        self.m.log.append(("tx", fn, data))
        if self.feed_active and (fn != Command.FEED or data[1] not in (5, 6)):
            return None
        response = b""
        key = (fn, data)
        faults = self.m.faults
        status = faults.reply_status.get(key, 0)
        if status:
            return Frame(request.address, status, fn)
        if fn == Session.ONLINE_CHECK:
            response = self.uid
        elif fn == Session.VERSION:
            response = self.version
        elif fn == Command.BOX_MODE:
            self.print_enabled = data[1] == 0 and faults.print_mode
        elif fn == Command.BOX_STATE:
            response = bytes((*self.air, 0, 2 if self.print_enabled else 0))
        elif fn == Command.FILAMENT_SENSORS:
            assert data in (b"\x00", b"\x01")
            response = bytes((self.inlet_mask if data == b"\x00" else self.connected_mask,))
        elif fn == Command.BUFFER_STATE:
            assert not data
            response = bytes((self.buffer_state,))
        elif fn == Command.MEASURING_WHEEL:
            assert data == b"\x01"
            response = pack(">f", self.wheel_position)
        elif (fn, data) == (Command.CONNECTION_MOTOR, b"\x01"):
            self._no_toolhead_motion()
            self.m.motor_idle = False
        elif fn == Command.FEED:
            self._no_toolhead_motion()
            mask, stage, _ = data
            if stage == 0:
                self.connected_mask = mask
                self.m.path_clear = False
                self.m.handoffs.clear()
                self.polls = 0
                if faults.arrival == "already_active":
                    self.m.filament.observe(True)
            if stage == 4:
                self.feed_active = True
                self.m.motor_idle = False
            if stage == 5:
                assert self.feed_active
                self.polls += 1
                if not faults.wheel_stalled:
                    self.wheel_position -= 10.0
                response = pack(">f", self.wheel_position)
                if self.polls == 3 and faults.arrival in ("fresh", "stale"):
                    eventtime = 0 if faults.arrival == "stale" else None
                    self.m.filament.observe(True, eventtime=eventtime)
            if stage == 6:
                assert self.feed_active
                self.feed_active = False
                self.m.motor_idle = True
                self.m.handoffs.add(Boundary.STAGE6_TO_CAPTURE)
            assert stage in (0, 4, 5, 6)
        elif fn == Command.RETRACT:
            self._no_toolhead_motion()
            if data[1] == 0:
                self.m.motor_idle = False
                self.m.handoffs.add(Boundary.RETRACT_START_TO_RELEASE)
            else:
                self.m.motor_idle = True
                self.m.path_clear = faults.reel_clears_path
                if faults.reel_clears_connections:
                    self.connected_mask = 0
        if key in faults.omitted_replies:
            return None
        return Frame(request.address, 0, fn, response)


class Rig:
    def __init__(self):
        self.log = []
        self.clock = SimClock()
        self.faults = Faults()
        self.host = SimHappyHare(self.log)
        self.mechanism = SimMechanism(self.clock, self.log, self.faults)
        self.box = SimBox(self.mechanism)
        self.transport = SimTransport(self.clock, self.box.handle)
        self.session = Session(self.clock, 1, UID, VERSION_SERIAL)
        self.unit = ExternalCfsUnit(
            Driver(self.session, PROFILE), self.mechanism, self.host, CALIBRATION,
        )
        self.mechanism.unit = self.unit
        self.unit.reconnect(self.transport)
        self.unit.confirm_empty()
        self.log.clear()
