# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic slot 3 history using Johnny's recorded post-6 encoder samples."""

import json
import struct
import time
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.arrival_recovery import recover_arrival
from klippy.extras.cfs_happy_hare.protocol import CfsError
from test_arrival_rebound import RECORDED


def arrival_record():
    """A single missed stage-6 settling deadline, then three pinned checks."""
    recorded = time.time() - 60.
    base, pull, parked = -268.5355224609375, -253.7910919189453, 774.9552612304688
    windows = {key: dict(seconds=1.05, span_mm=0., wheel=value) for key, value in (
        ("initial", base), ("before_cut", base), ("START", -253.79266357421875), ("FINISH", parked))}

    def settle(wheel):
        return dict(wheel=wheel, max_gap_seconds=.14, first_wheel=wheel, seconds=1.24,
                    span_mm=.001, quiet_seconds=1.05)

    cycle = dict(stage="feed", commands=["MMU_UNLOAD RESTORE=0", "MMU_LOAD TOOL=2 RESTORE=0"],
                 windows=windows, hub_idle_confirmed=False, baseline=base, released_before_cut=True,
                 full_depth=True, released_after_cut=True, start_seconds=.615, start_wheel=pull,
                 start_mm=14.744430541992188, start_settle=dict(settle(pull), relaxation_mm=.002),
                 gear_release_mm=12., finish_seconds=9.56, finish_wheel=parked,
                 finish_mm=1028.746353149414, finish_settle=settle(parked), cleared=True)
    edge = 17077.451078537
    trace = [dict(event="baseline", time=edge-8.33, wheel=parked, inlets=15, buffer=2),
             dict(event="start_reply", time=edge-3.82, raw="00"),
             dict(event="prepare_reply", time=edge-3.74, raw="")]

    def wheel_sample(event, when, position):
        raw = struct.pack(">f", position)
        trace.append(dict(event=event, time=when, position_mm=struct.unpack(">f", raw)[0], raw=raw.hex()))

    for i in range(101):
        wheel_sample("stage5_reply", edge-.010-(100-i)*.037, 288.244476-i*5.37693313)
    # The edge was timestamped while the last stage-5 transaction was in flight.
    wheel_sample("stage5_reply", edge+.027, -255.4369812)
    trace.extend([dict(event="pc14_edge", time=edge, present=True),
                  dict(event="stage6_write", time=edge+.028),
                  dict(event="stage6_reply", time=edge+.099, raw="", valid=True)])
    for elapsed, wheel in RECORDED:
        when = edge + elapsed
        wheel_sample("wheel_reply", when, wheel)
        trace.append(dict(event="hub_mask", time=when+.005, value=4))
        trace.append(dict(event="buffer_state", time=when+.012, value=1))
    trace[-1]["time"] = edge + 2.500266

    failed = dict(motion_locked=True, filament="Unknown", tool=-1, gate=-1, cfs_slot3_trial="failed",
                  cfs_serial_open=False, reason_for_pause="Slot 3 settling deadline elapsed before confirmation",
                  cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False))
    mmu = dict(failed, ttg_map=[0, 1, 2, 3], cfs_load=dict(
        motion_attempted=True, cycle=cycle, trace=trace, arrival={}, grip={}, nozzle={}))
    checks = []
    for i, y in enumerate((303.5, 303.5, 285.)):
        watch = dict(available=True, level=True, edge_count=2, edges=[[17054.98420286, False], [edge, True]])
        printer = dict(mmu=dict(failed), extruder=dict(target=0., temperature=148.-i*40),
                       heater_bed=dict(target=0.), toolhead=dict(position=[188., y, 40., -12.]),
                       cfs_pc14_watch=watch)
        reading = dict(hub_mask=4, inlet_mask=15, buffer=1, pc14_present=True, wheel_span=0.,
                       wheel=-267.3099670410156, permit="failed", slot3_path_present=True)
        checks.append(dict(recorded=recorded+10*(i+1), printer=printer, reading=reading))
    return dict(recorded=recorded, mmu=mmu, checks=checks)


class ArrivalRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.layout = SimpleNamespace(k1_purge_bucket=True, safe_z=40., safe_y=285.,
                                      cut_start_position=(39., 290.), cut_position=(39., 302.),
                                      purge_position=(188., 303.5), toolhead_runout_pin="!ToolHead:PC14",
                                      cutter_pin="ToolHead:PC13")

    def recover(self, data):
        return recover_arrival(json.dumps(data), self.layout)

    def test_later_stationary_checks_are_separate_from_arrival(self):
        data = arrival_record()
        cycle, arrival, wheel = self.recover(data)
        self.assertEqual(cycle, data["mmu"]["cfs_load"]["cycle"])
        self.assertEqual(wheel, -267.3099670410156)
        self.assertEqual(arrival["wheel"], wheel)
        self.assertAlmostEqual(arrival["forward_mm"], 1042.2652282714844)
        self.assertAlmostEqual(arrival["max_forward_mm_from_last_pre_edge_sample"], 17.891098, places=4)
        self.assertTrue(arrival["stage6_completed"])
        self.assertTrue(arrival["settled_after_deadline"])
        self.assertIsNone(arrival["stable_since_seconds_from_pc14"])
        self.assertFalse(arrival["hub_idle_confirmed"])
        self.assertEqual(arrival["wheel_settled_seconds"], 1.)
        self.assertEqual(arrival["settled_span_mm"], 0.)

    def test_only_this_failed_command_before_gear_capture(self):
        for path, value in [
                ("mmu.reason_for_pause", "No communication"), ("mmu.cfs_slot3_trial", "complete"),
                ("mmu.filament", "Loaded"), ("mmu.cfs_serial_open", True), ("mmu.motion_locked", False),
                ("mmu.ttg_map", [0, 2, 1, 3]), ("mmu.cfs_load.motion_attempted", False),
                ("mmu.cfs_load.grip", {"extruded_mm": 1}), ("mmu.cfs_load.nozzle", {"commanded_mm": 0}),
                ("mmu.cfs_load.arrival", {"stage6_completed": True}), ("cycle.stage", "grip"),
                ("cycle.after_arrival", True), ("cycle.commands", ["MMU_LOAD TOOL=2 RESTORE=0"]),
                ("cycle.released_before_cut", False), ("cycle.full_depth", False),
                ("cycle.released_after_cut", False), ("cycle.cleared", False), ("cycle.start_seconds", 8.),
                ("cycle.start_mm", -1.), ("cycle.finish_mm", 1029.), ("cycle.gear_release_mm", 13.),
                ("cycle.windows.START.wheel", -250.), ("cycle.windows.FINISH.seconds", .1),
                ("cycle.finish_settle.max_gap_seconds", .351), ("cycle.start_settle.quiet_seconds", .9)]:
            self.invalid(path, value)
        self.layout.safe_z = 39.
        with self.assertRaises(CfsError):
            self.recover(arrival_record())

    def invalid(self, path, value):
        with self.subTest(path=path, value=value):
            data = arrival_record()
            node = data
            if path.startswith("cycle.") or path.startswith("trace."):
                node = data["mmu"]["cfs_load"]
            *parts, field = path.split(".")
            for key in parts:
                node = node[int(key)] if isinstance(node, list) else node[key]
            node[field] = value
            with self.assertRaises(CfsError):
                self.recover(data)

    def test_incomplete_replayed_and_inconsistent_feed(self):
        for path, value in [
                ("0.wheel", 777.), ("0.buffer", 0), ("0.inlets", 4), ("1.raw", "01"), ("2.raw", "00"),
                ("3.raw", "00000000"), ("4.position_mm", float("nan")), ("5.time", 1.),
                ("105.present", False), ("105.time", 17077.7), ("106.event", "stage6_reply"),
                ("107.valid", False), ("107.raw", "00"), ("108.event", "stage6_write"),
                ("109.value", 12), ("110.value", 2), ("-1.time", 17078.), ("-1.value", 0)]:
            self.invalid("trace." + path, value)
        for index in (0, 33, 105, 106, 107, -1):
            for duplicate in (True, False):
                with self.subTest(index=index, duplicate=duplicate):
                    data = arrival_record()
                    trace = data["mmu"]["cfs_load"]["trace"]
                    if duplicate:
                        trace.insert(index, trace[index])
                    else:
                        trace.pop(index)
                    with self.assertRaises(CfsError):
                        self.recover(data)

    def test_coherent_raw_bytes_cannot_hide_unsafe_motion(self):
        for index, position in [(4, 299.), (111, -269.), (114, -267.25), (144, -267.335), (-3, -267.3)]:
            with self.subTest(index=index, position=position):
                data = arrival_record()
                sample = data["mmu"]["cfs_load"]["trace"][index]
                raw = struct.pack(">f", position)
                sample.update(raw=raw.hex(), position_mm=struct.unpack(">f", raw)[0])
                with self.assertRaises(CfsError):
                    self.recover(data)

    def test_partial_dwell_cannot_be_replaced_with_a_different_failure(self):
        for fault in ("already_settled", "still_rebounding"):
            with self.subTest(fault=fault):
                data = arrival_record()
                samples = [e for e in data["mmu"]["cfs_load"]["trace"] if e["event"] == "wheel_reply"]
                # Keep all timestamps, masks and the final position unchanged.
                # These traces either would have finished in time or lack the
                # measured half-second quiet interval before the deadline.
                for i, sample in enumerate(samples[2:], start=2):
                    position = -267.3107605
                    if fault == "still_rebounding":
                        position -= (len(samples)-1-i)*.00138
                    raw = struct.pack(">f", position)
                    sample.update(raw=raw.hex(), position_mm=struct.unpack(">f", raw)[0])
                with self.assertRaises(CfsError):
                    self.recover(data)

    def test_timing_and_travel_limits_are_independent(self):
        data = arrival_record()
        trace = data["mmu"]["cfs_load"]["trace"]
        # Preserve chronological ordering but create a 0.4 s gap during polling.
        for event in trace[:50]:
            event["time"] -= .4
        with self.assertRaises(CfsError):
            self.recover(data)
        data = arrival_record()
        trace = data["mmu"]["cfs_load"]["trace"]
        trace[-1]["time"] -= .001
        with self.assertRaises(CfsError):
            self.recover(data)
        # A distance violation from the last pre-edge reading even though
        # total travel from the parked strand is still within 1043 mm.
        for i, position in enumerate((-238., -239., -240., -241., -242.)):
            raw = struct.pack(">f", position)
            trace[99+i].update(raw=raw.hex(), position_mm=position)
        trace[-1]["time"] += .001
        with self.assertRaises(CfsError):
            self.recover(data)

    def test_only_three_fresh_matching_pinned_checks(self):
        for path, value in [
                ("recorded", time.time()-1801.), ("checks", []), ("checks.2.recorded", time.time()+60.),
                ("checks.0.printer.extruder.target", 260.), ("checks.1.printer.heater_bed.target", 40.),
                ("checks.2.printer.toolhead.position", [188., 303.5, 40., -12.]),
                ("checks.1.printer.toolhead.position", [188., 303.5, 40., -11.]),
                ("checks.0.printer.mmu.cfs_sensor_levels.cutter_pin", True),
                ("checks.1.printer.mmu.cfs_slot3_trial", "running"),
                ("checks.1.printer.cfs_pc14_watch.level", False),
                ("checks.0.printer.cfs_pc14_watch.available", False),
                ("checks.1.printer.cfs_pc14_watch.edge_count", 3),
                ("checks.2.printer.cfs_pc14_watch.edges", [[12., False], [17077.451078537, True]]),
                ("checks.1.printer.cfs_pc14_watch.edges", [[17054.98420286, False], [17077.452, True]]),
                ("checks.0.reading.hub_mask", 12), ("checks.1.reading.inlet_mask", 4),
                ("checks.2.reading.pc14_present", False), ("checks.2.reading.permit", "running"),
                ("checks.0.reading.slot3_path_present", False), ("checks.1.reading.buffer", 0),
                ("checks.0.reading.wheel_span", .004), ("checks.1.reading.wheel", -267.3)]:
            self.invalid(path, value)
        data = arrival_record()
        data["checks"][1] = data["checks"][0]
        with self.assertRaises(CfsError):
            self.recover(data)

    def test_malformed_data_reports_controlled_failure(self):
        for record in ("", "null", "{}", "[]", '{"recorded":1}'):
            with self.subTest(record=record), self.assertRaises(CfsError):
                recover_arrival(record, self.layout)
