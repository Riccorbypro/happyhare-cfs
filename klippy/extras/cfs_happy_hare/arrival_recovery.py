# SPDX-License-Identifier: GPL-3.0-only
"""Validate slot 3 arrival and interrupted grip records without accessing hardware."""

from math import isfinite
import time

from .arrival_trial import _REBOUND_MAX_MM, _REBOUND_QUIET_SECONDS, _STAGE6_MAX_POLL_AGE
from .driver import Driver
from .load_operator import MAX_FEED_MM, SETTLING
from .mmu_cycle import LOAD, UNLOAD
from .protocol import CfsError
from .roundtrip import _source
from .slot3_rewind import MAX_SAMPLE_GAP, QUIET_SECONDS, STOPPED_SPAN_MM


_FAULT = "Slot 3 settling deadline elapsed before confirmation"
_THERMAL_FAULT = "The PETG temperature left its capture band"
_DRAW_FAULT = "CFS wheel changed during gear capture"
_CYCLE_FIELDS = {
    "stage", "commands", "windows", "hub_idle_confirmed", "baseline", "released_before_cut",
    "full_depth", "released_after_cut", "start_seconds", "start_wheel", "start_mm", "start_settle",
    "gear_release_mm", "finish_seconds", "finish_wheel", "finish_mm", "finish_settle", "cleared",
}


def _number(value):
    if type(value) not in (float, int) or not isfinite(value):
        raise CfsError("Invalid slot 3 evidence measurement")
    return value


def _failed(mmu, fault=_FAULT, *, require_selection=True):
    levels = mmu["cfs_sensor_levels"]
    if not (mmu["motion_locked"] is True and mmu["cfs_serial_open"] is False
            and mmu["filament"] == "Unknown"
            and (not require_selection or ("tool" in mmu and "gate" in mmu))
            and mmu.get("tool", -1) == mmu.get("gate", -1) == -1
            and mmu.get("ttg_map", [0, 1, 2, 3]) == [0, 1, 2, 3]
            and mmu["cfs_slot3_trial"] == "failed" and mmu["reason_for_pause"] == fault
            and levels["toolhead_runout_pin"] is True and levels["cutter_pin"] is False
            and levels.get("bypass_runout_pin", False) is False):
        raise CfsError("Expected the original locked slot 3 failure with PC14 still present")


def _unloaded(cycle):
    base, pull, parked = (_number(cycle[key]) for key in ("baseline", "start_wheel", "finish_wheel"))
    windows = cycle["windows"]
    if not (set(cycle) == _CYCLE_FIELDS and cycle["stage"] == "feed"
            and cycle["commands"] == [UNLOAD, LOAD] and cycle["hub_idle_confirmed"] is False
            and all(cycle[key] is True for key in ("released_before_cut", "full_depth",
                                                  "released_after_cut", "cleared"))
            and 0 < _number(cycle["start_seconds"]) <= 7. and 0 < _number(cycle["finish_seconds"]) <= 30.
            and 1. <= _number(cycle["start_mm"]) == pull-base <= 32.
            and cycle["gear_release_mm"] == 12. and 950. <= cycle["finish_mm"] == parked-pull <= 1120.
            and set(windows) == {"initial", "before_cut", "START", "FINISH"}):
        raise CfsError("Incomplete or repeated slot 3 geared unload")
    for key, expected in (("initial", base), ("before_cut", base), ("START", pull), ("FINISH", parked)):
        window = windows[key]
        if not (_number(window["seconds"]) >= QUIET_SECONDS and 0 <= window["span_mm"] <= STOPPED_SPAN_MM
                and abs(_number(window["wheel"]) - expected) <= STOPPED_SPAN_MM):
            raise CfsError("Inconsistent slot 3 unload window")
    for key, expected in (("start_settle", pull), ("finish_settle", parked)):
        settle = cycle[key]
        if not (settle["wheel"] == expected and 0 < settle["max_gap_seconds"] <= MAX_SAMPLE_GAP
                and QUIET_SECONDS <= settle["quiet_seconds"] <= settle["seconds"] <= 12.
                and 0 <= settle["span_mm"] <= STOPPED_SPAN_MM):
            raise CfsError("Missing settled slot 3 retract endpoint")
    return parked


def _stationary_reading(check, *, y, extrusion, buffer):
    printer, reading = check["printer"], check["reading"]
    if not (printer["toolhead"]["position"] == [188., y, 40., extrusion]
            and 0 < _number(printer["extruder"]["temperature"]) <= 270.
            and _number(printer["extruder"]["target"]) == _number(printer["heater_bed"]["target"]) == 0.
            and reading["permit"] == "failed" and reading["slot3_path_present"] is True
            and reading["pc14_present"] is True and reading["inlet_mask"] == 15
            and reading["hub_mask"] == 4 and _number(reading["buffer"]) == buffer
            and _number(reading["wheel_span"]) == 0.):
        raise CfsError("Changed route, heat, toolhead or wheel during slot 3 checks")
    return _number(reading["wheel"])


def _later_checks(data, trace_start, edge):
    checks, previous, now = data["checks"], _number(data["recorded"]), time.time()
    if not isinstance(checks, list) or len(checks) != 3:
        raise CfsError("Expected three pinned slot 3 checks")
    cleared = None
    wheels = []
    for check, y in zip(checks, (303.5, 303.5, 285.)):
        printer = check["printer"]
        _failed(printer["mmu"])
        when, watch = _number(check["recorded"]), printer["cfs_pc14_watch"]
        edges = watch["edges"]
        if not (previous < when <= now and watch["available"] is True and watch["level"] is True
                and watch["edge_count"] == len(edges) == 2 and len(edges[0]) == len(edges[1]) == 2
                and edges[0][1] is False and edges[1][1] is True and edges[1][0] == edge
                and 0 < _number(edges[0][0]) < trace_start and (cleared is None or edges[0][0] == cleared)):
            raise CfsError("Stale check or inconsistent slot 3 PC14 history")
        previous, cleared = when, edges[0][0]
        wheels.append(_stationary_reading(check, y=y, extrusion=-12., buffer=1))
    return wheels


def _sample(event):
    raw = event["raw"]
    position = _number(event["position_mm"])
    if len(raw) != 8 or Driver._decode_wheel(bytes.fromhex(raw)) != position:
        raise CfsError("Inconsistent slot 3 encoder bytes")
    return position


def _arrival(data, trace, parked):
    # Only this interrupted capture is eligible. Its last stage-5 poll was
    # already in flight when the MCU timestamped the PC14 rising edge.
    feed_events = ["baseline", "start_reply", "prepare_reply"] + ["stage5_reply"] * 102
    expected = (feed_events + ["pc14_edge", "stage6_write", "stage6_reply"]
                + ["wheel_reply", "hub_mask", "buffer_state"] * 23)
    if [e["event"] for e in trace] != expected:
        raise CfsError("Incomplete or out-of-order slot 3 feed trace")
    baseline, start, prepare = trace[:3]
    polls = trace[3:len(feed_events)]
    switch, write, reply, *tail = trace[len(feed_events):]
    edge, origin = _number(switch["time"]), _number(baseline["wheel"])
    times = [_number(e["time"]) for e in trace if e is not switch]
    if not (times[0] > 0 and all(a < b for a, b in zip(times, times[1:]))
            and baseline["inlets"] == 15 and baseline["buffer"] == 2
            and abs(origin - parked) <= STOPPED_SPAN_MM and start["raw"] == "00" and prepare["raw"] == ""
            and switch["present"] is True and polls[-2]["time"] <= edge < polls[-1]["time"]
            and write["time"] - polls[-1]["time"] < _STAGE6_MAX_POLL_AGE
            and reply["valid"] is True and reply["raw"] == ""):
        raise CfsError("Invalid slot 3 feed, PC14 or stage-6 reply")
    samples = tail[::3]
    samples_at = [e["time"] for e in [prepare, *polls, *samples]]
    deadline = edge + SETTLING.max_arrival_seconds
    if not (all(b-a <= MAX_SAMPLE_GAP for a, b in zip(samples_at, samples_at[1:]))
            and all(status["time"] - sample["time"] <= MAX_SAMPLE_GAP for sample, status in zip(samples, tail[2::3]))
            and samples[-1]["time"] < deadline <= tail[-1]["time"]
            and all(e["value"] == 4 for e in tail[1::3]) and all(_number(e["value"]) == 1 for e in tail[2::3])):
        raise CfsError("Unexpected slot 3 timing, hub or compression during settling")
    feed, after = list(map(_sample, polls)), list(map(_sample, samples))
    readings = _later_checks(data, times[0], edge)
    # The measured wheel advanced for two post-6 readings, then relaxed
    # monotonically by about 0.03 mm. No renewed advance is eligible.
    pre_edge, low = feed[-2], after[1]
    forward = [origin, *feed, *after[:2]]
    end = after[1:] + readings
    held = [after[-1], *readings]
    if not (all(a > b for a, b in zip(forward, forward[1:]))
            and 0 < origin-low <= MAX_FEED_MM and 0 < pre_edge-low < SETTLING.max_travel_mm
            and all(a <= b for a, b in zip(after[1:], after[2:]))
            and min(end) == low and max(end)-low <= _REBOUND_MAX_MM
            and max(held)-min(held) <= STOPPED_SPAN_MM):
        raise CfsError("Unexpected slot 3 travel or rebound after arrival")
    # A full quiet second in any *completed* poll would have ended this
    # operation successfully. Require the recorded partial dwell at timeout.
    first = 1
    for i in range(1, len(samples)):
        while after[i]-after[first] > STOPPED_SPAN_MM:
            first += 1
        dwell = samples[i]["time"] - samples[first]["time"]
        if i < len(samples)-1 and dwell >= QUIET_SECONDS:
            raise CfsError("Recorded wheel already settled before the reported timeout")
    if dwell < _REBOUND_QUIET_SECONDS:
        raise CfsError("Missing partial quiet window at the slot 3 settling deadline")
    # A check_rewind_start reading covers one full quiet second. The three
    # later windows do not establish continuous sampling since the timeout.
    wheel = readings[-1]
    return dict(stage6_completed=True, pc14="present", hub_mask="0x04", buffer_state=1,
                wheel=wheel, forward_mm=origin-wheel, hub_idle_confirmed=False,
                settled_after_deadline=True, stable_since_seconds_from_pc14=None,
                wheel_settled_seconds=QUIET_SECONDS, settled_span_mm=max(readings)-min(readings),
                max_forward_mm_from_last_pre_edge_sample=pre_edge-low,
                max_reverse_excursion_mm=max(end)-low, wheel_span_mm=pre_edge-low,
                parked=(188., 303.5, 40.))


def recover_arrival(record, layout):
    """Return prior evidence only. The caller must recheck the current path."""
    try:
        data = _source(record, layout)
        mmu = data["mmu"]
        _failed(mmu)
        load = mmu["cfs_load"]
        if not (load["motion_attempted"] is True and load["arrival"] == load["grip"] == load["nozzle"] == {}):
            raise CfsError("Expected a stopped slot 3 feed before grip or nozzle motion")
        cycle = load["cycle"]
        arrival = _arrival(data, load["trace"], _unloaded(cycle))
        return cycle.copy(), arrival, arrival["wheel"]
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError) as error:
        raise CfsError("Malformed slot 3 arrival evidence") from error


def _grip_positions(cycle):
    if not (cycle["after_arrival"] is True and cycle["neutral_at_cutoff"] is True
            and cycle["stage"] == "grip" and cycle["commands"] == [LOAD]
            and set(cycle["windows"]) == {"held", "ARRIVAL"}):
        raise CfsError("Expected a single neutral slot 3 grip attempt")
    positions = [_number(cycle["grip_anchor"])]
    for window in cycle["windows"].values():
        if not (_number(window["seconds"]) >= QUIET_SECONDS and _number(window["span_mm"]) == 0.):
            raise CfsError("Missing stationary pre-grip window")
        positions.append(_number(window["wheel"]))
    return positions


def _previous_arrival(cycle, arrival):
    positions = _grip_positions(cycle)
    # Reconstruct the pre-continuation report for the original unload checks.
    # Extra fields from a later continuation must not survive validation.
    original = cycle.copy()
    original.update(stage="feed", commands=original.pop("previous_commands"),
                    windows=original.pop("previous_windows"))
    for key in ("after_arrival", "neutral_at_cutoff", "grip_anchor"):
        original.pop(key)
    parked = _unloaded(original)
    wheel, forward = _number(arrival["wheel"]), _number(arrival["forward_mm"])
    reverse = _number(arrival["max_reverse_excursion_mm"])
    post_edge = _number(arrival["max_forward_mm_from_last_pre_edge_sample"])
    if not (arrival["stage6_completed"] is True and arrival["pc14"] == "present"
            and arrival["hub_mask"] == "0x04" and _number(arrival["buffer_state"]) == 1
            and arrival["parked"] == [188., 303.5, 40.] and arrival["hub_idle_confirmed"] is False
            and arrival["settled_after_deadline"] is True and arrival["stable_since_seconds_from_pc14"] is None
            and _number(arrival["wheel_settled_seconds"]) == QUIET_SECONDS
            and _number(arrival["settled_span_mm"]) == 0.
            and 0 < post_edge == _number(arrival["wheel_span_mm"]) < SETTLING.max_travel_mm
            and 0 <= reverse <= _REBOUND_MAX_MM and post_edge < forward <= MAX_FEED_MM - reverse
            and abs(parked - wheel - forward) <= STOPPED_SPAN_MM):
        raise CfsError("Inconsistent prior slot 3 arrival before neutral grip")
    return [wheel, *positions]


def _stopped_grip(data, fault, *, total_mm, session_mm, hold_count):
    mmu = data["mmu"]
    _failed(mmu, fault)
    load = mmu["cfs_load"]
    grip = load["grip"]
    # The saved temperature is the last valid reading before that step.
    if not (load["trace"] == [] and load["motion_attempted"] is False and load["nozzle"] == {}
            and set(grip) == {"extruded_mm", "temperature", "neutral", "neutral_to_tension"}
            and type(grip["extruded_mm"]) is int and grip["extruded_mm"] == total_mm
            and grip["neutral"] is False and grip["neutral_to_tension"] is False
            and 258. <= _number(grip["temperature"]) <= 262.):
        raise CfsError(f"Expected exactly {total_mm} neutral grip steps and no CFS drive")
    checks, previous, now = data["checks"], _number(data["recorded"]), time.time()
    if not isinstance(checks, list) or len(checks) != hold_count + 1:
        raise CfsError("Missing or extra neutral slot 3 checks")
    wheels = []
    for index, check in enumerate(checks):
        printer = check["printer"]
        _failed(printer["mmu"], fault, require_selection=False)
        when, watch = _number(check["recorded"]), printer["cfs_pc14_watch"]
        if not (previous < when <= now and watch["available"] is True and watch["level"] is True
                and _number(watch["edge_count"]) == 0 and watch["edges"] == []):
            raise CfsError("Stale grip check or interrupted PC14 presence")
        previous = when
        y = 303.5 if index < hold_count else 285.
        wheels.append(_stationary_reading(check, y=y, extrusion=session_mm, buffer=0))
    return load["cycle"], load["arrival"], wheels


def recover_partial_grip(record, layout):
    """Accept only the thermal stop after 3 mm of E, before tension or PRINT."""
    try:
        data = _source(record, layout)
        cycle, arrival, readings = _stopped_grip(data, _THERMAL_FAULT, total_mm=3, session_mm=3, hold_count=1)
        wheels = _previous_arrival(cycle, arrival) + readings
        if max(wheels) - min(wheels) > STOPPED_SPAN_MM:
            raise CfsError("Filament moved across the slot 3 grip checks")
        return cycle.copy(), arrival.copy(), readings[-1]
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError) as error:
        raise CfsError("Malformed slot 3 grip evidence") from error


def recover_draw(record, layout):
    """Validate the wheel fault on E step 7 after 3 earlier steps, before PRINT."""
    try:
        data = _source(record, layout)
        cycle, arrival, readings = _stopped_grip(data, _DRAW_FAULT, total_mm=7, session_mm=4, hold_count=3)
        # Reconstruct precisely one interrupted three-step grip. _unloaded
        # rejects any additional continuation fields in the original history.
        partial = cycle.copy()
        if type(partial["partial_grip_mm"]) is not int or partial.pop("partial_grip_mm") != 3:
            raise CfsError("Expected a single earlier three-step neutral grip")
        partial.update(commands=partial.pop("partial_commands"), windows=partial.pop("partial_windows"),
                       grip_anchor=partial.pop("partial_anchor"))
        before = _previous_arrival(partial, arrival) + _grip_positions(cycle)
        if max(before) - min(before) > STOPPED_SPAN_MM:
            raise CfsError("Slot 3 wheel moved before the four-step draw")
        # Forward displacement decreases the wheel reading. The narrow
        # exception applies only between the last anchor and this one stop.
        wheel, anchor = readings[-1], cycle["grip_anchor"]
        if not (len(set(readings)) == 1 and anchor - .004 <= wheel < anchor - STOPPED_SPAN_MM
                and cycle["partial_anchor"] - .006 <= wheel < cycle["partial_anchor"]):
            raise CfsError("Unexpected slot 3 draw distance or inconsistent stopped wheel")
        return cycle.copy(), arrival.copy(), wheel
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError) as error:
        raise CfsError("Malformed slot 3 draw evidence") from error
