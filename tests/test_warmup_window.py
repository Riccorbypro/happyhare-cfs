# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic encoder traces during the heater ramp, before any commanded E."""

import unittest

from klippy.extras.cfs_happy_hare.protocol import CfsError
from test_capture_diagnostics import Capture


class Warmup(Capture):
    def __init__(self, offsets):
        super().__init__()
        self.load.compressed_warmup = True
        self.ramp = offsets
        self.times = []
        self.gap = None
        self.per_step = 0.

    def wheel_position(self):
        if self.target:
            if self.load.capture["phase"] == "warmup":
                # A 260 ms cadence puts the fifth sample just beyond one
                # second. The preceding sample must still bracket the window.
                if self.times:
                    interval = .36 if len(self.times) == self.gap else .26
                    self.clock.sleep(max(0., self.times[-1] + interval - self.clock.now()))
                self.times.append(self.clock.now())
                if len(self.times) >= len(self.ramp):
                    self.temperature = 260.
            offset = self.ramp[min(len(self.times), len(self.ramp)) - 1]
            self.offsets[self.wheel_reads + 1] = offset + self.per_step * self.steps
        return super().wheel_position()


class WarmupWindowTests(unittest.TestCase):
    def stopped(self, rig, *, steps=0, **options):
        with self.assertRaises(CfsError):
            rig.capture(**options)
        self.assertEqual((rig.steps, rig.target), (steps, 0.))
        self.assertFalse(rig.load.heating)
        self.assertFalse(rig.load.grip.get("neutral"))

    def test_only_opted_in_compressed_ramp_accepts_slow_recoil(self):
        ramp = [.00025 * i for i in range(40)]  # +.00975 mm, more than 32 samples
        rig = Warmup(ramp)
        rig.capture()
        self.assertEqual((rig.steps, rig.target), (1, 0.))
        self.assertTrue(rig.load.grip["neutral"])
        self.assertLessEqual(rig.load.grip["wheel_span"], .003)
        self.assertGreaterEqual(rig.times[-1] - rig.times[len(ramp) - 1], 3.)

        for kind in ("legacy", "neutral", "nozzle"):
            with self.subTest(kind=kind):
                rig = Warmup(ramp)
                options = {}
                if kind == "legacy":
                    rig.load.compressed_warmup = False
                else:
                    rig.buffer_state = lambda: 0
                    if kind == "neutral":
                        options["neutral_grip"] = True
                    else:
                        rig.load.start_buffer, rig.load.anchor = 0, rig.anchor
                        options["nozzle"] = object()
                self.stopped(rig, **options)
                self.assertGreater(len(rig.times), 1)
                self.assertLess(len(rig.times), len(ramp))

    def test_cold_preheat_never_uses_the_warmup_allowance(self):
        rig = Warmup([0.])
        rig.offsets = {i: .00065 * (i - 1) for i in range(1, 7)}
        self.stopped(rig)
        self.assertEqual((rig.wheel_reads, rig.times), (6, []))

    def test_prior_extrusion_does_not_get_a_fresh_allowance(self):
        for history in ("partial", "grip", "nozzle"):
            with self.subTest(history=history):
                rig = Warmup([.0004 * i for i in range(9)])
                if history == "partial":
                    rig.load.cycle["partial_grip_mm"] = 3
                elif history == "grip":
                    rig.load.grip["extruded_mm"] = 1
                else:
                    rig.load.previous_e = 26
                self.stopped(rig)
                self.assertEqual(len(rig.times), 9)

    def test_sudden_jump_stops_at_the_wheel_before_another_read(self):
        for jump in (.0031, -.0031):
            with self.subTest(jump=jump):
                rig = Warmup([0., jump])
                self.stopped(rig)
                self.assertEqual((len(rig.times), rig.heat_reads, rig.reads[-1]), (2, 1, "wheel"))

    def test_one_second_span_includes_the_bracketing_sample(self):
        rig = Warmup([0., .0008, .0016, .0024, .0032])
        self.stopped(rig)
        self.assertEqual(len(rig.times), 5)
        self.assertGreater(rig.times[-1] - rig.times[0], 1.)
        self.assertLess(rig.times[-1] - rig.times[1], 1.)

    def test_cumulative_limit_survives_eviction_from_recent_history(self):
        rig = Warmup([.00026 * i for i in range(40)])
        self.stopped(rig)
        self.assertEqual(len(rig.times), 40)  # .01014 mm

    def test_forward_is_bounded_from_the_peak_even_above_the_anchor(self):
        rig = Warmup([.0005 * i for i in range(11)] + [.005 - .0004 * i for i in range(1, 9)])
        self.stopped(rig)
        self.assertEqual(len(rig.times), 19)  # +.005 to +.0018 mm

    def test_late_sample_locks_out_grip_even_with_no_drift(self):
        rig = Warmup([0.] * 10)
        rig.gap = 5
        self.stopped(rig)
        self.assertEqual(len(rig.times), 6)

    def test_last_hot_window_stays_in_the_grip_band(self):
        # Hot at the first reading. The shift at 2.6 s falls inside the
        # last second of the three-second hold, before the first E step.
        rig = Warmup([0.] * 10 + [.0018])
        rig.temperature = 260.
        rig.per_step = .0018
        self.stopped(rig, steps=1)

    def test_active_grip_keeps_a_single_strict_band_across_steps(self):
        rig = Warmup([0.])
        rig.per_step = .0017
        rig.buffer_state = lambda: int(rig.steps < 2)
        self.stopped(rig, steps=2)
