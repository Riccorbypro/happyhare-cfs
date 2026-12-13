# SPDX-License-Identifier: GPL-3.0-only
"""Single-gate K1 Max nozzle prime after an attended, measured grip."""

from contextlib import nullcontext
import json
import time
from itertools import groupby
from math import isfinite

from .arrival_trial import _READS
from .driver import Command, Driver
from .flowguard import COMPRESSED_RECOIL_MM, REFILL_LIMIT, RefillWatch as _RefillWatch
from .protocol import CfsError, Frame, LinkError, REQUEST, slot_mask
from .read_first import ADDRESS, SerialIO
from .slot3_rewind import MAX_SAMPLE_GAP, QUIET_SECONDS, STOPPED_SPAN_MM
from .unit import Action, Extrusion


def _delayed_demand(data, test, settled, reading):
    """Reconcile the neutral draw that reached tension only after returning to IDLE."""
    prior = settled["prior"]
    neutral, points = prior["reading"], test["samples"]
    if not (test["commanded_mm"] == 26 and test["start_buffer"] == 0 and test["refill_count"] == 1
            and test["refills"] == [] and settled["no_edges"] is True
            and prior["recorded"] < data["recorded"] and 0 < data["recorded"] - prior["recorded"] <= 350.
            and neutral["pc14_present"] is True and neutral["buffer"] == 0
            and neutral["hub_mask"] == 4 and neutral["inlet_mask"] == 15
            and 0 <= neutral["wheel_span"] <= STOPPED_SPAN_MM
            and 25. < data["mmu"]["cfs_load"]["arrival"]["wheel"] - neutral["wheel"] < 27.
            and reading["buffer"] == 2 and abs(reading["wheel"] - neutral["wheel"]) <= .05
            and len(points) > 14 and [p["e"] for p in points[:14]] == list(range(0, 27, 2))
            and all(p["e"] == 26 for p in points[14:])
            and all(p["buffer"] == 0 and abs(p["forward_mm"]) < .05 for p in points)
            and all(0 < b["t"] - a["t"] < 3. for a, b in zip(points, points[1:]))
            and 1.5 <= points[-1]["t"] - points[13]["t"] < 2.5
            and abs(neutral["wheel"] - reading["wheel"] - points[-1]["forward_mm"]) <= .05):
        raise CfsError("Missing the prior stationary neutral draw or the subsequent tension observation")


def _refill_evidence(data, arrival, steps):
    """One completed refill, independently reconciled in IDLE after the failed dwell."""
    state, settled = data["mmu"], data["settled"]
    test = state["cfs_load"]["nozzle"]
    points, modes, reading = test["samples"], settled["modes"], settled["reading"]
    if not (state["cfs_slot3_trial"] == "failed" and steps == 2
            and test["previous_mm"] == 26
            and test["idle_ack"] is True and test["idle_verified"] is False
            and data["recorded"] <= settled["recorded"] <= time.time() and settled["quiet"] is True
            and reading["pc14_present"] is True and reading["hub_mask"] == 4
            and reading["inlet_mask"] == 15 and reading["buffer"] in (0, 1, 2)
            and 0 <= reading["wheel_span"] <= STOPPED_SPAN_MM and len(modes) == 2
            and all(m["mode"] == 0 and m["hub"] == 4 and m["buffer"] == reading["buffer"]
                    and abs(m["wheel"] - reading["wheel"]) <= STOPPED_SPAN_MM for m in modes)):
        raise CfsError("Expected quiet slot 3 after one acknowledged refill")
    if state["reason_for_pause"] == "No qualifying slot 3 refill within the observation window":
        _delayed_demand(data, test, settled, reading)
        return arrival, state["cfs_load"]["grip"], reading["inlet_mask"], reading["wheel"], 2
    if (state["reason_for_pause"] != "No settled compression refill from the stopped tension state"
            or test["commanded_mm"] != 0 or reading["buffer"] == 2):
        raise CfsError("Unexpected stopped refill history")
    if reading["buffer"] == 0:
        compressed = settled["compressed"]
        prior = compressed["reading"]
        if not (settled["no_edges"] is True and data["recorded"] <= compressed["recorded"] < settled["recorded"]
                and prior["buffer"] == 1 and prior["pc14_present"] is True
                and prior["hub_mask"] == 4 and prior["inlet_mask"] == 15
                and 0 <= prior["wheel_span"] <= STOPPED_SPAN_MM
                and abs(prior["wheel"] - reading["wheel"]) + prior["wheel_span"]
                    + reading["wheel_span"] <= STOPPED_SPAN_MM):
            raise CfsError("Neutral start requires the stationary compressed observation before homing")
    # The switch sequence and signed encoder trace must describe one refill
    # with no extruder movement. A quiet reading alone cannot establish that.
    phases = [(code, list(group)) for code, group in groupby(points, lambda p: p["buffer"])]
    if [code for code, _ in phases] != [2, 0, 1]:
        raise CfsError("Missing tension, neutral and compression sequence")
    compressed = phases[-1][1]
    advancing = points[:len(points) - len(compressed) + 1]
    if not (len(points) >= 5
            and all(s["e"] == 0 and 0 < s["forward_mm"] < 27 for s in points)
            and all(0 < b["t"] - a["t"] < .25 for a, b in zip(points, points[1:]))
            and 1.5 <= points[-1]["t"] - points[0]["t"] <= 2.1
            and all(a["forward_mm"] < b["forward_mm"] for a, b in zip(advancing, advancing[1:]))
            and all(0 <= compressed[0]["forward_mm"] - s["forward_mm"] <= .25 for s in compressed)
            and 25 < points[-1]["forward_mm"] < 27
            and abs(arrival["wheel"] - reading["wheel"] - points[-1]["forward_mm"]) <= .25):
        raise CfsError("Missing slot 3 refill travel or unexpected extruder motion")
    return arrival, state["cfs_load"]["grip"], reading["inlet_mask"], reading["wheel"], reading["buffer"]


def grip_evidence(record, layout, *, continuation=False, refilled=False):
    """Reconcile one recent operator-saved result. Never restore an old permit."""
    data = json.loads(record)
    state = data["mmu"]
    load = state["cfs_load"]
    arrival, grip = load["arrival"], load["grip"]
    steps = grip["extruded_mm"]
    if not (0 <= time.time() - data["recorded"] <= 1800 and state["motion_locked"] is True
            and state["cfs_serial_open"] is False
            and state["filament"] == "Unknown" and state["ttg_map"] == [0, 1, 2, 3]
            and state["cfs_sensor_levels"]["toolhead_runout_pin"] is True
            and state["cfs_sensor_levels"]["cutter_pin"] is False
            and arrival["stage6_completed"] is True and arrival["buffer_state"] == 1
            and arrival["pc14"] == "present" and arrival["hub_mask"] == "0x04"
            and isfinite(arrival["wheel"]) and arrival["wheel_settled_seconds"] >= 1.
            and 0 <= arrival["settled_span_mm"] <= STOPPED_SPAN_MM
            and tuple(arrival["parked"][:2]) == layout.purge_position[:2]
            and arrival["parked"][2] >= layout.safe_z
            and type(steps) is int and 1 <= steps <= 5 and grip["neutral"] is True
            and 258. <= grip["temperature"] <= 262. and 0 <= grip["wheel_span"] <= STOPPED_SPAN_MM):
        raise CfsError("Incomplete, stale or inconsistent slot 3 grip record")
    if refilled:
        return _refill_evidence(data, arrival, steps)
    if not continuation:
        baseline = load["trace"][0]
        if state["cfs_slot3_trial"] != "complete" or baseline["event"] != "baseline" or not baseline["inlets"] & 4:
            raise CfsError("Invalid initial grip baseline")
        return arrival, grip, baseline["inlets"], arrival["wheel"], 0

    test, exit_record = load["nozzle"], data["exit"]
    reading = exit_record["reading"]
    if not (state["cfs_slot3_trial"] == "failed" and steps == 2
            and state["reason_for_pause"] == "CFS replenishment outside the observed buffer envelope"
            and test["commanded_mm"] == 26 and test["idle_ack"] is True and test["idle_verified"] is False
            and [s["e"] for s in test["samples"]] == list(range(0, 27, 2))
            and all(s["buffer"] == 0 and abs(s["forward_mm"]) < .05 for s in test["samples"])
            and data["recorded"] <= exit_record["recorded"] <= time.time()
            and reading["pc14_present"] is True and reading["hub_mask"] == 4
            and reading["inlet_mask"] == 15 and reading["buffer"] == 2
            and 0 <= reading["wheel_span"] <= STOPPED_SPAN_MM
            and abs(reading["wheel"] - arrival["wheel"]) < .05):
        raise CfsError("Expected the stopped 26 mm nozzle test and subsequent stationary tension")
    return arrival, grip, reading["inlet_mask"], reading["wheel"], 2


def _wire(fn, data=b""):
    return Frame(ADDRESS, REQUEST, fn, data).encode()


_IDLE = _wire(Command.BOX_MODE, b"\x00\x01")
_STATE = _wire(Command.BOX_STATE)


class PathSerial(SerialIO):
    """Pinned route observations with no gate or mode-write capability."""
    epoch = 0

    def __init__(self, path, clock, interlock, opener):
        self.interlock = interlock
        super().__init__(path, clock, opener)

    def write(self, data):
        if self.interlock() is not True or (data not in _READS and data != _STATE):
            raise LinkError("Outside the read-only path check")
        super().write(data)


class NozzleSerial(SerialIO):
    """Hold one gate's buffer-mode interval. No stage, motor or retract writes."""
    epoch = 0
    phase = "observing"

    def __init__(self, path, clock, interlock, opener, *, gate=2):
        self._print = _wire(Command.BOX_MODE, bytes((slot_mask(gate), 0)))
        self._slot = gate + 1
        self.interlock = interlock
        super().__init__(path, clock, opener)

    def write(self, data):
        # Even if a sensor trips or a permit is revoked, allow precisely one
        # exit from this session's PRINT on a still-reconciled connection.
        if data == _IDLE and self.phase == "active":
            self.phase = "closing"
        else:
            if self.interlock() is not True:
                raise CfsError("Nozzle supervisor unavailable")
            if data == self._print and self.phase == "armed":
                self.phase = "active"
            elif data not in _READS and data != _STATE:
                raise LinkError(f"Outside the slot {self._slot} nozzle allowlist")
        super().write(data)


class NozzleDriver(Driver):
    def __init__(self, session, profile, *, air=None):
        super().__init__(session, profile)
        self.air = air

    def mode(self, expected):
        reply = self._request(Command.BOX_STATE)
        if len(reply) != 4 or reply[3] != expected:
            raise CfsError("Unexpected CFS box mode")
        if self.air:
            self.air.observe(reply, self.session.clock.now())

    def print_slot3(self):
        self.print_gate(2)

    def print_gate(self, gate):
        if self._request(Command.BOX_MODE, bytes((slot_mask(gate), 0))):
            raise CfsError("Invalid PRINT response payload")
        self.mode(2)


# The K1 Max test configuration's PC14-to-nozzle estimate, plus one small witness purge.
# Subtract every previously commanded millimetre of gear uptake.
SENSOR_TO_NOZZLE = 72
WITNESS_PRIME = 10
PRIME_TOTAL = 150
_MAX_IDLE_TAIL_MM = 8


def prime(supervisor, driver, serial, adapter, heater, deadline):
    clock = supervisor.clock
    gate = supervisor.gate
    mask = slot_mask(gate)
    origin = driver.wheel_position()
    report = supervisor.nozzle
    report.update(commanded_mm=0, idle_verified=False, samples=[])
    previous = supervisor.previous_e
    report["previous_mm"] = previous
    prior_refill = getattr(supervisor, "result", {}).get("proved_refill")
    carried = getattr(supervisor, "result", {}).get("partial_purge_refills")
    grip_draw = supervisor.grip["extruded_mm"]
    measured_grip = supervisor.grip.get("neutral_to_tension") is True
    slop = getattr(supervisor, "encoder_slop_mm", 0.)
    watch = (_RefillWatch(report, supervisor.start_buffer, fresh_load=previous == 0 or bool(carried), gate=gate,
                          neutral_settle=gate == 2 and bool(prior_refill),
                          initial_draw=grip_draw if measured_grip else 26., encoder_slop_mm=slop)
             if supervisor.refilled else None)
    if watch and measured_grip and (supervisor.start_buffer == 2 or prior_refill):
        report["initial_draw_mm"] = grip_draw
    if prior_refill:
        if watch is None or supervisor.start_buffer not in (0, 1) or (previous != 0 and not carried):
            raise CfsError("Prior refill requires a fresh purge window with no tension")
        report.update(refill_count=1, refills=[prior_refill.copy()], recovered_initial_refill=True)
    if carried:
        if not prior_refill or previous != 48 or len(carried) != 3 or carried[-1]["e"] != previous:
            raise CfsError("Unexpected history before partial purge continuation")
        report.update(refill_count=len(carried), refills=[r.copy() for r in carried], partial_purge_carried=True)
        watch.high_e = watch.last_e = watch.start_e = previous
    guard = getattr(supervisor, "flowguard", None)
    show_gates = getattr(supervisor, "show_gates", None)
    total = PRIME_TOTAL if watch else SENSOR_TO_NOZZLE + WITNESS_PRIME
    budget = total - grip_draw - previous
    best = 0.

    def observe(*, first_refill=False):
        nonlocal best
        start = last = clock.now()
        stable = None
        while True:
            supervisor._active()
            driver.mode(2)
            if driver.connection_mask() != mask or driver.inlet_mask() != supervisor.inlets:
                raise CfsError(f"Slot {gate + 1} route changed in PRINT")
            state = driver.buffer_state()
            wheel = driver.wheel_position()
            progress = origin - wheel
            moved = report["commanded_mm"]
            now = clock.now()
            report["samples"].append(dict(t=now, buffer=state, forward_mm=progress, e=moved))
            if watch:
                if not 0 <= now - last <= MAX_SAMPLE_GAP:
                    raise CfsError(f"Gap in slot {gate + 1} refill observations")
                supervisor._active()
                last = now
                sample = report["samples"][-1]
                if carried:
                    sample = dict(sample, e=sample["e"] + previous)
                ready = watch.observe(sample, window_start=start)
                if show_gates:
                    show_gates(mask, state, wheel)
                if ready:
                    return
                clock.sleep(.05)
                continue
            # Compare cumulative E to signed wheel movement, allowing a buffer
            # cycle. The initial reverse pull spanned 24.09 mm on this setup.
            balance = progress - moved - previous
            if progress < best - 1. or balance > 25. or (first_refill and progress > 35.):
                raise CfsError("CFS replenishment outside the observed buffer envelope")
            best = max(best, progress)
            if first_refill:
                # With the extruder stationary, require a measured refill
                # from tension to compression and a quiet encoder dwell.
                if state != 1 or progress < 1.:
                    stable = None
                elif stable is None or abs(stable[1] - progress) > STOPPED_SPAN_MM + slop:
                    stable = clock.now(), progress
                elif clock.now() - stable[0] >= .5:
                    report["first_refill_mm"] = progress
                    return
            elif state != 2 and balance >= -25.:
                return
            if clock.now() - start >= (1.8 if first_refill else 1.):
                if first_refill:
                    raise CfsError("No settled compression refill from the stopped tension state")
                if balance < -25.:
                    raise CfsError("CFS replenishment outside the observed buffer envelope")
                raise CfsError("Persistent buffer tension during nozzle advance")
            clock.sleep(.05)

    def hot():
        temp, target = heater.get_temp(clock.now())
        if not isfinite(temp) or abs(temp - supervisor.heat_target) > 5. or target != supervisor.heat_target:
            raise CfsError(f"{supervisor.material} temperature outside nozzle test limits")
        return temp

    driver.mode(0)
    if supervisor._observe(driver, allow_tension=supervisor.start_buffer == 2) != supervisor.start_buffer:
        raise CfsError("Nozzle test starting buffer changed")
    hot()
    with guard.monitor(watch) if guard is not None else nullcontext():
        serial.phase = "armed"
        supervisor.trace.motion_attempted = True
        try:
            driver.print_gate(gate)
            observe(first_refill=supervisor.start_buffer == 2)
            while report["commanded_mm"] < budget:
                if watch and (report["refill_count"] >= REFILL_LIMIT or supervisor.output_seen):
                    break
                if clock.now() + 5. >= deadline:
                    raise CfsError("Insufficient time for another nozzle step")
                remaining = budget - report["commanded_mm"]
                e = report["commanded_mm"] + (previous if carried else 0)
                step = min(watch.next_step(e) if watch else 2, remaining)
                report["last_temperature"] = hot()
                adapter.execute(Action.CAPTURE_SECOND, Extrusion(step, 2.), deadline)
                report["commanded_mm"] += step
                observe()
            if not watch or report["refill_count"] < REFILL_LIMIT:
                clock.sleep(.35)
                observe()
        finally:
            if watch:
                watch.phase = "idle_check"
            if serial.phase == "active" and driver.session.ready:
                driver.idle()
                report["idle_ack"] = True
        driver.mode(0)
        report["idle_verified"] = True
        # Allow the brake to settle, then check a full quiet window on the same
        # stream before releasing the adapter or allowing any XY travel.
        if watch:
            report["output_seen"] = supervisor.output_seen
            # Apply the allowance already measured against compression plus
            # the ordinary IDLE margin, up to the configured recoil ceiling.
            recoil_limit = min(COMPRESSED_RECOIL_MM, watch.peak - watch.origin + .25)
            _idle_window(supervisor, driver, origin, watch.peak, gate=gate, recoil_limit=recoil_limit)
            remaining = budget - report["commanded_mm"]
            if (not supervisor.output_seen and report["refill_count"] == REFILL_LIMIT
                    and 0 < remaining <= _MAX_IDLE_TAIL_MM):
                # The final verified refill can leave a few mm to purge. Keep
                # the box in IDLE so this tail cannot request another refill.
                anchor = report["idle_wheel"]
                def check_idle_tail():
                    supervisor._active()
                    driver.mode(0)
                    if driver.connection_mask() != mask or driver.inlet_mask() != supervisor.inlets:
                        raise CfsError("Route changed during the final IDLE purge")
                    if driver.buffer_state() not in (0, 1) or abs(driver.wheel_position()-anchor) > STOPPED_SPAN_MM + slop:
                        raise CfsError("Buffer or wheel changed during the final IDLE purge")
                while report["commanded_mm"] < budget:
                    check_idle_tail()
                    report["last_temperature"] = hot()
                    adapter.execute(Action.CAPTURE_SECOND, Extrusion(1., 2.), deadline)
                    report["commanded_mm"] += 1
                    check_idle_tail()
                _idle_window(supervisor, driver, origin, watch.peak, gate=gate,
                             recoil_limit=recoil_limit, require_neutral=True)
                report["idle_tail_mm"] = remaining
            return
    clock.sleep(.25)
    supervisor.low = supervisor.high = driver.wheel_position()
    for _ in range(11):
        report["buffer"] = supervisor._observe(driver)
        clock.sleep(.1)
    driver.mode(0)
    report.update(wheel_span=supervisor.high-supervisor.low, forward_mm=origin-supervisor.low)


def _idle_window(supervisor, driver, origin, peak, *, gate=2, recoil_limit=.25, require_neutral=False):
    """Allow bounded spring-back only in verified IDLE. End on a full quiet second."""
    clock, report = supervisor.clock, supervisor.nozzle
    show_gates = getattr(supervisor, "show_gates", None)
    mask = slot_mask(gate)
    start = last = clock.now()
    stable = None
    band = STOPPED_SPAN_MM + getattr(supervisor, "encoder_slop_mm", 0.)
    while clock.now() - start < 12.:
        supervisor._active()
        driver.mode(0)
        if driver.connection_mask() != mask or driver.inlet_mask() != supervisor.inlets:
            raise CfsError("Route changed while awaiting idle")
        state, wheel = driver.buffer_state(), driver.wheel_position()
        now = clock.now()
        if not 0 <= now - last <= MAX_SAMPLE_GAP:
            raise CfsError("Gap in IDLE wheel observations")
        last = now
        if state == 2 or not -band <= wheel - (origin - peak) <= recoil_limit:
            raise CfsError("Unexpected tension or wheel travel in IDLE")
        if show_gates:
            show_gates(mask, state, wheel)
        if require_neutral and state != 0:
            stable = None
            clock.sleep(.1)
            continue
        if stable is None:
            stable, low, high = now, wheel, wheel
        low, high = min(low, wheel), max(high, wheel)
        if high - low > band:
            stable, low, high = clock.now(), wheel, wheel
        if now - stable >= QUIET_SECONDS:
            report.update(buffer=state, wheel_span=high-low, forward_mm=origin-wheel,
                          settled_seconds=now-stable, idle_wheel=wheel)
            return
        clock.sleep(.1)
    if require_neutral:
        raise CfsError("No stationary neutral buffer window after the final IDLE purge")
    raise CfsError("No stationary wheel window in IDLE")
