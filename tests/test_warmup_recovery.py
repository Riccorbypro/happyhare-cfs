# SPDX-License-Identifier: GPL-3.0-only
"""A synthetic native load that stopped during compressed warmup before E."""

from copy import deepcopy
import json
import struct
import unittest

from klippy.extras.cfs_happy_hare.protocol import CfsError
from klippy.extras.cfs_happy_hare.warmup_recovery import (
    neutral_purge_reference, partial_neutral_draw, released_warmup_arrival, restart_neutral_reference, settled_neutral_arrival,
    stopped_arrival_handoff, stopped_first_refill, stopped_partial_purge, validate, visible_purge_evidence,
)
from test_arrival_handoff import _record as _arrival_record


def _sample(event, when, position):
    raw = struct.pack(">f", position)
    return dict(event=event, time=when, raw=raw.hex(), position_mm=struct.unpack(">f", raw)[0])


def history():
    """Return an independent, JSON-compatible archive with an in-flight last poll."""
    edge, base = 10., 910.
    trace = [dict(event="baseline", time=2., wheel=base, buffer=2, inlets=15),
             dict(event="start_reply", time=5.9, raw="00"),
             dict(event="prepare_reply", time=6., raw="")]
    trace.extend(_sample("stage5_reply", 6.03 + .04*i, 377. - 5*i) for i in range(101))
    trace.extend([dict(event="pc14_edge", time=edge, present=True),
                  dict(event="stage6_write", time=edge+.031),
                  dict(event="stage6_reply", time=edge+.09, raw="", valid=True)])
    for i in range(12):
        now = edge + .16 + i*.11
        trace.extend([_sample("wheel_reply", now, -127. if not i else -130.005),
                      dict(event="hub_mask", time=now+.01, value=4),
                      dict(event="buffer_state", time=now+.02, value=1)])
    anchor = trace[-3]["position_mm"]
    windows = {key: dict(seconds=1.1, span_mm=0., wheel=value)
               for key, value in (("initial", base), ("parked", base), ("ARRIVAL", anchor))}
    cycle = dict(operation="load", stage="grip", source_gate=None, target_gate=2,
                 cleared=True, commands=[], windows=windows, finish_wheel=base,
                 grip_anchor=anchor, hub_idle_confirmed=False)
    arrival = dict(stage6_completed=True, pc14="present", hub_mask="0x04", buffer_state=1,
                   wheel=anchor, forward_mm=base-anchor, parked=[188., 303.5, 40.],
                   wheel_settled_seconds=1.1, settled_span_mm=0., hub_idle_confirmed=False,
                   stable_since_seconds_from_pc14=.27, max_reverse_excursion_mm=0.,
                   max_forward_mm_from_last_pre_edge_sample=-118.-anchor, wheel_span_mm=-118.-anchor)
    capture = dict(kind="grip", phase="warmup", anchor=anchor, prior_e_mm=0,
                   attempted_mm=0, completed_mm=0)
    load = dict(motion_attempted=True, cycle=cycle, trace=trace, arrival=arrival,
                grip={}, nozzle={}, grip_samples=[], capture=capture, capture_samples=[])
    watch = dict(available=True, level=True, edge_count=1, edges=[[edge, True]])

    def state(y, temp, *, held=True):
        mmu = dict(filament="Unknown" if held else "Unloaded", motion_locked=True,
                   cfs_faulted=held, cfs_serial_open=False, operation=None,
                   print_state="pause_locked" if held else "standby",
                   cfs_sensor_levels=dict(toolhead_runout_pin=held, cutter_pin=False))
        return dict(mmu=mmu, toolhead=dict(position=[188., y, 40., 0.]),
                    stepper_enable=dict(steppers=dict(extruder=False)),
                    heater_bed=dict(target=0.), extruder=dict(temperature=temp, target=0.))

    gates = dict(ttg_map=[0, 1, 2, 3], gate_material=["", "", "PETG", ""],
                 gate_temperature=[0, 0, 260, 0], cfs_gates=dict(hub_mask=0, inlet_mask=15, wheel=base))
    checks = [dict(state=state(303.5, temp), pc14=dict(cfs_pc14_watch=deepcopy(watch)),
                   readings=[[time+i*.2, 4, 15, 1, -130.] for i in range(7)])
              for time, temp in ((30., 80.), (40., 60.))]
    stopped = dict(reason_for_pause="CFS wheel changed during gear capture", cfs_load=deepcopy(load))
    return dict(before=dict(state=state(285., 25., held=False), gates=gates),
                stop=dict(state=state(303.5, 95.), report=dict(cfs_load=load)), checks=checks,
                exit=dict(state=state(285., 40.), trace=dict(mmu=stopped, cfs_pc14_watch=watch,
                          gcode_move=dict(position=[188., 285., 40., 0.]))),
                cold=dict(hub_mask=4, inlet_mask=15, buffer=1, wheel=-130., captured_at=60.))


def neutral_macro_stop():
    evidence = _arrival_record()
    for key in ("fault", "exit"):
        row = evidence[key]
        state, mmu, watch = row["state"], row["mmu"], row["watch"]
        state.update(webhooks=dict(state="ready"), virtual_sdcard=dict(is_active=False, file_path=None))
        mmu.update(reason_for_pause="Slot 3 buffer did not stay in compression after stage 6",
                   operation=None, print_state="pause_locked")
        state["mmu"] = {k: mmu[k] for k in ("filament", "motion_locked", "cfs_serial_open", "cfs_faulted",
                                             "operation", "print_state", "cfs_sensor_levels")}
        watch.update(edge_count=2, edges=[[4., False], *watch["edges"]])
        trace = mmu["cfs_load"]["trace"]
        start = next(i for i, event in enumerate(trace) if event["event"] == "wheel_reply")
        del trace[start + 33:]
        for step, i in enumerate(range(start, len(trace), 3)):
            trace[i] = _sample("wheel_reply", trace[i]["time"], -530.)
            trace[i+2]["value"] = int(step < 5)
    evidence["exit"]["mmu"]["cfs_gates"].update(buffer=0, wheel=-530., captured_at=20.)
    checks = [dict(hub_mask=4, inlet_mask=14, buffer=0, wheel=-530., captured_at=t) for t in (30., 35.)]
    return dict(stop=evidence["fault"], exit=evidence["exit"], checks=checks)


def released_warmup_record():
    record = history()
    load = record["stop"]["report"]["cfs_load"]
    load["cycle"].update(operation="change", source_gate=1, target_gate=1)
    base = 1300.
    load["trace"][0].update(wheel=base, inlets=14)
    for item in load["trace"]:
        if item["event"] == "hub_mask":
            item["value"] = 2
    for name in ("initial", "parked"):
        load["cycle"]["windows"][name]["wheel"] = base
    load["cycle"]["finish_wheel"] = base
    wheel = load["arrival"]["wheel"]
    load["arrival"].update(hub_mask="0x02", forward_mm=base-wheel)
    load["capture_samples"] = [
        dict(t=t, phase="warmup", e=0, wheel=wheel, buffer=buffer, target=260)
        for t, buffer in ((13., 1), (13.25, 1), (13.5, 0))
    ]
    checkpoints = {}
    for name in ("stop", "exit"):
        state = record[name]["state"]
        state.update(cfs_pc14_watch=record["exit"]["trace"]["cfs_pc14_watch"],
                     webhooks=dict(state="ready"), print_stats=dict(state="standby"),
                     virtual_sdcard=dict(is_active=False, file_path=None), pause_resume=dict(is_paused=True))
        state["toolhead"]["homed_axes"] = "xyz"
        state["mmu"].update(cfs_load=load, reason_for_pause="Buffer changed during heating")
        checkpoints[name] = state
    for name, times in (("before_home", (25., 30.)), ("after_home", (35., 40.))):
        checkpoints[name] = [dict(mode=0, wheel=wheel, hub_mask=2, inlet_mask=14, buffer=0, captured_at=t)
                             for t in times]
    return deepcopy(checkpoints)


class ReleasedWarmupRecoveryTests(unittest.TestCase):
    def test_slot_two_replays_a_qualified_warmup_release(self):
        history = released_warmup_record()
        fresh = dict(history["after_home"][-1], captured_at=43.)
        edge, arrival, _, reference = released_warmup_arrival(history, fresh, 1500.)
        self.assertEqual((edge, reference), (10., fresh["wheel"]))
        self.assertTrue(arrival["bounded_neutral_draw"])
        self.assertGreater(arrival["forward_mm"], 1400.)
        with self.assertRaises(CfsError):
            released_warmup_arrival(history, fresh, 1300.)

    def test_rejects_partial_grip_or_changed_route(self):
        for invalid in ("moved_e", "moved_wheel", "new_edge", "drive_mode", "hub_changed", "pc14_cleared"):
            with self.subTest(invalid=invalid):
                history = released_warmup_record()
                fresh = dict(history["after_home"][-1], captured_at=43.)
                load = history["stop"]["mmu"]["cfs_load"]
                if invalid == "moved_e":
                    load["capture"]["attempted_mm"] = 1
                elif invalid == "moved_wheel":
                    history["before_home"][0]["wheel"] -= 1.
                elif invalid == "new_edge":
                    history["exit"]["cfs_pc14_watch"] = dict(available=True, level=True, edges=[])
                elif invalid == "drive_mode":
                    history["after_home"][0]["mode"] = 4
                elif invalid == "hub_changed":
                    fresh["hub_mask"] = 4
                else:
                    history["exit"]["mmu"]["cfs_sensor_levels"]["toolhead_runout_pin"] = False
                with self.assertRaises(CfsError):
                    released_warmup_arrival(history, fresh, 1500.)


def arrival_handoff_stop(*, timeout=False):
    evidence = _arrival_record()
    fault, leave = evidence["fault"], evidence["exit"]
    load = fault["mmu"]["cfs_load"]
    trace = load["trace"]
    first = next(i for i, event in enumerate(trace) if event["event"] == "wheel_reply")
    if not timeout:
        del trace[first + 33:]
    trace[0]["buffer"] = 2 if timeout else 0
    for step, i in enumerate(range(first, len(trace), 3)):
        offset = .312 + (step - 1) * .0015 if timeout and step else 0.
        trace[i] = _sample("wheel_reply", trace[i]["time"], -530. + offset)
    load["cycle"]["windows"] = {name: dict(seconds=1.1, span_mm=0., wheel=500.)
                                for name in ("initial", "parked")}
    load["arrival"] = dict(stage6_completed=True, pc14="present", hub_mask="0x04", buffer_state=1, wheel=-530.,
                           forward_mm=1030., parked=[188., 303.5, 40.], wheel_settled_seconds=1.10,
                           settled_span_mm=0., max_reverse_excursion_mm=0.)
    if timeout:
        load["arrival"] = {}
    else:
        fault["mmu"]["reason_for_pause"] = "Wheel position changed during ARRIVAL"
    for row in (fault, leave):
        state = row["state"]
        row["mmu"]["operation"] = None
        state.update(webhooks=dict(state="ready"), mmu=row["mmu"], cfs_pc14_watch=row["watch"])
        state["toolhead"]["homed_axes"] = "xyz"
        state["toolhead"]["position"][3] = -12.
    reading = dict(inlet_mask=14, hub_mask=4, buffer=1, wheel=-529.65 if timeout else -529.978)
    leave["mmu"]["cfs_gates"].update(reading, captured_at=18.)
    return dict(fault=fault, exit=leave["state"],
                before_home=[dict(reading, captured_at=t) for t in (25., 30.)],
                after_home=[dict(reading, captured_at=t) for t in (35., 40.)])


class ArrivalHandoffRecoveryTests(unittest.TestCase):
    def test_replays_acknowledged_arrival_timeout_before_grip(self):
        record = arrival_handoff_stop(timeout=True)
        reading = dict(record["after_home"][-1], captured_at=43.)
        edge, arrival, wheel = stopped_arrival_handoff(record, reading, neutral=False)
        self.assertEqual((edge, wheel, arrival["buffer_state"]), (13.5, -529.65, 1))
        self.assertAlmostEqual(arrival["max_reverse_excursion_mm"], .342, places=3)
        self.assertTrue(arrival["stage6_completed"])
        for event, changes in (("stage6_reply", dict(valid=False)),
                               ("buffer_state", dict(value=0)), ("hub_mask", dict(value=8))):
            with self.subTest(event=event):
                corrupt = deepcopy(record)
                trace = corrupt["fault"]["mmu"]["cfs_load"]["trace"]
                next(row for row in trace if row["event"] == event).update(changes)
                with self.assertRaises(CfsError):
                    stopped_arrival_handoff(corrupt, reading, neutral=False)

    def test_validates_fresh_compressed_or_neutral_path(self):
        for buffer in (0, 1):
            with self.subTest(buffer=buffer):
                record = arrival_handoff_stop()
                for row in record["after_home"]:
                    row["buffer"] = buffer
                reading = dict(record["after_home"][-1], captured_at=43.)
                edge, arrival, wheel = stopped_arrival_handoff(record, reading, neutral=buffer == 0)
                self.assertEqual((edge, arrival["wheel"], wheel), (13.5, -530., -529.978))

    def test_rejects_grip_route_motion_or_spent_style_snapshot(self):
        for fault in ("grip", "tool", "hub", "advance", "recoil", "torn", "stale"):
            with self.subTest(fault=fault):
                record = arrival_handoff_stop()
                reading = dict(record["after_home"][-1], captured_at=43.)
                if fault == "grip":
                    record["fault"]["mmu"]["cfs_load"]["grip"]["extruded_mm"] = 1
                elif fault == "tool":
                    record["exit"]["toolhead"]["position"][3] += 1
                elif fault == "hub":
                    reading["hub_mask"] = 0
                elif fault == "advance":
                    reading["wheel"] -= .02
                elif fault == "recoil":
                    reading["wheel"] += .12
                elif fault == "torn":
                    record["exit"]["cfs_pc14_watch"] = dict(available=True, level=True, edge_count=0, edges=[])
                else:
                    reading["captured_at"] = record["after_home"][-1]["captured_at"]
                with self.assertRaises(CfsError):
                    stopped_arrival_handoff(record, reading, neutral=False)

    def test_partial_arrival_draw_preserves_the_exact_extrusion_count(self):
        history, prior, partial = partial_arrival_draw()
        edge, arrival, _ = stopped_arrival_handoff(history, prior, neutral=True)
        reference, checked, band = partial_neutral_draw(partial, edge, arrival, steps=11)
        self.assertEqual((reference, checked, band), (partial["checks"][-1]["wheel"], 75., (reference, prior["wheel"])))
        with self.assertRaises(CfsError):
            partial_neutral_draw(partial, edge, arrival)


def stopped_neutral_draw(arrival, *, steps=16, anchor=-530.):
    trip = anchor - .003173828125
    rows = [dict(t=45.+step, e=step, wheel=anchor, low=anchor, high=anchor, buffer=0, temperature=260.)
            for step in range(steps)]
    rows.append(dict(t=45.+steps, e=steps, wheel=trip, low=trip, high=anchor))
    load = dict(arrival=arrival, grip=dict(extruded_mm=steps, neutral_to_tension=False), nozzle={}, trace=[],
                cycle=dict(operation="finish_neutral", stage="grip", target_gate=2,
                           neutral_at_cutoff=True, commands=[], grip_anchor=anchor),
                capture=dict(kind="neutral_grip", phase="grip", prior_e_mm=0, attempted_mm=steps,
                             completed_mm=steps, limit_mm=.003, anchor=anchor),
                grip_samples=rows, capture_samples=[dict(t=45.+steps, wheel=trip, span_mm=anchor-trip, e=steps)])
    def snapshot(y, t):
        state = deepcopy(neutral_macro_stop()["exit"]["state"])
        state["toolhead"]["position"] = [188., y, 40., float(steps)]
        wheel = dict(hub_mask=4, inlet_mask=14, buffer=0, wheel=trip, captured_at=t)
        return dict(state=state, mmu=dict(cfs_load=deepcopy(load), cfs_gates=wheel,
                                        reason_for_pause="CFS wheel changed during gear capture"),
                    watch=dict(available=True, level=True, edge_count=0, edges=[]))
    return dict(stop=snapshot(303.5, 62.), exit=snapshot(285., 64.),
                checks=[dict(hub_mask=4, inlet_mask=14, buffer=0, wheel=trip, captured_at=t) for t in (71., 75.)])


def partial_arrival_draw():
    history = arrival_handoff_stop()
    for row in history["after_home"]:
        row["buffer"] = 0
    prior = dict(history["after_home"][-1], captured_at=43.)
    return history, prior, stopped_neutral_draw(history["fault"]["mmu"]["cfs_load"]["arrival"],
                                                steps=11, anchor=prior["wheel"])


def restart_readings(boot_id):
    trip = -530.003173828125
    state = deepcopy(neutral_macro_stop()["exit"]["state"])
    state.update(pause_resume=dict(is_paused=False), toolhead=dict(position=[0.] * 4, homed_axes="", print_time=0))
    state["mmu"].update(cfs_faulted=False, print_state="ready")
    checks = [dict(state=deepcopy(state), watch=dict(available=True, level=True, edge_count=0, edges=[]),
                   reading=dict(hub_mask=4, inlet_mask=14, buffer=0, wheel=trip, captured_at=t)) for t in (1., 3.)]
    return dict(boot_id=boot_id, operator="CFS_POWERED_PATH_UNTOUCHED", checks=checks)


def stopped_refill():
    origin = -530.004
    wheel = origin-23.6
    points = [(2, 4.5), (0, 13.), (0, 20.), (1, 23.75)] + [(1, 23.72)] * 6
    load = dict(trace=[], cycle=dict(operation="finish_neutral", stage="purge", target_gate=2, neutral_at_cutoff=True,
                                      prior_draw_mm=16, prior_neutral_band=[-530.003173828125, -530.], commands=[],
                                      grip_anchor=origin),
                capture=dict(kind="nozzle", phase="prime", prior_e_mm=22, attempted_mm=0, completed_mm=0, anchor=origin),
                grip=dict(extruded_mm=22, neutral=False, neutral_to_tension=True, temperature=260., wheel_span=0.,
                          end_wheel=origin, draw_span_mm=.004),
                grip_samples=[dict(buffer=2, e=22, t=50.+.1*i) for i in range(10)],
                nozzle=dict(start_buffer=2, previous_mm=0, commanded_mm=0, idle_ack=True, idle_verified=False,
                            refill_count=0, refills=[],
                            samples=[dict(t=52.+.11*i, e=0, buffer=state, forward_mm=delta)
                                     for i, (state, delta) in enumerate(points)]))

    def snapshot(y):
        return dict(state=dict(toolhead=dict(position=[188., y, 40., 6.]), extruder=dict(target=0)),
                    mmu=dict(cfs_load=deepcopy(load), motion_locked=True, filament="Unknown", cfs_faulted=True,
                             reason_for_pause="Initial refill did not match the prior 26 mm draw",
                             cfs_gates=dict(hub_mask=4, inlet_mask=14, buffer=1, wheel=wheel, captured_at=55.)),
                    watch=dict(available=True, level=True, edge_count=0, edges=[]))

    return dict(stop=snapshot(303.5), exit=snapshot(285.),
                checks=[dict(hub_mask=4, inlet_mask=14, buffer=1, wheel=wheel, captured_at=t) for t in (57., 59.)])


def stopped_arrival_refill():
    history, prior, draw = partial_arrival_draw()
    edge, arrival, _ = stopped_arrival_handoff(history, prior, neutral=True)
    reference, _, band = partial_neutral_draw(draw, edge, arrival, steps=11)
    refill = stopped_refill()
    for record in (refill["stop"], refill["exit"]):
        mmu = record["mmu"]
        load = mmu["cfs_load"]
        load.update(arrival=dict(arrival, prior_neutral_mm=11, prior_neutral_band=list(band)))
        load["cycle"].update(prior_draw_mm=11, prior_neutral_band=list(band), grip_anchor=reference)
        load["capture"].update(prior_e_mm=23, anchor=reference)
        load["grip"].update(extruded_mm=23, end_wheel=reference)
        for row in load["grip_samples"]:
            row.update(e=23, t=row["t"] + 40.)
        for row in load["nozzle"]["samples"]:
            row["t"] += 40.
        record["state"]["toolhead"]["position"][3] = 12.
        mmu["cfs_gates"].update(wheel=reference-23.715, captured_at=98.)
    for i, row in enumerate(refill["checks"]):
        row.update(wheel=reference-23.705, captured_at=100. + 2.*i)
    return history, prior, draw, refill


def visible_purge_records():
    def snapshot(y):
        mmu = dict(filament="Unknown", motion_locked=True, cfs_faulted=True, operation=None,
                   cfs_serial_open=False, cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False))
        return dict(mmu=mmu, toolhead=dict(position=[188., y, 40., 49.]),
                    extruder=dict(target=0.), heater_bed=dict(target=0.), print_stats=dict(state="standby"),
                    webhooks=dict(state="ready"), virtual_sdcard=dict(is_active=False, file_path=None),
                    pause_resume=dict(is_paused=True), cfs_pc14_watch=dict(available=True, level=True, edge_count=0, edges=[]))

    def read(when):
        return dict(hub_mask=4, inlet_mask=14, buffer=0, wheel=-921.62, captured_at=when)

    load = dict(cycle=dict(operation="finish_purge", stage="purge", target_gate=2, commands=[]), trace=[],
                grip=dict(extruded_mm=23, temperature=260., neutral_to_tension=True),
                nozzle=dict(commanded_mm=49, previous_mm=0, idle_ack=True, idle_verified=False,
                            recovered_initial_refill=True, initial_draw_mm=23, refill_count=2,
                            refills=[dict(e=0, forward_mm=23.71), dict(e=24, forward_mm=24.24)],
                            samples=[dict(t=80., e=49, buffer=0, forward_mm=48.44)]))
    stop = dict(error="No qualifying slot 3 refill within the observation window",
                state=snapshot(303.5), result=dict(cfs_load=load))
    return stop, dict(state=snapshot(285.), before=[read(90.), read(92.)], reading=read(95.), observed_petg=True)


class VisiblePurgeEvidenceTests(unittest.TestCase):
    def test_confirms_only_witnessed_idle_purge_with_an_unchanged_route(self):
        stop, leave = visible_purge_records()
        self.assertEqual(visible_purge_evidence(stop, leave), (-921.62, 95.))
        for key, value in (("observed_petg", False), ("reading", dict(leave["reading"], hub_mask=2)),
                           ("before", list(reversed(leave["before"])))):
            with self.subTest(key=key), self.assertRaises(CfsError):
                visible_purge_evidence(stop, dict(leave, **{key: value}))


def stopped_after_48(initial_refill, grip, reference):
    origin = reference+.004
    wheel = origin-47.55
    load = dict(grip=grip, trace=[], cycle=dict(operation="finish_purge", stage="purge", target_gate=2, commands=[]),
                capture=dict(anchor=origin, prior_e_mm=22, phase="prime"),
                nozzle=dict(commanded_mm=48, previous_mm=0, start_buffer=0, recovered_initial_refill=True,
                            refill_count=2, refills=[initial_refill, dict(e=24, forward_mm=23.84, peak_mm=23.86)],
                            idle_ack=True, idle_verified=False,
                            samples=[dict(e=48, buffer=1, forward_mm=47.6, t=89.),
                                     dict(e=48, buffer=0, forward_mm=47.59, t=89.09)]))
    def snapshot(y):
        return dict(state=dict(toolhead=dict(position=[188.,y,40.,48.]),extruder=dict(target=0)),
                    mmu=dict(cfs_load=deepcopy(load),reason_for_pause="Compression lost during refill observation",
                             motion_locked=True,cfs_faulted=True,filament="Unknown",
                             cfs_gates=dict(wheel=wheel,buffer=0,hub_mask=4,inlet_mask=14,captured_at=91.)),
                    watch=dict(available=True,level=True,edge_count=0,edges=[]))
    return dict(stop=snapshot(303.5),exit=snapshot(285.),
                checks=[dict(wheel=wheel,buffer=0,hub_mask=4,inlet_mask=14,captured_at=t) for t in (93.,95.)])


class WarmupRecoveryTests(unittest.TestCase):
    def test_partial_purge_counts_only_a_settled_refill_at_the_existing_e_position(self):
        reference, _, first, grip = stopped_first_refill(stopped_refill(), -530.004, (-530.003173828125, -530.))
        data = stopped_after_48(first, grip, reference)
        _, _, refills = stopped_partial_purge(data, reference, first, grip)
        self.assertEqual([r["e"] for r in refills], [0, 24, 48])
        for change in ({"wheel": -700.}, {"buffer": 2}, {"hub_mask": 8}):
            broken = deepcopy(data)
            broken["checks"][-1].update(change)
            with self.assertRaises(CfsError):
                stopped_partial_purge(broken, reference, first, grip)
    def test_neutral_purge_permits_only_a_still_small_reverse_rebound(self):
        samples = [dict(hub_mask=4, inlet_mask=14, buffer=0, captured_at=t, wheel=-529.996) for t in (50., 52.)]
        self.assertEqual(neutral_purge_reference(samples, samples[-1].copy(), -530.), -529.996)
        for fault in ({"wheel": -530.001}, {"wheel": -529.989}, {"wheel": -529.991},
                      {"buffer": 2}, {"hub_mask": 8}, {"captured_at": 50.1}):
            with self.subTest(fault=fault):
                changed = deepcopy(samples)
                changed[-1].update(fault)
                with self.assertRaises(CfsError):
                    neutral_purge_reference(changed, changed[-1].copy(), -530.)
    def test_short_initial_refill_recovery_requires_an_unmoved_e_and_a_stopped_compressed_path(self):
        record = stopped_refill()
        origin = record["stop"]["mmu"]["cfs_load"]["capture"]["anchor"]
        band = (-530.003173828125, -530.)
        wheel, checked, refill, grip = stopped_first_refill(record, origin, band)
        self.assertEqual((wheel, checked, refill["e"], grip["extruded_mm"]), (origin-23.6, 59., 0, 22))
        self.assertAlmostEqual(refill["forward_mm"], 23.6)
        for fault in ("purged", "not_still", "no_tension", "changed_route", "moving", "short"):
            with self.subTest(fault=fault):
                changed = deepcopy(record)
                load = changed["stop"]["mmu"]["cfs_load"]
                changed["exit"]["mmu"]["cfs_load"] = load
                if fault == "purged":
                    load["nozzle"]["commanded_mm"] = 2
                elif fault == "not_still":
                    changed["exit"]["state"]["toolhead"]["position"][3] = 7.
                elif fault == "no_tension":
                    load["grip_samples"][-5]["buffer"] = 0
                elif fault == "changed_route":
                    changed["checks"][1]["hub_mask"] = 2
                elif fault == "moving":
                    changed["checks"][1]["wheel"] += .004
                elif fault == "short":
                    load["nozzle"]["samples"] = load["nozzle"]["samples"][:-3]
                with self.assertRaises(CfsError):
                    stopped_first_refill(changed, origin, band)
    def test_host_restart_requires_a_witness_and_two_unchanged_cold_checks(self):
        record = restart_readings("boot")
        wheel = record["checks"][-1]["reading"]["wheel"]
        self.assertEqual(restart_neutral_reference(record, 5., wheel, boot_id="boot"), wheel)
        for fault in ("boot", "power", "move", "edge", "wheel", "time"):
            with self.subTest(fault=fault):
                changed = deepcopy(record)
                row = changed["checks"][-1]
                if fault == "boot":
                    changed["boot_id"] = "other boot"
                elif fault == "power":
                    changed["operator"] = "POWER_CHANGED"
                elif fault == "move":
                    row["state"]["toolhead"]["print_time"] = 1.
                elif fault == "edge":
                    row["watch"]["edges"] = [[2.5, False], [2.6, True]]
                elif fault == "wheel":
                    row["reading"]["wheel"] += .004
                elif fault == "time":
                    row["reading"]["captured_at"] = 2.5
                with self.assertRaises(CfsError):
                    restart_neutral_reference(changed, 4. if fault != "time" else 1900., wheel, boot_id="boot")

    def test_partial_draw_preserves_the_original_16_mm_and_wheel_envelope(self):
        edge, _, _, arrival = settled_neutral_arrival(neutral_macro_stop())
        evidence = stopped_neutral_draw(arrival)
        wheel, last, band = partial_neutral_draw(evidence, edge, arrival)
        self.assertEqual((wheel, last, band), (-530.003173828125, 75., (-530.003173828125, -530.)))
        for fault in ("steps", "refill", "thermal", "moved", "stale", "switch"):
            with self.subTest(fault=fault):
                modified = deepcopy(evidence)
                load = modified["stop"]["mmu"]["cfs_load"]
                modified["exit"]["mmu"]["cfs_load"] = load
                if fault == "steps":
                    load["capture"]["completed_mm"] = 15
                elif fault == "refill":
                    load["nozzle"]["refills"] = [1]
                elif fault == "thermal":
                    load["grip_samples"][14]["temperature"] = 240.
                elif fault == "moved":
                    modified["exit"]["state"]["toolhead"]["position"][3] = 17.
                elif fault == "stale":
                    modified["checks"][1]["captured_at"] = 71.1
                elif fault == "switch":
                    modified["exit"]["watch"]["edge_count"] = 1
                with self.assertRaises(CfsError):
                    partial_neutral_draw(modified, edge, arrival)

    def test_settled_neutral_macro_stop_can_be_proven_without_feed_or_grip_history(self):
        captured = neutral_macro_stop()
        edge, reference, last, arrival = settled_neutral_arrival(captured)
        self.assertEqual((edge, reference, last, arrival["buffer_state"]), (13.5, -530., 35., 0))
        self.assertEqual(arrival["forward_mm"], 1030.)
        for fault in ("edge", "move", "extruder", "wrong_buffer", "wheel", "wrong_hub", "capture"):
            with self.subTest(fault=fault):
                data = deepcopy(captured)
                if fault == "edge":
                    data["exit"]["watch"]["edges"][-1] = [13.6, True]
                elif fault == "move":
                    data["exit"]["state"]["toolhead"]["position"][3] = 1.
                elif fault == "extruder":
                    data["stop"]["state"]["stepper_enable"]["steppers"]["extruder"] = True
                elif fault == "wrong_buffer":
                    data["checks"][1]["buffer"] = 2
                elif fault == "wheel":
                    data["checks"][1]["wheel"] += .005
                elif fault == "wrong_hub":
                    data["checks"][0]["hub_mask"] = 8
                elif fault == "capture":
                    data["stop"]["mmu"]["cfs_load"]["capture"]["attempted_mm"] = 1
                with self.assertRaises(CfsError):
                    settled_neutral_arrival(data)
    def test_persisted_archive_with_and_without_capture_counters(self):
        data = json.loads(json.dumps(history(), allow_nan=False))
        expected = (10., -130.0050048828125, -130.)
        self.assertEqual(validate(data), expected)
        data["exit"]["trace"]["mmu"]["reason_for_pause"] = "CFS wheel changed during compressed warmup"
        self.assertEqual(validate(data), expected)
        data["exit"]["trace"]["mmu"]["reason_for_pause"] = "CFS wheel changed during gear capture"
        for report in (data["stop"]["report"], data["exit"]["trace"]["mmu"]):
            del report["cfs_load"]["capture"]
            del report["cfs_load"]["capture_samples"]
        self.assertEqual(validate(data), expected)

    def invalid(self, cases):
        for path, value in cases:
            with self.subTest(path=path, value=value):
                data = history()
                node = data
                if path.startswith("load."):
                    node = data["stop"]["report"]["cfs_load"]
                *parts, field = path.removeprefix("load.").split(".")
                for key in parts:
                    node = node[int(key)] if isinstance(node, list) else node[key]
                node[int(field) if isinstance(node, list) else field] = value
                if path.startswith("load."):
                    # Keep the independent snapshots consistent so mismatched
                    # archives cannot mask a missing check within the load.
                    data["exit"]["trace"]["mmu"]["cfs_load"] = deepcopy(data["stop"]["report"]["cfs_load"])
                with self.assertRaises(CfsError):
                    validate(data)

    def test_only_the_original_unextruded_native_load_is_eligible(self):
        self.invalid([
            ("before.state.toolhead.position.3", 1.), ("before.state.mmu.filament", "Unknown"),
            ("before.state.stepper_enable.steppers.extruder", True), ("before.gates.cfs_gates.wheel", 909.),
            ("before.gates.ttg_map", [0, 2, 1, 3]), ("before.gates.gate_material.2", "PLA"),
            ("before.gates.gate_temperature.2", 250), ("before.gates.cfs_gates.hub_mask", 4),
            ("stop.state.extruder.temperature", 258.), ("stop.state.extruder.target", 260.),
            ("stop.state.stepper_enable.steppers.extruder", True), ("stop.state.mmu.motion_locked", False),
            ("exit.trace.mmu.reason_for_pause", "Other stop"), ("exit.trace.mmu.cfs_load", {}),
            ("exit.trace.gcode_move.position.3", 1.), ("exit.state.toolhead.position.1", 303.5),
            ("load.cycle.operation", "continue"), ("load.cycle.target_gate", 1), ("load.cycle.stage", "purge"),
            ("load.cycle.commands", ["MMU_LOAD"]), ("load.grip", {"extruded_mm": 1}),
            ("load.nozzle", {"commanded_mm": 0}), ("load.grip_samples", [{}]), ("load.capture.phase", "grip"),
            ("load.capture.prior_e_mm", 1), ("load.capture.attempted_mm", 1), ("load.capture.completed_mm", 1)])

    def test_missing_and_malformed_records_fail_closed(self):
        for key in history():
            data = history()
            del data[key]
            with self.subTest(missing=key), self.assertRaises(CfsError):
                validate(data)
        self.invalid([("load.capture", None), ("load.cycle.windows", []),
                      ("load.trace.3.raw", "zzzzzzzz"), ("checks.1.readings", [[40.]]),
                      ("checks.0.readings.0.4", True), ("cold.captured_at", "60")])

    def test_trace_raw_bytes_and_settling_must_agree(self):
        self.invalid([
            ("load.trace", []), ("load.trace.0.inlets", 11), ("load.trace.1.raw", "01"),
            ("load.trace.3.raw", "12345678"), ("load.trace.4.position_mm", float("nan")),
            ("load.trace.4", _sample("stage5_reply", 6.07, 378.)), ("load.trace.4.time", 6.03),
            ("load.trace.103.time", 9.), ("load.trace.104.present", False),
            ("load.trace.105.event", "stage6_reply"), ("load.trace.106.valid", False),
            ("load.trace.107.raw", "zzzzzzzz"), ("load.trace.108.value", 5),
            ("load.trace.109.value", 2), ("load.trace.-3.raw", "00000000"),
            ("load.trace.107", _sample("wheel_reply", 10.16, 123.)),
            ("load.trace.110", _sample("wheel_reply", 10.27, -150.)),
            ("load.trace.-6", _sample("wheel_reply", 11.26, -130.01)),
            ("load.arrival.stage6_completed", False), ("load.arrival.forward_mm", 1.),
            ("load.arrival.max_reverse_excursion_mm", .1), ("load.arrival.wheel_span_mm", 1.),
            ("load.arrival.wheel_settled_seconds", .9), ("load.arrival.settled_span_mm", .004),
            ("load.cycle.windows.initial.wheel", 910.01), ("load.cycle.windows.parked.wheel", 910.01),
            ("load.cycle.grip_anchor", -130.), ("load.cycle.windows.ARRIVAL.seconds", .5),
            ("exit.trace.cfs_pc14_watch.edges", [[10., False]])])

    def test_later_checks_must_stay_locked_compressed_and_still(self):
        self.invalid([
            ("checks", []), ("checks.0.readings", []), ("checks.1.readings.0.0", 30.),
            ("checks.0.readings.2.0", 31.), ("checks.0.readings.1.1", 0),
            ("checks.0.readings.2.2", 11), ("checks.0.readings.3.3", 0),
            ("checks.1.readings.3.4", -130.004), ("checks.0.pc14.cfs_pc14_watch.edge_count", 2),
            ("checks.1.state.mmu.cfs_serial_open", True), ("checks.1.state.mmu.cfs_sensor_levels.cutter_pin", True),
            ("checks.1.state.toolhead.position.3", -1.), ("cold.wheel", -129.99),
            ("cold.wheel", float("inf")), ("cold.captured_at", 41.), ("cold.hub_mask", 0),
            ("cold.inlet_mask", 7), ("cold.buffer", 0)])
