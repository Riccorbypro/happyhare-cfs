# SPDX-License-Identifier: GPL-3.0-only
"""Shared guarded K1 cut, rewind, reload and purge stages."""

from contextlib import contextmanager
from enum import Enum, auto
import json
from math import isfinite
import time

from .arrival_trial import _READS, _TrialSerial, _steady_wheel
from .driver import Command, Feed, Retract, WireProfile
from .load_operator import PROFILE, _LoadDriver
from .nozzle_trial import NozzleDriver, NozzleSerial, _IDLE, _STATE, _wire
from .protocol import CfsError, LinkError, Session, slot_mask
from .read_first import ADDRESS, INITIAL_QUIET, REPLY_TIMEOUT, SerialIO
from .slot3_rewind import MAX_SAMPLE_GAP, POLL_SECONDS, QUIET_SECONDS, STOPPED_SPAN_MM
from .unit import Action, Extrusion, Path, Selection


class Observation(Enum):
    START = auto()
    FINISH = auto()
    ARRIVAL = auto()
    OUTPUT = auto()


def _source(record, layout, *, history=False, present=True):
    data = json.loads(record)
    mmu = data["mmu"]
    if not (0 < data["recorded"] <= time.time()
            and (history or time.time() - data["recorded"] <= 1800)
            and layout.k1_purge_bucket and layout.safe_z >= 40 and layout.safe_y == 285
            and layout.cut_start_position == (39., 290.) and layout.cut_position == (39., 302.)
            and layout.purge_position == (188., 303.5)
            and layout.toolhead_runout_pin == "!ToolHead:PC14" and layout.cutter_pin == "ToolHead:PC13"
            and mmu["motion_locked"] is True
            and mmu["cfs_serial_open"] is False and (history or mmu["filament"] == "Unknown")
            and mmu["ttg_map"] == [0, 1, 2, 3] and mmu["cfs_sensor_levels"]["toolhead_runout_pin"] is present
            and mmu["cfs_sensor_levels"]["cutter_pin"] is False):
        raise CfsError("Invalid or stale slot 3 path or layout")
    return data


def require_loaded(record, layout):
    mmu = _source(record, layout)["mmu"]
    load = mmu["cfs_load"]
    arrival, grip, nozzle = load["arrival"], load["grip"], load["nozzle"]
    if not (mmu["cfs_slot3_trial"] == "complete"
            and arrival["stage6_completed"] is True and arrival["pc14"] == "present"
            and arrival["hub_mask"] == "0x04" and grip["extruded_mm"] == 2 and grip["neutral"] is True
            and nozzle["previous_mm"] == 52 and nozzle["commanded_mm"] == 96 and nozzle["buffer"] == 0
            and 105. < nozzle["forward_mm"] < 106. and nozzle["refill_count"] == 5
            and nozzle["idle_ack"] is True and nozzle["idle_verified"] is True
            and nozzle["settled_seconds"] >= 1. and 0 <= nozzle["wheel_span"] <= STOPPED_SPAN_MM):
        raise CfsError("Expected the recent completed slot 3 nozzle prime and matching K1 layout")


def require_pull(record, layout):
    """Only a successful START followed by an interrupted stationary check qualifies."""
    data = _source(record, layout)
    mmu, verified = data["mmu"], data["settled"]
    load = mmu["cfs_load"]
    cycle, reading, modes = load["cycle"], verified["reading"], verified["modes"]
    stroke = {"released_before_cut", "full_depth", "released_after_cut"}
    if not (mmu["cfs_slot3_trial"] == "failed"
            and mmu["reason_for_pause"] == "Unexpected wheel travel or sample gap after retract"
            and load["motion_attempted"] is True and load["grip"] == load["arrival"] == load["nozzle"] == {}
            and set(cycle) == stroke | {"stage", "baseline", "start_seconds"}
            and cycle["stage"] == "pull" and all(cycle[k] is True for k in stroke)
            and 0 < cycle["start_seconds"] <= 7. and verified["no_edges"] is True
            and verified["quiet"] is True and data["recorded"] <= verified["recorded"] <= time.time()
            and reading["pc14_present"] is True and reading["hub_mask"] == 4 and reading["inlet_mask"] == 15
            and reading["buffer"] == 2 and 0 <= reading["wheel_span"] <= STOPPED_SPAN_MM
            and 1. <= reading["wheel"] - cycle["baseline"] <= 32. and len(modes) == 2
            and all(m["mode"] == 0 and m["hub"] == 4 and m["buffer"] == 2
                    and abs(m["wheel"] - reading["wheel"]) <= STOPPED_SPAN_MM for m in modes)):
        raise CfsError("Missing verified cut, START and subsequently settled tension")
    return dict(cycle, start_wheel=reading["wheel"], start_mm=reading["wheel"] - cycle["baseline"],
                continued=True)


class _UnloadSerial(SerialIO):
    """A separate allowlist from feed and PRINT. Only one of each armed write."""
    epoch = 0

    def __init__(self, owner):
        self.owner = owner
        self.armed = False
        self.index = 0
        mask = slot_mask(owner.gate)
        self.writes = (_IDLE, _wire(Command.RETRACT, bytes((mask, Retract.START))),
                       _wire(Command.RETRACT, bytes((mask, Retract.FINISH))))
        if owner.pull is not None:
            self.writes = self.writes[-1:]
        hw = owner.host.hardware
        super().__init__(hw.path, owner.clock, hw.opener)

    def write(self, data):
        self.owner._active()
        if data not in _READS and data != _STATE:
            if not self.armed or self.index >= len(self.writes) or data != self.writes[self.index]:
                raise LinkError("Unexpected or repeated CFS unload command")
            self.armed = False
            self.index += 1
        super().write(data)


@contextmanager
def _connected(owner, link):
    host = owner.host
    host._slot3_trial.transport_open = True
    try:
        session = Session(owner.clock, ADDRESS, *host.hardware.expected_identity, strict=True)
        try:
            if link.read_until(owner.clock.now() + INITIAL_QUIET) is not None:
                raise LinkError("Unexpected traffic before CFS identity reconciliation")
            session.reconcile(link, REPLY_TIMEOUT)
            yield session
        finally:
            session.disconnect()
    finally:
        link.close()
        host._slot3_trial.transport_open = False


def _prompt(owner, stage, deadline):
    owner.cycle["stage"] = stage.name
    if not owner.host._rewind_operator.wait(stage, min(deadline, owner.clock.now() + 150.),
                                            owner._active, proof=owner._witness_proof):
        raise CfsError("Missing operator confirmation at " + stage.name)
    owner._active()
    owner.cycle["stage"] = stage.name + "_confirmed"


@contextmanager
def _hot(owner, deadline):
    heater = owner.head.get_extruder().get_heater()
    owner._active()
    try:
        owner.heating = True
        heater.set_temp(owner.heat_target)
        stable = None
        end = min(deadline, owner.clock.now() + 150.)
        while True:
            owner._active()
            now = owner.clock.now()
            temp, target = heater.get_temp(now)
            if not 0 < temp <= owner.heat_ceiling or target != owner.heat_target or now >= end:
                raise CfsError(f"Unable to stabilize for {owner.material} unloading")
            if abs(temp - owner.heat_target) > 2.:
                stable = None
            elif stable is None:
                stable = now
            elif now - stable >= 3.:
                break
            owner.clock.sleep(.25)
        yield heater
    finally:
        heater.set_temp(0.)
        owner.heating = False


def _stroke(owner, adapter, deadline):
    layout, clock, cutter = adapter.layout, owner.clock, adapter.cutter
    owner.cycle["stage"] = "cut"
    adapter._move_to(layout.cut_start_position, deadline)
    owner._active()
    if cutter.level is not False or tuple(owner.head.get_position()[:2]) != layout.cut_start_position:
        raise CfsError("Cutter not released at its approach")
    temp, target = owner.head.get_extruder().get_heater().get_temp(clock.now())
    if not isfinite(temp) or abs(temp - owner.heat_target) > 5. or target != owner.heat_target:
        raise CfsError(f"{owner.material} temperature changed before the cutter stroke")
    owner.cycle["released_before_cut"] = True
    edge = cutter.checkpoint() if hasattr(cutter, "checkpoint") else None
    owner.cutting = True
    try:
        # One slow straight stroke. Read the button at depth, before withdrawal.
        layout.move_to_point(owner.head, clock.now(), layout.cut_position, xy_speed=5., z_speed=10.,
                             direct_xy=True, before_move=owner._active)
        clock.sleep(.12)
        full = cutter.level is True and tuple(owner.head.get_position()[:2]) == layout.cut_position
        if edge is not None:
            full = full and tuple(level for _, level in cutter.edges_after(edge)) == (True,)
        owner.cycle["full_depth"] = full
        layout.move_to_point(owner.head, clock.now(), layout.cut_start_position, xy_speed=10., z_speed=10.,
                             direct_xy=True, before_move=owner._active)
        if not full:
            raise CfsError("No fresh full-depth cutter trigger")
        end = clock.now() + 3.
        while cutter.level is not False and clock.now() < end:
            owner._active()
            clock.sleep(.02)
        for _ in range(16):
            if cutter.level is not False:
                raise CfsError("Cutter failed to release stably")
            clock.sleep(.02)
        if edge is not None and tuple(level for _, level in cutter.edges_after(edge)) != (True, False):
            raise CfsError("Unexpected cutter switch transitions")
        owner.cycle["released_after_cut"] = True
    finally:
        owner.cutting = False
    owner._active()


def _route(owner, driver, hub, buffers):
    driver.mode(0)
    if driver.connection_mask() != hub:
        raise CfsError("Unexpected hub on the CFS path")
    if driver.inlet_mask() != owner.expected_inlets:
        raise CfsError("Unexpected inlet on the CFS path")
    buffer = driver.buffer_state()
    if buffer not in buffers:
        raise CfsError("Unexpected buffer on the CFS path")
    return buffer


def _settle(owner, driver, hub, buffers, *, pull_from=None, allow_clear_tip=False):
    """Observe filament settling only. This is not a shaft-speed measurement."""
    clock = owner.clock
    stage = "START" if pull_from is not None else "FINISH"
    report = owner.cycle[stage.lower() + "_settle"] = dict(max_gap_seconds=0.)
    started = last = clock.now()
    deadline = started + 12.
    first = None
    slop = getattr(owner, "encoder_slop_mm", 0.)
    while clock.now() < deadline:
        owner._active()
        buffer = _route(owner, driver, hub, buffers)
        position = driver.wheel_position()
        owner._active()
        now = clock.now()
        elapsed, gap = now - started, now - last
        report.update(seconds=elapsed, wheel=position, max_gap_seconds=max(gap, report["max_gap_seconds"]))
        if not 0. <= gap <= MAX_SAMPLE_GAP:
            raise CfsError(f"Wheel sample gap after {stage}")
        if now > deadline:
            break
        last = now
        if first is None:
            first = anchor = peak = trough = low = high = position
            report["first_wheel"] = first
            since = now
        if pull_from is not None:
            # Increasing wheel means reverse. Permit only initial spring-back
            # under tension, never a renewed pull or drift of the quiet band.
            # The independently verified cold slot 3 pull can clear the tip
            # before tension stops it. Apply the extra measured allowance only
            # while the guarded falling edge and tension are both present.
            maximum = 36. if allow_clear_tip and buffer == 2 and owner.filament.level is False else 32.
            maximum += slop
            if not 1. <= position - pull_from <= maximum:
                raise CfsError(f"START signed reverse travel outside 1 to {maximum:g} mm")
            peak, trough = max(peak, position), min(trough, position)
            report["relaxation_mm"] = max(report.get("relaxation_mm", 0.), peak - position)
            if peak - position > 1. + slop:
                raise CfsError("Excessive wheel relaxation after START")
            if position - trough > .25 + slop:
                raise CfsError("Unexpected continued reverse travel after START")
            if elapsed < 1.:
                anchor = position
            elif abs(position - anchor) > .25 + slop:
                raise CfsError("Unexpected late wheel travel after START")
        elif abs(position - first) > .25 + slop:
            raise CfsError("Unexpected wheel travel after FINISH")
        low, high = min(low, position), max(high, position)
        if high - low > STOPPED_SPAN_MM + slop:
            low = high = position
            since = now
        report.update(span_mm=high-low, quiet_seconds=now-since)
        if now - since >= QUIET_SECONDS:
            return position
        clock.sleep(min(POLL_SECONDS, deadline - now))
    raise CfsError(f"No stationary wheel window after {stage}")


def _unchanged(owner, driver, position, hub, buffers):
    slop = getattr(owner, "encoder_slop_mm", 0.)
    _route(owner, driver, hub, buffers)
    current = _steady_wheel(driver, owner.clock, STOPPED_SPAN_MM + slop)
    _route(owner, driver, hub, buffers)
    if abs(current - position) > .05 + slop:
        raise CfsError("Filament moved while awaiting confirmation")
    return current


def _cut_and_pull(owner, adapter, deadline, link, driver):
    clock, report = owner.clock, owner.cycle
    _route(owner, driver, slot_mask(owner.gate), (0,))
    band = STOPPED_SPAN_MM + getattr(owner, "encoder_slop_mm", 0.)
    base = _steady_wheel(driver, clock, band)
    if owner.starting_wheel is not None and abs(base - report["windows"]["before_cut"]["wheel"]) > band:
        raise CfsError("Filament moved before the cutting sequence")
    with _hot(owner, deadline):
        _unchanged(owner, driver, base, slot_mask(owner.gate), (0,))
        _stroke(owner, adapter, deadline)
    adapter.park_for_load(deadline)
    owner.parked = tuple(owner.head.get_position()[:3])
    _unchanged(owner, driver, base, slot_mask(owner.gate), (0,))
    link.armed = True
    driver.idle()
    clock.sleep(.3)
    _route(owner, driver, slot_mask(owner.gate), (0,))
    report.update(stage="pull", baseline=base)
    owner.trace.motion_attempted = True
    link.armed = True
    start = clock.now()
    if driver.retract(owner.gate, Retract.START, deadline=start + 7.):
        raise CfsError("Invalid geared retract START reply")
    report["start_seconds"] = clock.now() - start
    pulled = _settle(owner, driver, slot_mask(owner.gate), (2,), pull_from=base)
    report.update(start_wheel=pulled, start_mm=pulled-base)
    return pulled


def _unload(owner, adapter, deadline, link, driver, *, check_boundary=None):
    clock, report = owner.clock, owner.cycle
    if owner.pull is None:
        pulled = _cut_and_pull(owner, adapter, deadline, link, driver)
    else:
        pulled = owner.pull["start_wheel"]
        report.update(owner.pull)
        _unchanged(owner, driver, pulled, slot_mask(owner.gate), (2,))
        adapter.park_for_load(deadline)
        owner.parked = tuple(owner.head.get_position()[:3])
        _unchanged(owner, driver, pulled, slot_mask(owner.gate), (2,))
    if check_boundary is None:
        _prompt(owner, Observation.START, deadline)
    else:
        check_boundary(Observation.START, driver, pulled)
    _unchanged(owner, driver, pulled, slot_mask(owner.gate), (2,))
    with _hot(owner, deadline) as heater:
        _unchanged(owner, driver, pulled, slot_mask(owner.gate), (2,))
        temp, target = heater.get_temp(clock.now())
        if not isfinite(temp) or abs(temp - owner.heat_target) > 5. or target != owner.heat_target:
            raise CfsError(f"{owner.material} release temperature changed")
        owner._active()
        clear_baseline = owner.checkpoint
        owner.checkpoint = None
        report["stage"] = "gear_release"
        adapter.execute(Action.RELEASE, Extrusion(-12., 5.), deadline)
        report["gear_release_mm"] = 12.
    _route(owner, driver, slot_mask(owner.gate), (0, 1, 2))
    if abs(driver.wheel_position() - pulled) > 1.:
        raise CfsError("Unexpected drive movement during gear release")
    edges = owner.filament.edges_after(clear_baseline)
    if tuple(level for _, level in edges) not in ((), (False,)) or owner.filament.level is not (not edges):
        raise CfsError("Unexpected PC14 change during release")
    report["stage"] = "reel"
    link.armed = True
    start = clock.now()
    if driver.retract(owner.gate, Retract.FINISH, deadline=start + 30.):
        raise CfsError("Invalid geared retract FINISH reply")
    report["finish_seconds"] = clock.now() - start
    parked = _settle(owner, driver, 0, (0, 2))
    report.update(finish_wheel=parked, finish_mm=parked-pulled)
    if not 950. <= parked - pulled <= 1120. + getattr(owner, "encoder_slop_mm", 0.):
        raise CfsError("Unexpected travel during geared FINISH")
    def cleared():
        edges = owner.filament.edges_after(clear_baseline)
        if owner.filament.level is not False or tuple(level for _, level in edges) != (False,):
            raise CfsError("PC14 did not stay clear after the geared rewind")
    cleared()
    if check_boundary is None:
        _prompt(owner, Observation.FINISH, deadline)
    else:
        check_boundary(Observation.FINISH, driver, parked)
    _unchanged(owner, driver, parked, 0, (0, 2))
    cleared()
    owner.clear_checkpoint = owner.filament.checkpoint()
    report["cleared"] = True
    owner.host.commit(Selection(Path.EMPTY, owner.tool, owner.gate))


@contextmanager
def _print_job_runout(owner):
    # Kalico otherwise treats manual motion as printing. Keep PC14 enabled
    # and its edge callbacks live, and restore the original policy on exit.
    hw = owner.host.hardware
    key = hw.legacy_inputs.get("toolhead_runout_pin")
    if not key:
        yield
        return
    name = key.split(maxsplit=1)[1]
    sensor = owner._status(key)
    if name != "toolhead_sensor" or sensor["enabled"] is not True:
        raise CfsError("The configured toolhead sensor must be enabled")
    prior = int(sensor["smart"])
    try:
        owner.host.gcode.run_script_from_command("SET_FILAMENT_SENSOR SENSOR=toolhead_sensor SMART=1")
        if not owner._status(key)["smart"]:
            raise CfsError("Unable to select print-job runout handling")
        yield
    finally:
        owner.host.gcode.run_script_from_command(f"SET_FILAMENT_SENSOR SENSOR=toolhead_sensor SMART={prior}")


class _ReloadSerial(_TrialSerial):
    def __init__(self, owner):
        self.owner = owner
        hw = owner.host.hardware
        super().__init__(hw.path, owner.clock, self._check, hw.opener, trace=owner.trace, allow_setup=False, gate=owner.gate)

    def _check(self):
        # Losing the local client must not strand an active stage 4 feed.
        # Only stage 5 polls and the guarded stage 6 can follow it on this link.
        active = self._stage in (Feed.PREPARE, Feed.ADVANCE)
        return self.owner._active(finishing_feed=active)

    def _advance(self, stage):
        if stage in (Feed.START, Feed.PREPARE):
            switch = self.owner.filament
            if switch.level is not False or switch.edges_after(self.owner.clear_checkpoint):
                raise CfsError("PC14 changed between geared rewind and feed")
        super()._advance(stage)


def _reload(owner, adapter, deadline, *, check_boundary=None, select_arrival_buffer=None):
    owner._active()
    adapter._require_parked(deadline)
    owner.cycle["stage"] = "feed"
    owner.host.commit(Selection(Path.UNKNOWN))
    with _connected(owner, _ReloadSerial(owner)) as session:
        owner._arrival(_LoadDriver(session, PROFILE, owner.trace))
    if check_boundary is None:
        _prompt(owner, Observation.ARRIVAL, deadline)
    buffer = owner.result["buffer_state"]
    if select_arrival_buffer is not None:
        select_arrival_buffer(buffer)
    elif buffer != 1:
        raise CfsError("Neutral arrival requires the native grip checks")
    _grip_and_purge(owner, adapter, deadline, check_boundary=check_boundary, neutral_grip=buffer == 0)


def _grip_and_purge(owner, adapter, deadline, *, check_boundary, neutral_grip=False):
    """Grip a verified arrival. No feed or retract transport."""
    hw, clock = owner.host.hardware, owner.clock
    band = STOPPED_SPAN_MM + getattr(owner, "encoder_slop_mm", 0.)
    owner._active()
    adapter._require_parked(deadline)
    link = NozzleSerial(hw.path, clock, owner._active, hw.opener, gate=owner.gate)
    with _connected(owner, link) as session:
        driver = NozzleDriver(session, PROFILE, air=owner.host.air)
        held = "prior_draw_mm" in owner.cycle or "original_anchor" in owner.cycle
        reference = owner.starting_wheel if held else owner.result["wheel"]
        anchor = check_boundary(Observation.ARRIVAL, driver, reference) if check_boundary is not None else None
        if anchor is None:
            anchor = _unchanged(owner, driver, reference, slot_mask(owner.gate), (0,) if neutral_grip else (1,))
        owner.cycle["grip_anchor"] = anchor
        if (neutral_grip or held) and abs(owner.cycle["grip_anchor"] - reference) > band:
            raise CfsError("Slot 3 wheel moved before held grip")
        owner.cycle["stage"] = "grip"
        try:
            owner._capture(driver, adapter, deadline, neutral_grip=neutral_grip, keep_heat=True)
            neutral_grip = neutral_grip or owner.cycle.get("warmup_buffer_released") is True
            owner.refilled = True
            owner.previous_e = 0
            owner.start_buffer = 2 if neutral_grip else 0
            owner.anchor = _steady_wheel(driver, clock, band)
            endpoint = owner.grip.get("end_wheel", owner.cycle["grip_anchor"])
            if neutral_grip and (owner.grip.get("neutral_to_tension") is not True
                                 or abs(owner.anchor - endpoint) > band):
                raise CfsError("Missing stationary tension evidence before PRINT")
            owner.cycle["stage"] = "purge"
            owner._capture(driver, adapter, deadline, nozzle=link)
        finally:
            if owner.heating:
                owner.head.get_extruder().get_heater().set_temp(0.)
                owner.heating = False
    owner._active()
    owner.parked = None
    adapter.leave_purge(deadline)


def _purge_held(owner, adapter, deadline, check_boundary):
    """Resume after a verified initial refill, preserving grip and refill budgets."""
    owner._active()
    adapter._require_parked(deadline)
    hw, clock = owner.host.hardware, owner.clock
    band = STOPPED_SPAN_MM + getattr(owner, "encoder_slop_mm", 0.)
    link = NozzleSerial(hw.path, clock, owner._active, hw.opener, gate=owner.gate)
    with _connected(owner, link) as session:
        driver = NozzleDriver(session, PROFILE, air=owner.host.air)
        check_boundary(Observation.ARRIVAL, driver, owner.starting_wheel)
        owner.anchor = _steady_wheel(driver, clock, band)
        if abs(owner.anchor - owner.starting_wheel) > band:
            raise CfsError("Wheel moved before the held purge")
        owner.grip = owner.result["proved_grip"].copy()
        owner.start_buffer = owner.result["purge_start_buffer"]
        owner.previous_e = 48 if owner.result.get("partial_purge_refills") else 0
        owner.refilled = True
        owner.cycle["stage"] = "purge"
        owner._capture(driver, adapter, deadline, nozzle=link)
    owner._active()
    owner.parked = None
    adapter.leave_purge(deadline)


def round_trip(owner, adapter, deadline):
    owner.host.commit(Selection(Path.UNKNOWN))
    with _print_job_runout(owner):
        link = _UnloadSerial(owner)
        with _connected(owner, link) as session:
            driver = NozzleDriver(session, WireProfile(REPLY_TIMEOUT, 30., PROFILE.feed_args))
            _unload(owner, adapter, deadline, link, driver)
        _reload(owner, adapter, deadline)
        owner.cycle["stage"] = "complete"
