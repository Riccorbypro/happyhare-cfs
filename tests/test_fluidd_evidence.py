# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic, timestamped evidence for the two separate slot 3 operations."""

import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from klippy.extras.cfs_happy_hare.fluidd_cycle import prior_path
from klippy.extras.cfs_happy_hare.mmu_cycle import LOAD, UNLOAD
from klippy.extras.cfs_happy_hare.protocol import CfsError
from test_mmu_cycle import history


def paired():
    mmu = history()
    mmu.update(filament="Loaded", tool=2, gate=2)
    cycle = mmu["cfs_load"]["cycle"]
    cycle.pop("continued")
    cycle.update(commands=[UNLOAD, LOAD], output_confirmed=True, final_wheel=-268.54)
    return mmu


def window(wheel):
    return dict(seconds=1.1, span_mm=.001, wheel=wheel)


def loaded():
    mmu = paired()
    anchor = mmu["cfs_load"]["cycle"]["grip_anchor"]
    mmu["cfs_load"].update(motion_attempted=True, cycle=dict(
        operation="FLUIDD_LOAD", stage="complete", commands=[LOAD], cleared=True, completed_at=time.time()-5.,
        output_confirmed=True, grip_anchor=anchor, final_wheel=-268.54, windows={"final": window(-268.54)}))
    return mmu


def unloaded():
    mmu = history()
    mmu.update(filament="Unloaded", tool=2, gate=2)
    mmu["cfs_sensor_levels"]["toolhead_runout_pin"] = False
    cycle = dict(operation="FLUIDD_UNLOAD", stage="complete", commands=[UNLOAD], cleared=True, completed_at=time.time()-5.,
                 stop_confirmed=True, released_before_cut=True, full_depth=True, released_after_cut=True,
                 start_mm=10., gear_release_mm=12., finish_mm=1029.,
                 start_wheel=-260., finish_wheel=769., final_wheel=769.,
                 windows={"FINISH": window(769.), "final": window(769.)})
    mmu["cfs_load"] = dict(cycle=cycle, arrival={}, grip={}, nozzle={}, motion_attempted=True)
    return mmu


class FluiddEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.layout = SimpleNamespace(k1_purge_bucket=True, safe_z=40, safe_y=285,
                                      cut_start_position=(39., 290.), cut_position=(39., 302.),
                                      purge_position=(188., 303.5), toolhead_runout_pin="!ToolHead:PC14",
                                      cutter_pin="ToolHead:PC13")

    def prior(self, operation, mmu, age=0.):
        record = json.dumps(dict(recorded=time.time()-age, mmu=mmu))
        return prior_path(operation, record, self.layout)

    def reject_changes(self, operation, make_mmu, changes):
        for path, value in changes:
            with self.subTest(operation=operation, field=path, value=value):
                mmu = make_mmu()
                *parents, key = path.split(".")
                row = mmu
                for parent in parents:
                    row = row[parent]
                if value is None:
                    del row[key]
                else:
                    row[key] = value
                with self.assertRaises(CfsError):
                    self.prior(operation, mmu)

    def test_only_the_opposite_complete_path_supplies_a_wheel(self):
        self.assertEqual(self.prior("FLUIDD_LOAD", unloaded()), 769.)
        self.assertEqual(self.prior("FLUIDD_UNLOAD", loaded()), -268.54)
        self.assertEqual(self.prior("FLUIDD_UNLOAD", paired()), -268.54)
        self.assertAlmostEqual(self.prior("FLUIDD_UNLOAD", history()), -268.53946)
        for op, make in (("FLUIDD_LOAD", loaded), ("FLUIDD_LOAD", history), ("FLUIDD_LOAD", paired),
                         ("FLUIDD_UNLOAD", unloaded), ("MMU_CYCLE", paired), ("UNLOAD", loaded)):
            with self.subTest(op=op, source=make.__name__), self.assertRaises(CfsError):
                self.prior(op, make())

    def test_all_sources_require_a_recent_timestamp_including_legacy_history(self):
        with patch("time.time", return_value=1800000000.):
            for op, make in (("FLUIDD_LOAD", unloaded), ("FLUIDD_UNLOAD", loaded),
                             ("FLUIDD_UNLOAD", history), ("FLUIDD_UNLOAD", paired)):
                with self.subTest(op=op, source=make.__name__):
                    self.assertIsInstance(self.prior(op, make(), age=1800.), float)
                    for age in (1800.01, -1., float("nan")):
                        with self.subTest(age=age), self.assertRaises(CfsError):
                            self.prior(op, make(), age)

    def test_malformed_records_and_unverified_layout(self):
        for op in ("FLUIDD_LOAD", "FLUIDD_UNLOAD"):
            for value in ("", "{", "null", "[]", "{}", json.dumps(dict(recorded=time.time(), mmu={})),
                          json.dumps(dict(recorded="yesterday", mmu=unloaded()))):
                with self.subTest(op=op, value=value), self.assertRaises(CfsError):
                    prior_path(op, value, self.layout)
        self.layout.safe_z = 39.
        for op, make in (("FLUIDD_LOAD", unloaded), ("FLUIDD_UNLOAD", loaded)):
            with self.subTest(op=op), self.assertRaises(CfsError):
                self.prior(op, make())

    def test_wrong_slot_unsafe_state_or_unsettled_final_window(self):
        for op, make in (("FLUIDD_LOAD", unloaded), ("FLUIDD_UNLOAD", loaded)):
            self.reject_changes(op, make, (
                ("motion_locked", False), ("cfs_serial_open", True), ("cfs_slot3_trial", "failed"),
                ("filament", "Unknown"), ("tool", 1), ("gate", 0), ("ttg_map", [0, 2, 1, 3]),
                ("cfs_sensor_levels.cutter_pin", True),
                ("cfs_sensor_levels.toolhead_runout_pin", op == "FLUIDD_LOAD"),
                ("cfs_load.cycle.stage", "exited"), ("cfs_load.cycle.cleared", False),
                ("cfs_load.cycle.completed_at", time.time()-1801.), ("cfs_load.cycle.completed_at", time.time()+10.),
                ("cfs_load.cycle.commands", [UNLOAD, LOAD]), ("cfs_load.cycle.final_wheel", float("nan")),
                ("cfs_load.cycle.windows.final.seconds", .95), ("cfs_load.cycle.windows.final.span_mm", .004),
                ("cfs_load.cycle.windows.final.wheel", 99.)))

    def test_load_needs_a_witnessed_cut_and_empty_endpoint_without_reload(self):
        self.reject_changes("FLUIDD_UNLOAD", history, (
            ("cfs_load.cycle.commands", [UNLOAD]), ("cfs_load.cycle.output_confirmed", False),
            ("cfs_load.cycle.start_mm", True)))
        self.reject_changes("FLUIDD_LOAD", unloaded, (
            ("cfs_load.cycle.start_mm", True), ("cfs_load.cycle.continued", True),
            ("cfs_load.cycle.after_arrival", True), ("cfs_load.cycle.output_confirmed", True),
            ("cfs_load.motion_attempted", False), ("cfs_load.cycle.stop_confirmed", None),
            ("cfs_load.cycle.stop_confirmed", False), ("cfs_load.cycle.operation", "FLUIDD_LOAD"),
            ("cfs_load.cycle.released_before_cut", False), ("cfs_load.cycle.full_depth", False),
            ("cfs_load.cycle.released_after_cut", False), ("cfs_load.cycle.start_mm", -1.),
            ("cfs_load.cycle.gear_release_mm", 11.), ("cfs_load.cycle.finish_mm", 50.),
            ("cfs_load.cycle.start_wheel", -240.), ("cfs_load.cycle.finish_wheel", 775.),
            ("cfs_load.cycle.windows.FINISH", None), ("cfs_load.cycle.windows.FINISH.seconds", .9),
            ("cfs_load.cycle.windows.FINISH.span_mm", .005), ("cfs_load.cycle.windows.FINISH.wheel", 777.),
            ("cfs_load.arrival", {"stage6_completed": True}), ("cfs_load.grip", {"extruded_mm": 1}),
            ("cfs_load.nozzle", {"commanded_mm": 2})))

    def test_unload_needs_completed_arrival_grip_purge_and_output(self):
        self.reject_changes("FLUIDD_UNLOAD", loaded, (
            ("cfs_load.cycle.output_confirmed", None), ("cfs_load.cycle.output_confirmed", False),
            ("cfs_load.cycle.operation", "FLUIDD_UNLOAD"), ("cfs_load.cycle.continued", True),
            ("cfs_load.cycle.full_depth", True), ("cfs_load.cycle.grip_anchor", 0.),
            ("cfs_load.arrival.stage6_completed", False), ("cfs_load.arrival.hub_mask", "0x02"),
            ("cfs_load.arrival.pc14", "clear"), ("cfs_load.arrival.settled_span_mm", .004),
            ("cfs_load.grip.neutral", False), ("cfs_load.grip.extruded_mm", 2),
            ("cfs_load.nozzle.idle_ack", False), ("cfs_load.nozzle.idle_verified", False),
            ("cfs_load.nozzle.commanded_mm", 148), ("cfs_load.nozzle.buffer", 2)))
        self.reject_changes("FLUIDD_UNLOAD", paired, (
            ("cfs_load.cycle.output_confirmed", False), ("cfs_load.cycle.operation", "FLUIDD_LOAD")))
