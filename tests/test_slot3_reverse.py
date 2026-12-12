# SPDX-License-Identifier: GPL-3.0-only
from struct import pack
import unittest

from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, LinkError, ReplyTimeout
from tools.cfs_slot3_reverse import BRAKE, BUFFER, HUB, INLET, REVERSE, WHEEL, PulseLimits, Slot3ReversePulse
from tools.cfs_slot3_reverse import ONLINE, VERSION
from sim import SimClock, SimTransport, UID, VERSION_SERIAL


# Values are synthetic and only exercise the control flow.
LIMITS = PulseLimits(0.16, 1.0, 2.0, 0.04, 1.7)


class ReverseBox(SimTransport):
    def __init__(self, clock, *, fault=None, clear_hub=False):
        self.closed = False
        self.fault = fault
        self.phase = "still"
        self.position = 0.0
        self.clear_hub = clear_hub
        self.brake_reads = 0
        super().__init__(clock, self.handle)

    def close(self):
        self.closed = True

    def handle(self, request):
        if request == ONLINE:
            data = UID
        elif request == VERSION:
            data = VERSION_SERIAL
        elif request == REVERSE:
            self.phase = "reverse"
            if self.fault == "missing reverse reply":
                return None
            data = b""
        elif request == BRAKE:
            self.phase = "braking"
            if self.fault == "missing brake reply":
                return None
            data = b""
        elif request == INLET:
            data = b"\x0f"
        elif request == BUFFER:
            data = b"\x00"
        elif request == HUB:
            if self.phase == "reverse" and self.fault == "wrong lane":
                data = b"\x02"
            else:
                cleared = self.clear_hub and self.position >= 0.4
                data = b"\x00" if cleared else b"\x04"
        elif request == WHEEL:
            if self.phase == "reverse":
                if self.fault == "lost wheel reply":
                    return None
                step = {"forward": -0.1, "travel cap": 2.1, "no movement": 0.0}.get(self.fault, 0.4)
                self.position += step
            elif self.phase == "braking":
                self.brake_reads += 1
                if self.fault == "creep" or (self.brake_reads == 1 and self.fault != "no movement"):
                    self.position += 0.05
            data = pack(">f", self.position)
        else:
            raise AssertionError(f"Unexpected CFS request {request!r}")
        return Frame(1, 0, request.function, data)


class Slot3ReverseTests(unittest.TestCase):
    def fixture(self, *, fault=None, clear_hub=False, armed=True):
        clock = SimClock()
        box = ReverseBox(clock, fault=fault, clear_hub=clear_hub)
        events = []

        def arm():
            events.append("arm")
            return armed

        pulse = Slot3ReversePulse(box, clock, (UID, VERSION_SERIAL), LIMITS, lambda: True,
                                  arm, lambda: events.append("cut"))
        return box, pulse, events

    def assert_motion(self, box, expected):
        self.assertEqual([f for f in box.sent if f.function == REVERSE.function], expected)
        self.assertTrue(all(f in (REVERSE, BRAKE, INLET, HUB, BUFFER, WHEEL, ONLINE, VERSION)
                            for f in box.sent))

    def test_single_reverse_and_brake_observe_settling_without_claiming_hub_clearance(self):
        box, pulse, events = self.fixture()
        report = pulse.run()
        self.assertTrue(report["wheel_settled"])
        self.assertGreater(report["reverse_wheel_mm"], 1.0)
        self.assertFalse(report["hub_clear"])
        self.assertEqual(report["spool_takeup"], "review operator observation")
        self.assert_motion(box, [REVERSE, BRAKE])
        self.assertEqual(events, ["arm"])
        self.assertTrue(box.closed)
        times = {event["event"]: event["time"] for event in pulse.trace}
        self.assertLessEqual(times["brake_write"] - times["reverse_write"], LIMITS.drive_seconds)
        self.assertGreaterEqual(times["wheel_reply"] - times["brake_reply"], 1.0)
        with self.assertRaisesRegex(CfsError, "single-use"):
            pulse.run()

    def test_hub_clear_brakes_before_sampled_travel_threshold(self):
        box, pulse, events = self.fixture(clear_hub=True)
        report = pulse.run()
        self.assertTrue(report["hub_clear"])
        self.assertLess(report["reverse_wheel_mm"], LIMITS.brake_wheel_mm)
        self.assertEqual(report["inlet_mask"], 0x0F)
        self.assert_motion(box, [REVERSE, BRAKE])
        self.assertEqual(events, ["arm"])

    def test_cutoff_absent_prevents_reverse(self):
        box, pulse, events = self.fixture(armed=False)
        with self.assertRaisesRegex(CfsError, "cutoff is unavailable"):
            pulse.run()
        self.assert_motion(box, [])
        self.assertEqual(events, ["arm"])
        self.assertTrue(box.closed)

    def test_missing_reverse_brake_or_wheel_reply_requests_cutoff_without_retry(self):
        for fault in ("missing reverse reply", "missing brake reply", "lost wheel reply"):
            with self.subTest(fault=fault):
                box, pulse, events = self.fixture(fault=fault)
                with self.assertRaises(ReplyTimeout):
                    pulse.run()
                expected = [REVERSE, BRAKE] if fault == "missing brake reply" else [REVERSE]
                self.assert_motion(box, expected)
                self.assertEqual(events, ["arm", "cut"])
                self.assertTrue(box.closed)

    def test_wrong_direction_lane_and_overtravel_trip_cutoff(self):
        for fault, reason in (("forward", "Forward filament"), ("wrong lane", "Unexpected CFS hub"),
                              ("travel cap", "travel cap")):
            with self.subTest(fault=fault):
                box, pulse, events = self.fixture(fault=fault)
                with self.assertRaisesRegex(CfsError, reason):
                    pulse.run()
                self.assert_motion(box, [REVERSE])
                self.assertEqual(events, ["arm", "cut"])

    def test_wheel_creep_and_no_movement_are_inconclusive(self):
        for fault in ("creep", "no movement"):
            with self.subTest(fault=fault):
                box, pulse, events = self.fixture(fault=fault)
                with self.assertRaisesRegex(CfsError, "deadline|timed out|No measurable"):
                    pulse.run()
                self.assert_motion(box, [REVERSE, BRAKE])
                self.assertEqual(events, ["arm", "cut"])

    def test_allowlist_rejects_forward_and_stock_retract(self):
        box, pulse, _ = self.fixture()
        for frame in (Frame(1, 255, REVERSE.function, b"\x01"), Frame(1, 255, 0x11, b"\x04\x01")):
            with self.assertRaisesRegex(LinkError, "outside"):
                pulse.write(frame.encode())
        self.assertEqual(box.sent, [])
