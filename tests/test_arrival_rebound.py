# SPDX-License-Identifier: GPL-3.0-only
"""Replay slot 3's interrupted arrival with a synthetic, read-only continuation."""

from dataclasses import replace
from struct import pack
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.arrival_trial import (
    SettlingLimits, _ArrivalTrace, _EncoderArrivalUnit, _TrialDriver,
)
from klippy.extras.cfs_happy_hare.driver import Command, WireProfile
from klippy.extras.cfs_happy_hare.protocol import CfsError, ReplyTimeout
from sim import SimClock


# Johnny's PC14-relative wheel replies through the final recorded sample.
RECORDED = (
    (.105263, -267.1751099), (.215605, -267.3399353), (.324270, -267.3281250),
    (.431652, -267.3233948), (.543608, -267.3210144), (.650735, -267.3186646),
    (.758277, -267.3178711), (.865473, -267.3162842), (.972814, -267.3154907),
    (1.080309, -267.3147278), (1.186967, -267.3147278), (1.294431, -267.3139343),
    (1.401049, -267.3139343), (1.508018, -267.3131409), (1.615396, -267.3131409),
    (1.723210, -267.3123474), (1.831023, -267.3123474), (1.938260, -267.3123474),
    (2.048668, -267.3115540), (2.155713, -267.3115540), (2.262750, -267.3115540),
    (2.373980, -267.3107605), (2.483148, -267.3107605),
)
# Only the stationary endpoint was measured separately. All intervening
# samples and sensor latencies other than the last buffer reply are synthetic.
SYNTHETIC = tuple((2.483148 + .108*i, -267.3099670) for i in range(1, 18))
BASE = SettlingLimits(.003, 2.5, 24.1)


class Replay:
    """Enforce each request's deadline, including the real 2.500266 s buffer reply."""
    def __init__(self, *, samples=RECORDED + SYNTHETIC, fault=None):
        self.samples = iter(samples)
        self.fault = fault
        self.clock = SimClock()
        self.clock.wait_until = lambda at: self.clock.sleep(max(0., at-self.clock.now()))
        self.trace = _ArrivalTrace(self.clock)
        self.trace.record("stage5_reply", at=-.018811, position_mm=-249.44884)
        self.sent = []
        self.edges = [(0., True)]

    def run(self, extra=1.5):
        driver = _TrialDriver(self, WireProfile(.35, 6., (0, 0, 0, 0, 0)), self.trace)
        switch = SimpleNamespace(level=True, edges_after=lambda _: self.edges)
        unit = _EncoderArrivalUnit(driver, SimpleNamespace(filament=switch, execute=None), None, None)
        unit.settling_limits = replace(BASE, rebound_seconds=extra)
        unit._finish_feed(2, 0)
        return unit.settling_report

    def request(self, command, data, timeout):
        now = self.clock.now()
        self.sent.append((command, data))
        if command == Command.FEED and data == bytes((4, 6, 0)) and len(self.sent) == 1:
            at, result = .09878, b"bad" if self.fault == "ack" else b""
        elif command == Command.MEASURING_WHEEL:
            at, position = next(self.samples)
            result = pack(">f", position)
            if at > 2.5 and self.fault == "pc14":
                self.edges.extend(((now, False), (at, True)))
        elif command == Command.FILAMENT_SENSORS and data == bytes((1,)):
            at = now + .003
            result = bytes((5 if self.fault == "hub" and now > 2.5 else 4,))
        elif command == Command.BUFFER_STATE:
            at = 2.500266 if abs(now - 2.486148) < .000001 else now + .004
            lost = (self.fault == "compression" and now > 2.5) or (self.fault == "early" and now < .2)
            result = bytes((0 if lost else 1,))
        else:
            raise AssertionError("Unexpected write")
        if at < now:
            raise AssertionError("Replay would reverse time")
        if at >= now + timeout:
            self.clock.sleep(timeout)
            raise ReplyTimeout("Read exceeded its transport deadline")
        self.clock.sleep(at - now)
        return result


class ArrivalReboundTests(unittest.TestCase):
    def test_recorded_crossing_requires_opt_in_and_fresh_quiet_samples(self):
        strict = Replay()
        with self.assertRaises(ReplyTimeout):
            strict.run(0.)
        self.assertEqual(strict.clock.now(), 2.5)
        self.assertEqual(strict.sent[-1][0], Command.BUFFER_STATE)
        replay = Replay()
        result = replay.run()
        self.assertGreater(replay.clock.now(), 2.5)
        self.assertLess(replay.clock.now(), 4.)
        self.assertGreaterEqual(result["wheel_settled_seconds"], 1.)
        self.assertLessEqual(result["settled_span_mm"], .003)
        self.assertLess(result["wheel_span_mm"], 24.1)
        self.assertFalse(result["hub_idle_confirmed"])
        self.assertEqual(sum(command == Command.FEED for command, _ in replay.sent), 1)
        self.assertAlmostEqual(result["rebound_seconds"], replay.clock.now()-2.5)

    def test_slow_poll_can_cross_the_boundary_but_never_the_gap_limit(self):
        # Synthetic sparse polls. Neither individual gap exceeds .35 s.
        # The last complete poll before the 2.500266 buffer reply is at 2.14 s.
        samples = RECORDED[:18] + ((2.14, -267.311554), RECORDED[-1]) + SYNTHETIC
        replay = Replay(samples=samples)
        self.assertGreater(replay.run()["rebound_seconds"], 0.)

    def test_bounded_configuration_and_deadline(self):
        self.assertEqual(BASE.rebound_seconds, 0.)
        for extra in (-.001, 1.501, float("nan"), float("inf")):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                replace(BASE, rebound_seconds=extra)
        replay = Replay()
        with self.assertRaises(CfsError):
            replay.run(.05)
        self.assertLessEqual(replay.clock.now(), 2.55)

    def test_no_extension_for_late_advance_or_large_recoil(self):
        for fault in ("advance", "recoil"):
            with self.subTest(fault=fault):
                trace = [(t, p - (.08 if fault == "recoil" and t < .3 else 0.)
                          - (.002*i if fault == "advance" and t > 1.6 else 0.))
                         for i, (t, p) in enumerate(RECORDED)]
                replay = Replay(samples=trace)
                with self.assertRaises(CfsError):
                    replay.run()
                self.assertLessEqual(replay.clock.now(), 2.5)

    def test_rebound_rejects_drift_both_ways_gap_and_travel_cap(self):
        for fault, message in (("advance", "advance"), ("creep", "recoil"), ("gap", "deadline"),
                               ("travel", "travel cap")):
            with self.subTest(fault=fault):
                offset = {"advance": -.002, "creep": .002, "travel": -10., "gap": 0.}[fault]
                # Start a simulated advance before the quiet second could complete.
                prefix = RECORDED[:-3] if fault == "advance" else RECORDED
                synthetic = tuple((prefix[-1][0] + .108*i + (.36 if fault == "gap" else 0.),
                                   prefix[-1][1] + i*offset) for i in range(1, 10))
                replay = Replay(samples=prefix + synthetic)
                with self.assertRaisesRegex(CfsError, message):
                    replay.run()
                self.assertLessEqual(replay.clock.now(), 2.483148+.35)

    def test_no_extension_without_valid_reply_route_and_continuous_presence(self):
        for fault in ("ack", "early", "compression", "pc14", "hub"):
            with self.subTest(fault=fault):
                replay = Replay(fault=fault)
                with self.assertRaises(CfsError):
                    replay.run()
                if fault in ("ack", "early"):
                    self.assertLessEqual(replay.clock.now(), 2.5)
                else:
                    self.assertGreater(replay.clock.now(), 2.5)
