# SPDX-License-Identifier: GPL-3.0-only
"""One supervised paired MMU_UNLOAD / MMU_LOAD using the measured K1 route."""

from math import isfinite

from .arrival_trial import _TOTAL_RECOIL_MM
from .driver import WireProfile
from .flowguard import REFILL_DISTANCE_TOLERANCE_MM, initial_refill_matches
from .load_operator import DRAW_LIMIT_MM, DRAW_SPAN_MM, MAX_FEED_MM, PROFILE, _CAPTURE_PEAK_MM
from .nozzle_trial import NozzleDriver, PathSerial, PRIME_TOTAL, REFILL_LIMIT
from .protocol import CfsError, slot_mask
from .read_first import REPLY_TIMEOUT
from .roundtrip import (Observation, _UnloadSerial, _connected, _grip_and_purge, _print_job_runout,
                        _prompt, _reload, _route, _source, _unload)
from .slot3_rewind import MAX_SAMPLE_GAP, POLL_SECONDS, QUIET_SECONDS, STOPPED_SPAN_MM
from .unit import Path, Selection


UNLOAD = "MMU_UNLOAD RESTORE=0"
LOAD = "MMU_LOAD TOOL=2 RESTORE=0"
LOADED = Selection(Path.LOADED, 2, 2)
EMPTY = Selection(Path.EMPTY, 2, 2)
# The wheel can ease back after the stage 6 link has closed. These limits
# apply only to the read-only handoff with continuous slot 3 compression.
_ARRIVAL_HANDOFF_RECOIL_MM = .10
_ARRIVAL_HANDOFF_BAND_MM = .010


def _full_prime(grip, nozzle, *, neutral_start=False, draw=False, encoder_slop_mm=0.):
    steps = grip["extruded_mm"]
    forward = nozzle["forward_mm"]
    if draw and not (neutral_start and type(steps) is int and steps > 7
                     and 0 <= grip["draw_span_mm"] <= DRAW_SPAN_MM + encoder_slop_mm):
        return False
    limit = DRAW_LIMIT_MM if draw else (26 if neutral_start else 5)
    if neutral_start:
        # The first refill replaces the buffer draw made during grip, before
        # the PRINT phase's E counter begins. Count it once for the six-burst
        # limit, but compare only the later travel to the PRINT-phase draw.
        recovered = nozzle.get("recovered_initial_refill") is True
        if not (grip.get("neutral_to_tension") is True and grip["neutral"] is False
                and 258. <= grip["temperature"] <= 262.
                and nozzle["start_buffer"] in ((0, 1) if recovered else (2,))
                and nozzle["refills"] and nozzle["refills"][0]["e"] == 0):
            return False
        first = nozzle["refills"][0]["forward_mm"]
        if "initial_draw_mm" in nozzle:
            if nozzle["initial_draw_mm"] != steps or not initial_refill_matches(steps, first):
                return False
        elif not (23.5 if recovered else 24.) <= first <= 28.:
            return False
        if not recovered:
            forward -= nozzle["refills"][0]["forward_mm"]
    elif grip["neutral"] is not True or "neutral_to_tension" in grip or nozzle.get("start_buffer", 0) != 0:
        return False
    previous = nozzle["previous_mm"]
    expected_previous = 48 if neutral_start and nozzle.get("partial_purge_carried") is True else 0
    return (type(steps) is int and 1 <= steps <= limit
            and 0 <= grip["wheel_span"] <= STOPPED_SPAN_MM + encoder_slop_mm
            and previous == expected_previous and type(nozzle["commanded_mm"]) is int
            and grip["extruded_mm"] + previous + nozzle["commanded_mm"] == PRIME_TOTAL
            and nozzle["idle_ack"] is True and nozzle["idle_verified"] is True
            and nozzle["settled_seconds"] >= QUIET_SECONDS
            and 0 <= nozzle["wheel_span"] <= STOPPED_SPAN_MM + encoder_slop_mm
            and nozzle["buffer"] == 0 and 0 < nozzle["refill_count"] == len(nozzle["refills"]) <= REFILL_LIMIT
            and nozzle["commanded_mm"] - 32 <= forward <= nozzle["commanded_mm"] + REFILL_DISTANCE_TOLERANCE_MM)


def _arrival_ok(arrival, anchor):
    return (arrival["stage6_completed"] is True and arrival["pc14"] == "present"
            and arrival["hub_mask"] == "0x04" and arrival["buffer_state"] == 1
            and 0 < arrival["forward_mm"] <= MAX_FEED_MM
            and arrival["wheel_settled_seconds"] >= QUIET_SECONDS
            and 0 <= arrival["settled_span_mm"] <= STOPPED_SPAN_MM
            and abs(anchor - arrival["wheel"]) <= .05)


def prior_wheel(record, layout):
    """An archived cycle is provenance only. Reconcile live before committing Loaded."""
    return cycle_wheel(_source(record, layout, history=True)["mmu"])


def cycle_wheel(mmu):
    load = mmu["cfs_load"]
    cycle, arrival, nozzle = load["cycle"], load["arrival"], load["nozzle"]
    after_pull = (mmu["filament"] == "Unknown" and cycle.get("continued") is True
                  and mmu["tool"] == mmu["gate"] == -1)
    recovered = (cycle.get("after_arrival") is True and cycle.get("previous_commands") == [UNLOAD, LOAD]
                 and cycle.get("commands") == [LOAD] and arrival.get("settled_after_deadline") is True)
    paired = (mmu["filament"] == "Loaded" and mmu["tool"] == mmu["gate"] == 2
              and cycle.get("output_confirmed") is True and (cycle.get("commands") == [UNLOAD, LOAD] or recovered))
    if not ((after_pull or paired) and mmu["cfs_slot3_trial"] == "complete"
            and cycle["stage"] == "complete" and cycle["cleared"] is True
            and all(cycle[k] is True for k in ("released_before_cut", "full_depth", "released_after_cut"))
            and 1. <= cycle["start_mm"] <= 32. and cycle["gear_release_mm"] == 12.
            and 950. <= cycle["finish_mm"] <= 1120.
            and _arrival_ok(arrival, cycle["grip_anchor"])
            and _full_prime(load["grip"], nozzle, neutral_start=recovered and cycle.get("neutral_at_cutoff") is True,
                            draw=cycle.get("prior_draw_mm") == 7)):
        raise CfsError("Expected a completed, settled slot 3 reload and purge")
    # The first supervised AFTER_PULL recorded the grip anchor and net travel.
    # Subsequent cycles also save the measured absolute endpoint.
    anchor = cycle["grip_anchor"]
    if cycle.get("prior_draw_mm") == 7:
        end = load["grip"]["end_wheel"]
        if not (cycle.get("partial_grip_mm") == 3 and cycle.get("draw_commands") == [LOAD]
                and abs(end - anchor) <= load["grip"]["draw_span_mm"]):
            raise CfsError("Inconsistent neutral draw endpoint")
        anchor = end
    estimate = anchor - nozzle["forward_mm"]
    wheel = cycle["final_wheel"] if paired else estimate
    if not isfinite(wheel) or abs(wheel - estimate) > .05:
        raise CfsError("Inconsistent slot 3 wheel history")
    return wheel


class SupervisedCycle:
    """A narrow external unit bound only during each registered G-code dispatch.

    The extra quiet windows measure the filament, never shaft speed. An operator
    continuously supervises the independent printer and CFS stops.
    """

    def __init__(self, owner, adapter, deadline, *, after_arrival=False, on_sample=None):
        self.owner, self.host = owner, owner.host
        self.encoder_slop_mm = getattr(owner, "encoder_slop_mm", 0.)
        self.on_sample = on_sample
        self.adapter, self.deadline = adapter, deadline
        self.snapshot = {}
        self.report = owner.cycle
        self.after_arrival = after_arrival
        self.neutral_start = after_arrival and self.report.get("neutral_at_cutoff") is True
        self.held_buffer = 0 if self.neutral_start else 1
        self.arrival_recoil = None
        if after_arrival and "prior_draw_mm" in self.report:
            self.report.update(draw_commands=self.report["commands"], draw_windows=self.report["windows"],
                               draw_anchor=self.report["grip_anchor"], stage="occupied")
        elif after_arrival and "partial_grip_mm" in self.report:
            # Keep the original unload/load provenance and the intervening
            # partial load separate. This permit can only finish the latter.
            self.report.update(partial_commands=self.report["commands"], partial_windows=self.report["windows"],
                               partial_anchor=self.report["grip_anchor"], stage="occupied")
        elif after_arrival:
            self.report.update(previous_commands=self.report["commands"], previous_windows=self.report["windows"],
                               after_arrival=True, stage="occupied")
        self.report.update(commands=[], windows={}, hub_idle_confirmed=False)

    def _window(self, name, driver, wheel, hub, buffers, *, tolerance=STOPPED_SPAN_MM, recoil=None):
        clock = self.owner.clock
        last = clock.now()
        if recoil is not None:
            deadline = min(self.deadline, last + 3.)
            peak = wheel
            capture_limit = getattr(self.owner, "capture_peak_limit_mm", _CAPTURE_PEAK_MM + self.encoder_slop_mm)
            minimum = wheel + self.owner.result["forward_mm"] - capture_limit
            evidence = self.report["arrival_handoff"] = dict(reference_wheel=wheel, reverse_limit_mm=recoil)
        quiet_band = (STOPPED_SPAN_MM if recoil is None else _ARRIVAL_HANDOFF_BAND_MM) + self.encoder_slop_mm
        first = None
        while True:
            self.owner._active()
            buffer = _route(self.owner, driver, hub, buffers)
            current = driver.wheel_position()
            now = clock.now()
            if not 0 <= now - last <= MAX_SAMPLE_GAP:
                raise CfsError(f"Wheel sample gap during {name}")
            if recoil is not None:
                peak = max(peak, current)
                evidence.update(wheel=current, advance_mm=peak-current, reverse_mm=peak-wheel)
                if now >= deadline:
                    raise CfsError("Filament did not settle during ARRIVAL")
                if current < minimum or peak - current > quiet_band or peak - wheel > recoil:
                    raise CfsError("Wheel position changed during ARRIVAL")
            elif abs(current - wheel) > tolerance + self.encoder_slop_mm:
                raise CfsError(f"Wheel position changed during {name}")
            if first is None:
                first, low, high = now, current, current
            low, high = min(low, current), max(high, current)
            if high - low > quiet_band:
                if recoil is None:
                    raise CfsError(f"Filament moved during {name}")
                first, low, high = now, current, current
            if self.on_sample:
                self.on_sample(hub, buffer, current)
            if now - first >= QUIET_SECONDS:
                self.owner._active()
                self.snapshot.update(inlet_mask=self.owner.expected_inlets, hub_mask=hub, buffer=buffer, wheel=current)
                self.report["windows"][name] = dict(seconds=now-first, span_mm=high-low, wheel=current)
                return current
            last = now
            clock.sleep(POLL_SECONDS)

    def _boundary(self, stage, driver, wheel):
        mask = slot_mask(self.owner.gate)
        hub, buffers = {Observation.START: (mask, (2,)), Observation.FINISH: (0, (0, 2)),
                        Observation.ARRIVAL: (mask, (self.held_buffer,))}[stage]
        if stage is Observation.ARRIVAL and self.arrival_recoil is not None:
            return self._window(stage.name, driver, wheel, hub, buffers, recoil=self.arrival_recoil)
        self._window(stage.name, driver, wheel, hub, buffers)

    def select_arrival_buffer(self, buffer):
        if buffer not in (0, 1):
            raise CfsError("Unexpected buffer at the confirmed arrival")
        self.held_buffer = buffer
        self.neutral_start = buffer == 0
        if self.neutral_start:
            self.report["bounded_neutral_draw"] = True
        elif self.owner.compressed_warmup:
            # Allow late relaxation with headroom for wheel play. The early
            # capture recoil still shares the total travel cap.
            arrival = self.owner.result
            reverse = arrival["max_reverse_excursion_mm"]
            early = arrival.get("capture_recoil_mm", 0.)
            remaining = min(_ARRIVAL_HANDOFF_RECOIL_MM + early, _TOTAL_RECOIL_MM) + self.encoder_slop_mm - reverse
            if remaining > _ARRIVAL_HANDOFF_BAND_MM:
                self.arrival_recoil = remaining

    def _read_path(self, name, wheel, *, hub=None, buffers=(0,), **kwargs):
        owner, hw = self.owner, self.host.hardware
        if hub is None:
            hub = slot_mask(owner.gate)
        # No PRINT frame is available on this independent pinned connection.
        with _connected(owner, PathSerial(hw.path, owner.clock, owner._active, hw.opener)) as session:
            return self._window(name, NozzleDriver(session, PROFILE), wheel, hub, buffers, **kwargs)

    def _read_loaded(self, name, wheel, *, buffer=0, **kwargs):
        return self._read_path(name, wheel, buffers=(buffer,), **kwargs)

    def check_geometry(self):
        layout = self.adapter.layout
        xyz = self.adapter._bucket_position(self.deadline)
        geometry = self.owner._status("toolhead")
        if xyz[1] > layout.safe_y or any(
                not lo <= value <= hi for point in (layout.cut_start_position, layout.cut_position)
                for value, lo, hi in zip(point, geometry["axis_minimum"], geometry["axis_maximum"])):
            raise CfsError("Check the starting position and cutter clearance before the cycle")

    def run(self):
        owner, host = self.owner, self.host
        if (owner.starting_wheel is None or owner.pull is not None or host.selection != Selection(Path.UNKNOWN)
                or not 0 < owner._status("extruder")["temperature"] <= 50.):
            raise CfsError("Expected fresh, cold slot 3 cycle conditions")
        owner._active()
        self.check_geometry()
        if self.after_arrival:
            self.baseline = self._read_loaded("held", owner.starting_wheel, buffer=self.held_buffer)
        else:
            self.baseline = self._read_loaded("initial", owner.starting_wheel, tolerance=.05)
        with _print_job_runout(owner):
            if not self.after_arrival:
                host.commit(LOADED)
                host._dispatch_cycle_command(UNLOAD, self)
                owner._active()
                if host.selection != EMPTY or self.report["commands"] != [UNLOAD]:
                    raise CfsError("MMU_UNLOAD did not commit a clear path")
            host._dispatch_cycle_command(LOAD, self)
        owner._active()
        expected = [LOAD] if self.after_arrival else [UNLOAD, LOAD]
        if self.report["commands"] != expected or self.report["stage"] != "exited":
            raise CfsError("MMU_LOAD did not finish the purge and exit")
        # Ask for physical output only once the sequence has finished. A G-code
        # acknowledgement cannot establish nozzle delivery or hopper return.
        _prompt(owner, Observation.OUTPUT, self.deadline)
        self.report["final_wheel"] = self._read_loaded("final", owner.nozzle["idle_wheel"])
        owner._active()
        self.report.update(stage="complete", output_confirmed=True)
        host.commit(LOADED)

    def unload(self, *, restore):
        if self.after_arrival or restore or self.host.selection != LOADED or self.report["commands"]:
            raise CfsError("Expected one slot 3 unload without position restore")
        self.report["commands"].append(UNLOAD)
        owner = self.owner
        owner._active()
        self.cut_and_rewind()

    def cut_and_rewind(self):
        owner = self.owner
        link = _UnloadSerial(owner)
        with _connected(owner, link) as session:
            driver = NozzleDriver(session, WireProfile(REPLY_TIMEOUT, 30., PROFILE.feed_args))
            self._window("before_cut", driver, self.baseline, slot_mask(owner.gate), (0,))
            self.host.commit(Selection(Path.UNKNOWN))
            _unload(owner, self.adapter, self.deadline, link, driver, check_boundary=self._boundary)

    def load(self, tool, *, purge, restore):
        owner = self.owner
        owner._active()
        if tool != 2 or self.host.ttg_map[tool] != 2 or not purge or restore:
            raise CfsError("Only a slot 3 load with purge and no restore is allowed")
        if self.after_arrival:
            if (self.report["commands"] or self.host.selection != Selection(Path.UNKNOWN)
                    or owner.result.get("settled_after_deadline") is not True or owner.checkpoint is None
                    or owner.filament.level is not True or owner.filament.edges_after(owner.checkpoint)):
                raise CfsError("The verified arrival is no longer available")
            self.report["commands"].append(LOAD)
            self.adapter.park_for_load(self.deadline)
            owner.parked = tuple(owner.head.get_position()[:3])
            _grip_and_purge(owner, self.adapter, self.deadline, check_boundary=self._boundary,
                            neutral_grip=self.neutral_start)
        else:
            if (self.host.selection != EMPTY or self.report["commands"] != [UNLOAD]
                    or self.report.get("cleared") is not True or owner.clear_checkpoint is None
                    or owner.filament.level is not False or owner.filament.edges_after(owner.clear_checkpoint)):
                raise CfsError("Expected immediate slot 3 load from the verified empty path")
            self.report["commands"].append(LOAD)
            _reload(owner, self.adapter, self.deadline, check_boundary=self._boundary)
        self.verify_prime()

    def verify_prime(self):
        owner = self.owner
        neutral_start = self.neutral_start or self.report.get("warmup_buffer_released") is True
        if not _full_prime(owner.grip, owner.nozzle, neutral_start=neutral_start,
                           draw=self.report.get("prior_draw_mm") == 7, encoder_slop_mm=self.encoder_slop_mm):
            raise CfsError("The slot 3 purge was incomplete or not neutral")
        self.report["stage"] = "exited"
