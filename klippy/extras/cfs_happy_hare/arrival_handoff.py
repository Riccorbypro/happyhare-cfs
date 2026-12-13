# SPDX-License-Identifier: GPL-3.0-only
"""One-use evidence of the pre-update slot 3 arrival fault, never a movement permit."""

import json
import os
from pathlib import Path
import stat
import time

from .arrival_recovery import _number, _sample
from .arrival_trial import _FIRST_RECOIL_SECONDS, _REBOUND_MAX_MM, _STAGE6_MAX_POLL_AGE, _TOTAL_RECOIL_MM
from .load_operator import MAX_FEED_MM, SETTLING, _CAPTURE_PEAK_MM
from .protocol import CfsError
from .slot3_rewind import ENCODER_DISTANCE_SLOP_MM, MAX_SAMPLE_GAP, QUIET_SECONDS, STOPPED_SPAN_MM
from .warmup_recovery import identity_tag, incident_path


_FAULT = "Slot 3 filament did not settle before the PC14 deadline"
_TRAVEL_FAULT = "Missing stable compression or unexpected slot 3 travel or sensors"
_MAX_AGE = 1800.
_MAX_BYTES = 262144


def _check(ok):
    if not ok:
        raise CfsError("Inconsistent slot 3 arrival handoff")


def _held(entry, y, edge, last, *, settled=False):
    state, mmu, watch = entry["state"], entry["mmu"], entry["watch"]
    levels, gates = mmu["cfs_sensor_levels"], mmu["cfs_gates"]
    _check(state["stepper_enable"]["steppers"]["extruder"] is False
           and 0 < _number(state["extruder"]["temperature"]) < 50.
           and _number(state["extruder"]["target"]) == _number(state["heater_bed"]["target"]) == 0
           and list(map(_number, state["toolhead"]["position"])) == [188., y, 40., 0.]
           and state["print_stats"]["state"] == "standby" and state["pause_resume"]["is_paused"] is True
           and mmu["cfs_faulted"] is True and mmu["is_paused"] is True
           and mmu["reason_for_pause"] == (_TRAVEL_FAULT if settled else _FAULT)
           and mmu["cfs_serial_open"] is False and mmu["motion_locked"] is True and mmu["filament"] == "Unknown"
           and ("ttg_map" not in mmu or mmu["ttg_map"] == [0, 1, 2, 3])
           and levels["toolhead_runout_pin"] is True and levels["cutter_pin"] is False
           and watch["available"] is True and watch["level"] is True and _number(watch["edge_count"]) == 1
           and len(watch["edges"]) == 1 and len(watch["edges"][0]) == 2
           and watch["edges"][0][0] == edge and watch["edges"][0][1] is True)
    if settled and y == 303.5 and gates == {}:
        # The legacy error cleared the UI sample. The original trace
        # supplies the occupied route, and the exit must supply a pinned read.
        return last
    _check(gates["hub_mask"] == 4 and gates["inlet_mask"] == 14 and _number(gates["buffer"]) == 1)
    wheel = _number(gates["wheel"])
    _check(-STOPPED_SPAN_MM <= wheel - last <= .05)
    return wheel


def _arrival(load, *, settled=False, neutral=False, after_settling=False, after_timeout=False):
    settled = settled or after_settling
    cycle, trace = load["cycle"], load["trace"]
    report = load["arrival"]
    _check(load["motion_attempted"] is True
           and (after_settling or report == {})
           and load["grip"] == load["capture"] == load["nozzle"] == {}
           and load["capture_samples"] == load["grip_samples"] == []
           and cycle["operation"] == "load" and cycle["stage"] == "feed"
           and cycle["source_gate"] == cycle["target_gate"] == 2
           and cycle["cleared"] is True and cycle["commands"] == [])
    if after_settling or after_timeout:
        rebound = [e for e in trace if e["event"] == "passive_rebound"]
        _check(len(rebound) <= 1)
        trace = [e for e in trace if e["event"] != "passive_rebound"]
    names = [e["event"] for e in trace]
    i = names.index("pc14_edge")
    n = len(names) - i - 3
    _check(i >= 5 and n >= 6 and n % 3 == 0 and names == (
        ["baseline", "start_reply", "prepare_reply"] + ["stage5_reply"] * (i-3)
        + ["pc14_edge", "stage6_write", "stage6_reply"] + ["wheel_reply", "hub_mask", "buffer_state"] * (n//3)))
    base, start, prepare = trace[:3]
    switch, write, reply = trace[i:i+3]
    polls, tail = trace[3:i], trace[i+3:]
    origin, edge = _number(base["wheel"]), _number(switch["time"])
    times = [_number(e["time"]) for e in trace if e is not switch]
    _check(0 < times[0] < times[1] < times[2] and times[1]-times[0] <= 8. and edge-times[1] <= 10.
           and all(0 < b-a <= MAX_SAMPLE_GAP for a, b in zip(times[2:], times[3:]))
           and base["inlets"] == 14 and _number(base["buffer"]) in ((0, 2) if settled or after_timeout else (0,))
           and abs(origin-_number(cycle["finish_wheel"])) <= STOPPED_SPAN_MM
           and start["raw"] == "00" and prepare["raw"] == ""
           and switch["present"] is True and polls[-2]["time"] <= edge <= write["time"]
           and write["time"]-edge <= _STAGE6_MAX_POLL_AGE
           and write["time"]-polls[-1]["time"] < _STAGE6_MAX_POLL_AGE
           and reply["valid"] is True and reply["raw"] == "")

    samples = tail[::3]
    deadline = edge + SETTLING.max_arrival_seconds
    if (after_settling or after_timeout) and rebound:
        _check(0 <= deadline - _number(rebound[0]["time"]) <= 2*MAX_SAMPLE_GAP)
        deadline += SETTLING.rebound_seconds
    buffers = [_number(e["value"]) for e in tail[2::3]]
    if neutral:
        transition = buffers.index(0) if 0 in buffers else len(buffers)
        _check(2 <= transition < len(buffers)
               and buffers == [1] * transition + [0] * (len(buffers) - transition))
    else:
        _check(all(buffer == 1 for buffer in buffers))
    _check((settled or deadline - MAX_SAMPLE_GAP <= samples[-1]["time"])
           and samples[-1]["time"] < tail[-1]["time"] < deadline
           and all(e["value"] == 4 for e in tail[1::3])
           and all(0 < b["time"]-a["time"] <= MAX_SAMPLE_GAP
                   for a, b in zip([polls[-1], *samples], samples)))
    feed, after = list(map(_sample, polls)), list(map(_sample, samples))
    # The feed cap applied at the last active poll. The subsequent stage 6
    # travel and recoil describe a failed arrival, not a larger feed limit.
    pre = -1 if polls[-1]["time"] <= edge else -2
    post = feed[pre:] + after
    last = after[-1]
    low = post[0]
    slop = ENCODER_DISTANCE_SLOP_MM if after_timeout else 0.
    reverse_limit = _TOTAL_RECOIL_MM + slop if after_timeout else _REBOUND_MAX_MM if neutral else .5
    for wheel in post:
        low = min(low, wheel)
        _check(wheel-low <= reverse_limit)
    _check(origin > feed[0] and all(a > b for a, b in zip(feed, feed[1:]))
           and 0 < origin-feed[pre] < MAX_FEED_MM + slop and 950. <= origin-last
           and 0 < post[0]-low <= max(post)-low < SETTLING.max_travel_mm + slop)
    if neutral:
        _check(origin-low <= _CAPTURE_PEAK_MM)
    elif after_settling:
        _check(origin-low <= _CAPTURE_PEAK_MM and last-low <= _REBOUND_MAX_MM
               and report["stage6_completed"] is True and report["pc14"] == "present"
               and report["hub_mask"] == "0x04" and report["buffer_state"] == 1
               and report["wheel"] == last and report["forward_mm"] == origin-last
               and report["parked"] == [188., 303.5, 40.]
               and _number(report["wheel_settled_seconds"]) >= QUIET_SECONDS
               and 0 <= _number(report["settled_span_mm"]) <= STOPPED_SPAN_MM
               and last-low == _number(report["max_reverse_excursion_mm"]))
    elif after_timeout:
        _check(origin-low <= _CAPTURE_PEAK_MM + slop and len(after) >= 3
               and samples[1]["time"] - edge <= _FIRST_RECOIL_SECONDS
               and after[0] == low and _REBOUND_MAX_MM < after[1]-low <= reverse_limit
               and all(a <= b for a, b in zip(after[1:], after[2:]))
               and after[-1]-after[1] <= _REBOUND_MAX_MM)
    elif settled:
        _check(MAX_FEED_MM < origin-last <= origin-low <= _CAPTURE_PEAK_MM and last-low <= _REBOUND_MAX_MM)
    else:
        _check(_REBOUND_MAX_MM < last-low)
    # In the legacy travel case the final samples must already have met the
    # dwell. A timeout receipt requires the original, unsettled trace.
    first = 0
    dwell = False
    for j, sample in enumerate(samples):
        while max(after[first:j+1])-min(after[first:j+1]) > STOPPED_SPAN_MM:
            first += 1
        dwell = sample["time"]-samples[first]["time"] >= QUIET_SECONDS
        _check(not dwell or ((settled or after_timeout) and j == len(samples)-1))
    _check(not settled or dwell)
    return edge, origin-last, last


def _validate(data, identity, now):
    _check(identity and data["identity"] == identity_tag(identity)
           and 0 <= now-_number(data["recorded"]) <= _MAX_AGE)
    fault, exit_record = data["fault"], data["exit"]
    load = fault["mmu"]["cfs_load"]
    _check(load == exit_record["mmu"]["cfs_load"])
    settled = fault["mmu"]["reason_for_pause"] == _TRAVEL_FAULT
    edge, travel, last = _arrival(load, settled=settled)
    _held(fault, 303.5, edge, last, settled=settled)
    wheel = _held(exit_record, 285., edge, last, settled=settled)
    result = dict(gate=2, tool=2, travel=travel, wheel=wheel, inlets=14, buffer=1)
    if settled:
        result["settled_travel_fault"] = True
    return edge, result


def _validate_pulled(data, identity, now):
    prior = data["arrival"]
    arrival_edge, result = _validate(prior, identity, now)
    samples = data["after_start"]
    _check(len(samples) == 2 and 0 <= now - _number(data["recorded"]) <= _MAX_AGE)
    edge = None
    wheels = []
    times = []
    for sample in samples:
        state, mmu, watch = sample["state"], sample["mmu"], sample["watch"]
        gates = mmu["cfs_gates"]
        times.append(_number(gates["captured_at"]))
        _check(state["webhooks"]["state"] == "ready" and state["print_stats"]["state"] == "standby"
               and state["virtual_sdcard"]["is_active"] is False and not state["virtual_sdcard"]["file_path"]
               and not state["toolhead"]["homed_axes"] and state["toolhead"]["position"] == [0.] * 4
               and state["toolhead"]["print_time"] < state["toolhead"]["estimated_print_time"]
               and state["stepper_enable"]["steppers"] and not any(state["stepper_enable"]["steppers"].values())
               and 0 < _number(state["extruder"]["temperature"]) <= 50.
               and state["extruder"]["target"] == state["heater_bed"]["target"] == 0.
               and state["pause_resume"]["is_paused"] is True and mmu["cfs_faulted"] is True
               and mmu["print_state"] == "pause_locked" and mmu["filament"] == "Unknown"
               and mmu["motion_locked"] is True and mmu["cfs_serial_open"] is False
               and mmu["reason_for_pause"] == "START signed reverse travel outside 1 to 32 mm"
               and mmu["cfs_sensor_levels"]["toolhead_runout_pin"] is False
               and mmu["cfs_sensor_levels"]["cutter_pin"] is False
               and mmu["ttg_map"] == [0, 1, 2, 3]
               and watch["available"] is True and watch["level"] is False and watch["edge_count"] == 1
               and len(watch["edges"]) == 1 and watch["edges"][0][1] is False
               and (edge is None or edge == watch["edges"][0][0])
               and gates["inlet_mask"] == result["inlets"] and gates["hub_mask"] == 4 and gates["buffer"] == 2)
        edge = _number(watch["edges"][0][0])
        _check(0 < edge < times[-1])
        wheels.append(_number(gates["wheel"]))
    delta = wheels[-1] - result["wheel"]
    _check(data["observed_stop"] is True and times[-1] - times[0] >= QUIET_SECONDS
           and abs(wheels[-1] - wheels[0]) <= STOPPED_SPAN_MM and 32. < delta <= 36.)
    return arrival_edge, dict(result, wheel=wheels[-1], buffer=2, reverse_mm=delta)


def consume(identity, *, pulled=False):
    """Validate both snapshots and spend the physical edge before returning."""
    directory = Path.home() / ".cfs-happy-hare"
    try:
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(root)
            _check(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)
            filename = "pull-handoff.json" if pulled else "arrival-handoff.json"
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            with os.fdopen(fd, "rb") as receipt:
                info, now = os.fstat(fd), time.time()
                _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                       and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                       and 0 < info.st_size <= _MAX_BYTES and 0 <= now-info.st_mtime <= _MAX_AGE)
                raw = receipt.read(_MAX_BYTES+1)
                _check(len(raw) == info.st_size)
            validate = _validate_pulled if pulled else _validate
            edge, result = validate(json.loads(raw), identity, now)
            marker = incident_path(directory, edge).name
            if pulled:
                previous = os.stat(marker, dir_fd=root, follow_symlinks=False)
                _check(stat.S_ISREG(previous.st_mode) and previous.st_uid == os.getuid()
                       and stat.S_IMODE(previous.st_mode) == 0o600)
                marker += "-finish"
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=root)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(root)
            return result
        finally:
            os.close(root)
    except (OSError, AttributeError, TypeError, KeyError, IndexError, ValueError, OverflowError, RecursionError) as exc:
        raise CfsError("Missing, malformed or already spent slot 3 arrival handoff") from exc
