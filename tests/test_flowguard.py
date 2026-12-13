# SPDX-License-Identifier: GPL-3.0-only
"""CFS burst evidence, historical extrusion demand and offline print traces."""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.flowguard import FlowGuard, PrintStream, RefillWatch
from klippy.extras.cfs_happy_hare.protocol import CfsError


class FlowGuardTests(unittest.TestCase):
    def test_initial_refill_tracks_the_measured_grip_draw(self):
        for distance, accepted in ((23.77, True), (16.5, True), (29.5, True), (15.5, False), (30.5, False)):
            with self.subTest(distance=distance):
                watch = RefillWatch({}, 2, fresh_load=True, initial_draw=23.)
                watch.observe(dict(t=0., e=0, buffer=2, forward_mm=0.))
                watch.observe(dict(t=.2, e=0, buffer=0, forward_mm=distance / 2.))
                watch.observe(dict(t=.4, e=0, buffer=1, forward_mm=distance))
                sample = dict(t=1., e=0, buffer=1, forward_mm=distance)
                if accepted:
                    self.assertTrue(watch.observe(sample))
                    self.assertEqual(watch.report["refill_count"], 1)
                else:
                    with self.assertRaisesRegex(CfsError, "23 mm grip draw"):
                        watch.observe(sample)
                    self.assertEqual(watch.report["refill_count"], 0)

    def test_neutral_refill_counts_only_stationary_bounded_springback(self):
        for fault in ("none", "strict", "tension", "forward", "reverse", "extruder"):
            with self.subTest(fault=fault):
                watch = RefillWatch({}, 0, fresh_load=True, neutral_settle=fault != "strict")
                def read(t, e, state, wheel):
                    return watch.observe(dict(t=t, e=e, buffer=state, forward_mm=wheel))
                read(0., 0, 0, 0.)
                self.assertFalse(read(12., 24, 1, 23.8))
                if fault == "none":
                    self.assertFalse(read(12.1, 24, 0, 23.76))
                    self.assertTrue(read(12.6, 24, 0, 23.75))
                    self.assertEqual(watch.report["refill_count"], 1)
                else:
                    with self.assertRaises(CfsError):
                        read(12.1, 25 if fault == "extruder" else 24, 2 if fault == "tension" else 0,
                             23.9 if fault == "forward" else 23.5 if fault == "reverse" else 23.76)
                    self.assertEqual(watch.report["refill_count"], 0)

    def test_measured_prime_does_not_false_trigger(self):
        path = Path(__file__).parent / "fixtures/k1_max_prime_observations.json"
        points = json.loads(path.read_text(encoding="utf-8"))["samples"]
        fg = FlowGuard(True)
        watch = RefillWatch({}, 2)
        with fg.monitor(watch):
            for t, e, state, forward in points:
                watch.observe(dict(t=t, e=e, buffer=state, forward_mm=forward))
                self.assertFalse(fg.status()["flowguard"]["trigger"])
        self.assertEqual([s["e"] for s in watch.report["refills"]], [0, 27, 55, 82])
        self.assertFalse(fg.active)

    def test_fault_attribution_needs_uninterrupted_tension_and_no_burst(self):
        for code, mm, trigger in ((2, 0., "tangle"), (2, 26., "fault"), (0, 0., "fault"), (0, 26., "fault")):
            with self.subTest(code=code, mm=mm):
                fg = FlowGuard(True)
                watch = RefillWatch({}, 0, fresh_load=True)
                with self.assertRaises(CfsError), fg.monitor(watch):
                    watch.observe(dict(t=0., e=0, buffer=0, forward_mm=0.))
                    watch.observe(dict(t=14., e=26, buffer=2, forward_mm=0.))
                    for i in range(1, 21):
                        watch.observe(dict(t=14.+i*.1, e=26, buffer=code, forward_mm=mm))
                meter = fg.status()["flowguard"]
                self.assertEqual(meter["trigger"], trigger)
                self.assertEqual(meter["level"], -1. if trigger == "tangle" else 0.)
                self.assertFalse(meter["active"])
                with self.assertRaises(CfsError):
                    fg.configure(False)
                with self.assertRaises(CfsError):
                    watch.observe(dict(t=18., e=26, buffer=1, forward_mm=26.))
                self.assertEqual(fg.status()["flowguard"], meter)

    def test_invalid_samples_and_reversed_purge(self):
        for update in (dict(e=float("inf")), dict(buffer=True), dict(t=0.), dict(e=-1.),
                       dict(forward_mm=float("nan")), dict(buffer=3)):
            with self.subTest(update=update):
                watch = RefillWatch({}, 0, fresh_load=True)
                point = dict(t=0., e=0, buffer=0, forward_mm=0.)
                watch.observe(point)
                with self.assertRaises(CfsError):
                    watch.observe(dict(point, t=.05) | update)
                self.assertEqual(watch.trigger, "fault")

    def test_rebound_may_relax_but_cannot_advance_into_compression(self):
        watch = RefillWatch({}, 0, fresh_load=True)
        for t, e, state, mm in [(0., 0, 0, 0.), (10., 20, 0, 0.),
                                (14., 27, 1, 27.), (14.6, 27, 1, 26.95)]:
            watch.observe(dict(t=t, e=e, buffer=state, forward_mm=mm))
        self.assertTrue(watch.observe(dict(t=15., e=28, buffer=1, forward_mm=26.94)))
        with self.assertRaisesRegex(CfsError, "continued to advance"):
            watch.observe(dict(t=16., e=29, buffer=1, forward_mm=26.98))

    def test_purge_rebound_is_bounded_after_compression_with_e_held(self):
        for case in ("settle", "before_compression", "excessive", "short_refill", "advance", "extrusion"):
            with self.subTest(case=case):
                watch = RefillWatch({}, 0, fresh_load=True)
                self.assertTrue(watch.observe(dict(t=0., e=0, buffer=0, forward_mm=0.)))
                self.assertFalse(watch.observe(dict(t=10., e=24, buffer=0, forward_mm=15.5)))
                if case == "before_compression":
                    with self.assertRaisesRegex(CfsError, "wheel travel"):
                        watch.observe(dict(t=10.1, e=24, buffer=0, forward_mm=15.19))
                    continue
                self.assertFalse(watch.observe(dict(t=10.1, e=24, buffer=1, forward_mm=24.08)))
                if case == "settle":
                    self.assertFalse(watch.observe(dict(t=10.3, e=24, buffer=1, forward_mm=23.809)))
                    self.assertTrue(watch.observe(dict(t=10.7, e=24, buffer=1, forward_mm=23.70)))
                    self.assertEqual(watch.report["refill_count"], 1)
                    self.assertAlmostEqual(watch.report["refills"][0]["peak_mm"], 24.08)
                    self.assertTrue(watch.observe(dict(t=12., e=26, buffer=0, forward_mm=23.68)))
                elif case == "short_refill":
                    self.assertFalse(watch.observe(dict(t=10.3, e=24, buffer=1, forward_mm=14.28)))
                    with self.assertRaisesRegex(CfsError, "Unexpected refill distance"):
                        watch.observe(dict(t=10.7, e=24, buffer=1, forward_mm=14.28))
                    self.assertEqual(watch.report["refill_count"], 0)
                else:
                    wheel, e = {"excessive": (14.07, 24), "advance": (24.09, 24), "extrusion": (23.80, 25)}[case]
                    with self.assertRaises(CfsError):
                        watch.observe(dict(t=10.3, e=e, buffer=1, forward_mm=wheel))
                    self.assertEqual(watch.report["refill_count"], 0)


class StreamTests(unittest.TestCase):
    def source(self, gate=2, *, initial_draw=0., first_buffer=0, first_started=.07):
        self.tick, self.e, self.changed = 0, 0., False
        self.gate = gate
        self.queue = object()
        self.mcu = SimpleNamespace(estimated_print_time=lambda now: now+100.)
        self.sensor = SimpleNamespace(level=True, checkpoint=lambda: 42, edges_after=lambda n: self.changed)
        self.stepper = SimpleNamespace(get_trapq=lambda: self.queue)

        def history(stamp):
            self.assertAlmostEqual(stamp, 100.+self.tick*.1)
            return 94.75 + self.e

        self.extruder = SimpleNamespace(extruder_stepper=SimpleNamespace(stepper=self.stepper),
                                        get_trapq=lambda: self.queue, find_past_position=history)
        self.head = SimpleNamespace(get_extruder=lambda: self.extruder)
        self.watch = PrintStream(gate, 15, self.head, self.mcu, self.sensor, initial_draw=initial_draw)
        self.sample(0., first_buffer, 0., started=first_started)

    def sample(self, e, state, forward, **overrides):
        self.e = e
        self.tick += 1
        now = self.tick*.1
        sample = dict(started=now-.03, mode=2, hub=1 << self.gate, inlets=15,
                      buffer=state, wheel=300.-forward)
        self.watch.sample(now, **(sample | overrides))

    def test_four_gates_burst_retraction_unretraction_and_bounded_history(self):
        for gate in range(4):
            self.source(gate)
            for cycle in range(40):
                base = 27.*cycle
                for i in range(1, 27):
                    self.sample(base+i, 0, base)
                self.sample(base+24, 0, base)
                self.sample(base+26, 0, base)
                self.assertEqual(self.watch.draw, 26.)
                self.sample(base+27, 2, base)
                self.sample(base+27, 0, base+12)
                for i in range(8):
                    self.sample(base+27, 1, base+27.2 if not i else base+27)
            self.assertEqual(self.watch.report["refill_count"], 40)
            self.assertFalse(self.watch.report["refills"])
            self.assertFalse(self.watch.trigger)

    def test_uninterrupted_extrusion_during_bursts(self):
        self.source()
        for i in range(1, 27*5*8+1):
            e = i/5.
            count, rem = divmod(e, 27.)
            self.sample(e, int(count > 0 and rem < 2.), 27.*count)
        self.assertEqual(self.watch.report["refill_count"], 7)  # Eighth burst still settling
        self.assertEqual(self.watch.phase, "settling")
        self.assertEqual(self.watch.draw, 27.)
        self.assertFalse(self.watch.trigger)

    def test_handoff_keeps_unspent_draw_during_retract_and_continuous_refill(self):
        # Last recorded prime ran 96 mm, with the final refill at 82 mm.
        self.source(initial_draw=14.)
        self.assertEqual(self.watch.draw, 14.)
        for i in range(1, 61):
            self.sample(i*.2, 0, 0.)
        for e in (11.4, 10.8, 11.5, 12.):
            self.sample(e, 0, 0.)
            self.assertEqual(self.watch.draw, 26.)
        self.sample(12.2, 2, .01)
        self.sample(12.4, 0, 10.)
        self.sample(12.6, 0, 20.)
        self.sample(12.8, 1, 26.5)
        for i in range(1, 8):
            self.sample(12.8 + i*.2, 1, 26.5 - .02*i)
        self.assertEqual(self.watch.report["refill_count"], 1)
        self.assertAlmostEqual(self.watch.draw, 1.4)
        self.sample(13.4, 0, 26.36)
        self.sample(14.2, 0, 26.36)
        self.assertAlmostEqual(self.watch.draw, 1.4)
        self.sample(14.6, 0, 26.36)
        self.assertAlmostEqual(self.watch.draw, 1.8)

    def test_handoff_without_a_fresh_neutral_baseline_or_draw_budget_is_rejected(self):
        for initial in (-.01, 32., float("nan"), float("inf"), True, None, "14"):
            with self.subTest(initial=initial), self.assertRaises(CfsError):
                self.source(initial_draw=initial)
        for state in (1, 2):
            with self.subTest(buffer=state), self.assertRaises(CfsError):
                self.source(initial_draw=14., first_buffer=state)
        self.source(initial_draw=14.)
        self.sample(18., 0, 0.)
        self.assertEqual(self.watch.phase, "refill")
        with self.assertRaisesRegex(CfsError, "32 mm"):
            self.sample(18.01, 0, 0.)

    def test_handoff_keeps_a_measured_draw_separate_from_the_fixed_tension_probe(self):
        self.source(initial_draw=12.5)
        for i in range(1, 34):
            self.sample(i*.5, 0, 0.)
        # This replaces a 29 mm draw, not the historical stopped 26 mm test.
        for i in range(7):
            self.sample(16.5 + i*.1, 1, 29.)
        self.assertEqual(self.watch.report["refill_count"], 1)
        self.assertAlmostEqual(self.watch.draw, .6)

    def test_per_cycle_tolerance_cannot_accumulate(self):
        for error in (-4.5, 4.5):
            with self.subTest(error=error):
                self.source()
                for i in range(8):
                    self.sample(27., 1, 27.+error)
                self.sample(28., 0, 27.+error)
                self.assertEqual(self.watch.report["refill_count"], 1)
                with self.assertRaises(CfsError):
                    self.sample(54., 1, 54.+2*error)
                self.assertEqual(self.watch.report["refill_count"], 1)
                self.assertEqual(self.watch.trigger, "fault")

    def test_no_credit_for_missed_or_abbreviated_compression(self):
        for hold in (0, 1, 6):
            with self.subTest(hold=hold):
                self.source()
                for _ in range(hold):
                    self.sample(27., 1, 27.)
                # Even six polls only span 0.47 s of guaranteed evidence.
                self.assertEqual(self.watch.report["refill_count"], 0)
                with self.assertRaises(CfsError):
                    for _ in range(20):
                        self.sample(27., 0, 27.)
                self.assertEqual(self.watch.trigger, "fault")

    def test_compression_detects_readvance_after_rebound_and_draw_before_dwell(self):
        for problem in ("rebound", "retraction", "stuck"):
            with self.subTest(problem=problem):
                self.source()
                self.sample(26., 1, 26.)
                self.sample(26., 1, 25.85)
                with self.assertRaises(CfsError):
                    if problem == "rebound":
                        self.sample(26., 1, 25.9)
                    elif problem == "retraction":
                        self.sample(20., 1, 25.85)
                    else:
                        self.sample(31.1, 1, 25.85)
                self.assertEqual(self.watch.trigger, "clog" if problem == "stuck" else "fault")
                self.assertEqual(self.watch.report["refill_count"], 0)

    def test_sensor_age_and_history_failures_latch_even_outside_monitor(self):
        for failure in ("windows", "edge", "missing", "mcu", "history", "motor"):
            with self.subTest(failure=failure):
                # First transaction 0.30 s, next 0.03 s. Finishes are only
                # 0.1 s apart but individual route snapshots can be 0.4 s apart.
                self.source(first_started=-.2 if failure == "windows" else .07)

                def unavailable(*args):
                    raise CfsError("No more switch history")

                if failure == "edge":
                    self.sensor.edges_after = unavailable
                elif failure == "missing":
                    self.sensor.edges_after = lambda n: None
                elif failure == "mcu":
                    self.mcu.estimated_print_time = unavailable
                elif failure == "history":
                    def failed_stepper(stamp):
                        raise RuntimeError("Stepper disconnected")
                    self.extruder.find_past_position = failed_stepper
                elif failure == "motor":
                    self.extruder.extruder_stepper.stepper = SimpleNamespace(get_trapq=lambda: self.queue)
                with self.assertRaises(CfsError):
                    self.sample(5., 0, 0.)
                self.assertEqual(self.watch.trigger, "fault")
                reason = self.watch.reason
                with self.assertRaises(CfsError):
                    self.sample(5., 0, 0.)
                self.assertEqual(self.watch.reason, reason)

    def test_increasing_but_stale_mcu_history_does_not_mask_a_stall(self):
        self.source()
        self.mcu.estimated_print_time = lambda now: 100.1 + (now-.1)*.1
        self.extruder.find_past_position = lambda stamp: 95.
        with self.assertRaisesRegex(CfsError, "stale MCU"):
            for _ in range(4):
                self.sample(.25, 2, 0.)
        self.assertEqual(self.watch.trigger, "fault")

    def test_stalled_tension_gives_negative_level_and_latches(self):
        self.source()
        self.sample(26., 2, 0.)
        self.sample(26., 2, 0.)
        self.assertLess(self.watch.level, 0.)
        with self.assertRaisesRegex(CfsError, "tangle"):
            for _ in range(20):
                self.sample(26., 2, 0.)
        self.assertEqual(self.watch.max_tangle, -1.)

    def test_stale_stream_route_or_queue_loss_is_never_a_tangle(self):
        for failure in ("queue", "stepper", "switch", "edge", "time", "gap", "stale", "backward",
                        "wrong_hub", "wrong_mode", "tail", "wheel"):
            with self.subTest(failure=failure):
                self.source()
                extras = {"wrong_mode": dict(mode=0), "wrong_hub": dict(hub=5), "tail": dict(inlets=11),
                          "wheel": dict(wheel=float("nan")), "stale": dict(started=-.2)}
                if failure == "queue":
                    self.stepper.get_trapq = lambda: object()
                elif failure == "stepper":
                    self.extruder.extruder_stepper = None
                elif failure == "switch":
                    self.sensor.level = False
                elif failure == "edge":
                    self.changed = True
                elif failure == "time":
                    self.mcu.estimated_print_time = lambda now: float("nan")
                elif failure == "gap":
                    self.tick += 4
                elif failure == "backward":
                    self.mcu.estimated_print_time = lambda now: 99.
                with self.assertRaises(CfsError):
                    self.sample(12., 0, 0., **extras.get(failure, {}))
                self.assertEqual(self.watch.trigger, "fault")


if __name__ == "__main__":
    unittest.main()
