# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic warmup, grip and earlier E history for the capture recorder."""

import json
import unittest

from klippy.extras.cfs_happy_hare.protocol import CfsError
from test_neutral_grip import Grip


class Capture(Grip):
    def __init__(self):
        super().__init__()
        self.reads = []
        self.temperature = 127.
        self.heat_reads = self.wheel_reads = 0
        self.offsets = {}
        self.load.cycle["grip_anchor"] = self.anchor = self.load.result["wheel"] + .0004

    def connection_mask(self):
        self.reads.append("hub")
        return super().connection_mask()

    def inlet_mask(self):
        self.reads.append("inlet")
        return super().inlet_mask()

    def wheel_position(self):
        self.reads.append("wheel")
        self.wheel_reads += 1
        return self.anchor + self.offsets.get(self.wheel_reads, 0.)

    def buffer_state(self):
        self.reads.append("buffer")
        return int(self.steps == 0)

    def get_temp(self, now):
        self.heat_reads += 1
        return self.temperature, self.target

    def capture(self, **kwargs):
        self.load._capture(self, self, 200., **kwargs)


class CaptureDiagnosticsTests(unittest.TestCase):
    def test_warmup_keeps_failing_wheel_and_evicted_extremum_without_extra_reads(self):
        rig = Capture()
        # Each reading remains close to the anchor. Together they exceed
        # the full-window limit even after the first high sample rolls off.
        rig.offsets = {7: .0017, 47: -.0017}
        with self.assertRaisesRegex(CfsError, "wheel changed during gear capture"):
            rig.capture()
        self.assertEqual(rig.reads, ["hub", "inlet", "wheel", "buffer"] * 46 + ["hub", "inlet", "wheel"])
        self.assertEqual((rig.steps, rig.target, rig.heat_reads), (0, 0., 40))
        status = rig.load.status()
        capture, samples = status["capture"], status["capture_samples"]
        self.assertEqual((status["grip"], status["grip_samples"], status["nozzle"]), ({}, [], {}))
        self.assertEqual(capture, dict(kind="grip", phase="warmup", anchor=rig.anchor, limit_mm=.003,
                                       prior_e_mm=0, attempted_mm=0, completed_mm=0, sample_count=47))
        self.assertEqual(len(samples), 32)
        self.assertTrue(all(s["e"] == 0 and s["phase"] == "warmup" for s in samples))
        self.assertEqual((samples[-2]["buffer"], samples[-2]["temperature"], samples[-2]["target"]), (1, 127., 260.))
        fault = samples[-1]
        self.assertEqual(set(fault), {"t", "e", "phase", "wheel", "low", "high", "span_mm"})
        self.assertEqual(fault["wheel"], fault["low"])
        self.assertAlmostEqual(fault["high"], rig.anchor + .0017)
        self.assertAlmostEqual(fault["span_mm"], .0034)
        self.assertGreater(fault["t"], samples[-2]["t"])
        capture.clear()
        fault.clear()
        self.assertEqual(rig.load.status()["capture"]["sample_count"], 47)
        self.assertIn("wheel", rig.load.status()["capture_samples"][-1])

    def test_preheat_is_distinct_from_warmup_and_incomplete_command(self):
        rig = Capture()
        rig.offsets = {1: .01}
        with self.assertRaises(CfsError):
            rig.capture()
        self.assertEqual(rig.load.status()["capture"]["phase"], "preheat")
        self.assertEqual((rig.steps, rig.heat_reads, rig.target), (0, 0, 0.))

        def fail(*args):
            raise CfsError("failed extrusion")

        rig = Capture()
        rig.temperature = 260.
        rig.execute = fail
        with self.assertRaisesRegex(CfsError, "failed extrusion"):
            rig.capture()
        capture = rig.load.status()["capture"]
        self.assertEqual((capture["phase"], capture["attempted_mm"], capture["completed_mm"]), ("grip", 1, 0))
        self.assertEqual((rig.load.grip, rig.target), ({}, 0.))

    def test_normal_grip_preserves_original_schema_and_resets_for_nozzle_warmup(self):
        rig = Capture()
        rig.temperature = 260.
        rig.capture()
        old_grip = dict(extruded_mm=1, temperature=260., neutral=True, wheel_span=0.)
        first = rig.load.status()
        self.assertEqual((first["grip"], first["grip_samples"]), (old_grip, []))
        self.assertEqual(first["capture_samples"][-1]["e"], 1)
        rig.load.previous_e, rig.load.start_buffer, rig.load.anchor = 26, 0, rig.anchor
        rig.offsets = {rig.wheel_reads + 8: .004}
        with self.assertRaisesRegex(CfsError, "wheel changed"):
            rig.capture(nozzle=object())
        status = rig.load.status()
        capture = status["capture"]
        self.assertEqual((capture["kind"], capture["phase"], capture["prior_e_mm"]), ("nozzle", "warmup", 27))
        self.assertEqual((capture["attempted_mm"], capture["completed_mm"], capture["sample_count"]), (0, 0, 8))
        self.assertTrue(all(sample["e"] == 0 for sample in status["capture_samples"]))
        self.assertEqual((status["grip"], status["grip_samples"]), (old_grip, []))

    def test_neutral_draw_reports_local_and_cumulative_e_separately(self):
        rig = Grip(at=1)
        rig.load.cycle.update(partial_grip_mm=3, prior_draw_mm=7)
        rig.run()
        status = rig.load.status()
        capture = status["capture"]
        self.assertEqual((capture["kind"], capture["prior_e_mm"], capture["completed_mm"]), ("neutral_grip", 7, 1))
        self.assertEqual(status["capture_samples"][-1]["e"], 1)
        self.assertEqual((status["grip"]["extruded_mm"], status["grip_samples"][-1]["e"]), (8, 8))
        self.assertEqual(set(status["grip_samples"][-1]), {"t", "e", "wheel", "low", "high", "buffer", "temperature"})

    def test_nonfinite_heat_during_neutral_grip_keeps_both_histories_json_safe(self):
        rig = Grip()
        rig.get_temp = lambda now: (float("inf") if rig.steps else 260., rig.target)
        with self.assertRaisesRegex(CfsError, "temperature left"):
            rig.run()
        status = json.loads(json.dumps(rig.load.status(), allow_nan=False))
        for key in ("capture_samples", "grip_samples"):
            self.assertIsNone(status[key][-1]["temperature"])
        self.assertEqual((rig.steps, rig.target), (1, 0.))

    def test_nonfinite_heat_still_stops_and_diagnostics_are_json_safe(self):
        rig = Capture()
        rig.temperature = float("nan")
        with self.assertRaisesRegex(CfsError, "Unexpected hotend temperature"):
            rig.capture()
        status = json.loads(json.dumps(rig.load.status(), allow_nan=False))
        self.assertIsNone(status["capture_samples"][-1]["temperature"])
        self.assertEqual((rig.steps, rig.target), (0, 0.))
