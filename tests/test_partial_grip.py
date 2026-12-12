# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic failure and pinned checks at the K1 Max three- and seven-step stops."""

from copy import deepcopy
import json
import time
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.arrival_recovery import recover_arrival, recover_draw, recover_partial_grip
from klippy.extras.cfs_happy_hare.protocol import CfsError
from test_arrival_recovery import arrival_record


def partial_grip_record():
    """No CFS drive in this attempt. The extruder completed three 1 mm moves."""
    recorded = time.time() - 60.
    mmu = arrival_record()["mmu"]
    mmu["reason_for_pause"] = "The PETG temperature left its capture band"
    load = mmu["cfs_load"]
    cycle = load["cycle"]
    anchor = -267.3107604980469
    cycle.update(previous_commands=cycle["commands"], previous_windows=cycle["windows"],
                 after_arrival=True, neutral_at_cutoff=True, stage="grip", commands=["MMU_LOAD TOOL=2 RESTORE=0"],
                 grip_anchor=anchor, windows={key: dict(seconds=1.05, span_mm=0., wheel=anchor)
                                              for key in ("held", "ARRIVAL")})
    arrival = dict(stage6_completed=True, pc14="present", hub_mask="0x04", buffer_state=1,
                   wheel=-267.3099670410156, forward_mm=1042.2652282714844, hub_idle_confirmed=False,
                   settled_after_deadline=True, stable_since_seconds_from_pc14=None,
                   wheel_settled_seconds=1., settled_span_mm=0., max_forward_mm_from_last_pre_edge_sample=17.891098,
                   max_reverse_excursion_mm=.029968, wheel_span_mm=17.891098, parked=[188., 303.5, 40.])
    grip = dict(extruded_mm=3, neutral=False, neutral_to_tension=False, temperature=261.873643)
    load.update(motion_attempted=False, trace=[], arrival=arrival, grip=grip)
    checks = []
    for i, y in enumerate((303.5, 285.)):
        status = {k: v for k, v in mmu.items() if k not in ("cfs_load", "ttg_map", "tool", "gate")}
        status["cfs_sensor_levels"] = mmu["cfs_sensor_levels"].copy()
        printer = dict(mmu=status, extruder=dict(temperature=155.-i*35, target=0.), heater_bed=dict(target=0.),
                       toolhead=dict(position=[188., y, 40., 3.]),
                       cfs_pc14_watch=dict(available=True, level=True, edge_count=0, edges=[]))
        reading = dict(hub_mask=4, inlet_mask=15, pc14_present=True, buffer=0, wheel=-267.3123474121094,
                       wheel_span=0., permit="failed", slot3_path_present=True)
        checks.append(dict(recorded=recorded + 10*(i+1), printer=printer, reading=reading))
    return dict(recorded=recorded, mmu=mmu, checks=checks)


def draw_record():
    """Four new E steps after restart. No CFS drive. All four checks agree."""
    record = partial_grip_record()
    mmu = record["mmu"]
    mmu["reason_for_pause"] = "CFS wheel changed during gear capture"
    load = mmu["cfs_load"]
    cycle = load["cycle"]
    anchor = -267.3123474121094
    cycle.update(partial_grip_mm=3, partial_commands=cycle["commands"], partial_windows=cycle["windows"],
                 partial_anchor=cycle["grip_anchor"], commands=["MMU_LOAD TOOL=2 RESTORE=0"],
                 grip_anchor=anchor, windows={key: dict(seconds=1.05, span_mm=0., wheel=anchor)
                                              for key in ("held", "ARRIVAL")})
    load["grip"].update(extruded_mm=7, temperature=260.34358842)
    hold, exit_check = record["checks"]
    record["checks"] = [hold, deepcopy(hold), deepcopy(hold), exit_check]
    for i, check in enumerate(record["checks"]):
        check["recorded"] = record["recorded"] + 10*(i+1)
        printer = check["printer"]
        printer["toolhead"]["position"][3] = 4.
        printer["mmu"]["reason_for_pause"] = mmu["reason_for_pause"]
        check["reading"]["wheel"] = -267.31549072265625
    return record


class PartialGripTests(unittest.TestCase):
    def setUp(self):
        self.layout = SimpleNamespace(k1_purge_bucket=True, safe_z=40., safe_y=285.,
                                      cut_start_position=(39., 290.), cut_position=(39., 302.),
                                      purge_position=(188., 303.5), toolhead_runout_pin="!ToolHead:PC14",
                                      cutter_pin="ToolHead:PC13")

    def recover(self, record):
        return recover_partial_grip(json.dumps(record), self.layout)

    def test_retain_original_unload_and_arrival_but_use_latest_encoder(self):
        record = partial_grip_record()
        load = record["mmu"]["cfs_load"]
        cycle, arrival, wheel = self.recover(record)
        self.assertEqual(cycle, load["cycle"])
        self.assertEqual(cycle["previous_commands"], ["MMU_UNLOAD RESTORE=0", "MMU_LOAD TOOL=2 RESTORE=0"])
        self.assertEqual(arrival, load["arrival"])
        self.assertEqual(wheel, -267.3123474121094)
        self.assertNotEqual(wheel, arrival["wheel"])
        self.assertNotEqual(wheel, cycle["grip_anchor"])

    def test_previous_validator_report_survives_json_round_trip(self):
        original, arrival, _ = recover_arrival(json.dumps(arrival_record()), self.layout)
        record = partial_grip_record()
        record["mmu"]["cfs_load"]["arrival"] = arrival
        cycle, recovered, _ = self.recover(record)
        self.assertEqual(cycle["previous_windows"], original["windows"])
        self.assertEqual(recovered, json.loads(json.dumps(arrival)))

    def test_draw_keeps_each_attempt_and_the_latest_pinned_reading(self):
        record = draw_record()
        cycle, arrival, wheel = recover_draw(json.dumps(record), self.layout)
        self.assertEqual(cycle, record["mmu"]["cfs_load"]["cycle"])
        self.assertEqual(arrival, record["mmu"]["cfs_load"]["arrival"])
        self.assertEqual(wheel, -267.31549072265625)
        self.assertAlmostEqual(cycle["grip_anchor"] - wheel, .003143310546875)
        self.assertAlmostEqual(cycle["partial_anchor"] - wheel, .004730224609375)
        self.assertEqual(cycle["previous_commands"], ["MMU_UNLOAD RESTORE=0", "MMU_LOAD TOOL=2 RESTORE=0"])
        self.assertEqual(cycle["partial_commands"], cycle["commands"])
        with self.assertRaises(CfsError):
            self.recover(record)
        with self.assertRaises(CfsError):
            recover_draw(json.dumps(partial_grip_record()), self.layout)

    def reject(self, path, value, *, draw=False):
        with self.subTest(path=path, value=value):
            record = draw_record() if draw else partial_grip_record()
            node = record
            if path.split(".")[0] in ("cycle", "arrival", "grip"):
                node = record["mmu"]["cfs_load"]
            *parts, field = path.split(".")
            for key in parts:
                node = node[int(key)] if isinstance(node, list) else node[key]
            node[field] = value
            with self.assertRaises(CfsError):
                if draw:
                    recover_draw(json.dumps(record), self.layout)
                else:
                    self.recover(record)

    def test_only_the_first_four_step_draw_after_three_steps(self):
        for path, value in [
                ("mmu.reason_for_pause", "The PETG temperature left its capture band"),
                ("mmu.cfs_slot3_trial", "running"), ("mmu.motion_locked", False),
                ("mmu.cfs_load.trace", [{"event": "stage6_write"}]), ("mmu.cfs_load.motion_attempted", True),
                ("mmu.cfs_load.nozzle", {"commanded_mm": 0}), ("cycle.partial_grip_mm", 4),
                ("cycle.partial_grip_mm", 3.), ("cycle.partial_commands", []), ("cycle.previous_commands", []),
                ("cycle.commands", ["MMU_LOAD TOOL=2 RESTORE=0"]*2), ("cycle.draw_mm", 7),
                ("cycle.stage", "purge"), ("cycle.after_arrival", False), ("cycle.neutral_at_cutoff", False),
                ("cycle.previous_windows.START.span_mm", .01), ("cycle.cleared", False),
                ("arrival.stage6_completed", False), ("arrival.forward_mm", 1042.11),
                ("grip.extruded_mm", 4), ("grip.extruded_mm", 7.), ("grip.extruded_mm", 8),
                ("grip.temperature", 262.001), ("grip.neutral", True), ("grip.neutral_to_tension", True)]:
            self.reject(path, value, draw=True)

    def test_draw_does_not_widen_any_preceding_stationary_window(self):
        for path, value in [
                ("cycle.partial_anchor", -267.314), ("cycle.partial_windows.held.wheel", -267.309),
                ("cycle.partial_windows.ARRIVAL.seconds", .99), ("cycle.partial_windows.held.span_mm", .001),
                ("cycle.grip_anchor", -267.314), ("cycle.windows.ARRIVAL.wheel", -267.313),
                ("cycle.windows.held.seconds", .99), ("cycle.windows.ARRIVAL.span_mm", .001),
                ("cycle.windows.held.wheel", float("nan")), ("cycle.windows.extra", {})]:
            self.reject(path, value, draw=True)

    def test_signed_draw_is_strictly_over_stationary_and_at_most_four_thousandths(self):
        for delta, allowed in [(-.0032, False), (0., False), (.003, False), (.003001, True),
                               (.004, True), (.004001, False)]:
            with self.subTest(delta=delta):
                record = draw_record()
                endpoint = record["mmu"]["cfs_load"]["cycle"]["grip_anchor"] - delta
                for check in record["checks"]:
                    check["reading"]["wheel"] = endpoint
                if allowed:
                    self.assertEqual(recover_draw(json.dumps(record), self.layout)[2], endpoint)
                else:
                    with self.assertRaises(CfsError):
                        recover_draw(json.dumps(record), self.layout)

    def test_cumulative_limit_from_initial_grip_anchor(self):
        record = draw_record()
        cycle = record["mmu"]["cfs_load"]["cycle"]
        endpoint = cycle["grip_anchor"] - .004
        for check in record["checks"]:
            check["reading"]["wheel"] = endpoint
        cycle["partial_anchor"] = endpoint + .006
        self.assertEqual(recover_draw(json.dumps(record), self.layout)[2], endpoint)
        cycle["partial_anchor"] += .000001
        with self.assertRaisesRegex(CfsError, "draw distance"):
            recover_draw(json.dumps(record), self.layout)

    def test_three_pinned_holds_and_exit_all_agree(self):
        for path, value in [
                ("recorded", time.time()-1801.), ("checks.0.recorded", time.time()-90.),
                ("checks.3.recorded", time.time()+30.), ("checks.0.printer.mmu.cfs_serial_open", True),
                ("checks.1.printer.mmu.reason_for_pause", "Unknown fault"),
                ("checks.2.printer.cfs_pc14_watch.edge_count", 1), ("checks.3.printer.cfs_pc14_watch.level", False),
                ("checks.1.printer.cfs_pc14_watch.edges", [[20., False], [21., True]]),
                ("checks.0.printer.toolhead.position", [188., 303.5, 40., 7.]),
                ("checks.1.printer.toolhead.position", [188., 285., 40., 4.]),
                ("checks.2.printer.extruder.target", 260.), ("checks.3.printer.heater_bed.target", 1.),
                ("checks.3.printer.toolhead.position", [188., 303.5, 40., 4.]),
                ("checks.0.reading.inlet_mask", 4), ("checks.1.reading.hub_mask", 12),
                ("checks.2.reading.buffer", 2), ("checks.3.reading.permit", "offered"),
                ("checks.1.reading.pc14_present", False), ("checks.2.reading.wheel_span", .00001),
                ("checks.3.reading.wheel", float("nan"))]:
            self.reject(path, value, draw=True)
        for i in range(4):
            self.reject(f"checks.{i}.reading.wheel", -267.31549, draw=True)
        for count in (3, 5):
            record = draw_record()
            if count == 3:
                record["checks"].pop(1)
            else:
                record["checks"].insert(1, deepcopy(record["checks"][0]))
                record["checks"][1]["recorded"] += 1.
            with self.assertRaises(CfsError):
                recover_draw(json.dumps(record), self.layout)

    def test_only_thermal_stop_before_tension_or_print(self):
        for path, value in [
                ("mmu.reason_for_pause", "Buffer changed during heating"),
                ("mmu.cfs_slot3_trial", "complete"), ("mmu.motion_locked", False),
                ("mmu.filament", "Loaded"), ("mmu.gate", 2), ("mmu.tool", 2),
                ("mmu.cfs_sensor_levels.cutter_pin", True), ("mmu.ttg_map", [1, 0, 2, 3]),
                ("mmu.cfs_load.trace", [{"event": "stage6_write"}]), ("mmu.cfs_load.motion_attempted", True),
                ("mmu.cfs_load.nozzle", {"commanded_mm": 0}), ("cycle.commands", []),
                ("cycle.stage", "purge"), ("cycle.after_arrival", False), ("cycle.neutral_at_cutoff", False),
                ("cycle.partial_grip", True), ("grip.extruded_mm", 2), ("grip.extruded_mm", 4),
                ("grip.extruded_mm", 3.0), ("grip.neutral", True), ("grip.neutral_to_tension", True),
                ("grip.temperature", 262.1), ("grip.temperature", float("nan")), ("grip.wheel_span", 0.)]:
            self.reject(path, value)

    def test_original_cut_unload_and_late_arrival_remain_required(self):
        for path, value in [
                ("cycle.previous_commands", ["MMU_LOAD TOOL=2 RESTORE=0"]), ("cycle.full_depth", False),
                ("cycle.released_after_cut", False), ("cycle.gear_release_mm", 11.),
                ("cycle.previous_windows.START.seconds", .5), ("cycle.previous_windows.FINISH.wheel", 775.5),
                ("cycle.finish_mm", 1030.), ("cycle.cleared", False), ("arrival.stage6_completed", False),
                ("arrival.pc14", "clear"), ("arrival.hub_mask", "0x02"), ("arrival.buffer_state", 0),
                ("arrival.parked", [188., 285., 40.]), ("arrival.forward_mm", 1042.25),
                ("arrival.max_reverse_excursion_mm", .1), ("arrival.wheel_span_mm", 24.1),
                ("arrival.hub_idle_confirmed", True), ("arrival.settled_after_deadline", False),
                ("arrival.stable_since_seconds_from_pc14", 1.), ("arrival.wheel_settled_seconds", .99)]:
            self.reject(path, value)
        self.layout.safe_z = 39.
        with self.assertRaises(CfsError):
            self.recover(partial_grip_record())

    def test_only_two_fresh_ordered_checks_at_the_held_and_exit_positions(self):
        for path, value in [
                ("recorded", time.time()-1801.), ("checks", []), ("checks.0.recorded", time.time()-300.),
                ("checks.1.recorded", time.time()+60.), ("checks.0.printer.extruder.target", 260.),
                ("checks.1.printer.heater_bed.target", 25.), ("checks.0.printer.extruder.temperature", float("inf")),
                ("checks.0.printer.toolhead.position", [188., 303.5, 40., 4.]),
                ("checks.1.printer.toolhead.position", [188., 303.5, 40., 3.]),
                ("checks.1.printer.mmu.cfs_slot3_trial", "running"), ("checks.0.printer.mmu.cfs_serial_open", True),
                ("checks.0.printer.mmu.tool", 2), ("checks.1.printer.mmu.reason_for_pause", "Different fault"),
                ("checks.0.printer.cfs_pc14_watch.available", False), ("checks.0.printer.cfs_pc14_watch.level", False),
                ("checks.1.printer.cfs_pc14_watch.edge_count", 1),
                ("checks.1.printer.cfs_pc14_watch.edges", [[1., False], [2., True]]),
                ("checks.0.reading.hub_mask", 0), ("checks.1.reading.inlet_mask", 4),
                ("checks.1.reading.permit", "offered"), ("checks.0.reading.slot3_path_present", False),
                ("checks.1.reading.pc14_present", False), ("checks.1.reading.buffer", 1),
                ("checks.0.reading.buffer", 2), ("checks.1.reading.wheel_span", .001)]:
            self.reject(path, value)
        record = partial_grip_record()
        record["checks"][1]["recorded"] = record["checks"][0]["recorded"]
        with self.assertRaises(CfsError):
            self.recover(record)

    def test_total_wheel_span_includes_original_arrival_both_windows_and_both_checks(self):
        for path, value in [
                ("cycle.grip_anchor", -267.316), ("cycle.windows.held.span_mm", .001),
                ("cycle.windows.held.wheel", -267.308), ("cycle.windows.ARRIVAL.seconds", .8),
                ("cycle.windows.ARRIVAL.wheel", -267.308), ("arrival.settled_span_mm", .001),
                ("arrival.wheel", -267.308), ("checks.0.reading.wheel", -267.313),
                ("checks.1.reading.wheel", -267.313), ("checks.1.reading.wheel", float("nan"))]:
            self.reject(path, value)
        # Every adjacent difference is below the limit. Cumulative travel
        # between the old arrival and the latest check exceeds 0.003 mm.
        record = partial_grip_record()
        record["checks"][1]["reading"]["wheel"] = -267.314
        with self.assertRaisesRegex(CfsError, "Filament moved"):
            self.recover(record)

    def test_malformed_or_incomplete_records_fail_closed(self):
        for malformed in ("", "null", "[]", "{}", '{"mmu": {}}'):
            with self.subTest(malformed=malformed), self.assertRaises(CfsError):
                recover_partial_grip(malformed, self.layout)
        for path in ("mmu.cfs_load", "grip", "cycle.windows", "cycle.previous_windows", "arrival",
                     "checks.0.reading", "checks.1.printer.cfs_pc14_watch"):
            self.reject(path, {})
