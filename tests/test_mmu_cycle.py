# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic cycle history based on the measured slot 3 endpoints."""

import json
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.mmu_cycle import LOAD, UNLOAD, prior_wheel
from klippy.extras.cfs_happy_hare.protocol import CfsError


def history():
    # The continuation's early pull and total reload are rounded. The frame
    # history is synthetic and deliberately contains no identity or credentials.
    cycle = dict(stage="complete", cleared=True, continued=True, released_before_cut=True,
                 full_depth=True, released_after_cut=True, start_mm=10.842, gear_release_mm=12.,
                 finish_mm=1028.95, grip_anchor=-132.6613)
    arrival = dict(stage6_completed=True, buffer_state=1, pc14="present", hub_mask="0x04",
                   wheel=-132.662, forward_mm=1041.21, wheel_settled_seconds=1.072, settled_span_mm=.00237)
    grip = dict(extruded_mm=1, neutral=True, wheel_span=.001)
    nozzle = dict(commanded_mm=149, previous_mm=0, forward_mm=135.87816, refill_count=5,
                  refills=[dict(e=n) for n in [28, 56, 83, 111, 139]], buffer=0, settled_seconds=1.064,
                  wheel_span=0., idle_ack=True, idle_verified=True)
    return dict(motion_locked=True, cfs_serial_open=False, cfs_slot3_trial="complete",
                filament="Unknown", tool=-1, gate=-1, ttg_map=[0, 1, 2, 3],
                cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False),
                cfs_load=dict(cycle=cycle, arrival=arrival, grip=grip, nozzle=nozzle))


class CycleEvidenceTests(unittest.TestCase):
    def wheel(self, mmu):
        layout = SimpleNamespace(k1_purge_bucket=True, safe_z=40, safe_y=285, cut_start_position=(39., 290.),
                                 cut_position=(39., 302.), purge_position=(188., 303.5),
                                 toolhead_runout_pin="!ToolHead:PC14", cutter_pin="ToolHead:PC13")
        return prior_wheel(json.dumps(dict(recorded=1., mmu=mmu)), layout)

    def test_history_only_supplies_an_expected_wheel(self):
        mmu = history()
        self.assertAlmostEqual(self.wheel(mmu), -268.53946)
        mmu.update(filament="Loaded", tool=2, gate=2)
        cycle = mmu["cfs_load"]["cycle"]
        cycle.pop("continued")
        cycle.update(commands=[UNLOAD, LOAD], final_wheel=-268.54)
        with self.assertRaises(CfsError):
            self.wheel(mmu)
        cycle["output_confirmed"] = True
        self.assertEqual(self.wheel(mmu), -268.54)
        cycle["final_wheel"] += 1.
        with self.assertRaises(CfsError):
            self.wheel(mmu)

    def test_incomplete_or_inconsistent_record(self):
        for field, key, value in [
                ("cycle", "continued", False), ("cycle", "cleared", False), ("cycle", "full_depth", False),
                ("cycle", "finish_mm", 14.), ("cycle", "stage", "purge"), ("cycle", "grip_anchor", 0.),
                ("arrival", "stage6_completed", False), ("arrival", "forward_mm", 1044.),
                ("grip", "neutral", False), ("grip", "extruded_mm", 2),
                ("nozzle", "commanded_mm", 145), ("nozzle", "idle_verified", False),
                ("nozzle", "refills", []), ("nozzle", "wheel_span", .004), ("nozzle", "buffer", 2)]:
            with self.subTest(field=field, key=key):
                mmu = history()
                mmu["cfs_load"][field][key] = value
                with self.assertRaises(CfsError):
                    self.wheel(mmu)
