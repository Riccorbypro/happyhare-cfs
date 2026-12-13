# SPDX-License-Identifier: GPL-3.0-only
"""Independent, single-use permits for a supervised K1 Max slot 3 load."""

from collections import deque
from dataclasses import dataclass
from hmac import compare_digest
from math import isfinite

from .arrival_trial import (_ArrivalTrace, _EncoderArrivalUnit, _ObservationState,
                            _TrialDriver, _TrialSerial, _steady_wheel, SettlingLimits)
from .driver import Command, Feed, WireProfile
from .klippy_backend import KlippyToolhead
from .nozzle_trial import NozzleDriver, NozzleSerial, grip_evidence, prime
from .protocol import CfsError, ReplyTimeout, Session, slot_mask
from .read_first import ADDRESS, INITIAL_QUIET, REPLY_TIMEOUT
from .rewind_operator import AttendedSupervisor
from .slot3_rewind import MAX_SAMPLE_GAP, POLL_SECONDS, QUIET_SECONDS, STOPPED_SPAN_MM
from .slot3_trial import MMU_STEPS
from .unit import Action, Extrusion, Path, Selection


@dataclass(frozen=True)
class _FeedOnly:
    feed_timeout: float = 10.
    poll_interval: float = 0.015
    wheel_stall_timeout: float = 0.35
    wheel_progress_mm: float = 0.5
    stage_settle: float = 0.07


# A stock CFS capture contains a valid START reply at 6.684 s.
# Give only START more time. The later feed stages keep their own deadlines.
PROFILE = WireProfile(REPLY_TIMEOUT, 6., (0, 0, 0, 0, 0), feed_start_timeout=7.)
# Reject observations outside the preceding rewind's total wheel travel
# (1042.5 mm) and initial pull (24.09 mm), rounded up. These diagnostic
# thresholds cannot stop an in-flight drive. The operator owns the cutoff.
MAX_FEED_MM = 1043.
# The qualified native slot 3 PETG path peaked at 1043.769 mm after PC14.
# Apply the separate peak bound throughout capture, regardless of recoil.
_CAPTURE_PEAK_MM = 1044.
# The observed compression-to-neutral capture relaxed 0.016 mm before
# settling. Keep this within the ordinary passive rebound allowance.
_NEUTRAL_ARRIVAL_REVERSE_MM = .05
SETTLING = SettlingLimits(STOPPED_SPAN_MM, 2.5, 24.1, rebound_seconds=1.5)
PETG_TARGET = 260.
# A later, stationary observation on the compressed slot 3 path was
# +0.0079 mm from the original grip anchor. That endpoint does not identify
# the trip sample. This is a supervised test ceiling, never a stop threshold.
WARMUP_SPAN_MM = .010
# Largest neutral draw span in the three completed windows in
# k1_max_prime_observations.json was 0.015770 mm. This applies only
# during the attended draw, never to a stationary encoder window.
DRAW_SPAN_MM = .016
DRAW_LIMIT_MM = 28
NOZZLE_RECORDS = {"NOZZLE": "grip_record", "CONTINUE": "stopped_record", "PRIME": "refill_record"}
CYCLE_STEPS = {"ROUNDTRIP": "LOADED_AT_CUTOFF", "AFTER_PULL": "QUIET_AT_CUTOFF",
               **dict.fromkeys(MMU_STEPS, "LOADED_AT_CUTOFF")}


class _LoadDriver(_TrialDriver):
    def _request(self, command, data=b"", **kwargs):
        if command != Command.FEED:
            return super()._request(command, data, **kwargs)

        stage = Feed(data[1])
        started = self.trace.clock.now()
        try:
            result = super()._request(command, data, **kwargs)
        except ReplyTimeout as error:
            slot = data[0].bit_length()
            timed_out = self.trace.clock.now()
            self.trace.record("feed_timeout", at=timed_out, slot=slot, stage=stage.value,
                              elapsed_seconds=timed_out - started)
            raise ReplyTimeout(f"{error} during slot {slot} feed stage {stage.value} ({stage.name})") from error

        if stage in (Feed.START, Feed.PREPARE):
            self.trace.record("start_reply" if stage == Feed.START else "prepare_reply", raw=result.hex())
            if result != (b"\x00" if stage == Feed.START else b""):
                raise CfsError("Unexpected stock feed reply")
        return result


class _Arrival(_EncoderArrivalUnit):
    settling_limits = SETTLING

    def _prepare_feed(self):
        # Previously parked in IDLE. No preload, tighten or mode changes.
        if self.driver.connection_mask() or self.driver.buffer_state() != self.rest:
            raise CfsError("The parked CFS path changed before feed")

    def _arrival_observed(self, switch, baseline, start):
        arrived = super()._arrival_observed(switch, baseline, start)
        last = self.driver.trace.events[-1]
        if (not arrived and last["event"] == "stage5_reply"
                and last["position_mm"] <= self.pre_edge_minimum):
            raise CfsError("No PC14 edge within the permitted rewind travel")
        return arrived


class _WarmupWindow:
    """Enforce every overlapping quiet second as well as the full ramp."""

    def __init__(self, original=None, *, encoder_slop_mm=0.):
        self.samples = deque()
        self.original = original
        self.encoder_slop_mm = encoder_slop_mm

    def check(self, point):
        now, wheel = point["t"], point["wheel"]
        if self.samples:
            gap = now - self.samples[-1][0]
            point["gap_seconds"] = gap
            if not 0 < gap <= MAX_SAMPLE_GAP:
                raise CfsError("Gap in the compressed warmup wheel readings")
        self.samples.append((now, wheel))
        # Keep the older bracketing sample. Dropping it could admit a
        # step between two disjoint one-second windows.
        while len(self.samples) > 1 and now - self.samples[1][0] >= QUIET_SECONDS:
            self.samples.popleft()
        positions = [position for _, position in self.samples]
        self.low, self.high = min(positions), max(positions)
        point.update(window_span_mm=self.high-self.low, window_seconds=now-self.samples[0][0],
                     advance_mm=point["high"]-wheel)
        if (point["window_span_mm"] > STOPPED_SPAN_MM + self.encoder_slop_mm
                or point["advance_mm"] > STOPPED_SPAN_MM + self.encoder_slop_mm
                or (self.original is not None and wheel-self.original > WARMUP_SPAN_MM + self.encoder_slop_mm)
                or point["span_mm"] > WARMUP_SPAN_MM + self.encoder_slop_mm):
            raise CfsError("CFS wheel changed during compressed warmup")


class AttendedLoad:
    """The slot 3 permits and the shared, single-gate load stages."""

    # The historical permits and their recovery records are PETG only.
    # Native manual commands override these values for the active gate.
    material = "PETG"
    heat_target = PETG_TARGET
    heat_ceiling = 270.
    encoder_slop_mm = 0.
    compressed_warmup = False
    allow_neutral_arrival = False
    allow_bounded_post_edge_travel = False
    allow_neutral_warmup = False
    tool = 2
    gate = 2
    expected_inlets = 15
    expected_map = (0, 1, 2, 3)

    def __init__(self, host):
        self.host = host
        self.clock = host.hardware.clock
        self.trace = _ArrivalTrace(self.clock)
        self.result = {}
        self.grip = {}
        self.grip_samples = []
        self.capture = {}
        self.capture_samples = deque(maxlen=32)
        self._warming = None
        self.nozzle = {}
        self.previous_e = 0
        self.start_buffer = None
        self.refilled = False
        self.output_seen = False
        self._witness_proof = None
        self.cycle = {}
        self.pull = None
        self.starting_wheel = None
        self._cycle_client = None
        self.clear_checkpoint = None
        self.cutting = False
        self.heating = False
        self.checkpoint = None
        self.parked = None

    def status(self):
        return dict(arrival=self.result.copy(), grip=self.grip.copy(), cycle=self.cycle.copy(),
                    grip_samples=[point.copy() for point in self.grip_samples],
                    capture=self.capture.copy(), capture_samples=[point.copy() for point in self.capture_samples],
                    nozzle={k: list(v) if k == "samples" else v for k, v in self.nozzle.items()},
                    trace=list(self.trace.events), motion_attempted=self.trace.motion_attempted)

    def _status(self, name):
        return self.host.printer.lookup_object(name).get_status(self.clock.now())

    def _print_idle(self):
        return self._status("print_stats")["state"] == "standby"

    def _guard(self, *, require_xyz=True):
        host = self.host
        bypass = host.cfs_inputs.get("bypass_runout_pin")
        if (host._motion is not None or host.pause_resume.is_paused
                or (bypass is not None and bypass.level is not False)
                or host.cfs.state in ("stopped", "reading", "failed")
                or tuple(host.ttg_map) != self.expected_map or not host.hardware.layout.k1_purge_bucket
                or not self._print_idle()
                or self._status("heater_bed")["target"] != 0
                or self._status("extruder")["target"] != (self.heat_target if self.heating else 0)
                or (not self.cutting and host.cfs_inputs["cutter_pin"].level is not False)
                or (require_xyz and not set("xyz").issubset(self._status("toolhead")["homed_axes"]))):
            raise CfsError("Lost idle, homing, cutter, bypass, heat or tool map conditions")
        if self.parked is not None and tuple(self.head.get_position()[:3]) != self.parked:
            raise CfsError("Bucket position changed")
        if self.checkpoint is not None and (self.filament.level is not True
                                            or self.filament.edges_after(self.checkpoint)):
            raise CfsError("PC14 did not stay present after arrival")

    def _active(self, *, finishing_feed=False):
        self.host._slot3_trial._check_deadline()
        if (self.starting_wheel is not None and not finishing_feed
                and (self._cycle_client is None or self._cycle_client.is_closed())):
            raise CfsError("Lost the supervised MMU cycle client")
        self._guard()
        return True

    def witness(self, request):
        """The same local operator can end PRIME early on visible nozzle output."""
        proof = request.get_str("proof", "")
        if (self.starting_wheel is not None or self._witness_proof is None or not proof.isascii() or self.output_seen
                or self.host._slot3_trial.state != "running" or not self.nozzle.get("commanded_mm")
                or self.nozzle.get("idle_ack") or not compare_digest(self._witness_proof, proof)):
            request.send(dict(accepted=False))
            return
        self.output_seen = True
        request.send(dict(accepted=True))

    def prepare(self, request):
        op = request.get_str("operation")
        try:
            host = self.host
            if self.gate != 2:
                raise CfsError("The supervised trial is restricted to slot 3")
            host._require_slot3_host_idle()
            if host._slot3_trial.state == "offered":
                raise CfsError("A supervised operation is already reserved")
            confirmations = dict(ARRIVAL="CLEAR_AT_CUTOFF", GRIP="QUIET_AT_CUTOFF", **CYCLE_STEPS,
                                 **dict.fromkeys(NOZZLE_RECORDS, "AT_CUTOFF"))
            if (op not in confirmations or request.get_str("confirmation") != confirmations[op]
                    or not AttendedSupervisor._authorized(request.get_str("proof"), op.lower())):
                raise CfsError("Missing local load authorization")
            neutral = request.get_str("neutral_at_cutoff", "")
            if neutral and (op != "AFTER_ARRIVAL" or neutral != "NEUTRAL_AT_CUTOFF"):
                raise CfsError("Neutral grip is restricted to a supervised arrival continuation")
            self.head = host.hardware.toolhead_adapter.toolhead
            self.filament = host.hardware.toolhead_adapter.filament
            self._guard()
            if self._status("idle_timeout")["state"] not in ("Ready", "Idle"):
                raise CfsError("Wait for the printer to be idle")
            if op == "ARRIVAL":
                if self.filament.level is not False or self._status("extruder")["temperature"] > 50.:
                    raise CfsError("Arrival requires a cold toolhead and clear PC14")
            elif op in CYCLE_STEPS:
                from .roundtrip import require_loaded, require_pull
                if (host._slot3_trial.state != "unavailable" or self.filament.level is not True
                        or not 0 < self._status("extruder")["temperature"] <= 50.):
                    raise CfsError("Round trip requires a fresh cold controller with PC14 occupied")
                self.pull = None
                if op in MMU_STEPS:
                    if request.get_str("supervision") != "WATCHING_BOTH_STOPS":
                        raise CfsError("The continuous cycle requires supervision at both stops")
                    if op == "AFTER_ARRIVAL":
                        from .arrival_recovery import recover_arrival, recover_draw, recover_partial_grip
                        arrival = request.get_str("arrival_record", "")
                        partial = request.get_str("partial_grip_record", "")
                        draw = request.get_str("draw_record", "")
                        if sum(map(bool, (arrival, partial, draw))) != 1 or (not arrival and not neutral):
                            raise CfsError("Expected one matching slot 3 arrival or grip record")
                        if draw:
                            self.cycle, self.result, self.starting_wheel = recover_draw(draw, host.hardware.layout)
                            self.cycle["prior_draw_mm"] = 7
                        elif partial:
                            self.cycle, self.result, self.starting_wheel = recover_partial_grip(
                                partial, host.hardware.layout)
                            self.cycle["partial_grip_mm"] = 3
                        else:
                            self.cycle, self.result, self.starting_wheel = recover_arrival(
                                arrival, host.hardware.layout)
                        if neutral:
                            self.cycle["neutral_at_cutoff"] = True
                        self.inlets = 15
                    else:
                        from .mmu_cycle import prior_wheel
                        self.starting_wheel = prior_wheel(request.get_str("loaded_record"), host.hardware.layout)
                elif op == "AFTER_PULL":
                    self.pull = require_pull(request.get_str("pull_record"), host.hardware.layout)
                else:
                    require_loaded(request.get_str("loaded_record"), host.hardware.layout)
                self.checkpoint = self.filament.checkpoint()
                if neutral and self.checkpoint != 0:
                    raise CfsError("PC14 changed since restart before neutral grip")
            elif op in NOZZLE_RECORDS:
                if host._slot3_trial.state != "unavailable" or self.filament.level is not True:
                    raise CfsError("Nozzle advance needs a fresh locked controller and occupied PC14")
                record = request.get_str(NOZZLE_RECORDS[op])
                self.result, self.grip, self.inlets, self.anchor, self.start_buffer = grip_evidence(
                    record, host.hardware.layout, continuation=op == "CONTINUE", refilled=op == "PRIME")
                self.refilled = op == "PRIME"
                self.previous_e = 0 if op == "NOZZLE" else 26
                if self.refilled and self.start_buffer == 2:
                    self.previous_e += 26
                self.checkpoint = self.filament.checkpoint()
            elif (self.checkpoint is None or self.parked is None or self.result.get("buffer_state") != 1
                  or self.clock.now() - self.arrived_at > 600.):
                raise CfsError("A recent compressed, settled arrival is required")
            self.issued = self.clock.now()
            timeout = 930. if op in CYCLE_STEPS else 320.
            deadline = self.issued + {"ARRIVAL": 42., "GRIP": 190., "AFTER_ARRIVAL": 570.}.get(op, timeout)
            permit = host._offer_slot3_trial(op, self, deadline=deadline)
            if self.refilled or op in CYCLE_STEPS:
                self._witness_proof = request.get_str("proof")
        except (CfsError, OSError, KeyError, AttributeError, TypeError, IndexError, ValueError, OverflowError) as error:
            request.send(dict(accepted=False, reason=str(error) if isinstance(error, CfsError)
                              else "Check local proof and required K1 inputs"))
            return
        request.send(dict(accepted=True, permit=permit))

    def run_cycle(self, request):
        """Keep the complete normal-command pair inside one Kalico G-code lock."""
        host = self.host
        try:
            with host.gcode.get_mutex():
                host._require_slot3_host_idle()
                operation = request.get_str("operation", "MMU_CYCLE")
                if operation not in MMU_STEPS:
                    raise CfsError("Expected a reserved Happy Hare command")
                self._cycle_client = request.get_client_connection()
                try:
                    host._slot3_trial.run(operation, request.get_str("permit", ""))
                finally:
                    self._cycle_client = None
        except (CfsError, OSError, ImportError, host.gcode.error) as error:
            request.send(dict(complete=False, reason=str(error)))
            return
        request.send(dict(complete=True))

    def run(self, op, deadline):
        host = self.host
        if self.gate != 2:
            raise CfsError("The supervised trial is restricted to slot 3")
        self._active()
        if self.clock.now() - self.issued > 5.:
            raise CfsError("The local load command was delayed")
        hw = host.hardware
        adapter = KlippyToolhead(self.head, self.clock, hw.layout, hw.inputs, permit_motion=self._active,
                                 xy_speed=60., z_speed=10.)
        if op in CYCLE_STEPS:
            from .roundtrip import round_trip
            try:
                if op in MMU_STEPS:
                    from .mmu_cycle import SupervisedCycle
                    return SupervisedCycle(self, adapter, deadline, after_arrival=op == "AFTER_ARRIVAL").run()
                return round_trip(self, adapter, deadline)
            finally:
                self._witness_proof = None
        if op == "ARRIVAL":
            if self.filament.level is not False:
                raise CfsError("PC14 is occupied")
            adapter.park_for_load(deadline)
            self.parked = tuple(self.head.get_position()[:3])
        elif op == "GRIP":
            adapter._require_parked(deadline)
        # Neither a tip at PC14 nor initial gear uptake qualifies as a nozzle load.
        host.commit(Selection(Path.UNKNOWN))
        session = Session(self.clock, ADDRESS, *hw.expected_identity, strict=True)
        if op in NOZZLE_RECORDS:
            transport = NozzleSerial(hw.path, self.clock, self._active, hw.opener)
        else:
            transport = _TrialSerial(hw.path, self.clock, self._active, hw.opener,
                                     allow_motion=op == "ARRIVAL", allow_setup=False,
                                     trace=self.trace if op == "ARRIVAL" else None)
        host._slot3_trial.transport_open = True
        try:
            if transport.read_until(self.clock.now() + INITIAL_QUIET) is not None:
                raise CfsError("Unexpected traffic on the CFS bus")
            session.reconcile(transport, REPLY_TIMEOUT)
            if op == "ARRIVAL":
                self._arrival(_LoadDriver(session, PROFILE, self.trace))
            elif op in NOZZLE_RECORDS:
                driver = NozzleDriver(session, PROFILE)
                self.low = self.high = self.anchor
                driver.mode(0)
                if self._observe(driver, allow_tension=self.start_buffer == 2) != self.start_buffer:
                    raise CfsError("Nozzle test buffer changed before parking")
                adapter.park_for_load(deadline)
                self.parked = tuple(self.head.get_position()[:3])
                self._capture(driver, adapter, deadline, nozzle=transport)
            else:
                self._capture(_TrialDriver(session, PROFILE, _ArrivalTrace(self.clock)), adapter, deadline)
        finally:
            self._witness_proof = None
            session.disconnect()
            transport.close()
            host._slot3_trial.transport_open = False
        self._active()
        if op != "ARRIVAL":
            self.parked = None
            adapter.leave_purge(deadline)

    def shared_path_clear(self):
        return self.filament.level is False

    def execute(self, *_args):
        raise CfsError("No toolhead actions during CFS feed")

    @property
    def feed_limit_mm(self):
        return MAX_FEED_MM + self.encoder_slop_mm

    @property
    def capture_peak_limit_mm(self):
        return self.feed_limit_mm + (_CAPTURE_PEAK_MM - MAX_FEED_MM)

    def _arrival(self, driver):
        gate = self.gate
        mask = slot_mask(gate)
        unit = _Arrival(driver, self, _ObservationState(), _FeedOnly())
        baseline = self.filament.checkpoint()
        unit.confirm_empty()
        unit.rest = driver.buffer_state()
        self.inlets = driver.inlet_mask()
        if self.clear_checkpoint is not None and self.inlets != self.expected_inlets:
            raise CfsError(f"Inlet mask changed before slot {gate + 1} reload")
        if unit.rest not in (0, 2) or self.inlets & mask == 0:
            raise CfsError(f"Unexpected empty-path buffer or missing slot {gate + 1}")
        unit.encoder_slop_mm = self.encoder_slop_mm
        unit.origin = _steady_wheel(driver, self.clock, STOPPED_SPAN_MM + self.encoder_slop_mm)
        feed_limit = self.feed_limit_mm
        unit.pre_edge_minimum = unit.origin - feed_limit
        if self.compressed_warmup:
            unit.capture_minimum = unit.origin - self.capture_peak_limit_mm
        self.trace.record("baseline", wheel=unit.origin, buffer=unit.rest, inlets=self.inlets)
        if self.filament.edges_after(baseline) or driver.inlet_mask() != self.inlets:
            raise CfsError("The parked path changed")
        if self.clear_checkpoint is not None and (
                self.filament.edges_after(self.clear_checkpoint)
                or abs(unit.origin - self.cycle["finish_wheel"]) > STOPPED_SPAN_MM + self.encoder_slop_mm):
            raise CfsError(f"The slot {gate + 1} path changed between unload and feed")
        result = unit._observe_arrival(gate)
        self.trace.deadline = None
        slot = gate + 1
        if driver.inlet_mask() != self.inlets:
            raise CfsError(f"Slot {slot} inlet changed after stage 6")
        samples = [e["value"] for e in self.trace.events if e["event"] == "buffer_state"]
        transition = samples.index(0) if 0 in samples else len(samples)
        neutral = (self.allow_neutral_arrival and result["buffer_state"] == 0
                   and result["max_reverse_excursion_mm"] <= _NEUTRAL_ARRIVAL_REVERSE_MM
                   and 2 <= transition < len(samples)
                   and all(value == 1 for value in samples[:transition])
                   and all(value == 0 for value in samples[transition:]))
        if not neutral and (result["buffer_state"] != 1 or not all(value == 1 for value in samples)):
            raise CfsError(f"Slot {slot} buffer did not stay in compression after stage 6")
        if self.filament.level is not True or len(self.filament.edges_after(baseline)) != 1:
            raise CfsError(f"Slot {slot} toolhead switch changed after stage 6")
        travel = unit.origin - result["wheel"]
        # The native arrival unit caps travel to PC14 and separately bounds
        # the run-on after stage 6. The historical trial retains its total cap.
        if not self.allow_bounded_post_edge_travel and unit.capture_minimum is None and travel > feed_limit:
            raise CfsError(f"Slot {slot} settled travel {travel:.2f} mm exceeds {feed_limit:g} mm")
        self.checkpoint = self.filament.checkpoint()
        self.arrived_at = self.clock.now()
        self.result = dict(result, forward_mm=travel, parked=self.parked)

    def _observe(self, driver, *, allow_tension=False, grip_e=None, capture=False):
        self._active()
        if driver.connection_mask() != slot_mask(self.gate) or driver.inlet_mask() != self.inlets:
            raise CfsError(f"Slot {self.gate + 1} route changed during capture")
        wheel = driver.wheel_position()
        self.observed_wheel = wheel
        self.low, self.high = min(self.low, wheel), max(self.high, wheel)
        if capture or grip_e is not None:
            sampled = self.clock.now()
        if capture:
            # Record the wheel before the limit check. Buffer and temperature
            # belong to this sample only if their existing reads are reached.
            self.capture["sample_count"] += 1
            self.capture_samples.append(dict(t=sampled, phase=self.capture["phase"],
                                             e=self.capture["completed_mm"], wheel=wheel,
                                             low=self.low, high=self.high, span_mm=self.high-self.low))
        if grip_e is not None:
            # Preserve the actual failing sample. A later quiet endpoint
            # cannot establish either the peak or the direction of a pulse.
            point = dict(t=sampled, e=grip_e, wheel=wheel, low=self.low, high=self.high)
            self.grip_samples.append(point)
        if capture and self._warming is not None:
            self._warming.check(self.capture_samples[-1])
        if (self.high - self.low > STOPPED_SPAN_MM + self.encoder_slop_mm
                and not (capture and self._warming is not None and self.capture["phase"] == "warmup")):
            raise CfsError("CFS wheel changed during gear capture")
        state = driver.buffer_state()
        if capture:
            self.capture_samples[-1]["buffer"] = state
        if grip_e is not None:
            point["buffer"] = state
        self._active()
        if state == 2 and not allow_tension:
            raise CfsError("Buffer reached tension")
        return state

    def _record_capture_heat(self, temp, target):
        # Keep an invalid heater reading out of the JSON status as NaN/Inf.
        point = self.capture_samples[-1]
        for name, value in (("temperature", temp), ("target", target)):
            point[name] = value if type(value) in (float, int) and isfinite(value) else None

    def _neutral_grip(self, driver, adapter, heater, deadline):
        """Draw from neutral in IDLE, stopping at the first sign of tension."""
        measured = "prior_draw_mm" in self.cycle or self.cycle.get("bounded_neutral_draw") is True
        previous = self.cycle.get("prior_draw_mm", self.cycle.get("partial_grip_mm", 0))
        if type(previous) is not int or previous not in ((0, 7, 11, 16) if measured else (0, 3)):
            raise CfsError("Unexpected previous slot 3 grip distance")
        limit = DRAW_LIMIT_MM if previous == 7 else 26
        low, high, worst = self.low, self.high, 0.
        if previous in (11, 16):
            previous_low, previous_high = self.cycle["prior_neutral_band"]
            low, high = min(low, previous_low), max(high, previous_high)

        def sample():
            nonlocal low, high, worst
            driver.mode(0)
            state = self._observe(driver, allow_tension=True, grip_e=self.grip.get("extruded_mm", previous),
                                  capture=True)
            if measured:
                worst = max(worst, self.high - self.low)
                low, high = min(low, self.low), max(high, self.high)
                if (high-low > DRAW_SPAN_MM + self.encoder_slop_mm
                        or self.observed_wheel-low > STOPPED_SPAN_MM + self.encoder_slop_mm):
                    raise CfsError("Unexpected cumulative travel or reversal during the neutral draw")
            if state not in (0, 2):
                raise CfsError("Unexpected compression during neutral grip")
            temp, target = heater.get_temp(self.clock.now())
            self._record_capture_heat(temp, target)
            self.grip_samples[-1]["temperature"] = self.capture_samples[-1]["temperature"]
            if not isfinite(temp) or abs(temp - PETG_TARGET) > 2. or target != PETG_TARGET:
                raise CfsError("The PETG temperature left its capture band")
            return state, temp

        state, temp = sample()
        if state != 0:
            raise CfsError("Expected neutral before the first grip step")
        for step in range(previous + 1, limit + 1):
            if measured:
                # Compare the entire step and dwell to the last stationary
                # sample. Retain a separate peak-to-peak bound across steps.
                self.low = self.high = self.observed_wheel
            self.capture["attempted_mm"] = step - previous
            adapter.execute(Action.CAPTURE_FIRST, Extrusion(1., 1.), deadline)
            self.capture["completed_mm"] = step - previous
            self.grip = dict(extruded_mm=step, temperature=temp, neutral=False, neutral_to_tension=False)
            # Sample immediately, and again before moving. Only the final
            # step gets an extended wait for late buffer tension.
            state, temp = sample()
            last = self.clock.now()
            dwell = QUIET_SECONDS if measured else .15
            end = last + (3. if step == limit else dwell)
            while state == 0:
                remaining = end - self.clock.now()
                if remaining <= 0.:
                    break
                self.clock.sleep(min(POLL_SECONDS if measured or step == limit else .15, remaining))
                state, temp = sample()
                now = self.clock.now()
                if measured and not 0 <= now - last <= MAX_SAMPLE_GAP:
                    raise CfsError("Gap in the neutral draw wheel observations")
                last = now
            if state == 2:
                break
        else:
            raise CfsError(f"No tension after {limit} mm of neutral grip")

        for _ in range(10 if measured else 5):
            self.clock.sleep(POLL_SECONDS)
            state, temp = sample()
            now = self.clock.now()
            if measured and not 0 <= now - last <= MAX_SAMPLE_GAP:
                raise CfsError("Gap in the neutral grip tension observations")
            last = now
            if state != 2:
                raise CfsError("The tension indication was transient")
        self.grip.update(neutral_to_tension=True, temperature=temp, wheel_span=self.high - self.low)
        if measured:
            self.grip.update(wheel_span=worst, draw_span_mm=high-low, end_wheel=self.observed_wheel)

    def _capture(self, driver, adapter, deadline, nozzle=None, *, neutral_grip=False, keep_heat=False):
        if neutral_grip and (nozzle is not None or self.checkpoint is None):
            raise CfsError("Neutral grip requires a PC14 checkpoint and a separate grip operation")
        expected = self.start_buffer if nozzle is not None else (0 if neutral_grip else 1)
        self.low = self.high = (self.anchor if nozzle is not None
                                else self.cycle.get("grip_anchor", self.result["wheel"]))
        # Local E counters describe only this capture call. A previous partial
        # grip or nozzle test must never look like an E move during warmup.
        prior = self.cycle.get("prior_draw_mm", self.cycle.get("partial_grip_mm", 0))
        if nozzle is not None:
            prior = self.previous_e + self.grip.get("extruded_mm", 0)
        allow_release = (nozzle is None and self.allow_neutral_warmup and self.checkpoint is not None
                         and not prior and not self.grip)
        self.capture_samples.clear()
        self.capture = dict(kind="nozzle" if nozzle is not None else "neutral_grip" if neutral_grip else "grip",
                            phase="preheat", anchor=self.low, limit_mm=STOPPED_SPAN_MM + self.encoder_slop_mm,
                            sample_count=0,
                            prior_e_mm=prior, attempted_mm=0, completed_mm=0)
        self._warming = None
        if (self.compressed_warmup and nozzle is None and not neutral_grip
                and not self.grip and not prior and not self.previous_e):
            self._warming = _WarmupWindow(self.cycle.get("original_anchor"), encoder_slop_mm=self.encoder_slop_mm)
            self.capture["warmup_limit_mm"] = WARMUP_SPAN_MM + self.encoder_slop_mm
        heater = self.head.get_extruder().get_heater()
        for _ in range(6):
            if neutral_grip:
                driver.mode(0)
            if self._observe(driver, allow_tension=expected == 2, capture=True) != expected:
                raise CfsError("Buffer changed before heating")
            self.clock.sleep(.2)
        self._active()
        grip_verified = False
        try:
            self.capture["phase"] = "warmup"
            if not self.heating:
                self.heating = True
                heater.set_temp(self.heat_target)
            stable = None
            reserve = 120. if nozzle is not None else (45. if neutral_grip else 15.)
            heating_deadline = min(self.clock.now() + 150., deadline - reserve)
            while True:
                if neutral_grip:
                    driver.mode(0)
                state = self._observe(driver, allow_tension=expected == 2, capture=True)
                if state != expected:
                    if not (allow_release and expected == 1 and state == 0):
                        raise CfsError("Buffer changed during heating")
                    # The wheel and route checks just passed, and no E step
                    # has run. Require neutral from here until a guarded draw
                    # proves gear uptake by reaching sustained tension.
                    expected, neutral_grip = 0, True
                    stable = None
                    heating_deadline = min(heating_deadline, deadline - 45.)
                    self.capture["kind"] = "neutral_grip"
                    self.cycle.update(warmup_buffer_released=True, bounded_neutral_draw=True)
                now = self.clock.now()
                temp, target = heater.get_temp(now)
                self._record_capture_heat(temp, target)
                if not isfinite(temp) or temp <= 0. or temp > self.heat_ceiling or target != self.heat_target:
                    raise CfsError("Unexpected hotend temperature or target")
                if abs(temp - self.heat_target) > 2.:
                    stable = None
                elif stable is None:
                    stable = now
                # On the neutral start the initial ramp crossed the top of
                # the band after three 1 mm steps. Wait out the overshoot
                # before drawing. Keep the 258–262 °C limits during uptake.
                elif now - stable >= (15. if neutral_grip else 3.):
                    break
                if now >= heating_deadline:
                    raise CfsError(f"{self.material} temperature did not stabilize")
                self.clock.sleep(.2 if self._warming is not None else .25)

            if nozzle is not None:
                self.capture["phase"] = "prime"
                return prime(self, driver, nozzle, adapter, heater, deadline)
            if self._warming is not None:
                point = self.capture_samples[-1]
                if point["window_seconds"] < QUIET_SECONDS:
                    raise CfsError("Missing quiet window before gear capture")
                self.cycle["warmup"] = dict(anchor=self.capture["anchor"], wheel=point["wheel"],
                                            span_mm=point["span_mm"], window_span_mm=point["window_span_mm"],
                                            window_seconds=point["window_seconds"])
                # Carry a full quiet window into grip. No more drift allowance
                # and no re-anchoring between steps.
                self.low, self.high = self._warming.low, self._warming.high
                self._warming = None
            self.capture["phase"] = "grip"
            if neutral_grip:
                self._neutral_grip(driver, adapter, heater, deadline)
                grip_verified = True
                return
            for i in range(1, 6):
                if self._observe(driver, capture=True) != 1:
                    raise CfsError("Lost compression before a capture step")
                temp, target = heater.get_temp(self.clock.now())
                self._record_capture_heat(temp, target)
                if not isfinite(temp) or abs(temp - self.heat_target) > 2. or target != self.heat_target:
                    raise CfsError(f"The {self.material} temperature left its capture band")
                self.capture["attempted_mm"] = i
                adapter.execute(Action.CAPTURE_FIRST, Extrusion(1., 1.), deadline)
                self.capture["completed_mm"] = i
                self.grip = dict(extruded_mm=i, temperature=temp, neutral=False)
                self.clock.sleep(.15)
                if self._observe(driver, capture=True) == 0:
                    for _ in range(5):
                        self.clock.sleep(.1)
                        if self._observe(driver, capture=True) != 0:
                            raise CfsError("The neutral buffer indication was transient")
                    self.grip.update(neutral=True, wheel_span=self.high - self.low)
                    grip_verified = True
                    return
            raise CfsError("No compression release in 5 mm of commanded extrusion")
        finally:
            if not (keep_heat and grip_verified):
                heater.set_temp(0.)
                self.heating = False
