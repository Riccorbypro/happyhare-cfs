# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic post-START wheel traces. No transport or motion controller."""

from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.protocol import CfsError
from klippy.extras.cfs_happy_hare.roundtrip import _settle


class SettlingTests(unittest.TestCase):
    def setUp(self):
        self.reset()

    def reset(self):
        self.t = 0.
        self.index = 0
        self.change = {}
        self.box_mode = 0
        self.hub, self.inlets, self.buffer = 4, 15, 2
        self.pc14 = True
        self.delay = {}
        self.readings = [10.]
        self.owner = SimpleNamespace(clock=SimpleNamespace(now=lambda: self.t, sleep=self.sleep),
                                     cycle={}, expected_inlets=15, _active=self.active)

    def sleep(self, seconds):
        self.t += seconds

    def active(self):
        if not self.pc14:
            raise CfsError("PC14 lost")

    # These are the only permitted driver methods during observation.
    def mode(self, expected):
        self.assertEqual(expected, 0)
        if self.box_mode != expected:
            raise CfsError("Unexpected mode")

    def connection_mask(self):
        return self.hub

    def inlet_mask(self):
        return self.inlets

    def buffer_state(self):
        return self.buffer

    def wheel_position(self):
        self.sleep(self.delay.get(self.index, 0.))
        self.index += 1
        if self.index == 2:
            for name, value in self.change.items():
                setattr(self, name, value)
        return -131. + self.readings[min(self.index, len(self.readings))-1]

    def settle(self):
        return _settle(self.owner, self, 4, (2,), pull_from=-131.)

    def test_early_relaxation_needs_a_new_full_stationary_second(self):
        self.readings = [11., 10.65, 10.42, 10.4, 10.401, 10.399]
        self.assertAlmostEqual(self.settle(), -120.601)
        self.assertGreaterEqual(self.t, 1.3)
        report = self.owner.cycle["start_settle"]
        self.assertAlmostEqual(report["relaxation_mm"], .601)
        self.assertLessEqual(report["span_mm"], .003)
        self.assertGreaterEqual(report["quiet_seconds"], 1.)

    def test_bad_signed_travel_or_excess_motion_cannot_recover(self):
        cases = (([-1., 10.], "signed"), ([.99, 10.], "signed"),
                 ([31.9, 32.01, 31.9], "signed"), ([10., 9.6, 8.99], "relaxation"),
                 ([10., 10.26], "continued reverse"), ([10., 9.45, 9.71], "continued reverse"),
                 ([10. - .01*i for i in range(12)] + [9.55], "late"))
        for trace, fault in cases:
            with self.subTest(fault=fault, trace=trace):
                self.reset()
                self.readings = trace
                with self.assertRaisesRegex(CfsError, fault):
                    self.settle()

    def test_first_or_later_slow_read_is_a_gap_not_relaxation(self):
        for index in (0, 2):
            with self.subTest(index=index):
                self.reset()
                self.delay[index] = .36
                with self.assertRaisesRegex(CfsError, "sample gap"):
                    self.settle()
                self.assertGreater(self.owner.cycle["start_settle"]["max_gap_seconds"], .35)

    def test_no_stationary_window_on_creep(self):
        self.readings = [10. - .001*i for i in range(150)]
        with self.assertRaisesRegex(CfsError, "stationary"):
            self.settle()
        self.assertEqual(self.t, 12.)

    def test_sensor_requirements_hold_during_relaxation(self):
        for field, value, error in (("pc14", False, "PC14"), ("hub", 0, "hub"), ("inlets", 11, "inlet"),
                                    ("buffer", 0, "buffer"), ("box_mode", 2, "mode")):
            with self.subTest(field=field):
                self.reset()
                self.readings = [10., 9.7]
                self.change = {field: value}
                with self.assertRaisesRegex(CfsError, error):
                    self.settle()
                self.assertEqual(self.index, 2)

    def test_finish_does_not_borrow_start_relaxation(self):
        self.hub, self.buffer = 0, 0
        self.readings = [1020., 1019.6]
        with self.assertRaisesRegex(CfsError, "FINISH"):
            _settle(self.owner, self, 0, (0, 2))
