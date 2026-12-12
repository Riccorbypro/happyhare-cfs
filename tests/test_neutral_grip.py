# SPDX-License-Identifier: GPL-3.0-only
"""Exercise only the attended neutral-to-tension grip, with simulated E and heat."""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.load_operator import AttendedLoad, DRAW_LIMIT_MM, DRAW_SPAN_MM
from klippy.extras.cfs_happy_hare.protocol import CfsError
from klippy.extras.cfs_happy_hare.unit import Action, Extrusion
from sim import SimClock


class Grip:
    def __init__(self, *, at=3, delay=0., fault=None):
        self.at, self.delay, self.fault = at, delay, fault
        self.steps = self.tension_reads = self.target = 0
        self.clock = SimClock()
        self.last_step = 0.
        host = SimpleNamespace(_motion=None, pause_resume=SimpleNamespace(is_paused=False),
            cfs=SimpleNamespace(state="ready"), ttg_map=[0, 1, 2, 3],
            cfs_inputs={"cutter_pin": SimpleNamespace(level=False)},
            hardware=SimpleNamespace(clock=self.clock, layout=SimpleNamespace(k1_purge_bucket=True)),
            _slot3_trial=SimpleNamespace(_check_deadline=lambda: None))
        load = self.load = AttendedLoad(host)
        load.head = SimpleNamespace(get_extruder=lambda: SimpleNamespace(get_heater=lambda: self))
        load.inlets = 15
        load.checkpoint = 0
        load.result = {"wheel": -267.31}
        load.filament = SimpleNamespace(level=True, edges_after=lambda _: ())
        load._status = lambda name: {"print_stats": {"state": "standby"}, "heater_bed": {"target": 0},
                                     "toolhead": {"homed_axes": "xyz"}, "extruder": {"target": self.target}}[name]

    def mode(self, expected):
        if expected != 0 or (self.fault == "mode" and self.steps):
            raise CfsError("Expected IDLE")

    def connection_mask(self):
        return 5 if self.fault == "hub" and self.steps else 4

    def inlet_mask(self):
        return 15

    def wheel_position(self):
        return -267.30 if self.fault == "drift" and self.steps else -267.31

    def buffer_state(self):
        if self.fault == "initial":
            return 1
        if self.fault == "heating" and self.target:
            return 2
        if self.fault == "compression" and self.steps:
            return 1
        if self.steps >= self.at and self.clock.now()-self.last_step >= self.delay:
            self.tension_reads += 1
            if self.fault == "transient" and self.tension_reads > 1:
                return 0
            return 2
        return 0

    def set_temp(self, target):
        self.target = target

    def get_temp(self, now):
        return (250. if self.fault == "heat" and self.steps else 260.), self.target

    def execute(self, action, extrusion, deadline):
        if (action != Action.CAPTURE_FIRST or extrusion != Extrusion(1., 1.) or self.target != 260.
                or self.steps >= 26 or self.tension_reads):
            raise AssertionError("Unexpected or repeated extrusion")
        self.clock.sleep(1.)
        self.steps += 1
        self.last_step = self.clock.now()
        if self.fault == "pc14":
            self.load.filament.level = False

    def run(self, **options):
        self.load._capture(self, self, 200., neutral_grip=True, **options)
        return self.load.grip


class NeutralGripTests(unittest.TestCase):
    def test_measured_neutral_windows_and_demand_intervals(self):
        # Prior PRINT observations bound the experiment. They are not a
        # measurement of the idle shaft or of the interrupted grip itself.
        path = Path(__file__).parent / "fixtures/k1_max_prime_observations.json"
        samples = json.loads(path.read_text())["samples"]
        spans = []
        for start, end in ((2, 26), (29, 54), (57, 81)):
            points = [w for _, e, state, w in samples if start <= e <= end and state == 0]
            spans.append(round(max(points)-min(points), 6))
        self.assertEqual(spans, [.015770, .014198, .014984])
        self.assertLessEqual(max(spans), DRAW_SPAN_MM)
        bursts = [b[1] for a, b in zip(samples, samples[1:]) if b[1] and b[3]-a[3] > 1. and a[1] != b[1]]
        self.assertEqual(bursts, [27, 55, 82])
        self.assertEqual(max(b-a for a, b in zip([0]+bursts, bursts)), DRAW_LIMIT_MM)

    def test_draw_keeps_the_step_dwell_and_cumulative_limits_independent(self):
        for slope, fault in ((.00079, None), (.0031, "step"), (.00097, "span"), (-.0008, "reverse")):
            rig = Grip(at=18)
            rig.load.cycle.update(prior_draw_mm=7, partial_grip_mm=3)
            rig.wheel_position = lambda: -267.31 - slope * rig.steps
            with self.subTest(fault=fault):
                if fault:
                    with self.assertRaises(CfsError):
                        rig.run()
                    self.assertEqual(rig.steps, {"step": 1, "span": 17, "reverse": 4}[fault])
                else:
                    grip = rig.run()
                    self.assertAlmostEqual(grip["draw_span_mm"], .00079*18)
                    self.assertAlmostEqual(grip["wheel_span"], .00079)
                    self.assertEqual(grip["extruded_mm"], 25)
                    self.assertGreaterEqual(rig.clock.now(), 15. + 2.*18)
                self.assertEqual(rig.target, 0.)

    def test_drift_during_one_stationary_window_stops_before_next_step(self):
        rig = Grip(at=10)
        rig.load.cycle.update(prior_draw_mm=7, partial_grip_mm=3)
        rig.wheel_position = lambda: -267.31 - (.004*(rig.clock.now()-rig.last_step) if rig.steps else 0.)
        with self.assertRaisesRegex(CfsError, "wheel changed"):
            rig.run()
        self.assertEqual((rig.target, rig.steps), (0., 1))
        samples = rig.load.status()["grip_samples"]
        self.assertEqual((samples[0]["e"], samples[-1]["e"]), (7, 8))
        self.assertGreater(samples[-1]["high"] - samples[-1]["low"], .003)
        self.assertEqual(samples[-2]["buffer"], 0)
        self.assertNotIn("buffer", samples[-1])
        self.assertNotIn("temperature", samples[-1])
        samples[-1]["wheel"] = None
        self.assertIsNotNone(rig.load.status()["grip_samples"][-1]["wheel"])

    def test_tension_at_step_or_during_dwell_stops_any_next_step(self):
        for at, delay in ((1, 0.), (4, .1), (26, 2.85)):
            with self.subTest(at=at):
                rig = Grip(at=at, delay=delay)
                self.assertEqual(rig.run(), dict(neutral=False, neutral_to_tension=True, extruded_mm=at,
                                                 temperature=260., wheel_span=0.))
                self.assertEqual((rig.target, rig.steps, rig.tension_reads), (0., at, 6))

    def test_no_tension_has_a_hard_step_cap_and_bounded_dwell(self):
        rig = Grip(at=27)
        with self.assertRaisesRegex(CfsError, "26 mm"):
            rig.run()
        self.assertEqual((rig.target, rig.steps), (0., 26))
        self.assertAlmostEqual(rig.clock.now()-rig.last_step, 3.)
        self.assertFalse(rig.load.grip["neutral_to_tension"])

    def test_first_ramp_overshoot_resets_settle_before_any_gear_step(self):
        rig = Grip(at=1)
        def ramp(now):
            if now < 12.:
                self.assertEqual(rig.steps, 0)
            return (262.3 if 8. < now < 12. else 260.), rig.target
        rig.get_temp = ramp
        rig.run()
        self.assertGreaterEqual(rig.last_step, 28.)

    def test_partial_grip_debits_the_same_total_even_if_tension_never_arrives(self):
        rig = Grip(at=27)
        rig.load.cycle.update(partial_grip_mm=3)
        with self.assertRaisesRegex(CfsError, "26 mm"):
            rig.run()
        self.assertEqual((rig.steps, rig.load.grip["extruded_mm"], rig.target), (23, 26, 0.))
        rig = Grip(at=5)
        rig.load.cycle.update(partial_grip_mm=3)
        self.assertEqual(rig.run()["extruded_mm"], 8)
        self.assertEqual(rig.steps, 5)

    def test_faults_cannot_trigger_a_further_step(self):
        for fault in ("initial", "heating", "compression", "drift", "transient", "mode", "hub", "pc14", "heat"):
            with self.subTest(fault=fault):
                rig = Grip(at=1, fault=fault)
                with self.assertRaises(CfsError):
                    rig.run()
                self.assertEqual(rig.steps, 0 if fault in ("initial", "heating") else 1)
                self.assertEqual(rig.target, 0.)
                self.assertFalse(rig.load.grip.get("neutral_to_tension"))

    def test_requires_opt_in_and_separate_grip_with_a_checkpoint(self):
        rig = Grip()
        with self.assertRaises(CfsError):
            rig.load._capture(rig, rig, 200.)
        with self.assertRaises(CfsError):
            rig.run(nozzle=object())
        rig.load.checkpoint = None
        with self.assertRaises(CfsError):
            rig.run()
        self.assertEqual((rig.target, rig.steps), (0., 0))
