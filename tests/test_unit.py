# SPDX-License-Identifier: GPL-3.0-only
from dataclasses import replace
from struct import pack
import unittest

from klippy.extras.cfs_happy_hare.driver import Command
from klippy.extras.cfs_happy_hare.protocol import CfsError, LinkError, ReplyTimeout
from klippy.extras.cfs_happy_hare.unit import AbortResult, Action, Boundary, Path, Selection

from sim import CALIBRATION, Rig, SimTransport


class ExternalUnitTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()

    def tx(self, command):
        return [args for event, op, *args in self.rig.log if event == "tx" and op == command]

    def moves(self):
        return [action for event, action, *_ in self.rig.log if event == "move"]

    def assert_locked(self):
        r = self.rig
        self.assertIs(r.host.selection.path, Path.UNKNOWN)
        self.assertTrue(r.host.paused)
        self.assertFalse(any(r.unit.permits(action) for action in Action))
        self.assertFalse(any(event[0] == "commit" for event in r.log))
        trace = r.log[:]
        with self.assertRaisesRegex(CfsError, "locked or busy"):
            r.unit.change_tool(3)
        self.assertEqual(r.log, trace)

    def loaded(self):
        self.rig.unit.change_tool(0)
        self.rig.log.clear()

    def test_load_and_swap_commit_only_after_box_and_toolhead_confirmation(self):
        r = self.rig
        r.unit.change_tool(0)
        self.assertEqual(r.host.selection, Selection(Path.LOADED, 0, 2))
        self.assertEqual(
            self.tx(Command.FEED),
            [[bytes((4, stage, arg))] for stage, arg in ((0, 0), (4, 0), (5, 0), (5, 0),
                                                       (5, 0), (6, 0))],
        )
        prepare = r.log.index(("tx", Command.FEED, b"\x04\x04\x00"))
        handoff = r.log.index(("tx", Command.FEED, b"\x04\x06\x00"))
        capture = r.log.index(("move", Action.CAPTURE_FIRST, CALIBRATION.capture_first))
        self.assertEqual(r.log[prepare + 1:handoff], [("tx", Command.FEED, b"\x04\x05\x00")] * 3)
        self.assertIn(("tx", Command.BUFFER_STATE, b""), r.log[handoff + 1:capture])
        self.assertIn(("tx", Command.FILAMENT_SENSORS, b"\x01"), r.log[handoff + 1:capture])
        self.assertEqual(self.tx(Command.CONNECTION_MOTOR), [])
        self.assertEqual(self.moves(), [
            Action.PARK, Action.CAPTURE_FIRST, Action.CAPTURE_SECOND, Action.PURGE, Action.RESTORE,
        ])
        self.assertEqual(r.log[-1], ("commit", Selection(Path.LOADED, 0, 2)))
        self.assertIn(("move", Action.CAPTURE_FIRST, CALIBRATION.capture_first), r.log)
        self.assertIn(("move", Action.CAPTURE_SECOND, CALIBRATION.capture_second), r.log)
        self.assertEqual(self.tx(Command.BOX_MODE), [[b"\x00\x01"], [b"\x04\x00"]])
        print_status = r.log.index(("tx", Command.BOX_STATE, b""))
        self.assertLess(print_status, r.log.index(("move", Action.PURGE, None)))
        r.log.clear()

        r.unit.change_tool(1, purge=False, restore=False)
        self.assertEqual(r.host.selection, Selection(Path.LOADED, 1, 0))
        events = [
            entry for entry in r.log
            if entry[0] == "move" or entry[:2] == ("tx", Command.RETRACT)
        ]
        self.assertEqual(events, [
            ("move", Action.PARK, None), ("move", Action.CUT_ADVANCE, None),
            ("move", Action.CUT_WITHDRAW, None), ("tx", Command.RETRACT, b"\x04\x00"),
            ("move", Action.RELEASE, CALIBRATION.release),
            ("tx", Command.RETRACT, b"\x04\x01"),
            ("move", Action.CAPTURE_FIRST, CALIBRATION.capture_first),
            ("move", Action.CAPTURE_SECOND, CALIBRATION.capture_second),
        ])
        self.assertGreater(r.box.motor_ownership_checks, 10)
        self.assertEqual(r.log[-1], ("commit", Selection(Path.LOADED, 1, 0)))
        self.assertEqual(self.tx(Command.FEED)[0], [b"\x01\x00\x00"])

    def test_same_gate_alias_confirms_without_moves(self):
        self.loaded()
        r = self.rig
        r.host.ttg_map[3] = 2
        r.unit.change_tool(3)
        self.assertEqual(r.host.selection, Selection(Path.LOADED, 3, 2))
        self.assertEqual(self.moves(), [])
        self.assertEqual(self.tx(Command.FEED), [])
        self.assertEqual(self.tx(Command.RETRACT), [])

    def test_slot3_arrival_observation_stops_at_stage6_and_leaves_path_unknown(self):
        self.rig.host.ttg_map[0] = 0  # The observation targets the physical lane directly.
        self.rig.unit.observe_slot3_arrival()
        self.assertEqual(self.tx(Command.FEED),
                         [[bytes((4, stage, 0))] for stage in (0, 4, 5, 5, 5, 6)])
        self.assertEqual(self.tx(Command.BOX_MODE), [[b"\x00\x01"]])
        self.assertEqual(self.tx(Command.CONNECTION_MOTOR), [])
        self.assertEqual(self.tx(Command.RETRACT), [])
        self.assertEqual(self.moves(), [])
        self.assert_locked()

    def test_slot3_arrival_observation_rejects_a_loaded_path(self):
        self.loaded()
        with self.assertRaisesRegex(CfsError, "requires a confirmed empty path"):
            self.rig.unit.observe_slot3_arrival()
        self.assertEqual(self.tx(Command.FEED), [])
        self.assertEqual(self.moves(), [])
        self.assert_locked()

    def test_motion_remains_blocked_until_autonomous_feed_and_reel_reply(self):
        r = self.rig
        original_handler = r.transport.on_frame
        checked = []

        def verify_pending(label):
            self.assertFalse(any(r.unit.permits(action) for action in Action))
            checked.append(label)

        def intercept(frame):
            reply = original_handler(frame)
            if (frame.function == Command.FEED and frame.data[1] == 5
                    and r.mechanism.filament.level is True):
                r.clock.schedule(0.005, lambda: verify_pending("feed"))
            if frame.function == Command.RETRACT and frame.data[1] == 1:
                r.clock.schedule(0.005, lambda: verify_pending("reel"))
            return reply

        r.transport.on_frame = intercept
        r.unit.change_tool(0)
        r.unit.change_tool(1)
        self.assertEqual(checked, ["feed", "reel", "feed"])

    def test_missing_stale_and_preactive_filament(self):
        for fault, message in [
            ("missing", "No fresh filament arrival"),
            ("already_active", "before stage 4"),
            ("stale", "arrival was stale"),
        ]:
            with self.subTest(fault=fault):
                self.rig = Rig()
                self.rig.faults.arrival = fault
                with self.assertRaisesRegex(CfsError, message):
                    self.rig.unit.change_tool(0)
                self.assertEqual(self.moves(), [Action.PARK])
                self.assertEqual(self.tx(Command.RETRACT), [])
                self.assert_locked()

    def test_jammed_feed_locks_without_reel_or_retry(self):
        r = self.rig
        r.faults.arrival = "missing"
        r.faults.wheel_stalled = True
        with self.assertRaisesRegex(CfsError, "wheel stalled"):
            r.unit.change_tool(0)
        self.assertEqual(self.tx(Command.FEED).count([b"\x04\x00\x00"]), 1)
        self.assertEqual(self.tx(Command.RETRACT), [])
        self.assertEqual(self.moves(), [Action.PARK])
        self.assertFalse(r.mechanism.motor_idle)
        self.assert_locked()

    def test_reverse_encoder_motion_cannot_complete_a_feed(self):
        r = self.rig
        original_handler = r.transport.on_frame

        def reverse_samples(frame):
            reply = original_handler(frame)
            if frame.function == Command.FEED and frame.data[1] == 5:
                return replace(reply, data=pack(">f", 10.0 * r.box.polls))
            return reply

        r.transport.on_frame = reverse_samples
        with self.assertRaisesRegex(CfsError, "wheel moved in reverse"):
            r.unit.change_tool(0)
        self.assertNotIn([b"\x04\x06\x00"], self.tx(Command.FEED))
        self.assertEqual(self.moves(), [Action.PARK])
        self.assert_locked()

    def test_missing_inlet_filament_blocks_feed_start(self):
        self.rig.box.inlet_mask = 0x0B
        with self.assertRaisesRegex(CfsError, "inlet did not detect filament"):
            self.rig.unit.change_tool(0)
        self.assertEqual(self.tx(Command.FEED), [])
        self.assert_locked()

    def test_arrival_without_forward_wheel_progress_cannot_trigger_stage6(self):
        self.rig.faults.wheel_stalled = True
        with self.assertRaisesRegex(CfsError, "arrived without forward wheel progress"):
            self.rig.unit.change_tool(0)
        self.assertNotIn([b"\x04\x06\x00"], self.tx(Command.FEED))
        self.assert_locked()

    def test_missing_stage6_reply_never_allows_capture_or_a_retry(self):
        self.rig.faults.omitted_replies.add((Command.FEED, b"\x04\x06\x00"))
        with self.assertRaises(ReplyTimeout):
            self.rig.unit.change_tool(0)
        self.assertEqual(self.tx(Command.FEED).count([b"\x04\x06\x00"]), 1)
        self.assertEqual(self.tx(Command.BUFFER_STATE), [])
        self.assertEqual(self.moves(), [Action.PARK])
        self.assert_locked()

    def test_invalid_post_feed_buffer_or_wrong_hub_lane_blocks_capture(self):
        for fault, error in [
            ("buffer", "Invalid CFS buffer state"), ("hub", "requested feed slot"),
            ("idle", "motor idle state was not confirmed"),
        ]:
            with self.subTest(fault=fault):
                self.rig = Rig()
                r = self.rig
                handle = r.transport.on_frame

                def lose_handoff(frame):
                    reply = handle(frame)
                    if frame.function == Command.FEED and frame.data[1] == 6:
                        if fault == "buffer":
                            r.box.buffer_state = 3
                        elif fault == "hub":
                            r.box.connected_mask = 0x01
                        else:
                            r.mechanism.motor_idle = False
                    return reply

                r.transport.on_frame = lose_handoff
                with self.assertRaisesRegex(CfsError, error):
                    r.unit.change_tool(0)
                self.assertEqual(self.moves(), [Action.PARK])
                self.assert_locked()

    def test_arrival_does_not_prove_grip_or_continued_presence(self):
        for issue, message in [("grip", "lacked fresh"), ("presence", "was lost")]:
            with self.subTest(issue=issue):
                self.rig = Rig()
                r = self.rig
                r.mechanism.grip_count = 9  # A previous capture cannot prove this one.
                r.faults.grip = issue != "grip"
                r.faults.lose_presence = issue == "presence"
                with self.assertRaisesRegex(CfsError, message):
                    r.unit.change_tool(0)
                self.assertEqual(self.moves(), [Action.PARK, Action.CAPTURE_FIRST, Action.CAPTURE_SECOND])
                self.assertNotIn([b"\x04\x07\x02"], self.tx(Command.FEED))
                self.assert_locked()

    def test_missing_feed_or_release_handoff_blocks_its_dispatched_move(self):
        cases = [
            (Boundary.STAGE6_TO_CAPTURE, False, Action.CAPTURE_FIRST),
            (Boundary.RETRACT_START_TO_RELEASE, True, Action.RELEASE),
        ]
        for boundary, unload, motion in cases:
            with self.subTest(boundary=boundary):
                self.rig = Rig()
                if unload:
                    self.loaded()
                self.rig.faults.blocked_handoff = boundary
                with self.assertRaisesRegex(CfsError, boundary.name):
                    self.rig.unit.change_tool(int(unload))
                self.assertNotIn(motion, self.moves())
                self.assertNotIn([b"\x04\x01"], self.tx(Command.RETRACT))
                self.assert_locked()

    def test_cut_locks_retract_and_next_gate_after_any_cutter_fault(self):
        cases = [
            ("already active", True, "fresh", "stable", [], "before unload"),
            ("missing sensor", None, "fresh", "stable", [], "before unload"),
            ("stuck open", False, "missing", "stable", [Action.CUT_ADVANCE], "full-depth"),
            ("stale trigger", False, "stale", "stable", [Action.CUT_ADVANCE], "full-depth"),
            ("late trigger", False, "late", "stable", [Action.CUT_ADVANCE], "full-depth"),
            ("stuck active", False, "fresh", "stuck",
             [Action.CUT_ADVANCE, Action.CUT_WITHDRAW], "release stably"),
            ("release bounce", False, "fresh", "bounce",
             [Action.CUT_ADVANCE, Action.CUT_WITHDRAW], "release stably"),
        ]
        for label, level, trigger, release, cut_moves, message in cases:
            with self.subTest(label=label):
                self.rig = Rig()
                self.loaded()
                self.rig.mechanism.cutter.observe(level)
                self.rig.faults.cutter_trigger = trigger
                self.rig.faults.cutter_release = release
                with self.assertRaisesRegex(CfsError, message):
                    self.rig.unit.change_tool(1)
                self.assertEqual(self.moves(), [Action.PARK, *cut_moves] if cut_moves else [])
                self.assertEqual(self.tx(Command.RETRACT), [])
                self.assertEqual(self.tx(Command.FEED), [])
                self.assert_locked()

    def test_incomplete_retract_never_selects_next_gate(self):
        for fault, message in [
            ("start", "returned 0x13"), ("finish", "returned 0x1a"),
            ("switch", "Filament switch"), ("shared path", "not confirmed clear"),
            ("box connections", "not confirmed clear"),
        ]:
            with self.subTest(fault=fault):
                self.rig = Rig()
                self.loaded()
                options = self.rig.faults
                if fault in ("start", "finish"):
                    data = b"\x04\x00" if fault == "start" else b"\x04\x01"
                    options.reply_status[Command.RETRACT, data] = 0x13 if fault == "start" else 0x1A
                options.release_clears_switch = fault != "switch"
                options.reel_clears_path = fault != "shared path"
                options.reel_clears_connections = fault != "box connections"
                with self.assertRaisesRegex(CfsError, message):
                    self.rig.unit.change_tool(1)
                self.assertEqual(self.tx(Command.FEED), [])
                if fault == "start":
                    self.assertEqual(self.tx(Command.RETRACT), [[b"\x04\x00"]])
                    self.assertNotIn(Action.RELEASE, self.moves())
                self.assert_locked()

    def test_retract_start_waits_for_stable_release_after_the_withdrawal_move(self):
        self.loaded()
        r = self.rig
        original_handler = r.transport.on_frame
        cutter_clear_at_start = []

        def record_start(frame):
            if frame.function == Command.RETRACT and frame.data[1] == 0:
                release_at, released = r.mechanism.cutter.edges[-1]
                cutter_clear_at_start.append((released, r.clock.now() - release_at))
            return original_handler(frame)

        r.transport.on_frame = record_start
        r.unit.change_tool(1)
        (level, duration), = cutter_clear_at_start
        self.assertIs(level, False)
        self.assertGreaterEqual(duration, CALIBRATION.cutter_release_stable)

    def test_reel_timeout_blocks_next_gate_even_with_clear_path_signals(self):
        self.loaded()
        r = self.rig
        r.faults.omitted_replies.add((Command.RETRACT, b"\x04\x01"))
        with self.assertRaises(ReplyTimeout):
            r.unit.change_tool(1)
        self.assertTrue(r.mechanism.path_clear)
        self.assertIs(r.mechanism.filament.level, False)
        self.assertEqual(self.tx(Command.RETRACT), [[b"\x04\x00"], [b"\x04\x01"]])
        self.assertEqual(self.tx(Command.FEED), [])
        self.assert_locked()

    def test_print_mode_must_be_verified_before_purge_restore_and_commit(self):
        self.rig.faults.print_mode = False
        with self.assertRaisesRegex(CfsError, "print mode"):
            self.rig.unit.change_tool(0)
        self.assertNotIn(Action.PURGE, self.moves())
        self.assertNotIn(Action.RESTORE, self.moves())
        self.assert_locked()

    def test_timeout_quarantines_and_does_not_retry_or_infer_motor_stop(self):
        r = self.rig
        r.faults.omitted_replies.add((Command.FEED, b"\x04\x05\x00"))
        with self.assertRaises(ReplyTimeout):
            r.unit.change_tool(0)
        self.assertFalse(r.session.ready)
        self.assertFalse(r.mechanism.motor_idle)
        self.assertEqual(self.tx(Command.FEED).count([b"\x04\x05\x00"]), 1)
        self.assert_locked()
        trace = r.log[:]
        self.assertEqual(r.unit.abort(), AbortResult(False, False))
        self.assertEqual(r.log, trace)

    def test_abort_acknowledgement_and_independent_idle_evidence(self):
        r = self.rig
        r.faults.arrival = "missing"
        with self.assertRaises(CfsError):
            r.unit.change_tool(0)
        # Once the blocking feed loop is gone, the firmware can acknowledge STOP.
        r.box.feed_active = False
        self.assertEqual(r.unit.abort(), AbortResult(True, False))
        r.mechanism.motor_idle = True
        self.assertEqual(r.unit.abort(), AbortResult(True, True))
        self.assert_locked()

    def test_abort_timeout_is_not_motor_stop_confirmation(self):
        r = self.rig
        r.faults.arrival = "missing"
        with self.assertRaises(CfsError):
            r.unit.change_tool(0)
        self.assertEqual(r.unit.abort(), AbortResult(False, False))
        self.assertFalse(r.session.ready)
        self.assertFalse(r.mechanism.motor_idle)
        self.assert_locked()

    def test_disconnect_during_feed_and_identity_only_reconnect(self):
        r = self.rig
        r.clock.schedule(0.12, r.unit.disconnect)
        with self.assertRaises(LinkError):
            r.unit.change_tool(0)
        self.assertEqual(self.moves(), [Action.PARK])
        self.assert_locked()
        r.log.clear()
        r.box.feed_active = False
        transport = SimTransport(r.clock, r.box.handle)
        r.unit.reconnect(transport)
        self.assertEqual([frame.function for frame in transport.sent], [0xA2, 0x14])
        self.assertTrue(r.session.ready)
        self.assert_locked()
        with self.assertRaises(CfsError):
            r.unit.confirm_empty()
        self.assert_locked()

    def test_explicit_recovery_requires_clear_evidence_and_never_resumes_print(self):
        r = self.rig
        r.unit.disconnect()
        r.unit.reconnect(SimTransport(r.clock, r.box.handle))
        self.assert_locked()
        r.unit.confirm_empty()
        self.assertEqual(r.host.selection, Selection(Path.EMPTY))
        self.assertTrue(r.host.paused)
        self.assertEqual(self.moves(), [])

    def test_toolhead_failure_does_not_restore_or_change_gate(self):
        self.loaded()
        r = self.rig
        r.faults.motion_error = Action.CUT_WITHDRAW
        with self.assertRaisesRegex(CfsError, "CUT_WITHDRAW failure"):
            r.unit.change_tool(1)
        self.assertEqual(self.moves(), [Action.PARK, Action.CUT_ADVANCE, Action.CUT_WITHDRAW])
        self.assertEqual(self.tx(Command.RETRACT), [])
        self.assertEqual(self.tx(Command.FEED), [])
        self.assert_locked()
