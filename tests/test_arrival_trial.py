# SPDX-License-Identifier: GPL-3.0-only
from dataclasses import replace
from struct import pack
import unittest

from klippy.extras.cfs_happy_hare.arrival_trial import SettlingLimits, Slot3ArrivalTrial, _TrialSerial
from klippy.extras.cfs_happy_hare.driver import Command, Feed
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, FrameParser, LinkError, ReplyTimeout
from sim import CALIBRATION, PROFILE, Rig, UID, VERSION_SERIAL


LIMITS = SettlingLimits(stationary_band_mm=0.08, max_arrival_seconds=1.8, max_travel_mm=15.0)


class SerialEndpoint:
    def __init__(self, handle):
        self.closed = False
        self.handle = handle
        self.tx = []
        self.pending = b""

    def write(self, data):
        frame, = FrameParser().feed(data)
        self.tx.append(frame)
        reply = self.handle(frame)
        if reply is not None:
            self.pending_append(reply)
        return len(data)

    def pending_append(self, reply):
        self.pending += reply.encode()

    def read(self, _size):
        data, self.pending = self.pending, b""
        return data

    def close(self):
        self.closed = True


class ArrivalTrialTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.clock = self.rig.clock
        self.clock.wait_until = lambda deadline: self.clock.sleep(deadline - self.clock.now())
        self.endpoint = SerialEndpoint(self.rig.box.handle)
        self.armed = True
        self.opens = []

    def opener(self, path):
        self.opens.append(path)
        return self.endpoint

    def trial(self, calibration=CALIBRATION, *, encoder_only=False, limits=LIMITS):
        return Slot3ArrivalTrial("fake", (UID, VERSION_SERIAL), self.clock, PROFILE,
                                 calibration, self.rig.mechanism, lambda: self.armed,
                                 encoder_only=encoder_only, settling_limits=limits, opener=self.opener)

    def replay_settling(self, offsets=(), *, stage6_delay=0, fault=None):
        """Feed signed offsets from the last stage-5 position at successive wheel GETs."""
        original = self.endpoint.handle
        get_count = 0
        origin = None

        def handle(frame):
            nonlocal origin, get_count
            if frame.function == Command.FEED and frame.data[1] == Feed.CAPTURE:
                origin = self.rig.box.wheel_position
                reply = original(frame)
                if fault == "stage5 replay":
                    return Frame(1, 0, frame.function, pack(">f", origin))
                if stage6_delay:
                    self.clock.schedule(stage6_delay, lambda: self.endpoint.pending_append(reply))
                    return None
                return reply
            if origin is not None and frame.function == Command.MEASURING_WHEEL:
                if offsets:
                    self.rig.box.wheel_position = origin + offsets[min(get_count, len(offsets) - 1)]
                get_count += 1
                if get_count == 2:
                    if fault == "pc14":
                        self.rig.mechanism.filament.observe(False)
                        self.rig.mechanism.filament.observe(True)
                    if fault == "hub":
                        self.rig.box.connected_mask = 0x05
                    if fault == "missing wheel":
                        return None
                    if fault == "bad wheel":
                        return Frame(1, 0, frame.function, b"bad")
            return original(frame)

        self.endpoint.handle = handle

    def test_one_attempt_sends_only_slot3_stages_and_releases_serial(self):
        runner = self.trial()
        runner.run()
        self.assertEqual([frame.data for frame in self.endpoint.tx if frame.function == Command.FEED],
                         [bytes((4, stage, 0)) for stage in (0, 4, 5, 5, 5, 6)])
        self.assertTrue(self.endpoint.closed)
        self.assertFalse(any(entry[0] == "move" for entry in self.rig.log))
        with self.assertRaisesRegex(CfsError, "already been attempted"):
            runner.run()
        self.assertEqual(self.opens, ["fake"])

    def test_disarmed_or_missing_idle_evidence_never_opens_serial(self):
        self.armed = False
        with self.assertRaisesRegex(CfsError, "interlock"):
            self.trial().run()
        self.armed = True
        self.rig.mechanism.motor_idle = False
        with self.assertRaisesRegex(CfsError, "motor idle"):
            self.trial().run()
        self.assertEqual(self.opens, [])

    def test_timeout_after_stage4_closes_without_any_retry_or_stop(self):
        self.rig.faults.omitted_replies.add((Command.FEED, b"\x04\x05\x00"))
        with self.assertRaises(ReplyTimeout):
            self.trial().run()
        self.assertTrue(self.endpoint.closed)
        self.assertEqual([frame.data for frame in self.endpoint.tx if frame.function == Command.FEED],
                         [b"\x04\x00\x00", b"\x04\x04\x00", b"\x04\x05\x00"])

    def test_motion_detected_at_the_wheel_blocks_stage0_even_with_idle_signal(self):
        positions = iter((0.0, -1.0))
        original = self.endpoint.handle

        def moving_wheel(frame):
            if frame.function == Command.MEASURING_WHEEL:
                return Frame(1, 0, frame.function, pack(">f", next(positions)))
            return original(frame)

        self.endpoint.handle = moving_wheel
        with self.assertRaisesRegex(CfsError, "Filament is moving"):
            self.trial().run()
        self.assertTrue(self.endpoint.closed)
        self.assertFalse(any(frame.function == Command.FEED for frame in self.endpoint.tx))

    def test_encoder_readiness_uses_reads_only_and_cannot_arm_the_same_instance(self):
        self.rig.mechanism.motor_idle = False
        runner = self.trial(encoder_only=True)
        self.assertEqual(runner.check_encoder_preflight(), 0.0)
        self.assertTrue(self.endpoint.closed)
        self.assertFalse(any(frame.function not in (0xA2, 0x14, 0x08, 0x05, 0x0E)
                             for frame in self.endpoint.tx))
        with self.assertRaisesRegex(CfsError, "already been attempted"):
            runner.run()

    def test_encoder_run_without_limits_is_rejected_before_open(self):
        with self.assertRaisesRegex(CfsError, "Explicit settling limits"):
            self.trial(encoder_only=True, limits=None).run()
        self.assertEqual(self.opens, [])

    def test_read_only_transport_refuses_setup_and_stage0(self):
        adapter = _TrialSerial("fake", self.clock, lambda: True, self.opener, allow_motion=False)
        try:
            for command, data in ((Command.BOX_MODE, b"\x00\x01"), (Command.FEED, b"\x04\x00\x00")):
                with self.assertRaises(LinkError):
                    adapter.write(Frame(1, 255, command, data).encode())
            self.assertEqual(self.endpoint.tx, [])
        finally:
            adapter.close()

    def test_encoder_trial_leaves_filament_at_pc14_without_claiming_rotor_idle(self):
        def no_rotor_witness():
            self.fail("Encoder-only observation must not consult rotor idle")

        self.rig.mechanism.motion_idle = no_rotor_witness
        report = self.trial(encoder_only=True).run()
        self.assertEqual(report["pc14"], "present")
        self.assertGreaterEqual(report["wheel_settled_seconds"], 1.0)
        self.assertFalse(report["hub_idle_confirmed"])
        end = next(i for i, frame in enumerate(self.endpoint.tx)
                   if frame.function == Command.FEED and frame.data[1] == Feed.CAPTURE)
        post = self.endpoint.tx[end + 1:]
        self.assertTrue(all(frame.function in (0x05, 0x08, 0x0E) for frame in post))
        self.assertGreater(sum(frame.function == 0x0E for frame in post), 2)
        self.assertTrue(self.endpoint.closed)
        self.assertFalse(any(entry[0] == "move" for entry in self.rig.log))

    def test_encoder_trial_settles_after_bounded_travel_and_jitter(self):
        self.replay_settling((0, -0.9, -1.2, -1.16, -1.21, -1.19), stage6_delay=0.06)
        runner = self.trial(encoder_only=True)
        report = runner.run()
        self.assertTrue(self.endpoint.closed)
        self.assertAlmostEqual(report["max_forward_mm_from_last_pre_edge_sample"], 1.21, places=4)
        self.assertAlmostEqual(report["max_reverse_excursion_mm"], 0.04, places=4)
        self.assertLessEqual(report["settled_span_mm"], LIMITS.stationary_band_mm)
        arrival = next(event for event in runner.trace if event["event"] == "pc14_edge")
        sent = next(event for event in runner.trace if event["event"] == "stage6_write")
        end = next(event for event in runner.trace if event["event"] == "stage6_reply")
        wheel = [event for event in runner.trace if event["event"] == "wheel_reply"]
        self.assertLessEqual(arrival["time"], sent["time"])
        self.assertAlmostEqual(end["time"] - sent["time"], 0.06, delta=0.0051)
        self.assertLess(wheel[0]["time"] - end["time"], 0.01)
        self.assertEqual(wheel[0]["raw"], pack(">f", -30.0).hex())
        self.assertGreaterEqual(report["stable_since_seconds_from_pc14"], wheel[2]["time"] - arrival["time"])

    def test_encoder_trial_rejects_creep_renewed_feed_and_reversal_beyond_cap(self):
        for offsets, failure in (([-i * 0.02 for i in range(30)], "PC14 deadline|timed out|Deadline elapsed"),
                                 ([0.0] * 8 + [-0.2] * 3 + [-0.4] * 20, "PC14 deadline|Deadline elapsed"),
                                 ([0.0, -8.0, 8.0], "travel cap")):
            with self.subTest(failure=failure):
                self.setUp()
                self.replay_settling(offsets)
                runner = self.trial(encoder_only=True)
                with self.assertRaisesRegex(CfsError, failure):
                    runner.run()
                self.assertTrue(self.endpoint.closed)
                self.assertTrue(runner.motion_attempted)
                self.assertGreater(len([event for event in runner.trace if event["event"] == "wheel_reply"]), 1)
                self.assertEqual([f.data[1] for f in self.endpoint.tx if f.function == Command.FEED].count(6), 1)
                self.assertFalse(any(entry[0] == "move" for entry in self.rig.log))

    def test_encoder_trial_rejects_bad_replies_and_lost_sensor_evidence(self):
        for problem, failure in (("pc14", "was lost"), ("hub", "another slot"),
                                 ("missing wheel", "0x0e timed out"), ("bad wheel", "Missing CFS wheel"),
                                 ("stage5 replay", "Invalid stage-6 reply payload")):
            with self.subTest(problem=problem):
                self.setUp()
                runner = self.trial(encoder_only=True)
                self.replay_settling(fault=problem)
                with self.assertRaisesRegex(CfsError, failure):
                    runner.run()
                self.assertTrue(self.endpoint.closed)
                self.assertEqual([f.data[1] for f in self.endpoint.tx if f.function == Command.FEED].count(6), 1)
                self.assertFalse(any(entry[0] == "move" for entry in self.rig.log))
                if problem == "pc14":
                    self.assertEqual([e["present"] for e in runner.trace if e["event"] == "pc14_edge"],
                                     [True, False, True])

    def test_late_or_missing_stage6_reply_never_dispatches_a_wheel_get(self):
        for delay in (0.36, None):
            with self.subTest(delay=delay):
                self.setUp()
                if delay is None:
                    self.rig.faults.omitted_replies.add((Command.FEED, b"\x04\x06\x00"))
                else:
                    self.replay_settling(stage6_delay=delay)
                runner = self.trial(encoder_only=True)
                with self.assertRaisesRegex(ReplyTimeout, "0x10 timed out"):
                    runner.run()
                self.assertTrue(self.endpoint.closed)
                self.assertTrue(runner.motion_attempted)
                self.assertEqual(self.endpoint.tx[-1].data, b"\x04\x06\x00")
                self.assertEqual(runner.trace[-1]["event"], "stage6_write")
                last_poll = next(e for e in reversed(runner.trace) if e["event"] == "stage5_reply")
                self.assertAlmostEqual(self.clock.now() - last_poll["time"], 0.35)

    def test_transport_rejects_wrong_lane_step7_active_reads_and_late_stage6(self):
        self.endpoint.handle = lambda frame: None
        adapter = _TrialSerial("fake", self.clock, lambda: True, self.opener)

        def request(stage):
            return Frame(1, 255, Command.FEED, bytes((4, stage, 0))).encode()

        with self.assertRaises(LinkError):
            adapter.write(Frame(1, 255, Command.FEED, b"\x08\x00\x00").encode())
        with self.assertRaises(LinkError):
            adapter.write(request(Feed.FINISH))
        for stage in (Feed.START, Feed.PREPARE, Feed.ADVANCE):
            adapter.write(request(stage))
        with self.assertRaises(LinkError):
            adapter.write(Frame(1, 255, Command.BUFFER_STATE).encode())
        self.clock.sleep(0.3)
        with self.assertRaisesRegex(LinkError, "too late"):
            adapter.write(request(Feed.CAPTURE))
        self.assertEqual(len(self.endpoint.tx), 3)
