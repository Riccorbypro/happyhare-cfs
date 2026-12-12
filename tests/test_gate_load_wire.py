# SPDX-License-Identifier: GPL-3.0-only
"""One frozen gate per feed/PRINT link. All routes and replies are synthetic."""

from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.arrival_trial import _TrialSerial
from klippy.extras.cfs_happy_hare.driver import Command, Feed
from klippy.extras.cfs_happy_hare.load_operator import AttendedLoad, PROFILE, _LoadDriver
from klippy.extras.cfs_happy_hare.nozzle_trial import NozzleDriver, NozzleSerial, PathSerial, _idle_window, prime
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, LinkError, ReplyTimeout, REQUEST, Session
from sim import Rig, UID, VERSION_SERIAL
from test_arrival_trial import SerialEndpoint


def wire(command, *data):
    return Frame(1, REQUEST, command, bytes(data)).encode()


class GateWireTests(unittest.TestCase):
    def test_empty_observer_cannot_write_motion_or_change_mode(self):
        writes = []
        port = SimpleNamespace(write=lambda data: writes.append(data) or len(data))
        link = PathSerial("fixture", None, lambda: True, lambda _: port)
        for gate in (0, 1, 2, 4, 8):
            for command in (Command.BOX_MODE, Command.RETRACT, Command.FEED):
                with self.assertRaises(LinkError):
                    link.write(wire(command, gate, 0))
        with self.assertRaises(LinkError):
            link.write(wire(Command.BOX_MODE, 0, 1))
        self.assertFalse(writes)

    def test_invalid_gate_fails_before_open(self):
        for link in (_TrialSerial, NozzleSerial):
            for gate in (-1, 4, True, 2., "2", None):
                with self.subTest(link=link, gate=gate), self.assertRaises(ValueError):
                    link("fixture", None, lambda: True, self.fail, gate=gate)

    def test_wrong_mask_blocked_at_every_stage_and_in_print(self):
        for gate in range(4):
            mask = 1 << gate
            writes = []
            port = SimpleNamespace(write=lambda data: writes.append(data) or len(data))
            args = "fixture", SimpleNamespace(now=lambda: 0.), lambda: True, lambda _: port
            feed = _TrialSerial(*args, gate=gate, allow_setup=False)
            nozzle = NozzleSerial(*args, gate=gate)
            nozzle.phase = "armed"
            for stage in (0, 4, 5, 6):
                for wrong in range(16):
                    if wrong != mask:
                        with self.assertRaises(LinkError):
                            feed.write(wire(Command.FEED, wrong, stage, 0))
                        with self.assertRaises(LinkError):
                            nozzle.write(wire(Command.BOX_MODE, wrong, 0))
                feed.write(wire(Command.FEED, mask, stage, 0))
            with self.assertRaises(LinkError):
                feed.write(wire(Command.FEED, mask, 0, 0))
            nozzle.write(wire(Command.BOX_MODE, mask, 0))
            with self.assertRaises(LinkError):
                nozzle.write(wire(Command.BOX_MODE, mask, 0))
            nozzle.interlock = lambda: False
            nozzle.write(wire(Command.BOX_MODE, 0, 1))
            with self.assertRaises(CfsError):
                nozzle.write(wire(Command.BOX_MODE, 0, 1))
            self.assertEqual(writes, [wire(Command.FEED, mask, stage, 0) for stage in (0, 4, 5, 6)]
                             + [wire(Command.BOX_MODE, mask, 0), wire(Command.BOX_MODE, 0, 1)])

    def route(self, gate, *, wrong_hub=False):
        rig = Rig()
        clock, box = rig.clock, rig.box
        clock.wait_until = lambda at: clock.sleep(max(0., at-clock.now()))
        owner = AttendedLoad(SimpleNamespace(hardware=SimpleNamespace(clock=clock)))
        owner.gate = gate
        owner._active = lambda: True
        owner.filament = rig.mechanism.filament
        owner.clear_checkpoint = owner.filament.checkpoint()
        owner.cycle["finish_wheel"] = box.wheel_position
        owner.expected_inlets = box.inlet_mask = 1 << gate

        def reply(frame):
            result = box.handle(frame)
            if frame.function == Command.FEED:
                if frame.data[1] == Feed.START:
                    return Frame(1, 0, frame.function, b"\x00")
                if frame.data[1] == Feed.CAPTURE:
                    box.buffer_state = 1
                    if wrong_hub:
                        box.connected_mask |= 1 << ((gate + 1) % 4)
            return result

        port = SerialEndpoint(reply)
        serial = _TrialSerial("fixture", clock, owner._active, lambda _: port, gate=gate,
                              trace=owner.trace, allow_setup=False)
        session = Session(clock, 1, UID, VERSION_SERIAL, strict=True)
        session.reconcile(serial, PROFILE.reply_timeout)
        self.addCleanup(serial.close)
        return owner, box, port, _LoadDriver(session, PROFILE, owner.trace)

    def test_arrival_capture_and_prime_follow_one_route(self):
        for gate in range(4):
            with self.subTest(gate=gate):
                owner, box, port, feed = self.route(gate)
                owner._arrival(feed)
                mask = 1 << gate
                self.assertEqual(owner.result["hub_mask"], f"0x{mask:02x}")
                self.assertEqual([f.data for f in port.tx if f.function == Command.FEED],
                                 [bytes((mask, stage, 0)) for stage in (0, 4, 5, 5, 5, 6)])
                feed.session.disconnect()
                port.close()
                box.buffer_state = owner.start_buffer = 0
                owner.low = owner.high = box.wheel_position
                owner.grip = {"extruded_mm": 2}
                port = SerialEndpoint(box.handle)
                serial = NozzleSerial("fixture", owner.clock, owner._active, lambda _: port, gate=gate)
                session = Session(owner.clock, 1, UID, VERSION_SERIAL, strict=True)
                session.reconcile(serial, PROFILE.reply_timeout)
                driver = NozzleDriver(session, PROFILE)
                heater = SimpleNamespace(get_temp=lambda at: (260., 260.))

                def draw(action, extrusion, deadline):
                    box.wheel_position -= extrusion.mm

                prime(owner, driver, serial, SimpleNamespace(execute=draw), heater, 300.)
                self.assertEqual([f.data for f in port.tx if f.function == Command.BOX_MODE],
                                 [bytes((mask, 0)), bytes((0, 1))])
                self.assertTrue(owner.nozzle["idle_verified"])
                _idle_window(owner, driver, box.wheel_position, 0., gate=gate)
                box.connected_mask = 1 << ((gate + 1) % 4)
                with self.assertRaisesRegex(CfsError, "route changed"):
                    owner._observe(driver)
                with self.assertRaisesRegex(CfsError, "Route changed"):
                    _idle_window(owner, driver, box.wheel_position, 0., gate=gate)
                serial.close()

    def test_inlet_drift_before_feed_and_second_hub_after_capture(self):
        owner, box, port, feed = self.route(0)
        box.inlet_mask |= 4
        with self.assertRaisesRegex(CfsError, "Inlet mask"):
            owner._arrival(feed)
        self.assertFalse(any(frame.function == Command.FEED for frame in port.tx))
        owner, _, _, feed = self.route(3, wrong_hub=True)
        with self.assertRaisesRegex(CfsError, "Slot 4 hub"):
            owner._arrival(feed)
        self.assertEqual(owner.result, {})

    def test_missing_feed_reply_identifies_stage_and_stops_dispatch(self):
        for stage, expected_writes in ((Feed.START, [0]), (Feed.PREPARE, [0, 4]), (Feed.ADVANCE, [0, 4, 5])):
            with self.subTest(stage=stage):
                owner, box, port, feed = self.route(0)
                original = port.handle

                def drop_reply(frame):
                    reply = original(frame)
                    if frame.function == Command.FEED and frame.data[1] == stage:
                        return None
                    return reply

                port.handle = drop_reply
                with self.assertRaisesRegex(ReplyTimeout, rf"slot 1 feed stage {stage.value} \({stage.name}\)"):
                    owner._arrival(feed)
                self.assertEqual([f.data[1] for f in port.tx if f.function == Command.FEED], expected_writes)
                self.assertFalse(feed.session.ready)
                failure = owner.trace.events[-1]
                self.assertEqual((failure["event"], failure["slot"], failure["stage"]),
                                 ("feed_timeout", 1, stage.value))
                wait = {Feed.START: PROFILE.feed_start_timeout, Feed.PREPARE: PROFILE.motor_timeout,
                        Feed.ADVANCE: PROFILE.reply_timeout}
                self.assertAlmostEqual(failure["elapsed_seconds"], wait[stage])
                if stage == Feed.START:
                    self.assertEqual(box.connected_mask, 1)

    def test_start_acknowledgement_at_captured_delay(self):
        owner, _, port, feed = self.route(0)
        original = port.handle

        def delayed_start(frame):
            reply = original(frame)
            if frame.function == Command.FEED and frame.data[1] == Feed.START:
                owner.clock.schedule(6.684, lambda: port.pending_append(reply))
                return None
            return reply

        port.handle = delayed_start
        owner._arrival(feed)
        self.assertTrue(owner.result["stage6_completed"])
        self.assertEqual([f.data[1] for f in port.tx if f.function == Command.FEED], [0, 4, 5, 5, 5, 6])
