# SPDX-License-Identifier: GPL-3.0-only
"""Validate a private, one-use record of a native pre-extrusion stop."""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from .arrival_recovery import _number, _sample
from .arrival_trial import _STAGE6_MAX_POLL_AGE
from .flowguard import initial_refill_matches
from .load_operator import DRAW_SPAN_MM, MAX_FEED_MM, SETTLING, WARMUP_SPAN_MM
from .protocol import CfsError
from .slot3_rewind import ENCODER_DISTANCE_SLOP_MM, MAX_SAMPLE_GAP, QUIET_SECONDS, STOPPED_SPAN_MM


def _check(ok):
    if not ok:
        raise CfsError("Incomplete or changed warmup evidence")


def _held(state, y):
    mmu = state["mmu"]
    _check(mmu["filament"] == "Unknown" and mmu["motion_locked"] is True
           and mmu["cfs_faulted"] is True and mmu["cfs_serial_open"] is False
           and mmu["print_state"] == "pause_locked" and mmu["operation"] is None
           and mmu["cfs_sensor_levels"]["toolhead_runout_pin"] is True
           and mmu["cfs_sensor_levels"]["cutter_pin"] is False
           and state["toolhead"]["position"] == [188., y, 40., 0.]
           and state["stepper_enable"]["steppers"]["extruder"] is False
           and state["extruder"]["target"] == state["heater_bed"]["target"] == 0.)


def _arrival(load, watch, *, gate=2, inlets=15, travel_limit=MAX_FEED_MM):
    c, report = load["cycle"], load["arrival"]
    # The slot 2 failure came from a tool change with a selected but empty path.
    operation, source = ("change", gate) if gate == 1 else ("load", None)
    hub = 1 << gate
    _check(c["operation"] == operation and c["target_gate"] == gate and c["source_gate"] == source
           and c["stage"] == "grip" and c["cleared"] is True and c["commands"] == []
           and set(c["windows"]) == {"initial", "parked", "ARRIVAL"}
           and load["motion_attempted"] is True and load["grip"] == load["nozzle"] == {}
           and load["grip_samples"] == [])
    # Earlier driver versions have no capture counter. Require the independent
    # physical E, disabled stepper and cold-ramp evidence in either case.
    if "capture" in load:
        cap = load["capture"]
        _check(cap["kind"] == "grip" and cap["phase"] == "warmup"
               and cap["prior_e_mm"] == cap["attempted_mm"] == cap["completed_mm"] == 0)
    for window in c["windows"].values():
        _check(_number(window["seconds"]) >= QUIET_SECONDS and 0 <= _number(window["span_mm"]) <= STOPPED_SPAN_MM)
    trace = load["trace"]
    if gate == 1:
        # Current arrival tracing can record one extension of the settling
        # window. It adds no command or new motor evidence.
        rebounds = [i for i, event in enumerate(trace) if event["event"] == "passive_rebound"]
        _check(len(rebounds) <= 1)
        if rebounds:
            j = rebounds[0]
            rebound = trace[j]
            _check(3 <= j < len(trace)-3 and trace[j-1]["event"] == "buffer_state"
                   and trace[j-3]["event"] == trace[j+1]["event"] == "wheel_reply"
                   and rebound["wheel"] == _sample(trace[j-3])
                   and trace[j-1]["time"] <= rebound["time"] < trace[j+1]["time"])
            trace = trace[:j] + trace[j+1:]
    names = [sample["event"] for sample in trace]
    i = names.index("pc14_edge")
    n = len(names) - i - 3
    _check(i >= 5 and n >= 6 and n % 3 == 0 and names == (
        ["baseline", "start_reply", "prepare_reply"] + ["stage5_reply"] * (i-3)
        + ["pc14_edge", "stage6_write", "stage6_reply"] + ["wheel_reply", "hub_mask", "buffer_state"]*(n//3)))
    base, start, prepare = trace[:3]
    switch, write, reply = trace[i:i+3]
    edge = _number(switch["time"])
    _check(watch["level"] is True and watch["available"] is True and watch["edge_count"] == 1
           and watch["edges"] == [[edge, True]] and switch["present"] is True
           and trace[i-2]["time"] <= edge <= write["time"]
           and 0 <= write["time"]-trace[i-1]["time"] <= _STAGE6_MAX_POLL_AGE
           and 0 <= write["time"]-edge <= _STAGE6_MAX_POLL_AGE
           and base["inlets"] == inlets and base["buffer"] in (0, 2)
           and start["raw"] == "00" and prepare["raw"] == ""
           and reply["valid"] is True and reply["raw"] == "")
    tail = trace[i+3:]
    times = [_number(r["time"]) for r in [*trace[2:i], write, reply, *tail]]
    _check(all(0 < b-a <= MAX_SAMPLE_GAP for a, b in zip(times, times[1:]))
           and times[-1]-edge <= SETTLING.max_arrival_seconds
           and all(e["value"] == hub for e in tail[1::3]) and all(e["value"] == 1 for e in tail[2::3]))
    polls = [_sample(e) for e in trace[3:i]]
    after = [_sample(e) for e in tail[::3]]
    end = after[-1]
    pre = polls[-1] if trace[i-1]["time"] <= edge else polls[-2]
    post = [pre, polls[-1], *after]
    low, reverse = pre, 0.
    for position in post:
        low = min(low, position)
        reverse = max(reverse, position-low)
    _check(max(post)-low == _number(report["wheel_span_mm"]) < SETTLING.max_travel_mm
           and pre-low == _number(report["max_forward_mm_from_last_pre_edge_sample"])
           and reverse == _number(report["max_reverse_excursion_mm"]))
    _check(base["wheel"] > polls[0] and all(a > b for a, b in zip(polls, polls[1:]))
           and base["wheel"] - min(polls+after) <= travel_limit
           and abs(base["wheel"]-c["windows"]["initial"]["wheel"]) <= STOPPED_SPAN_MM)
    _check(0 < _number(base["wheel"])-end == _number(report["forward_mm"]) <= travel_limit
           and abs(base["wheel"]-c["windows"]["parked"]["wheel"]) <= STOPPED_SPAN_MM
           and 0 < pre-min(after) < SETTLING.max_travel_mm and report["stage6_completed"] is True
           and report["parked"] == [188., 303.5, 40.] and report["pc14"] == "present"
           and report["hub_mask"] == f"0x{hub:02x}" and report["buffer_state"] == 1 and report["wheel"] == end
           and _number(report["wheel_settled_seconds"]) >= QUIET_SECONDS
           and 0 <= _number(report["settled_span_mm"]) <= STOPPED_SPAN_MM)
    t = tail[-3]["time"]
    first = max(j for j, e in enumerate(tail[::3]) if t-e["time"] >= QUIET_SECONDS)
    _check(max(after[first:])-min(after[first:]) <= STOPPED_SPAN_MM)
    anchor = _number(c["grip_anchor"])
    _check(abs(anchor-end) <= STOPPED_SPAN_MM and abs(anchor-c["windows"]["ARRIVAL"]["wheel"]) <= STOPPED_SPAN_MM)
    return edge, anchor


def released_warmup_arrival(history, reading, travel_limit):
    """Confirm the slot 2 stage 6 arrival and a passive release before any gear draw."""
    stop, leave = history["stop"], history["exit"]
    load = stop["mmu"]["cfs_load"]
    watch = stop["cfs_pc14_watch"]
    edge, anchor = _arrival(load, watch, gate=1, inlets=14, travel_limit=travel_limit)
    for state, y in ((stop, 303.5), (leave, 285.)):
        _held(state, y)
        _check(state["toolhead"]["homed_axes"] == "xyz" and state["webhooks"]["state"] == "ready"
               and state["print_stats"]["state"] == "standby" and state["pause_resume"]["is_paused"] is True
               and not state["virtual_sdcard"]["is_active"] and not state["virtual_sdcard"]["file_path"]
               and state["mmu"]["reason_for_pause"] == "Buffer changed during heating"
               and state["cfs_pc14_watch"] == watch)
    _check(0 < _number(leave["extruder"]["temperature"]) <= 50.
           and leave["mmu"]["cfs_load"] == load)
    cap, samples = load["capture"], load["capture_samples"]
    _check(cap["kind"] == "grip" and cap["phase"] == "warmup"
           and cap["prior_e_mm"] == cap["attempted_mm"] == cap["completed_mm"] == 0
           and len(samples) >= 3 and samples[-1]["phase"] == samples[-2]["phase"] == "warmup"
           and samples[-1]["buffer"] == 0 and samples[-2]["target"] == 260)
    last = _number(load["trace"][-1]["time"])
    for point in samples:
        when = _number(point["t"])
        _check(last < when and point["e"] == 0 and point["phase"] in ("preheat", "warmup")
               and point["buffer"] == (0 if point is samples[-1] else 1)
               and abs(_number(point["wheel"])-anchor) <= WARMUP_SPAN_MM)
        last = when
    reference = _number(samples[-1]["wheel"])
    for records in (history["before_home"], history["after_home"]):
        _check(len(records) == 2 and records[1]["captured_at"]-records[0]["captured_at"] >= QUIET_SECONDS)
        quiet = _number(records[0]["wheel"])
        for point in records:
            when = _number(point["captured_at"])
            wheel = _number(point["wheel"])
            _check(last < when and point["mode"] == 0 and point["hub_mask"] == 2
                   and point["inlet_mask"] == 14 and point["buffer"] == 0
                   and abs(wheel-reference) <= WARMUP_SPAN_MM and abs(wheel-quiet) <= STOPPED_SPAN_MM)
            last = when
    now = _number(reading["captured_at"])
    quiet = _number(history["after_home"][-1]["wheel"])
    _check(last < now <= edge+7200. and now-last <= 60.
           and reading["hub_mask"] == 2 and reading["inlet_mask"] == 14 and reading["buffer"] == 0
           and abs(_number(reading["wheel"])-quiet) <= STOPPED_SPAN_MM)
    return edge, dict(load["arrival"], bounded_neutral_draw=True), anchor, quiet


def validate(history):
    """Check an archive offline. This never grants permission to move."""
    try:
        before, stop, exit_record = history["before"], history["stop"], history["exit"]
        prior, trace = before["gates"], exit_record["trace"]
        _check(before["state"]["toolhead"]["position"][3] == 0.
               and before["state"]["stepper_enable"]["steppers"]["extruder"] is False
               and before["state"]["mmu"]["filament"] == "Unloaded"
               and before["state"]["mmu"]["cfs_sensor_levels"]["toolhead_runout_pin"] is False
               and prior["ttg_map"] == [0, 1, 2, 3] and prior["gate_material"][2] == "PETG"
               and prior["gate_temperature"][2] == 260 and prior["cfs_gates"]["hub_mask"] == 0
               and prior["cfs_gates"]["inlet_mask"] == 15)
        _held(stop["state"], 303.5)
        _held(exit_record["state"], 285.)
        load = stop["report"]["cfs_load"]
        _check(abs(load["cycle"]["windows"]["initial"]["wheel"]-prior["cfs_gates"]["wheel"]) <= STOPPED_SPAN_MM)
        _check(0 < _number(stop["state"]["extruder"]["temperature"]) < 258.
               and trace["mmu"]["reason_for_pause"] in ("CFS wheel changed during gear capture",
                                                        "CFS wheel changed during compressed warmup")
               and trace["mmu"]["cfs_load"] == load and trace["gcode_move"]["position"] == [188., 285., 40., 0.])
        edge, anchor = _arrival(load, trace["cfs_pc14_watch"])
        last = load["trace"][-1]["time"]
        wheels = []
        _check(len(history["checks"]) == 2)
        for check in history["checks"]:
            _held(check["state"], 303.5)
            _check(check["pc14"]["cfs_pc14_watch"] == trace["cfs_pc14_watch"])
            rows = check["readings"]
            _check(rows[0][0] > last and rows[-1][0]-rows[0][0] >= QUIET_SECONDS
                   and all(0 < b[0]-a[0] <= MAX_SAMPLE_GAP for a, b in zip(rows, rows[1:]))
                   and all(row[1:4] == [4, 15, 1] for row in rows))
            last = rows[-1][0]
            wheels.extend(_number(row[4]) for row in rows)
        cold = history["cold"]
        _check(cold["hub_mask"] == 4 and cold["inlet_mask"] == 15 and cold["buffer"] == 1
               and _number(cold["captured_at"]) > last)
        wheels.append(_number(cold["wheel"]))
        _check(max(wheels)-min(wheels) <= STOPPED_SPAN_MM
               and 0 <= min(wheels)-anchor <= max(wheels)-anchor <= WARMUP_SPAN_MM)
        return edge, anchor, wheels[-1]
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError) as exc:
        raise CfsError("Malformed slot 3 warmup record") from exc


def incident_path(directory, edge):
    # Identify the original physical edge, independent of filenames or a
    # later Klippy restart. The marker is never cleared by a gate check.
    return directory / ("used-" + sha256(float(edge).hex().encode()).hexdigest())


def identity_tag(identity):
    return sha256(b".".join(s.hex().encode() for s in identity)).hexdigest()


def neutral_reference(checks, cold, current):
    """Independently qualify a cold neutral start. No grip is inferred."""
    try:
        _check(isinstance(checks, list) and len(checks) == 2)
        last, wheels = _number(cold["captured_at"]), []
        for check in checks:
            rows, state = check["readings"], check["state"]
            sensor, mmu = check["pc14"]["cfs_pc14_watch"], state["mmu"]
            _check(sensor["available"] is True and sensor["level"] is True
                   and sensor["edge_count"] == 0 and sensor["edges"] == []
                   and mmu["motion_locked"] is True and mmu["filament"] == "Unknown"
                   and mmu["operation"] is None and mmu["cfs_serial_open"] is False
                   and mmu["cfs_sensor_levels"]["toolhead_runout_pin"] is True
                   and mmu["cfs_sensor_levels"]["cutter_pin"] is False
                   and state["toolhead"]["print_time"] == 0 and state["toolhead"]["position"][3] == 0
                   and state["stepper_enable"]["steppers"]["extruder"] is False
                   and 0 < _number(state["extruder"]["temperature"]) < 50.
                   and state["extruder"]["target"] == state["heater_bed"]["target"] == 0)
            _check(last < rows[0][0] and rows[-1][0]-rows[0][0] >= 3*QUIET_SECONDS
                   and all(0 < b[0]-a[0] <= MAX_SAMPLE_GAP for a, b in zip(rows, rows[1:]))
                   and all(row[1:4] == [4, 15, 0] for row in rows))
            last = rows[-1][0]
            wheels.extend(_number(row[4]) for row in rows)
        # Between disconnected observations we only know the endpoints.
        # Reject advance and larger changes than the IDLE spring-back cap.
        # Every measured window and subsequent live check stays at 0.003.
        _check(0 < current-last <= 1800. and max(wheels)-min(wheels) <= STOPPED_SPAN_MM
               and 0 <= min(wheels)-cold["wheel"] <= max(wheels)-cold["wheel"] <= .25)
        return wheels[-1]
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
        raise CfsError("Malformed slot 3 neutral checks") from exc


def settled_neutral_arrival(history):
    """Validate the original cold macro stop and the unmoved neutral strand."""
    from .arrival_handoff import _arrival

    stop, leave = history["stop"], history["exit"]
    load = stop["mmu"]["cfs_load"]
    _check(load == leave["mmu"]["cfs_load"])
    edge, travel, wheel = _arrival(load, settled=True, neutral=True)
    last = load["trace"][-1]["time"]
    original_watch = stop["watch"]
    edges = original_watch["edges"]
    _check(original_watch["available"] is True and original_watch["level"] is True
           and original_watch["edge_count"] == len(edges) and len(edges) in (1, 2)
           and edges[-1] == [edge, True])
    if len(edges) == 2:
        _check(edges[0][1] is False and 0 < _number(edges[0][0]) < load["trace"][0]["time"])
    for record, y in ((stop, 303.5), (leave, 285.)):
        state, mmu = record["state"], record["mmu"]
        _held(state, y)
        _check(state["webhooks"]["state"] == "ready" and state["print_stats"]["state"] == "standby"
               and not state["virtual_sdcard"]["is_active"] and not state["virtual_sdcard"]["file_path"]
               and state["pause_resume"]["is_paused"] is True and 0 < state["extruder"]["temperature"] < 50.
               and mmu["reason_for_pause"] == "Slot 3 buffer did not stay in compression after stage 6"
               and record["watch"] == original_watch)
    samples = [leave["mmu"]["cfs_gates"], *history["checks"]]
    _check(len(samples) == 3)
    wheels = []
    for row in samples:
        when, position = _number(row["captured_at"]), _number(row["wheel"])
        _check(when > last and row["hub_mask"] == 4 and row["inlet_mask"] == 14 and row["buffer"] == 0
               and -STOPPED_SPAN_MM <= position - wheel <= .05)
        last = when
        wheels.append(position)
    _check(samples[-1]["captured_at"] - samples[1]["captured_at"] >= QUIET_SECONDS
           and max(wheels) - min(wheels) <= STOPPED_SPAN_MM)
    arrival = dict(stage6_completed=True, pc14="present", hub_mask="0x04", buffer_state=0,
                   wheel=wheel, forward_mm=travel, parked=[188., 303.5, 40.])
    return edge, wheels[-1], last, arrival


def stopped_arrival_handoff(history, reading, *, neutral):
    """Reconcile a stage 6 arrival that stopped before any grip or heat."""
    from .arrival_handoff import _arrival
    from .mmu_cycle import _ARRIVAL_HANDOFF_BAND_MM, _ARRIVAL_HANDOFF_RECOIL_MM

    fault, exit_record = history["fault"], history["exit"]
    original = fault["state"]
    load = fault["mmu"]["cfs_load"]
    reason = fault["mmu"]["reason_for_pause"]
    timeout = reason == "Slot 3 filament did not settle before the PC14 deadline"
    _check(timeout or reason == "Wheel position changed during ARRIVAL")
    edge, travel, anchor = _arrival(load, after_settling=not timeout, after_timeout=timeout)
    arrival = load["arrival"]
    if timeout:
        peak = min(row["position_mm"] for row in load["trace"] if row["event"] == "wheel_reply")
        arrival = dict(stage6_completed=True, pc14="present", hub_mask="0x04", buffer_state=1,
                       wheel=anchor, forward_mm=travel, max_reverse_excursion_mm=anchor-peak,
                       parked=[188., 303.5, 40.])
    cycle = load["cycle"]
    _check(set(cycle["windows"]) == {"initial", "parked"} and "grip_anchor" not in cycle)
    watch = original["cfs_pc14_watch"]
    edges = watch["edges"]
    _check(watch["available"] is True and watch["level"] is True
           and watch["edge_count"] == len(edges) and len(edges) in (1, 2) and edges[-1] == [edge, True])
    if len(edges) == 2:
        _check(edges[0][1] is False and 0 < _number(edges[0][0]) < load["trace"][0]["time"])
    for state, y in ((original, 303.5), (exit_record, 285.)):
        mmu = state["mmu"]
        _check(state["toolhead"]["position"] == [188., y, 40., original["toolhead"]["position"][3]]
               and state["toolhead"]["homed_axes"] == "xyz"
               and state["webhooks"]["state"] == "ready" and state["print_stats"]["state"] == "standby"
               and state["pause_resume"]["is_paused"] is True
               and state["extruder"]["target"] == state["heater_bed"]["target"] == 0.
               and mmu["filament"] == "Unknown" and mmu["motion_locked"] is True
               and mmu["cfs_faulted"] is True and mmu["cfs_serial_open"] is False and mmu["operation"] is None
               and mmu["cfs_sensor_levels"] == {"toolhead_runout_pin": True, "cutter_pin": False}
               and state["cfs_pc14_watch"] == watch)
    before = history["before_home"]
    after = history["after_home"]
    _check(len(before) == len(after) == 2)
    last = load["trace"][-1]["time"]
    peak = anchor
    limit = _ARRIVAL_HANDOFF_RECOIL_MM + (ENCODER_DISTANCE_SLOP_MM if timeout else 0.) - arrival["max_reverse_excursion_mm"]
    for samples, buffers in (([exit_record["mmu"]["cfs_gates"]], (1,)), (before, (1,)),
                              ([*after, reading], (0,) if neutral else (1,))):
        for row in samples:
            position = _number(row["wheel"])
            when = _number(row["captured_at"])
            _check(last < when <= edge + 7200. and row["hub_mask"] == 4 and row["inlet_mask"] == 14
                   and row["buffer"] in buffers and peak-position <= _ARRIVAL_HANDOFF_BAND_MM
                   and position-anchor <= limit)
            peak, last = max(peak, position), when
        if len(samples) > 1:
            positions = [_number(row["wheel"]) for row in samples]
            _check(max(positions)-min(positions) <= STOPPED_SPAN_MM
                   and samples[1]["captured_at"]-samples[0]["captured_at"] >= QUIET_SECONDS)
    return edge, arrival, _number(reading["wheel"])


def partial_neutral_draw(history, edge, arrival, *, steps=16):
    """Reconcile a spent neutral arrival stopped at a recorded gear step."""
    stop, leave = history["stop"], history["exit"]
    load = stop["mmu"]["cfs_load"]
    _check(load == leave["mmu"]["cfs_load"] and load["arrival"] == arrival)
    cycle, capture, grip = load["cycle"], load["capture"], load["grip"]
    rows = load["grip_samples"]
    watch = stop["watch"]
    _check(watch == leave["watch"] and watch == dict(available=True, level=True, edge_count=0, edges=[]))
    _check(cycle["operation"] == "finish_neutral" and cycle["stage"] == "grip"
           and cycle["target_gate"] == 2 and cycle["neutral_at_cutoff"] is True and cycle["commands"] == []
           and load["nozzle"] == {} and load["trace"] == []
           and capture["kind"] == "neutral_grip" and capture["phase"] == "grip"
           and capture["prior_e_mm"] == 0 and capture["attempted_mm"] == capture["completed_mm"] == steps
           and grip["extruded_mm"] == steps and grip["neutral_to_tension"] is False
           and capture["limit_mm"] == STOPPED_SPAN_MM and capture["anchor"] == cycle["grip_anchor"]
           and len(rows) > steps and rows[0]["e"] == 0 and rows[-1]["e"] == steps)
    last, low, high = edge, cycle["grip_anchor"], cycle["grip_anchor"]
    for i, row in enumerate(rows):
        wheel, when, count = _number(row["wheel"]), _number(row["t"]), _number(row["e"])
        _check(when > last and (i == 0 or count in (rows[i-1]["e"], rows[i-1]["e"]+1)))
        low, high = min(low, wheel), max(high, wheel)
        _check(row["low"] == low and row["high"] == high and wheel-low <= STOPPED_SPAN_MM)
        if i < len(rows)-1:
            _check(row["buffer"] == 0 and 258. <= _number(row["temperature"]) <= 262.
                   and high-low <= STOPPED_SPAN_MM)
        last = when
    trip = load["capture_samples"][-1]
    _check(trip["t"] == last and trip["wheel"] == rows[-1]["wheel"]
           and trip["span_mm"] == high-low and STOPPED_SPAN_MM < high-low <= .004
           and trip["e"] == steps and "buffer" not in trip and "temperature" not in trip)
    for record,y in ((stop, 303.5), (leave, 285.)):
        state, mmu = record["state"], record["mmu"]
        state_mmu = state["mmu"]
        _check(state["webhooks"]["state"] == "ready" and state["print_stats"]["state"] == "standby"
               and not state["virtual_sdcard"]["is_active"] and not state["virtual_sdcard"]["file_path"]
               and state["pause_resume"]["is_paused"] is True and state_mmu["cfs_faulted"] is True
               and state_mmu["filament"] == "Unknown" and state_mmu["motion_locked"] is True
               and state_mmu["cfs_serial_open"] is False and state_mmu["operation"] is None
               and state_mmu["cfs_sensor_levels"]["toolhead_runout_pin"] is True
               and state_mmu["cfs_sensor_levels"]["cutter_pin"] is False
               and state["toolhead"]["position"] == [188., y, 40., float(steps)]
               and state["extruder"]["target"] == state["heater_bed"]["target"] == 0.
               and mmu["reason_for_pause"] == "CFS wheel changed during gear capture")
    samples = [leave["mmu"]["cfs_gates"], *history["checks"]]
    _check(len(samples) == 3)
    positions = []
    for row in samples:
        when, position = _number(row["captured_at"]), _number(row["wheel"])
        _check(when > last and row["hub_mask"] == 4 and row["inlet_mask"] == 14 and row["buffer"] == 0
               and abs(position - trip["wheel"]) <= STOPPED_SPAN_MM)
        last = when
        positions.append(position)
    _check(samples[-1]["captured_at"]-samples[1]["captured_at"] >= QUIET_SECONDS
           and max(positions)-min(positions) <= STOPPED_SPAN_MM
           and max(high, *positions)-min(low, *positions) <= DRAW_SPAN_MM)
    return positions[-1], last, (min(low, *positions), max(high, *positions))


def restart_neutral_reference(record, current, reference, *, boot_id):
    """Bridge a host clock reset with a witnessed unchanged, powered CFS."""
    _check(record["boot_id"] == boot_id and record["operator"] == "CFS_POWERED_PATH_UNTOUCHED")
    checks = record["checks"]
    _check(len(checks) == 2)
    positions, times = [], []
    for check in checks:
        state, watch, reading = check["state"], check["watch"], check["reading"]
        _check(state["webhooks"]["state"] == "ready" and state["print_stats"]["state"] == "standby"
               and not state["virtual_sdcard"]["is_active"] and not state["virtual_sdcard"]["file_path"]
               and not state["pause_resume"]["is_paused"]
               and state["mmu"]["filament"] == "Unknown" and state["mmu"]["motion_locked"] is True
               and state["mmu"]["operation"] is None and state["mmu"]["cfs_serial_open"] is False
               and state["mmu"]["cfs_sensor_levels"]["toolhead_runout_pin"] is True
               and state["mmu"]["cfs_sensor_levels"]["cutter_pin"] is False
               and watch == dict(available=True, level=True, edge_count=0, edges=[])
               and state["toolhead"]["position"] == [0.] * 4 and not state["toolhead"]["homed_axes"]
               and state["toolhead"]["print_time"] == 0
               and state["stepper_enable"]["steppers"] and not any(state["stepper_enable"]["steppers"].values())
               and state["extruder"]["target"] == state["heater_bed"]["target"] == 0
               and 0 < _number(state["extruder"]["temperature"]) < 50.
               and reading["inlet_mask"] == 14 and reading["hub_mask"] == 4 and reading["buffer"] == 0)
        positions.append(_number(reading["wheel"]))
        times.append(_number(reading["captured_at"]))
    _check(0 < times[0] and times[1]-times[0] >= QUIET_SECONDS
           and 0 < current-times[1] <= 1800.
           and max(reference, *positions)-min(reference, *positions) <= STOPPED_SPAN_MM)
    return positions[-1]


def stopped_first_refill(history, prior_ref, prior_band, *, prior_steps=16):
    """Accept a quiet first refill after a verified grip."""
    stop, leave = history["stop"], history["exit"]
    load = stop["mmu"]["cfs_load"]
    _check(leave["mmu"]["cfs_load"] == load and load["trace"] == [])
    cycle, capture, grip, nozzle = (load[part] for part in ("cycle", "capture", "grip", "nozzle"))
    steps = grip["extruded_mm"]
    new_handoff = prior_steps == 11
    _check(type(steps) is int and (prior_steps < steps <= 26 if new_handoff else steps == 22))
    _check(cycle["operation"] == "finish_neutral" and cycle["stage"] == "purge"
           and cycle["target_gate"] == 2 and cycle["neutral_at_cutoff"] is True
           and cycle["prior_draw_mm"] == prior_steps and cycle["commands"] == []
           and list(cycle["prior_neutral_band"]) == list(prior_band)
           and abs(_number(cycle["grip_anchor"])-prior_ref) <= STOPPED_SPAN_MM
           and capture["kind"] == "nozzle" and capture["phase"] == "prime"
           and capture["prior_e_mm"] == steps and capture["attempted_mm"] == capture["completed_mm"] == 0
           and grip["neutral"] is False and grip["neutral_to_tension"] is True
           and 258. <= _number(grip["temperature"]) <= 262.
           and 0 <= _number(grip["wheel_span"]) <= STOPPED_SPAN_MM
           and 0 <= _number(grip["draw_span_mm"]) <= DRAW_SPAN_MM
           and abs(_number(grip["end_wheel"])-_number(capture["anchor"])) <= STOPPED_SPAN_MM
           and nozzle["start_buffer"] == 2 and nozzle["previous_mm"] == nozzle["commanded_mm"] == 0
           and nozzle["idle_ack"] is True and nozzle["idle_verified"] is False
           and nozzle["refill_count"] == 0 and nozzle["refills"] == [])
    tension = load["grip_samples"][-10:]
    _check(len(tension) == 10 and all(row["buffer"] == 2 and row["e"] == steps for row in tension))
    rows = nozzle["samples"]
    values, times = [_number(row["forward_mm"]) for row in rows], [_number(row["t"]) for row in rows]
    peak = max(values)
    compression = next((i for i, row in enumerate(rows) if row["buffer"] == 1), -1)
    _check(len(rows) >= 5 and compression >= 1 and times[0] > tension[-1]["t"]
           and all(0 < b-a <= MAX_SAMPLE_GAP for a,b in zip(times,times[1:]))
           and all(row["e"] == 0 for row in rows)
           and rows[0]["buffer"] == 2 and all(row["buffer"] in (2,0) for row in rows[:compression])
           and all(row["buffer"] == 1 for row in rows[compression:])
           and times[-1]-times[compression] >= .5 and times[-1]-times[0] < 1.8
           and values[-1] < 24. and initial_refill_matches(steps, values[-1])
           and (new_handoff or values[-1] >= 23.5) and peak == values[compression]
           and all(a < b for a,b in zip(values[:compression],values[1:compression+1]))
           and all(a >= b for a,b in zip(values[compression:],values[compression+1:]))
           and peak-values[-1] <= .25)
    for record, y in ((stop, 303.5), (leave, 285.)):
        state, mmu = record["state"], record["mmu"]
        _check(record["watch"] == dict(available=True, level=True, edge_count=0, edges=[])
               and state["toolhead"]["position"] == [188., y, 40., steps-prior_steps]
               and state["extruder"]["target"] == 0
               and mmu["reason_for_pause"] == "Initial refill did not match the prior 26 mm draw"
               and mmu["motion_locked"] is True and mmu["filament"] == "Unknown" and mmu["cfs_faulted"] is True)
    last = times[-1]
    wheels = []
    for row in [leave["mmu"]["cfs_gates"], *history["checks"]]:
        wheel, when = _number(row["wheel"]), _number(row["captured_at"])
        net = _number(capture["anchor"])-wheel
        _check(when > last and row["hub_mask"] == 4 and row["inlet_mask"] == 14 and row["buffer"] == 1
               and initial_refill_matches(steps, net) and (new_handoff or net >= 23.5)
               and net <= values[-1]+STOPPED_SPAN_MM and peak-net <= .25)
        last = when
        wheels.append(wheel)
    _check(len(history["checks"]) == 2
           and history["checks"][-1]["captured_at"]-history["checks"][0]["captured_at"] >= QUIET_SECONDS
           and (max(wheels[1:])-min(wheels[1:]) if new_handoff else max(wheels)-min(wheels)) <= STOPPED_SPAN_MM)
    return wheels[-1], last, dict(e=0, forward_mm=capture["anchor"]-wheels[-1], peak_mm=peak), grip


def neutral_purge_reference(samples, reading, reference):
    """Verify limited spring-back to neutral, then re-anchor the still wheel."""
    _check(len(samples) == 2 and samples[-1] == reading)
    _check(_number(samples[1]["captured_at"])-_number(samples[0]["captured_at"]) >= QUIET_SECONDS)
    wheels = [_number(sample["wheel"]) for sample in samples]
    _check(all(sample["hub_mask"] == 4 and sample["inlet_mask"] == 14 and sample["buffer"] == 0
               for sample in samples)
           and 0. <= min(wheels)-reference <= max(wheels)-reference <= WARMUP_SPAN_MM
           and max(wheels)-min(wheels) <= STOPPED_SPAN_MM)
    return wheels[-1]


def visible_purge_evidence(stop, leave):
    """Check an observed purge interrupted before FlowGuard accepted a refill."""
    load = stop["result"]["cfs_load"]
    cycle, grip, nozzle = load["cycle"], load["grip"], load["nozzle"]
    drawn, purged = grip["extruded_mm"], nozzle["commanded_mm"]
    _check(stop["error"] == "No qualifying slot 3 refill within the observation window"
           and cycle["operation"] == "finish_purge" and cycle["stage"] == "purge"
           and cycle["target_gate"] == 2 and cycle["commands"] == [] and load["trace"] == []
           and type(drawn) is int and 1 <= drawn <= 26 and grip["neutral_to_tension"] is True
           and 258. <= _number(grip["temperature"]) <= 262.
           and type(purged) is int and 0 < purged < 150-drawn and nozzle["previous_mm"] == 0
           and nozzle["idle_ack"] is True and nozzle["idle_verified"] is False
           and nozzle["recovered_initial_refill"] is True and nozzle["initial_draw_mm"] == drawn
           and 1 <= nozzle["refill_count"] == len(nozzle["refills"]) <= 6
           and nozzle["refills"][0]["e"] == 0
           and initial_refill_matches(drawn, nozzle["refills"][0]["forward_mm"])
           and leave["observed_petg"] is True)
    for state, y in ((stop["state"], 303.5), (leave["state"], 285.)):
        mmu = state["mmu"]
        _check(state["webhooks"]["state"] == "ready" and state["print_stats"]["state"] == "standby"
               and not state["virtual_sdcard"]["is_active"] and not state["virtual_sdcard"]["file_path"]
               and state["pause_resume"]["is_paused"] is True
               and state["toolhead"]["position"] == [188., y, 40., purged]
               and state["extruder"]["target"] == state["heater_bed"]["target"] == 0.
               and state["cfs_pc14_watch"] == dict(available=True, level=True, edge_count=0, edges=[])
               and mmu["filament"] == "Unknown" and mmu["motion_locked"] is True and mmu["cfs_faulted"] is True
               and mmu["cfs_serial_open"] is False and mmu["operation"] is None
               and mmu["cfs_sensor_levels"] == {"toolhead_runout_pin": True, "cutter_pin": False})
    before = leave["before"]
    _check(len(before) == 2)
    previous = _number(nozzle["samples"][-1]["t"])
    wheels = []
    for reading in (*before, leave["reading"]):
        when = _number(reading["captured_at"])
        _check(when-previous >= QUIET_SECONDS and reading["inlet_mask"] == 14
               and reading["hub_mask"] == 4 and reading["buffer"] == 0)
        previous = when
        wheels.append(_number(reading["wheel"]))
    _check(max(wheels)-min(wheels) <= WARMUP_SPAN_MM)
    return wheels[-1], previous


def _restart_purge_witness(record, directory):
    state, checks = record["restart_check"]["state"], record["restart_check"]["reads"]
    mmu = state["mmu"]
    _check(record["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
           and state["webhooks"]["state"] == "ready" and state["print_stats"]["state"] == "standby"
           and state["virtual_sdcard"]["is_active"] is False and not state["virtual_sdcard"]["file_path"]
           and state["pause_resume"]["is_paused"] is False
           and state["toolhead"]["homed_axes"] == "" and state["toolhead"]["position"] == [0.]*4
           and state["toolhead"]["print_time"] == 0
           and not any(state["stepper_enable"]["steppers"].values())
           and state["extruder"]["target"] == state["heater_bed"]["target"] == 0.
           and mmu["filament"] == "Unknown" and mmu["motion_locked"] is True and mmu["cfs_faulted"] is False
           and mmu["cfs_serial_open"] is False and mmu["operation"] is None and not mmu["flowguard"]["active"]
           and mmu["cfs_sensor_levels"] == {"toolhead_runout_pin": True, "cutter_pin": False}
           and state["cfs_pc14_watch"] == dict(available=True, level=True, edge_count=0, edges=[])
           and len(checks) == 2 and state["mmu"]["cfs_gates"] == checks[-1])
    first, last = checks
    stopped = _number(last["captured_at"])
    wheels = [_number(row["wheel"]) for row in checks]
    _check(stopped-_number(first["captured_at"]) >= QUIET_SECONDS
           and abs(wheels[1]-wheels[0]) <= STOPPED_SPAN_MM
           and all((row["inlet_mask"], row["hub_mask"], row["buffer"]) == (14, 4, 0) for row in checks))
    witness = record["witness_id"]
    _check(type(witness) is str and len(witness) == 32 and all(c in "0123456789abcdef" for c in witness))
    return wheels[-1], stopped, directory / ("loaded-witness-" + witness)


def consume_visible_purge(host, readings):
    """Use a local nozzle-output witness once, with a fresh stationary route."""
    directory = Path.home() / ".cfs-happy-hare"
    path = directory / "loaded.json"
    try:
        _check(not directory.is_symlink() and directory.is_dir())
        for item in (directory, path):
            meta = item.lstat()
            _check(meta.st_uid == os.getuid() and not meta.st_mode & 0o077)
        _check(stat.S_ISREG(meta.st_mode) and meta.st_size <= 262144)
        record = json.loads(path.read_bytes())
        now = host.reactor.monotonic()
        _check(record["pid"] == os.getpid() and record["identity"] == identity_tag(host.hardware.expected_identity)
               and 0 <= now-_number(record["checked"]) <= 120.)
        if record["operator"] == "VISIBLE_SLOT3_PETG_AFTER_RESTART":
            reference, stopped, claimed = _restart_purge_witness(record, directory)
        else:
            _check(record["operator"] == "VISIBLE_SLOT3_PETG")
            reference, stopped = visible_purge_evidence(record["stop"], record["exit"])
            original = incident_path(directory, _number(record["edge"]))
            purge = original.with_name(original.name+"-draw11-purge")
            meta = purge.lstat()
            _check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and stat.S_IMODE(meta.st_mode) == 0o600)
            claimed = purge.with_name(purge.name+"-loaded")
        _check(0 < record["checked"]-stopped <= 1800. and len(readings) == 2)
        wheels = [_number(row["wheel"]) for row in readings]
        _check(all(row["inlet_mask"] == 14 and row["hub_mask"] == 4 and row["buffer"] == 0 for row in readings)
               and max(wheels)-min(wheels) <= STOPPED_SPAN_MM
               and all(abs(wheel-reference) <= .05 for wheel in wheels))
        fd = os.open(claimed, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return wheels[-1]
    except (OSError, AttributeError, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError) as exc:
        raise CfsError("Missing, invalid or spent slot 3 purge confirmation") from exc


def stopped_partial_purge(history, reference, initial_refill, grip):
    """Preserve one 48 mm purge stopped on a settled neutral refill."""
    stop, leave = history["stop"], history["exit"]
    load = stop["mmu"]["cfs_load"]
    _check(leave["mmu"]["cfs_load"] == load and load["grip"] == grip and load["trace"] == [])
    cycle, capture, nozzle = (load[part] for part in ("cycle", "capture", "nozzle"))
    anchor = _number(capture["anchor"])
    _check(cycle["operation"] == "finish_purge" and cycle["stage"] == "purge" and cycle["target_gate"] == 2
           and cycle["commands"] == [] and capture["prior_e_mm"] == 22 and capture["phase"] == "prime"
           and 0 <= anchor-reference <= WARMUP_SPAN_MM
           and nozzle["commanded_mm"] == 48 and nozzle["previous_mm"] == 0 and nozzle["start_buffer"] == 0
           and nozzle["recovered_initial_refill"] is True and nozzle["refill_count"] == len(nozzle["refills"]) == 2
           and nozzle["refills"][0] == initial_refill and nozzle["refills"][1]["e"] == 24
           and nozzle["idle_ack"] is True and nozzle["idle_verified"] is False)
    first = _number(nozzle["refills"][1]["forward_mm"])
    _check(19. <= first <= 29. and 0 <= _number(nozzle["refills"][1]["peak_mm"])-first <= .25)
    compressed, relaxed = nozzle["samples"][-2:]
    peak, released, last = _number(compressed["forward_mm"]), _number(relaxed["forward_mm"]), _number(relaxed["t"])
    _check(compressed["e"] == relaxed["e"] == 48 and compressed["buffer"] == 1 and relaxed["buffer"] == 0
           and 0 < last-_number(compressed["t"]) <= MAX_SAMPLE_GAP
           and 19. <= released-first <= 29. and -.003 <= peak-released <= .25)
    for record,y in ((stop,303.5),(leave,285.)):
        s,m=record["state"],record["mmu"]
        _check(record["watch"] == dict(available=True, level=True, edge_count=0, edges=[])
               and s["toolhead"]["position"] == [188.,y,40.,48.] and s["extruder"]["target"] == 0
               and m["reason_for_pause"] == "Compression lost during refill observation"
               and m["motion_locked"] is True and m["cfs_faulted"] is True and m["filament"] == "Unknown")
    wheels = []
    for row in [leave["mmu"]["cfs_gates"], *history["checks"]]:
        wheel, when = _number(row["wheel"]), _number(row["captured_at"])
        _check(when > last and row["hub_mask"] == 4 and row["inlet_mask"] == 14 and row["buffer"] == 0
               and -.003 <= peak-(anchor-wheel) <= .25 and 19. <= anchor-wheel-first <= 29.)
        last = when
        wheels.append(wheel)
    _check(len(history["checks"]) == 2
           and history["checks"][-1]["captured_at"]-history["checks"][0]["captured_at"] >= QUIET_SECONDS
           and max(wheels)-min(wheels) <= STOPPED_SPAN_MM)
    refill = dict(e=48, forward_mm=anchor-wheels[-1]-first, peak_mm=peak-first)
    return wheels[-1], last, [*nozzle["refills"], refill]


def consume(host, reading, *, neutral, purge_only=False, gate=2, travel_limit=MAX_FEED_MM):
    """Only the local supervisor can provision the private startup receipt."""
    directory = Path.home() / ".cfs-happy-hare"
    path = directory / "warmup.json"
    try:
        _check(not directory.is_symlink() and directory.is_dir())
        for item in (directory, path):
            meta = item.lstat()
            _check(meta.st_uid == os.getuid() and not meta.st_mode & 0o077)
        _check(stat.S_ISREG(meta.st_mode) and meta.st_size <= 262144)
        data = json.loads(path.read_bytes())
        current = _number(reading["captured_at"])
        _check(data["pid"] == os.getpid() and data["checked"] == current
               and data["identity"] == identity_tag(host.hardware.expected_identity)
               and 0 <= host.reactor.monotonic()-current <= 60.)
        marker = None
        if gate == 1:
            _check(neutral and not purge_only and data["operator"] == "SLOT2_PETG_NEUTRAL_QUIET")
            edge, arrival, anchor, reference = released_warmup_arrival(data["released_warmup"], reading, travel_limit)
        elif "stopped_arrival_handoff" in data:
            _check(data["operator"] == "SLOT3_PETG_ARRIVAL_QUIET")
            if "partial_arrival_draw" in data:
                _check(neutral)
                prior_reading = data["arrival_reading"]
                edge, arrival, prior = stopped_arrival_handoff(data["stopped_arrival_handoff"], prior_reading,
                                                               neutral=True)
                original = incident_path(directory, edge)
                meta = original.lstat()
                _check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
                       and stat.S_IMODE(meta.st_mode) == 0o600)
                partial = data["partial_arrival_draw"]
                load = partial["stop"]["mmu"]["cfs_load"]
                _check(load["cycle"]["grip_anchor"] == prior
                       and _number(load["grip_samples"][0]["t"]) > _number(prior_reading["captured_at"]))
                reference, checked, band = partial_neutral_draw(partial, edge, arrival, steps=11)
                arrival = dict(arrival, prior_neutral_mm=11, prior_neutral_band=list(band))
                marker = original.with_name(original.name + "-draw11")
                _check(0 < current-edge <= 7200. and reading["hub_mask"] == 4 and reading["inlet_mask"] == 14)
                if purge_only:
                    meta = marker.lstat()
                    _check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
                           and stat.S_IMODE(meta.st_mode) == 0o600)
                    refill_history = data["stopped_first_refill"]
                    refill_load = refill_history["stop"]["mmu"]["cfs_load"]
                    _check(refill_load["arrival"] == arrival
                           and _number(refill_load["grip_samples"][0]["t"]) > checked)
                    reference, checked, refill, grip = stopped_first_refill(refill_history, reference, band,
                                                                            prior_steps=11)
                    _check(0 < current-checked <= 1800. and reading["buffer"] in (0, 1))
                    if "neutral_purge_checks" in data:
                        _check(_number(data["neutral_purge_checks"][0]["captured_at"]) > checked)
                        reference = neutral_purge_reference(data["neutral_purge_checks"], reading, reference)
                    _check(abs(_number(reading["wheel"])-reference) <= STOPPED_SPAN_MM)
                    arrival.update(proved_refill=refill, proved_grip=grip, purge_start_buffer=reading["buffer"])
                    marker = marker.with_name(marker.name + "-purge")
                else:
                    _check(0 < current-checked <= 1800. and reading["buffer"] == 0
                           and abs(_number(reading["wheel"])-reference) <= STOPPED_SPAN_MM)
            else:
                _check(not purge_only)
                edge, arrival, reference = stopped_arrival_handoff(data["stopped_arrival_handoff"], reading,
                                                                  neutral=neutral)
                if neutral:
                    arrival = dict(arrival, bounded_neutral_draw=True)
            anchor = reference
        elif "settled_neutral" in data:
            edge, reference, checked, arrival = settled_neutral_arrival(data["settled_neutral"])
            restarted = "host_reboot" in data
            if "partial_neutral_draw" in data:
                original = incident_path(directory, edge)
                meta = original.lstat()
                _check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and stat.S_IMODE(meta.st_mode) == 0o600)
                reference, checked, band = partial_neutral_draw(data["partial_neutral_draw"], edge, arrival)
                arrival.update(prior_neutral_mm=16, prior_neutral_band=band)
                marker = original.with_name(original.name + "-draw16")
            if purge_only:
                _check(restarted and marker is not None)
                meta = marker.lstat()
                _check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and stat.S_IMODE(meta.st_mode) == 0o600)
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                history = data["stopped_first_refill"]
                refill_start = _number(history["stop"]["mmu"]["cfs_load"]["nozzle"]["samples"][0]["t"])
                restart_ref = restart_neutral_reference(data["host_reboot"], refill_start, reference, boot_id=boot_id)
                reference, checked, refill, grip = stopped_first_refill(history, restart_ref, band)
                marker = marker.with_name(marker.name + "-purge")
                if "stopped_partial_purge" in data:
                    meta = marker.lstat()
                    _check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
                           and stat.S_IMODE(meta.st_mode) == 0o600)
                    reference, checked, history = stopped_partial_purge(
                        data["stopped_partial_purge"], reference, refill, grip)
                    arrival["partial_purge_refills"] = history
                    marker = marker.with_name(marker.name + "-48")
                _check(0 < current-checked <= 1800.)
                if "neutral_purge_checks" in data:
                    _check(_number(data["neutral_purge_checks"][0]["captured_at"]) > checked)
                    reference = neutral_purge_reference(data["neutral_purge_checks"], reading, reference)
                arrival.update(proved_refill=refill, proved_grip=grip, purge_start_buffer=reading["buffer"])
            elif restarted:
                _check(marker is not None and current < edge)
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                reference = restart_neutral_reference(data["host_reboot"], current, reference, boot_id=boot_id)
            else:
                _check(0 < current-edge <= 7200. and 0 < current-checked <= 1800.)
            _check(neutral and data["operator"] == "SLOT3_PETG_NEUTRAL_QUIET"
                   and reading["hub_mask"] == 4 and reading["inlet_mask"] == 14
                   and reading["buffer"] in ((0, 1) if purge_only else (0,))
                   and abs(reading["wheel"]-reference) <= STOPPED_SPAN_MM)
            anchor = reference
        else:
            _check(not purge_only)
            edge, anchor, cold = validate(data["history"])
            _check(data["history"]["cold"]["captured_at"] < current and 0 < current-edge <= 7200.
                   and reading["hub_mask"] == 4 and reading["inlet_mask"] == 15)
            arrival = data["history"]["stop"]["report"]["cfs_load"]["arrival"]
        if gate == 2 and neutral and not ("settled_neutral" in data or "stopped_arrival_handoff" in data):
            _check(data["operator"] == "SLOT3_PETG_NEUTRAL_QUIET" and reading["buffer"] == 0)
            reference = neutral_reference(data["neutral"], data["history"]["cold"], current)
            _check(abs(reading["wheel"]-reference) <= STOPPED_SPAN_MM)
        elif not neutral and "stopped_arrival_handoff" not in data:
            _check("neutral" not in data and reading["buffer"] == 1
                   and abs(reading["wheel"]-cold) <= STOPPED_SPAN_MM
                   and -STOPPED_SPAN_MM <= reading["wheel"]-anchor <= WARMUP_SPAN_MM)
            reference = anchor
        fd = os.open(marker or incident_path(directory, edge), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return arrival, anchor, reference
    except (OSError, AttributeError, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError) as exc:
        raise CfsError(f"Missing, invalid or already spent local slot {gate+1} warmup receipt") from exc
