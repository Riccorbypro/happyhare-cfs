#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Run an attended Happy Hare slot 3 load step or round trip on a K1 Max."""

import argparse
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
from secrets import token_hex
import stat
import sys
import time

if __package__:
    from .cfs_buffer_map import assert_released, query
else:
    from cfs_buffer_map import assert_released, query


OPERATIONS = {"ARRIVAL": ("CLEAR_AT_CUTOFF", 50), "GRIP": ("QUIET_AT_CUTOFF", 210),
              "NOZZLE": ("AT_CUTOFF", 350), "CONTINUE": ("AT_CUTOFF", 350), "PRIME": ("AT_CUTOFF", 350),
              "ROUNDTRIP": ("LOADED_AT_CUTOFF", 960), "AFTER_PULL": ("QUIET_AT_CUTOFF", 960),
              "MMU_CYCLE": ("LOADED_AT_CUTOFF", 960), "AFTER_ARRIVAL": ("LOADED_AT_CUTOFF", 600),
              "FLUIDD_LOAD": ("CLEAR_AT_CUTOFF", 900), "FLUIDD_UNLOAD": ("LOADED_AT_CUTOFF", 900)}
CYCLE_ENDPOINT_OPERATIONS = ("MMU_CYCLE", "AFTER_ARRIVAL")
FLUIDD_OPERATIONS = ("FLUIDD_LOAD", "FLUIDD_UNLOAD")
SUPERVISED_OPERATIONS = CYCLE_ENDPOINT_OPERATIONS + FLUIDD_OPERATIONS
PRIME_TOTAL = 150
REFILL_LIMIT = 6
ROUNDTRIP_STAGES = ("START", "FINISH", "ARRIVAL")
OBSERVATIONS = (*ROUNDTRIP_STAGES, "OUTPUT")
MMU_FIELDS = ["cfs_load", "filament", "tool", "gate", "ttg_map", "motion_locked",
              "cfs_serial_open", "cfs_slot3_trial", "cfs_sensor_levels", "reason_for_pause"]


def _status(sock, *, preflight=False, verify_idle=False, gate_profile=False):
    objects = {"mmu": MMU_FIELDS, "extruder": ["target"], "heater_bed": ["target"]}
    if gate_profile:
        objects["mmu"] = MMU_FIELDS + ["cfs_selected_gate", "cfs_confirmed_gate", "gate_material", "gate_temperature"]
        objects["extruder"].append("temperature")
        objects["idle_timeout"] = ["state"]
    if preflight or verify_idle:
        objects.update({
            "webhooks": ["state"], "print_stats": ["state"],
            "virtual_sdcard": ["is_active", "file_path"], "pause_resume": ["is_paused"],
        })
    if preflight:
        objects["configfile"] = ["settings"]
        objects["toolhead"] = ["homed_axes", "axis_minimum", "axis_maximum"]
    if verify_idle or gate_profile:
        objects["motion_report"] = ["live_velocity", "live_extruder_velocity"]
    return query(sock, "objects/query", {"objects": objects})["status"]


def _check_locked(state):
    mmu = state["mmu"]
    if mmu["motion_locked"] is not True or mmu["cfs_serial_open"] is not False:
        raise RuntimeError("Normal motion must be locked and the CFS adapter closed")
    if any(state[name]["target"] != 0 for name in ("extruder", "heater_bed")):
        raise RuntimeError("Nozzle and bed targets must both be zero")


def _check_idle(state):
    if (state["webhooks"]["state"] != "ready" or state["print_stats"]["state"] != "standby"
            or state["pause_resume"]["is_paused"] is not False
            or state["virtual_sdcard"] != {"is_active": False, "file_path": None}):
        raise RuntimeError("The printer must be ready, idle and unpaused")


def _preflight(sock, operation):
    if any(name.casefold().startswith("afc") for name in query(sock, "objects/list")["objects"]):
        raise RuntimeError("AFC is active")
    state = _status(sock, preflight=True, gate_profile=operation in FLUIDD_OPERATIONS)
    _check_locked(state)
    _check_idle(state)
    unit = state["configfile"]["settings"]["mmu_unit cfs"]
    if unit["identity_mode"] != "pinned" or unit["hardware_backend"] != "klippy":
        raise RuntimeError("The attended load requires a pinned Klippy CFS")
    mmu = state["mmu"]
    mapping = mmu["ttg_map"]
    if len(mapping) != 4 or mapping[2] != 2 or mapping.count(2) != 1:
        raise RuntimeError("Happy Hare must map only T2 to physical slot 3")
    levels = mmu["cfs_sensor_levels"]
    if operation in FLUIDD_OPERATIONS:
        if (state["idle_timeout"]["state"] not in ("Idle", "Ready")
                or not all(abs(state["motion_report"][k]) < 1.e-12
                           for k in ("live_velocity", "live_extruder_velocity"))
                or mmu["cfs_slot3_trial"] not in ("unavailable", "complete")):
            raise RuntimeError("Wait for a stationary printer and an available slot 3 supervisor")
        materials, temperatures = mmu["gate_material"], mmu["gate_temperature"]
        temperature = state["extruder"]["temperature"]
        if (mapping != [0, 1, 2, 3] or mmu["gate"] != 2
                or 2 not in (mmu.get("cfs_selected_gate"), mmu.get("cfs_confirmed_gate"))
                or not isinstance(materials, list)
                or not isinstance(temperatures, list) or len(materials) != 4 or len(temperatures) != 4
                or not isinstance(materials[2], str) or materials[2].upper() != "PETG"
                or temperatures[2] != 260):
            raise RuntimeError("Select slot 3 with its 260 C PETG profile in Fluidd")
        if type(temperature) not in (int, float) or not 0 < temperature <= 50.:
            raise RuntimeError("Wait for a cold toolhead before the attended Fluidd action")
    occupied = operation not in ("ARRIVAL", "FLUIDD_LOAD")
    if levels["toolhead_runout_pin"] is not occupied or levels["cutter_pin"] is not False:
        raise RuntimeError("Unexpected arrival or cutter input for " + operation)

    head = state["toolhead"]
    if not set("xyz").issubset(head["homed_axes"]):
        raise RuntimeError("Home XYZ before the supervised load")
    lower, upper = head["axis_minimum"], head["axis_maximum"]
    z, y, purge = unit["safe_z"], unit["safe_y"], unit["purge_position"]
    if (unit["k1_purge_bucket"] is not True or len(purge) not in (2, 3)
            or not all(map(isfinite, (z, y, *purge))) or not 40 <= z <= upper[2] or z < lower[2]
            or not lower[1] <= y < purge[1] or (len(purge) == 3 and purge[2] < z)
            or not all(lower[i] <= value <= upper[i] for i, value in enumerate(purge))):
        raise RuntimeError("Invalid K1 purge bucket route or Z clearance")
    adapter = Path(unit["serial"])
    device = adapter.resolve(strict=True)
    if not adapter.is_symlink() or not stat.S_ISCHR(device.stat().st_mode):
        raise RuntimeError("The pinned CFS adapter must resolve to a serial device")
    assert_released(device)
    return device


def _private_record(path, *, credential=False, cycle_history=False):
    def open_local(filename, flags):
        return os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, encoding="utf-8", opener=open_local) as stream:
        info = os.fstat(stream.fileno())
        # Only completed-cycle history can predate the current session.
        # The controller still has to reconcile the live pinned path.
        max_age = float("inf") if cycle_history else 1800
        if credential:
            max_age = OPERATIONS["ROUNDTRIP"][1]
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or not isfinite(info.st_mtime)
                or not 0 <= time.time() - info.st_mtime <= max_age):
            raise RuntimeError("Expected a private local 0600 file with a valid timestamp")
        return info.st_mtime, stream.read(65) if credential else json.load(stream)


def _stationary_slot3(reading, buffers):
    return (isinstance(reading, dict) and reading.get("pc14_present") is True
            and reading.get("hub_mask") == 4 and reading.get("inlet_mask") == 15
            and type(reading.get("buffer")) is int and reading["buffer"] in buffers
            and isfinite(reading["wheel"]) and 0 <= reading["wheel_span"] <= .003)


def _settled_slot3(path, recorded, buffers):
    _, settled = _private_record(path)
    if (not isinstance(settled, dict) or settled.get("quiet") is not True
            or not recorded <= settled["recorded"] <= time.time()):
        raise ValueError(f"Expected a subsequent quiet observation in {path.name}")
    reading, modes = settled["reading"], settled["modes"]
    if (not _stationary_slot3(reading, buffers)
            or not isinstance(modes, list) or len(modes) != 2
            or not all(m["mode"] == 0 and m["hub"] == 4 and m["buffer"] == reading["buffer"]
                       and abs(m["wheel"] - reading["wheel"]) <= .003 for m in modes)):
        raise ValueError(f"Expected a stable slot 3 buffer and two idle observations in {path.name}")
    return settled


def _after_pull(path, recorded, mmu):
    load, levels = mmu["cfs_load"], mmu["cfs_sensor_levels"]
    cycle = load.get("cycle")
    # Only the exact pre-release stop qualifies. Any subsequent stage invalidates this record.
    cut = {"full_depth", "released_before_cut", "released_after_cut"}
    if (mmu.get("cfs_slot3_trial") != "failed" or mmu.get("motion_locked") is not True
            or mmu.get("cfs_serial_open") is not False or levels["toolhead_runout_pin"] is not True
            or levels["cutter_pin"] is not False
            or mmu.get("reason_for_pause") != "Unexpected wheel travel or sample gap after retract"
            or any(load.get(key) != {} for key in ("arrival", "grip", "nozzle"))
            or not isinstance(cycle, dict) or set(cycle) != cut | {"baseline", "stage", "start_seconds"}
            or not all(cycle[key] is True for key in cut) or cycle["stage"] != "pull"
            or not isfinite(cycle["baseline"]) or not 0 < cycle["start_seconds"] <= 7.):
        raise ValueError("Expected the stopped slot 3 cut and START before any extruder release or FINISH")
    settled = _settled_slot3(path.with_name("pulled.json"), recorded, (2,))
    if settled.get("no_edges") is not True or not 1. <= settled["reading"]["wheel"] - cycle["baseline"] <= 32.:
        raise ValueError("Expected unchanged PC14 and a settled reverse pull in pulled.json")
    return settled


def _settled_refill(path, recorded, mmu):
    nozzle = mmu["cfs_load"].get("nozzle")
    reason = mmu.get("reason_for_pause")
    stopped_prime = reason == "No qualifying slot 3 refill within the observation window"
    if (not isinstance(nozzle, dict) or mmu.get("cfs_slot3_trial") != "failed"
            or type(nozzle.get("commanded_mm")) is not int
            or nozzle.get("previous_mm") != 26 or nozzle.get("idle_ack") is not True
            or nozzle.get("idle_verified") is not False
            or mmu["cfs_sensor_levels"]["toolhead_runout_pin"] is not True):
        raise ValueError("Expected a stopped slot 3 test with idle acknowledgement and PC14 present")
    if stopped_prime:
        if (nozzle["commanded_mm"] != 26 or nozzle.get("start_buffer") != 0
                or nozzle.get("refill_count") != 1 or nozzle.get("refills") != []
                or not isinstance(nozzle.get("samples"), list) or not nozzle["samples"]):
            raise ValueError("Expected the stopped 26 mm PRIME from a neutral buffer")
    elif reason != "No settled compression refill from the stopped tension state" or nozzle["commanded_mm"] != 0:
        raise ValueError("Expected the stopped refill with no additional extrusion")
    settled = _settled_slot3(path.with_name("settled.json"), recorded, (2,) if stopped_prime else (0, 1))
    reading = settled["reading"]
    if stopped_prime:
        prior = settled.get("prior")
        if (settled.get("no_edges") is not True or not isinstance(prior, dict)
                or not 0 < prior["recorded"] < recorded or not _stationary_slot3(prior.get("reading"), (0,))):
            raise ValueError("Tension needs the earlier neutral reading and unchanged PC14")
    if reading["buffer"] == 0 and (settled.get("no_edges") is not True
                                   or not isinstance(settled.get("compressed"), dict)):
        raise ValueError("Neutral start needs the prior compression record and unchanged PC14")
    return settled


def _check_cycle(mmu, *, historical=False):
    load, levels = mmu["cfs_load"], mmu["cfs_sensor_levels"]
    cycle, arrival, grip, nozzle = load["cycle"], load["arrival"], load["grip"], load["nozzle"]
    if not all(isinstance(part, dict) for part in (cycle, arrival, grip, nozzle, levels)):
        raise ValueError("Malformed slot 3 cycle report")
    # AFTER_PULL left Happy Hare Unknown even after a successful reload.
    # Native MMU cycles must always finish with the T2 / gate 2 selection.
    after_pull = (historical and mmu["filament"] == "Unknown" and mmu["tool"] == mmu["gate"] == -1
                  and cycle.get("continued") is True)
    loaded = (mmu["filament"] == "Loaded" and mmu["tool"] == mmu["gate"] == 2
              and cycle.get("output_confirmed") is True)
    steps = grip["extruded_mm"]
    draw = cycle.get("prior_draw_mm") == 7
    if draw or cycle.get("neutral_at_cutoff") is True or grip.get("neutral_to_tension") is True:
        # This recovery starts PRINT under tension. The first refill must
        # precede any nozzle advance and counts against the six-refill cap.
        refills = nozzle.get("refills")
        travel_ok = type(steps) is int and 1 <= steps <= 26
        if draw:
            travel_ok = (type(steps) is int and 8 <= steps <= 28
                         and 0 <= grip.get("draw_span_mm", -1) <= .016
                         and 0 <= grip.get("wheel_span", -1) <= .003)
        first_refill_ok = False
        surplus_limit = 5.
        if isinstance(refills, list) and refills and isinstance(refills[0], dict):
            forward = refills[0].get("forward_mm")
            if "initial_draw_mm" in nozzle:
                if not __package__ and str(Path(__file__).resolve().parents[1]) not in sys.path:
                    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                from klippy.extras.cfs_happy_hare.flowguard import REFILL_DISTANCE_TOLERANCE_MM, initial_refill_matches
                first_refill_ok = nozzle["initial_draw_mm"] == steps and initial_refill_matches(steps, forward)
                surplus_limit = REFILL_DISTANCE_TOLERANCE_MM
            else:
                first_refill_ok = type(forward) in (float, int) and 24. <= forward <= 28.
        grip_ok = (loaded and cycle.get("after_arrival") is True and cycle.get("neutral_at_cutoff") is True
                   and grip["neutral"] is False and grip.get("neutral_to_tension") is True
                   and travel_ok
                   and nozzle.get("start_buffer") == 2 and nozzle.get("previous_mm") == 0
                   and type(nozzle.get("commanded_mm")) is int and steps + nozzle["commanded_mm"] == PRIME_TOTAL
                   and type(nozzle.get("buffer")) is int and nozzle["buffer"] == 0
                   and isinstance(refills, list) and type(nozzle.get("refill_count")) is int
                   and 1 <= len(refills) == nozzle["refill_count"] <= REFILL_LIMIT
                   and first_refill_ok and refills[0].get("e") == 0
                   and nozzle["commanded_mm"] - 32 <= nozzle["forward_mm"] - refills[0]["forward_mm"]
                   <= nozzle["commanded_mm"] + surplus_limit)
    else:
        grip_ok = grip["neutral"] is True and type(steps) is int and 1 <= steps <= 5
    if not ((after_pull or loaded) and mmu["ttg_map"] == [0, 1, 2, 3]
            and mmu["motion_locked"] is True and mmu["cfs_serial_open"] is False
            and mmu["cfs_slot3_trial"] == "complete" and cycle["stage"] == "complete"
            and cycle["cleared"] is True and levels["toolhead_runout_pin"] is True
            and levels["cutter_pin"] is False and arrival["stage6_completed"] is True
            and arrival["pc14"] == "present" and arrival["hub_mask"] == "0x04"
            and grip_ok
            and nozzle["idle_ack"] is True and nozzle["idle_verified"] is True):
        raise ValueError("Expected a complete slot 3 unload, reload and idle stop with the cutter released")


def _check_fluidd(mmu, operation, *, historical=False):
    """Use the packaged controller's receipt checks before consuming a file."""
    if not __package__ and str(Path(__file__).resolve().parents[1]) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from klippy.extras.cfs_happy_hare.fluidd_cycle import path_wheel
    from klippy.extras.cfs_happy_hare.protocol import CfsError
    if not historical and mmu["cfs_load"]["cycle"].get("operation") != operation:
        raise ValueError("Expected the completed slot 3 " + operation)
    try:
        path_wheel("FLUIDD_UNLOAD" if operation == "FLUIDD_LOAD" else "FLUIDD_LOAD", mmu)
    except CfsError as error:
        raise ValueError(str(error)) from error


def _after_arrival(path, recorded, failure):
    """Only a completed stage 6 interrupted during its stationary check can continue."""
    if not isinstance(failure, dict) or failure.get("complete") is not False:
        raise ValueError("Expected the original failed MMU cycle record")
    mmu = failure["mmu"]
    load, levels = mmu["cfs_load"], mmu["cfs_sensor_levels"]
    cycle = load["cycle"]
    replies = [event for event in load["trace"] if event["event"] == "stage6_reply"]
    if not (mmu["motion_locked"] is True and mmu["cfs_serial_open"] is False
            and mmu["cfs_slot3_trial"] == "failed" and mmu["filament"] == "Unknown"
            and mmu["reason_for_pause"] == "Slot 3 settling deadline elapsed before confirmation"
            and levels["toolhead_runout_pin"] is True and levels["cutter_pin"] is False
            and cycle["stage"] == "feed" and cycle["cleared"] is True
            and cycle["commands"] == ["MMU_UNLOAD RESTORE=0", "MMU_LOAD TOOL=2 RESTORE=0"]
            and load["arrival"] == load["grip"] == load["nozzle"] == {}
            and len(replies) == 1 and replies[0]["valid"] is True and replies[0]["raw"] == ""):
        raise ValueError("Expected the slot 3 stage 6 settling timeout before grip or purge")

    checks = []
    previous = recorded
    for name in ("after-stage6-0.json", "after-stage6-1.json", "settled-after-exit.json"):
        _, check = _private_record(path.with_name(name))
        watch, reading = check["printer"]["cfs_pc14_watch"], check["reading"]
        edges = watch["edges"]
        if not (time.time() - 1800. <= recorded <= previous < check["recorded"] <= time.time()
                and _stationary_slot3(reading, (1,))
                and watch["available"] is True and watch["level"] is True and watch["edge_count"] == 2
                and len(edges) == 2 and all(len(edge) == 2 and isfinite(edge[0]) for edge in edges)
                and edges[0][0] < edges[1][0] and edges[0][1] is False and edges[1][1] is True
                and all(sample["printer"]["cfs_pc14_watch"]["edges"] == edges
                        and abs(sample["reading"]["wheel"] - reading["wheel"]) <= .003 for sample in checks)):
            raise ValueError(f"Expected a subsequent stationary slot 3 check with unchanged PC14 in {name}")
        previous = check["recorded"]
        checks.append(check)
    return dict(recorded=recorded, mmu=mmu, checks=checks)


def _partial_grip(path, recorded, failure, *, draw=False):
    """Recognize the two neutral grip stops before the first tension signal or PRINT."""
    if not isinstance(failure, dict) or failure.get("complete") is not False:
        raise ValueError("Expected the private failed AFTER_ARRIVAL report")
    mmu = failure["mmu"]
    load, levels = mmu["cfs_load"], mmu["cfs_sensor_levels"]
    cycle, grip, arrival = load["cycle"], load["grip"], load["arrival"]
    if draw:
        reason, steps = "CFS wheel changed during gear capture", 7
        names = ("gear-hold-0.json", "gear-hold-1.json", "gear-hold-2.json", "gear-exit.json")
        if cycle.get("partial_grip_mm") != 3 or cycle.get("partial_commands") != ["MMU_LOAD TOOL=2 RESTORE=0"]:
            raise ValueError("Expected the prior 3 mm grip and a single slot 3 load")
    else:
        reason, steps = "The PETG temperature left its capture band", 3
        names = ("thermal-hold.json", "thermal-exit.json")
    if not (mmu["motion_locked"] is True and mmu["cfs_serial_open"] is False
            and mmu["cfs_slot3_trial"] == "failed" and mmu["filament"] == "Unknown"
            and mmu["reason_for_pause"] == reason
            and levels["toolhead_runout_pin"] is True and levels["cutter_pin"] is False
            and cycle["stage"] == "grip" and cycle["after_arrival"] is True and cycle["neutral_at_cutoff"] is True
            and cycle["commands"] == ["MMU_LOAD TOOL=2 RESTORE=0"]
            and arrival["stage6_completed"] is True and arrival["settled_after_deadline"] is True
            and arrival["pc14"] == "present" and arrival["hub_mask"] == "0x04"
            and type(grip["extruded_mm"]) is int and grip["extruded_mm"] == steps
            and grip["neutral"] is False and grip["neutral_to_tension"] is False and load["nozzle"] == {}):
        raise ValueError(f"Expected the neutral slot 3 stop after exactly {steps} mm of grip travel")

    checks = []
    previous = recorded
    tolerance = 0. if draw else .003
    for name in names:
        _, check = _private_record(path.with_name(name))
        watch, reading = check["printer"]["cfs_pc14_watch"], check["reading"]
        now = time.time()
        if not (now - 1800. <= recorded <= previous < check["recorded"] <= now
                and _stationary_slot3(reading, (0,)) and watch["available"] is True and watch["level"] is True
                and type(watch["edge_count"]) is int and watch["edge_count"] == 0 and watch["edges"] == []
                and reading["wheel_span"] <= tolerance
                and (not checks or abs(checks[0]["reading"]["wheel"] - reading["wheel"]) <= tolerance)):
            raise ValueError(f"Expected neutral, stationary slot 3 and continuous PC14 presence in {name}")
        checks.append(check)
        previous = check["recorded"]
    return dict(recorded=recorded, mmu=mmu, checks=checks)


def _load_record(path, operation):
    if operation == "MMU_CYCLE":
        recorded, mmu = _private_record(path, cycle_history=True)
    else:
        recorded, mmu = _private_record(path)
    if operation == "AFTER_ARRIVAL":
        return json.dumps(_after_arrival(path, recorded, mmu), allow_nan=False)
    if operation in ("PARTIAL_GRIP", "DRAW"):
        return json.dumps(_partial_grip(path, recorded, mmu, draw=operation == "DRAW"), allow_nan=False)
    if not isinstance(mmu, dict) or not isinstance(mmu.get("cfs_load"), dict):
        raise ValueError("Expected the original MMU JSON from the load helper")
    record = {"recorded": recorded, "mmu": mmu}
    if operation == "FLUIDD_UNLOAD":
        _check_fluidd(mmu, "FLUIDD_LOAD", historical=True)
    elif operation == "MMU_CYCLE":
        _check_cycle(mmu, historical=True)
    elif operation == "FLUIDD_LOAD":
        _check_fluidd(mmu, "FLUIDD_UNLOAD")
    elif operation == "AFTER_PULL":
        record["settled"] = _after_pull(path, recorded, mmu)
    elif operation == "ROUNDTRIP":
        load = mmu["cfs_load"]
        grip, nozzle, levels = load["grip"], load["nozzle"], mmu["cfs_sensor_levels"]
        if (mmu.get("cfs_slot3_trial") != "complete" or mmu.get("motion_locked") is not True
                or mmu.get("cfs_serial_open") is not False or levels["toolhead_runout_pin"] is not True
                or levels["cutter_pin"] is not False or load["arrival"]["stage6_completed"] is not True
                or grip["extruded_mm"] != 2 or grip["neutral"] is not True
                or nozzle["commanded_mm"] != 96 or nozzle["previous_mm"] != 52
                or nozzle["idle_ack"] is not True or nozzle["idle_verified"] is not True
                or type(nozzle["buffer"]) is not int or nozzle["buffer"] != 0 or nozzle["refill_count"] != 5):
            raise ValueError("Expected the completed slot 3 PRIME with five refills and a verified idle stop")
    elif operation == "PRIME":
        record["settled"] = _settled_refill(path, recorded, mmu)
    elif operation == "CONTINUE":
        nozzle = mmu["cfs_load"].get("nozzle")
        if (not isinstance(nozzle, dict) or mmu.get("cfs_slot3_trial") != "failed"
                or mmu.get("reason_for_pause") != "CFS replenishment outside the observed buffer envelope"
                or nozzle.get("commanded_mm") != 26 or nozzle.get("idle_ack") is not True
                or mmu["cfs_sensor_levels"]["toolhead_runout_pin"] is not True):
            raise ValueError("Expected the stopped 26 mm nozzle test with idle acknowledgement and PC14 present")
        _, exit_record = _private_record(path.with_name("exit.json"))
        if not isinstance(exit_record, dict) or not {"reading", "printer", "recorded"} <= exit_record.keys():
            raise ValueError("Expected the post-egress pinned reading in exit.json")
        record["exit"] = exit_record
    elif not mmu["cfs_load"].get("grip"):
        raise ValueError("Expected the MMU JSON saved by grip --output")
    return json.dumps(record, allow_nan=False)


def _consume(path):
    # Persist the one-use marker and its directory entry before sending any
    # motion request. A timeout or lost response must never clear the marker.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if hasattr(os, "O_DIRECTORY"):
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def run_local(sock, operation, *, from_grip=None, from_stopped_test=None, from_refill=None, from_prime=None,
              from_pull=None, from_cycle=None, from_arrival=None, from_partial_grip=None, from_draw=None,
              from_unload=None, watching_both_stops=False, neutral_at_cutoff=False):
    confirmation, timeout = OPERATIONS[operation]
    params = {"operation": operation, "confirmation": confirmation}
    record_kind, arrival_key, arrival_source = operation, "arrival_record", from_arrival
    if from_partial_grip is not None or from_draw is not None:
        if (operation != "AFTER_ARRIVAL" or from_arrival is not None or neutral_at_cutoff is not True
                or (from_partial_grip is not None and from_draw is not None)):
            raise ValueError("Grip recovery requires one AFTER_ARRIVAL input and neutral confirmation")
        if from_draw is not None:
            record_kind, arrival_key, arrival_source = "DRAW", "draw_record", from_draw
        else:
            record_kind, arrival_key, arrival_source = "PARTIAL_GRIP", "partial_grip_record", from_partial_grip
    if neutral_at_cutoff is not False:
        if operation != "AFTER_ARRIVAL" or neutral_at_cutoff is not True:
            raise ValueError("Neutral buffer confirmation applies only to AFTER_ARRIVAL")
        params["neutral_at_cutoff"] = "NEUTRAL_AT_CUTOFF"
    if from_unload is not None and (operation != "FLUIDD_LOAD" or from_cycle is not None):
        raise ValueError("Only FLUIDD_LOAD takes an unloaded record")
    sources = {"NOZZLE": ("grip_record", from_grip), "CONTINUE": ("stopped_record", from_stopped_test),
               "PRIME": ("refill_record", from_refill), "ROUNDTRIP": ("loaded_record", from_prime),
               "AFTER_PULL": ("pull_record", from_pull), "MMU_CYCLE": ("loaded_record", from_cycle),
               "AFTER_ARRIVAL": (arrival_key, arrival_source),
               "FLUIDD_LOAD": ("record", from_unload), "FLUIDD_UNLOAD": ("record", from_cycle)}
    if operation in SUPERVISED_OPERATIONS:
        _, source = sources[operation]
        if watching_both_stops is not True or source is None:
            raise ValueError(f"{operation} requires a previous cycle record and continuous supervision at both stops")
        params["supervision"] = "WATCHING_BOTH_STOPS"
    device = _preflight(sock, operation)
    used = fingerprint = None
    if operation in sources:
        key, source = sources[operation]
        params[key] = _load_record(source, record_kind)
        suffix = "mmu_cycle" if operation == "FLUIDD_UNLOAD" else operation.lower()
        used = source.with_name(source.name + "." + suffix + "-used")
        if operation in (*FLUIDD_OPERATIONS, "MMU_CYCLE"):
            # The same operation can be saved under another name or handed
            # to either unload entry point. Exclude the file's timestamp.
            cycle = json.loads(params[key])["mmu"]["cfs_load"]["cycle"]
            digest = sha256(json.dumps(cycle, sort_keys=True, allow_nan=False).encode()).hexdigest()
            fingerprint = Path.home() / (".cfs-hh-used-" + digest)
        if used.exists() or (fingerprint is not None and fingerprint.exists()):
            raise RuntimeError("This load record has already been consumed")
    proof = token_hex(32)
    params["proof"] = proof
    marker = Path.home() / (".cfs-hh-attended-" + operation.lower())
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as credential:
            credential.write(proof)
        reply = None
        if operation in FLUIDD_OPERATIONS:
            # The single request waits for Fluidd and runs the action. Treat
            # even a missing reply as a consumed physical attempt.
            _consume(used)
            _consume(fingerprint)
            reply = query(sock, "cfs_fluidd/attend", params, timeout=timeout)
        else:
            result = query(sock, "cfs_load/attend", params)
            if result["accepted"] is not True:
                raise RuntimeError(result.get("reason") or "No attended load permit issued")
            if not re.fullmatch(r"[0-9a-f]{32}", result["permit"]):
                raise RuntimeError("Malformed attended load permit")
            if used is not None:
                _consume(used)
                if fingerprint is not None:
                    _consume(fingerprint)
            if operation in CYCLE_ENDPOINT_OPERATIONS:
                dispatch = {"permit": result["permit"]}
                if operation == "AFTER_ARRIVAL":
                    dispatch["operation"] = operation
                reply = query(sock, "cfs_load/run_cycle", dispatch, timeout=timeout)
            else:
                command = f"CFS_SUPERVISED_TRIAL OP={operation} PERMIT={result['permit']}"
                query(sock, "gcode/script", {"script": command}, timeout=timeout)
        if operation in SUPERVISED_OPERATIONS and (not isinstance(reply, dict) or reply.get("complete") is not True):
            reason = reply.get("reason") if isinstance(reply, dict) else None
            raise RuntimeError(reason or "Klippy did not confirm completion of the MMU cycle")
    finally:
        marker.unlink(missing_ok=True)
        assert_released(device)
    state = _status(sock, verify_idle=used is not None)
    _check_locked(state)
    if used is not None:
        _check_idle(state)
        velocities = state["motion_report"]
        # Kalico can report about -7e-15 mm/s at a stationary endpoint.
        if (state["mmu"]["cfs_slot3_trial"] != "complete"
                or (operation != "FLUIDD_UNLOAD" and state["mmu"]["cfs_load"]["nozzle"].get("idle_verified") is not True)
                or not all(abs(velocities[k]) < 1.e-12 for k in ("live_velocity", "live_extruder_velocity"))):
            raise RuntimeError("Attended operation did not finish idle")
    if operation in FLUIDD_OPERATIONS:
        _check_fluidd(state["mmu"], operation)
    if operation in CYCLE_ENDPOINT_OPERATIONS:
        _check_cycle(state["mmu"])
        if from_draw is not None and state["mmu"]["cfs_load"]["cycle"].get("prior_draw_mm") != 7:
            raise ValueError("Missing the 7 mm draw in the final cycle record")
        if state["mmu"]["cfs_load"]["cycle"].get("neutral_at_cutoff", False) is not neutral_at_cutoff:
            raise RuntimeError("Completed grip profile did not match the supervised request")
    return state["mmu"]


def _operator_prompt(args):
    """Read a live challenge and forward only an explicit, matching observation."""
    prompt = query(args.klippy_socket, "cfs_rewind/stop_prompt")
    pending = (prompt.get("pending") is True and prompt.get("stage") in OBSERVATIONS
               and prompt["seconds_remaining"] > 0 and re.fullmatch(r"[0-9a-f]{32}", prompt["challenge"]))
    if args.action == "status":
        if not pending:
            return {"pending": False}
        return {k: prompt[k] for k in ("pending", "stage", "challenge", "seconds_remaining")}
    if not pending or (prompt["stage"], prompt["challenge"]) != (args.stage, args.challenge):
        return {"accepted": False}
    if args.fluidd_unload:
        if args.stage != "FINISH" or args.answer not in ("STOPPED", "ABORT"):
            return {"accepted": False}
        suffix = "fluidd_unload"
    elif args.fluidd_load or args.mmu_cycle or args.after_arrival:
        if args.stage != "OUTPUT" or args.answer not in ("PURGED", "ABORT"):
            return {"accepted": False}
        suffix = "fluidd_load" if args.fluidd_load else ("after_arrival" if args.after_arrival else "mmu_cycle")
    else:
        if args.stage not in ROUNDTRIP_STAGES or args.answer not in ("STOPPED", "ABORT"):
            return {"accepted": False}
        suffix = "after_pull" if args.after_pull else "roundtrip"
    _, proof = _private_record(Path.home() / (".cfs-hh-attended-" + suffix), credential=True)
    if not re.fullmatch(r"[0-9a-f]{64}", proof):
        raise RuntimeError("Missing round trip credential")
    params = dict(stage=args.stage, challenge=args.challenge, answer=args.answer, proof=proof)
    result = query(args.klippy_socket, "cfs_rewind/confirm_stop", params)
    return {"accepted": result.get("accepted") is True}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--klippy-socket", required=True, type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="Read the pending operator observation without replying")
    confirm = actions.add_parser("confirm", allow_abbrev=False, help="Submit one operator observation")
    confirm.add_argument("--stage", required=True, choices=OBSERVATIONS)
    confirm.add_argument("--challenge", required=True)
    confirm.add_argument("--answer", required=True, choices=("STOPPED", "PURGED", "ABORT"))
    selector = confirm.add_mutually_exclusive_group()
    selector.add_argument("--after-pull", action="store_true", help="Use only the active AFTER_PULL credential")
    selector.add_argument("--mmu-cycle", action="store_true", help="Confirm final output or abort an MMU cycle")
    selector.add_argument("--after-arrival", action="store_true", help="Confirm final output or abort AFTER_ARRIVAL")
    selector.add_argument("--fluidd-load", action="store_true", help="Confirm purged output or abort FLUIDD_LOAD")
    selector.add_argument("--fluidd-unload", action="store_true", help="Confirm the final stop or abort FLUIDD_UNLOAD")
    for operation, (confirmation, _) in OPERATIONS.items():
        sub = actions.add_parser(operation.lower(), allow_abbrev=False)
        sub.add_argument("--" + confirmation.lower().replace("_", "-"), action="store_true", required=True)
        if operation == "NOZZLE":
            sub.add_argument("--from-grip", type=Path, required=True, help="Private JSON saved by grip --output")
        if operation == "CONTINUE":
            sub.add_argument("--from-stopped-test", type=Path, required=True,
                             help="Private JSON from the stopped 26 mm nozzle test")
        if operation == "PRIME":
            sub.add_argument("--from-refill", type=Path, required=True,
                             help="Private continuation or stopped PRIME JSON beside the subsequent settled.json")
        if operation == "ROUNDTRIP":
            sub.add_argument("--from-prime", type=Path, required=True, help="Private JSON from the completed PRIME")
        if operation == "AFTER_PULL":
            sub.add_argument("--from-pull", type=Path, required=True,
                             help="Private round trip JSON beside the subsequent pulled.json")
        if operation == "MMU_CYCLE":
            sub.add_argument("--from-cycle", type=Path, required=True,
                             help="Private MMU JSON saved by a completed after_pull or mmu_cycle")
        if operation == "FLUIDD_UNLOAD":
            sub.add_argument("--from-cycle", type=Path, required=True,
                             help="Recent private MMU JSON from a completed reload or Fluidd load")
        if operation == "FLUIDD_LOAD":
            sub.add_argument("--from-unload", type=Path, required=True,
                             help="Recent private MMU JSON from a completed Fluidd unload")
        if operation == "AFTER_ARRIVAL":
            arrival_source = sub.add_mutually_exclusive_group(required=True)
            arrival_source.add_argument("--from-arrival", type=Path,
                                        help="Failed MMU cycle JSON beside the three stationary stage 6 observations")
            arrival_source.add_argument("--from-partial-grip", type=Path,
                                        help="Failed 3 mm grip JSON beside thermal-hold.json and thermal-exit.json")
            arrival_source.add_argument("--from-draw", type=Path,
                                        help="Failed 7 mm grip JSON beside three gear-hold checks and gear-exit.json")
            sub.add_argument("--neutral-at-cutoff", action="store_true",
                             help="Confirm a neutral buffer at the cutoff for the supervised grip check")
        if operation in SUPERVISED_OPERATIONS:
            sub.add_argument("--watching-both-stops", action="store_true", required=True,
                             help="Confirm continuous supervision at the printer stop and CFS power cutoff")
        sub.add_argument("--output", type=Path, required=operation in SUPERVISED_OPERATIONS,
                         help="Write the resulting MMU status to a new JSON file")
    args = parser.parse_args()
    if (args.action == "after_arrival" and (args.from_partial_grip is not None or args.from_draw is not None)
            and not args.neutral_at_cutoff):
        parser.error("--from-partial-grip and --from-draw require --neutral-at-cutoff")
    output = None
    try:
        if args.action in ("status", "confirm"):
            response = _operator_prompt(args)
            print(json.dumps(response, sort_keys=True))
            return 1 if response.get("accepted") is False else 0
        if args.output:
            output = os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")
        try:
            status = run_local(args.klippy_socket, args.action.upper(), from_grip=getattr(args, "from_grip", None),
                               from_stopped_test=getattr(args, "from_stopped_test", None),
                               from_refill=getattr(args, "from_refill", None),
                               from_prime=getattr(args, "from_prime", None),
                               from_pull=getattr(args, "from_pull", None),
                               from_cycle=getattr(args, "from_cycle", None),
                               from_unload=getattr(args, "from_unload", None),
                               from_arrival=getattr(args, "from_arrival", None),
                               from_partial_grip=getattr(args, "from_partial_grip", None),
                               from_draw=getattr(args, "from_draw", None),
                               neutral_at_cutoff=getattr(args, "neutral_at_cutoff", False),
                               watching_both_stops=getattr(args, "watching_both_stops", False))
            code = 0
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError) as error:
            if args.action not in ("arrival", "grip"):
                print("If autonomous feed may still be active, cut CFS power immediately.", file=sys.stderr, flush=True)
            print(f"Attended {args.action} stopped. Check the printer before any further action. {error}",
                  file=sys.stderr, flush=True)
            # A failed RPC can still have moved filament. Retrieve observations only.
            status = _status(args.klippy_socket)["mmu"]
            if args.action.upper() in SUPERVISED_OPERATIONS:
                # An ambiguous reply must not create reusable cycle evidence.
                status = {"complete": False, "mmu": status}
            code = 1
        record = json.dumps(status, sort_keys=True)
        print(record, flush=True)
        if output:
            print(record, file=output)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        print(f"Could not record attended load status. {error}", file=sys.stderr, flush=True)
        return 1
    finally:
        if output:
            output.close()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
