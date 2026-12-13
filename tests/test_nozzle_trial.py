# SPDX-License-Identifier: GPL-3.0-only
"""Check the nozzle supervisor's physical write boundary."""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.driver import Command
from klippy.extras.cfs_happy_hare.nozzle_trial import NozzleSerial, _RefillWatch, _idle_window
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, REQUEST
from klippy.extras.cfs_happy_hare.roundtrip import _UnloadSerial
from sim import SimClock


class GearedWireTests(unittest.TestCase):
    def test_retract_only_allows_the_reserved_gate_at_each_stage(self):
        for gate in range(4):
            sent = []
            port = SimpleNamespace(write=lambda data: sent.append(data) or len(data))
            hardware = SimpleNamespace(path="fixture", opener=lambda path: port)
            owner = SimpleNamespace(clock=None, gate=gate, pull=None, host=SimpleNamespace(hardware=hardware),
                                    _active=lambda: True)
            link = _UnloadSerial(owner)
            idle = Frame(1, REQUEST, Command.BOX_MODE, b"\x00\x01").encode()
            link.armed = True
            link.write(idle)
            expected = [idle]
            for stage in (0, 1):
                link.armed = True
                for mask in range(16):
                    if mask != 1 << gate:
                        with self.assertRaises(CfsError):
                            link.write(Frame(1, REQUEST, Command.RETRACT, bytes((mask, stage))).encode())
                expected.append(Frame(1, REQUEST, Command.RETRACT, bytes((1 << gate, stage))).encode())
                link.write(expected[-1])
                self.assertFalse(link.armed)
            self.assertEqual(sent, expected)

    def test_pull_record_transport_cannot_repeat_start_or_feed(self):
        sent = []
        def write(data):
            sent.append(data)
            return len(data)
        hardware = SimpleNamespace(path="fixture", opener=lambda path: SimpleNamespace(write=write))
        owner = SimpleNamespace(clock=None, gate=2, pull={}, host=SimpleNamespace(hardware=hardware), _active=lambda: True)
        port = _UnloadSerial(owner)
        idle = Frame(1, REQUEST, Command.BOX_MODE, b"\x00\x01").encode()
        start = Frame(1, REQUEST, Command.RETRACT, b"\x04\x00").encode()
        finish = Frame(1, REQUEST, Command.RETRACT, b"\x04\x01").encode()
        with self.assertRaises(CfsError):
            port.write(finish)
        port.armed = True
        for frame in (idle, start, Frame(1, REQUEST, Command.RETRACT, b"\x02\x01").encode(),
                      Frame(1, REQUEST, Command.FEED, b"\x04\x00\x00").encode()):
            with self.assertRaises(CfsError):
                port.write(frame)
        port.write(finish)
        port.armed = True
        with self.assertRaises(CfsError):
            port.write(finish)
        self.assertEqual(sent, [finish])


class RefillTests(unittest.TestCase):
    def setUp(self):
        self.report = {}
        self.watch = _RefillWatch(self.report)
        self.assertTrue(self.sample(0, 1, 0., 0.))
        self.assertTrue(self.sample(4, 0, .01, 2.))

    def sample(self, e, state, wheel, t):
        return self.watch.observe(dict(t=t, e=e, buffer=state, forward_mm=wheel))

    def test_replay_measured_slot3_prime(self):
        fixture = Path(__file__).parent / "fixtures" / "k1_max_prime_observations.json"
        recorded = json.loads(fixture.read_text(encoding="utf-8"))
        self.watch = _RefillWatch(self.report, 2)
        self.assertEqual(self.report["refill_count"], recorded["prior_refills"])
        last, permitted = 0, False
        for t, e, state, wheel in recorded["samples"]:
            if e != last:
                self.assertTrue(permitted, f"Observed next step at {e} mm without release")
                self.assertEqual(e - last, min(self.watch.next_step(last), 96 - last))
            permitted = self.sample(e, state, wheel, t)
            last = e
        self.assertTrue(permitted)
        self.assertEqual(last + recorded["prior_commanded_e_mm"], 150)
        self.assertEqual(self.report["refill_count"], 5)
        self.assertEqual([burst["e"] for burst in self.report["refills"]], [0, 27, 55, 82])

    def test_replay_measured_refill_with_rebound(self):
        # Rounded, relative encoder readings on the K1 Max. The extruder is held
        # during observation. Preceding draw is simulated for this next burst.
        points = [5.84068, 12.08120, 24.01728, 26.03621, 26.01018, 26.00229,
                  25.99677, 25.99362, 25.99046, 25.98810, 25.98573, 25.98415]
        complete = False
        for i, wheel in enumerate(points):
            state = [2, 0, 0][i] if i < 3 else 1
            if self.sample(26, state, wheel, 13. + .083 * i):
                complete = True
                break
        self.assertTrue(complete)
        self.assertEqual(self.report["refill_count"], 2)
        self.assertTrue(self.sample(28, 1, 25.97154, 15.))
        self.assertEqual(self.report["refill_count"], 2)

    def test_no_continued_drive_release_or_large_reverse_on_compression(self):
        for state, wheel, reason in [(1, 26.01, "continued to advance"), (1, 25.49, "wheel travel"),
                                     (0, 26., "Compression lost")]:
            with self.subTest(state=state, wheel=wheel):
                self.watch = _RefillWatch(self.report)
                self.sample(0, 1, 0., 0.)
                self.sample(4, 0, .01, 2.)
                self.assertFalse(self.sample(26, 1, 26., 13.))
                with self.assertRaisesRegex(CfsError, reason):
                    self.sample(26, state, wheel, 13.2)

    def test_tension_never_releases_a_step_without_a_refill(self):
        self.watch = _RefillWatch(self.report, 2)
        self.assertFalse(self.sample(0, 2, 0., 0.))
        self.assertFalse(self.sample(0, 0, .15, .1))
        self.assertFalse(self.sample(0, 0, 19., .2))
        self.assertFalse(self.sample(0, 1, 26.04, .3))
        self.assertTrue(self.sample(0, 1, 25.98, .9))
        self.assertEqual(self.report["refill_count"], 2)
        self.assertTrue(self.sample(4, 0, 25.96, 3.))
        self.assertEqual(self.watch.next_step(24), 1)
        self.assertTrue(self.sample(26, 0, 25.98, 15.))
        self.assertTrue(self.sample(27, 0, 25.98, 16.))
        self.assertFalse(self.sample(28, 2, 25.98, 17.))
        self.assertFalse(self.sample(28, 0, 25.98, 17.2))
        self.assertFalse(self.sample(28, 1, 53., 17.3))
        self.assertTrue(self.sample(28, 1, 52.99, 17.9))
        self.assertEqual(self.report["refill_count"], 3)

    def test_larger_draw_stops_on_neutral_at_32(self):
        self.watch = _RefillWatch(self.report, 2)
        self.assertFalse(self.sample(0, 1, 26., 0.))
        self.assertTrue(self.sample(0, 1, 25.99, .6))
        self.assertTrue(self.sample(30, 0, 26., 19.))
        self.assertTrue(self.sample(31, 0, 26., 20.))
        self.assertFalse(self.sample(32, 0, 26., 21.))
        with self.assertRaises(CfsError):
            self.sample(33, 0, 26., 22.)

    def test_idle_requires_full_dwell_after_rebound(self):
        for rate in (.008, -.1, .1, 0.):
            clock = SimpleNamespace(time=0.)
            clock.now = lambda: clock.time
            clock.sleep = lambda dt: setattr(clock, "time", clock.time + dt)
            host = SimpleNamespace(clock=clock, nozzle={}, _active=lambda: True, inlets=15)
            driver = SimpleNamespace(mode=lambda value: self.assertEqual(value, 0), connection_mask=lambda: 4,
                                     inlet_mask=lambda: 15, buffer_state=lambda: 1,
                                     wheel_position=lambda: -26. + min(clock.time, 3.5) * rate)
            if abs(rate) > .01:
                with self.assertRaises(CfsError):
                    _idle_window(host, driver, 0., 26.)
            else:
                _idle_window(host, driver, 0., 26.)
                self.assertGreaterEqual(host.nozzle["settled_seconds"], 1.)
                self.assertLessEqual(host.nozzle["wheel_span"], .003)
                if rate:
                    self.assertGreater(clock.time, 4.)

    def test_idle_can_verify_the_settled_wheel_after_a_confirmed_refill(self):
        clock = SimClock()
        host = SimpleNamespace(clock=clock, nozzle={}, _active=lambda: True, inlets=15)
        driver = SimpleNamespace(mode=lambda value: self.assertEqual(value, 0), connection_mask=lambda: 4,
                                 inlet_mask=lambda: 15, buffer_state=lambda: 1,
                                 wheel_position=lambda: -26. + min(clock.now(), 1.) * .36)
        _idle_window(host, driver, 0., 26., recoil_limit=.50)
        self.assertGreaterEqual(clock.now(), 2.)
        self.assertAlmostEqual(host.nozzle["forward_mm"], 25.64)
        self.assertLessEqual(host.nozzle["wheel_span"], .003)


class NozzleAllowlistTests(unittest.TestCase):
    def test_one_print_and_one_idle_only_even_after_cancellation(self):
        writes = []
        allowed = True
        def write(data):
            writes.append(data)
            return len(data)
        link = NozzleSerial("fixture", None, lambda: allowed, lambda _: SimpleNamespace(write=write))
        # Compare against the original slot 3 K1 Max wire capture.
        active = bytes.fromhex("f70105ff040400c3")
        idle = bytes.fromhex("f70105ff04000190")
        with self.assertRaises(CfsError):
            link.write(active)
        link.phase = "armed"
        with self.assertRaises(CfsError):
            link.write(idle)
        link.write(active)
        with self.assertRaises(CfsError):
            link.write(active)
        allowed = False
        link.write(idle)
        allowed = True
        for wire in (active, idle):
            with self.assertRaises(CfsError):
                link.write(wire)
        self.assertEqual(writes, [active, idle])

    def test_no_other_lanes_stages_or_motor_writes(self):
        def fail(data):
            self.fail(f"Unexpected write {data.hex()}")
        link = NozzleSerial("fixture", None, lambda: True, lambda _: SimpleNamespace(write=fail))
        forbidden = [(Command.BOX_MODE, bytes((lane, 0))) for lane in (0, 1, 2, 3, 8, 15)]
        forbidden.extend((Command.FEED, bytes((4, stage, 0))) for stage in (0, 4, 5, 6, 7))
        forbidden.extend([(Command.RETRACT, b"\x04\x01"), (Command.TIGHTEN, b"\x01"),
                          (Command.CONNECTION_MOTOR, b"\x01"), (Command.PRELOADING, b"\x0f\x00")])
        for phase in ("observing", "armed", "active", "closing"):
            link.phase = phase
            for command, payload in forbidden:
                with self.subTest(phase=phase, command=command, payload=payload):
                    with self.assertRaises(CfsError):
                        link.write(Frame(1, REQUEST, command, payload).encode())
