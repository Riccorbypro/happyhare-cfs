# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the one-shot gate check with split, scheduled, synthetic serial replies."""

from struct import pack
import traceback
import unittest
from unittest.mock import Mock

from klippy.extras.cfs_happy_hare.gate_snapshot import BOX_STATE, _GateAirSerial, read_gates
from klippy.extras.cfs_happy_hare.rewind_check import _RewindCheckSerial
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame
from klippy.extras.cfs_happy_hare.read_first import ReadFirstCfs, ReadResult
from test_read_first import Clock, Endpoint, TX, UID, VERSION


INLET = Frame(1, 0xff, 8, bytes([0])).encode()
BUFFER = Frame(1, 0xff, 5).encode()
WHEEL = Frame(1, 0xff, 14, bytes([1])).encode()
REQUESTS = (*TX[:2], INLET, TX[2], BUFFER, WHEEL, INLET, TX[2])
# Public K1 Max stock proxy capture. See docs/fluidd.md for provenance.
AIR_READ = bytes.fromhex("f70103ff0a5c")
AIR_REPLY = bytes.fromhex("f70107000a1a1c00006d")
# Synthetic address-1 fixtures. Each GET_RFID request carries one slot bit.
RFID_READS = tuple(bytes.fromhex(s) for s in (
    "f70104ff02015e", "f70104ff020257", "f70104ff020445", "f70104ff020861"))
TAG = b"AB125" b"0276" b"B4" b"101001" b"0E7A18E" b"0330" b"918273" b"654321"


class GatePort(Endpoint):
    requests = REQUESTS

    def write(self, data):
        index = len(self.writes)
        self.writes.append(data)
        if self.closed or index >= len(self.requests) or data != self.requests[index]:
            raise AssertionError("Unexpected serial dispatch")
        if self.partial:
            return len(data)-1
        reply = self.replies[index]
        if reply is not None:
            self.pending.extend([(self.clock.now()+.01, reply[:4]), (self.clock.now()+.02, reply[4:])])
        return len(data)


class GateSnapshotTests(unittest.TestCase):
    def fixture(self, inlet=15, hub=4, buffer=0):
        clock = Clock()
        masks = (bytes([inlet]), bytes([hub]))
        payloads = (UID, VERSION, *masks, bytes([buffer]), pack(">f", -12.5), *masks)
        port = GatePort(clock, [Frame(1, 0, wire[4], payload).encode() for wire, payload in zip(REQUESTS, payloads)])
        return ReadFirstCfs(None, clock, "fixture", (UID, VERSION), opener=port.open), port

    def rfid_fixture(self, gate, reply):
        cfs, port = self.fixture(hub=0)
        port.requests = REQUESTS + (RFID_READS[gate], INLET, TX[2])
        port.replies.extend((reply, *port.replies[-2:]))
        return cfs, port

    def test_rfid_single_gate_after_pinning_no_spin_or_private_fields(self):
        self.assertTrue(set(RFID_READS).isdisjoint(_GateAirSerial.allowed_frames))
        for gate, letter in enumerate(b"ABCD"):
            with self.subTest(gate=gate):
                payload = bytes([letter]) + b":" + TAG + b";"
                cfs, port = self.rfid_fixture(gate, Frame(1, 0, 2, payload).encode())
                previous = ReadResult(UID, VERSION, 0)
                cfs.state, cfs.result = "matched", previous
                snapshot = read_gates(cfs, rfid_gate=gate)
                self.assertEqual(snapshot, dict(
                    inlet_mask=15, hub_mask=0, buffer=0, wheel=-12.5,
                    rfid=dict(gate=gate, state="cached", color="E7A18E", material_code="01001")))
                self.assertEqual(port.writes, list(port.requests))
                self.assertEqual((port.opened, port.closed, cfs.transport, cfs.state), (1, 1, None, "matched"))
                self.assertIs(cfs.result, previous)

    def test_rfid_sentinels_and_absent_inlet_never_trigger_refresh(self):
        for state in ("none", "busy", "unknown"):
            with self.subTest(state=state):
                cfs, port = self.rfid_fixture(0, Frame(1, 0, 2, f"A:{state};".encode()).encode())
                self.assertEqual(read_gates(cfs, rfid_gate=0)["rfid"], dict(gate=0, state=state))
                self.assertEqual(port.writes, list(port.requests))
        cfs, port = self.fixture(inlet=14, hub=4)
        self.assertEqual(read_gates(cfs, rfid_gate=0)["rfid"], dict(gate=0, state="empty"))
        self.assertEqual(port.writes, list(REQUESTS))

    def test_rfid_transport_refuses_preload_and_non_slot_queries(self):
        cfs, port = self.rfid_fixture(0, Frame(1, 0, 2, b"A:none;").encode())

        def check_allowlist():
            for command, payload in ((13, b"\x01\x02"), (13, b"\x0f\x00"), (2, b"\x0f"),
                                     (2, b"\x00"), (2, b"\x02"), (2, b"\x01\x01"), (10, b"")):
                with self.assertRaises(CfsError):
                    cfs.transport.write(Frame(1, 0xff, command, payload).encode())
            self.assertFalse(port.writes)

        def deny_repeat():
            with self.assertRaises(CfsError):
                cfs.transport.write(RFID_READS[0])

        write = port.write

        def intercept(data):
            if data == RFID_READS[0]:
                cfs.clock.callback = deny_repeat
            return write(data)

        port.write = intercept
        cfs.clock.callback = check_allowlist
        read_gates(cfs, rfid_gate=0)
        self.assertIsNone(cfs.clock.callback)
        self.assertEqual(port.writes, list(port.requests))

    def test_invalid_rfid_selection_does_not_open_link(self):
        for gate, air in ((-1, False), (4, False), (True, False), (False, False),
                          (0., False), ("0", False), (0, True)):
            with self.subTest(gate=gate, air=air):
                cfs, port = self.fixture()
                with self.assertRaises(CfsError):
                    read_gates(cfs, internal_air=air, rfid_gate=gate)
                self.assertEqual((port.opened, port.writes, cfs.state), (0, [], "unread"))

    def test_rfid_bad_frames_and_records_fail_once_without_exposing_tag(self):
        payload = b"A:" + TAG + b";"
        good = Frame(1, 0, 2, payload).encode()
        cases = [None, good + good, good[:-1] + bytes([good[-1] ^ 1]),
                 Frame(2, 0, 2, payload).encode(), Frame(1, 0x30, 2, payload).encode(),
                 Frame(1, 0, 3, payload).encode()]
        for body in (b"B:" + TAG + b";", payload + b"B:none;", payload + b"\x00", payload[:-1],
                     b"A:PLA;", b"A:" + TAG[:-1] + b";", payload.replace(b"E7A18E", b"X7A18E"),
                     payload.replace(b"01001", b"01?01"), payload.replace(b"101001", b"201001"),
                     payload.replace(b"0E7A18E", b"1E7A18E"), payload.replace(b"AB125", b"AB12\xff")):
            cases.append(Frame(1, 0, 2, body).encode())
        for index, reply in enumerate(cases):
            with self.subTest(case=index):
                cfs, port = self.rfid_fixture(0, reply)
                with self.assertRaises(CfsError) as failure:
                    read_gates(cfs, rfid_gate=0)
                message = "".join(traceback.format_exception(failure.exception)).lower()
                for private in (TAG[28:34], TAG[34:40]):
                    self.assertNotIn(private.decode(), message)
                    self.assertNotIn(private.hex(), message)
                self.assertEqual(port.writes, list(REQUESTS) + [RFID_READS[0]])
                self.assertEqual((cfs.state, cfs.result, cfs.transport, port.closed), ("failed", None, None, 1))

    def test_rfid_identity_and_mask_checks_bracket_cached_read(self):
        for index, data in ((0, UID[::-1]), (1, b"113 OTHER"), (6, b"\x0e"), (7, b"\x04"),
                            (9, b"\x0e"), (10, b"\x04")):
            with self.subTest(index=index):
                cfs, port = self.rfid_fixture(0, Frame(1, 0, 2, b"A:" + TAG + b";").encode())
                port.replies[index] = Frame(1, 0, port.requests[index][4], data).encode()
                with self.assertRaises(CfsError):
                    read_gates(cfs, rfid_gate=0)
                self.assertEqual(port.writes, list(port.requests[:index+1]))
                self.assertEqual((cfs.state, cfs.transport, port.closed), ("failed", None, 1))

    def test_air_read_is_last_after_pinning_and_gate_recheck(self):
        self.assertEqual(BOX_STATE.encode(), AIR_READ)
        self.assertEqual(_GateAirSerial.allowed_frames - _RewindCheckSerial.allowed_frames, {AIR_READ})
        self.assertNotIn(AIR_READ, _RewindCheckSerial.allowed_frames)
        cfs, port = self.fixture()
        port.requests = REQUESTS + (AIR_READ,)
        port.replies.append(AIR_REPLY)
        self.assertEqual(read_gates(cfs, internal_air=True)["box_state"], bytes([26, 28, 0, 0]))
        self.assertEqual(port.writes, list(port.requests))
        self.assertEqual((port.closed, cfs.transport), (1, None))
        for index in (0, 1, 7):
            cfs, port = self.fixture()
            port.replies[index] = Frame(1, 0, port.requests[index][4], b"\0").encode()
            with self.assertRaises(CfsError):
                read_gates(cfs, internal_air=True)
            self.assertNotIn(AIR_READ, port.writes)

    def test_insert_notification_requires_independent_idle_and_unchanged_banks(self):
        inserted = Frame(1, 0x30, 10, bytes([0, 0, 3, 0])).encode()
        for fault in ("none", "repeat", "other_slot", "occupied", "bad_crc", "changed", "multiple", "timeout"):
            with self.subTest(fault=fault):
                cfs, port = self.fixture(inlet=11 if fault == "other_slot" else 15, hub=4 if fault == "occupied" else 0)
                port.requests = REQUESTS + (AIR_READ, AIR_READ, INLET, TX[2])
                event = inserted
                if fault == "bad_crc":
                    event = inserted[:-1]+bytes([inserted[-1] ^ 1])
                if fault == "multiple":
                    event = Frame(1, 0x30, 10, bytes([3, 0, 3, 0])).encode()
                idle = {"repeat": inserted, "timeout": None}.get(fault, AIR_REPLY)
                hub = Frame(1, 0, 8, b"\x04").encode() if fault == "changed" else port.replies[-1]
                port.replies.extend((event, idle, port.replies[-2], hub))
                if fault == "none":
                    self.assertEqual(read_gates(cfs, internal_air=True)["box_state"], bytes([26, 28, 0, 0]))
                    self.assertEqual(port.writes, list(port.requests))
                else:
                    with self.assertRaises(CfsError):
                        read_gates(cfs, internal_air=True)
                    self.assertEqual(cfs.state, "failed")
                self.assertEqual(port.closed, 1)

    def test_pullout_notice_needs_empty_inlet_hub_and_independent_idle(self):
        for gate in range(4):
            notice = Frame(1, 0x30, 10, bytes(2 if i == gate else 0 for i in range(4))).encode()
            for fault in ("none", "occupied", "hub", "repeat", "changed", "error", "wrong_mode"):
                with self.subTest(gate=gate, fault=fault):
                    mask = 15 if fault == "occupied" else 15 ^ (1 << gate)
                    cfs, port = self.fixture(inlet=mask, hub=1 if fault == "hub" else 0)
                    port.requests = REQUESTS + (AIR_READ, AIR_READ, INLET, TX[2])
                    idle = {"repeat": notice, "error": Frame(1, 12, 10, bytes(4)).encode(),
                            "wrong_mode": Frame(1, 0, 10, bytes([26, 28, 0, 2])).encode()}.get(fault, AIR_REPLY)
                    inlet = Frame(1, 0, 8, b"\x0f").encode() if fault == "changed" else port.replies[-2]
                    port.replies.extend((notice, idle, inlet, port.replies[-1]))
                    if fault == "none":
                        reading = read_gates(cfs, internal_air=True)
                        self.assertEqual(reading["box_state"], bytes([26, 28, 0, 0]))
                        self.assertEqual(reading["inlet_mask"], mask)
                        self.assertEqual(port.writes, list(port.requests))
                    else:
                        with self.assertRaises(CfsError):
                            read_gates(cfs, internal_air=True)
                        self.assertEqual(cfs.state, "failed")
                        if fault in ("occupied", "hub"):
                            self.assertEqual(port.writes, list(REQUESTS) + [AIR_READ])
                    self.assertEqual((port.closed, cfs.transport), (1, None))

    def test_air_read_rejects_events_faults_corruption_and_wrong_mode(self):
        normal = bytes([26, 28, 0, 0])
        for reply in (None, AIR_REPLY + AIR_REPLY, AIR_REPLY[:-1]+b"\0",
                      Frame(1, 0x30, 10, b"\0\2\0\0").encode(), Frame(1, 12, 10, normal).encode(),
                      Frame(2, 0, 10, normal).encode(), Frame(1, 0, 5, normal).encode(),
                      Frame(1, 0, 10, normal[:2]).encode(), Frame(1, 0, 10, normal + b"\0").encode(),
                      Frame(1, 0, 10, bytes([26, 28, 0, 2])).encode()):
            with self.subTest(reply=reply):
                cfs, port = self.fixture()
                port.requests = REQUESTS + (AIR_READ,)
                port.replies.append(reply)
                with self.assertRaises(CfsError):
                    read_gates(cfs, internal_air=True)
                self.assertEqual(port.writes, list(port.requests))
                self.assertEqual((cfs.state, port.closed, cfs.transport), ("failed", 1, None))

    def test_raw_masks_with_all_routes_including_missing_inlet(self):
        for inlet, hub, buffer in ((0, 0, 0), (1, 1, 1), (3, 2, 2), (11, 4, 0), (15, 8, 1)):
            with self.subTest(inlet=inlet, hub=hub):
                cfs, port = self.fixture(inlet, hub, buffer)
                self.assertEqual((port.opened, port.writes), (0, []))
                self.assertEqual(read_gates(cfs), dict(inlet_mask=inlet, hub_mask=hub, buffer=buffer, wheel=-12.5))
                self.assertEqual(port.writes, list(REQUESTS))
                self.assertEqual((port.opened, port.closed, cfs.transport), (1, 1, None))
                self.assertEqual((cfs.state, cfs.result), ("unread", None))
                with self.assertRaisesRegex(CfsError, "motion locked"):
                    cfs.change_tool(0)

    def test_serial_is_reserved_during_read_and_prior_handshake_is_preserved(self):
        cfs, port = self.fixture()
        previous = ReadResult(UID, VERSION, 0)
        cfs.state, cfs.result = "matched", previous

        def check_owner():
            self.assertEqual(cfs.state, "reading")
            self.assertIsNotNone(cfs.transport)
            with self.assertRaises(CfsError):
                read_gates(cfs)

        cfs.clock.callback = check_owner
        self.assertEqual(read_gates(cfs)["hub_mask"], 4)
        self.assertEqual((port.opened, port.closed, cfs.state), (1, 1, "matched"))
        self.assertIs(cfs.result, previous)

    def test_ineligible_read_does_not_touch_the_bus(self):
        for key, value in (("expected_identity", None), ("expected_identity", (UID, b"114-invalid")),
                           ("state", "failed"), ("state", "stopped"), ("state", "reading"),
                           ("motion_transport", object()), ("transport", object())):
            with self.subTest(key=key, value=value):
                cfs, port = self.fixture()
                setattr(cfs, key, value)
                with self.assertRaises(CfsError):
                    read_gates(cfs)
                self.assertIs(getattr(cfs, key), value)
                self.assertEqual((port.opened, port.closed, port.writes), (0, 0, []))

    def test_bad_identity_payloads_or_inconsistent_masks_fail_closed(self):
        cases = ((0, UID[::-1]), (1, b"113 OTHER"), (2, bytes([16])), (2, b""),
                 (3, bytes([3])), (3, bytes([16])), (4, bytes([3])), (4, bytes([1, 2])),
                 (5, pack(">f", float("nan"))), (5, pack(">f", float("inf"))), (5, b"bad"),
                 (6, bytes([7])), (7, bytes([8])), (7, bytes([12])))
        for index, payload in cases:
            with self.subTest(index=index, payload=payload):
                cfs, port = self.fixture()
                cfs.state, cfs.result = "matched", ReadResult(UID, VERSION, 0)
                port.replies[index] = Frame(1, 0, REQUESTS[index][4], payload).encode()
                with self.assertRaises(CfsError):
                    read_gates(cfs)
                self.assertEqual(port.writes, list(REQUESTS[:index+1]))
                self.assertEqual((cfs.state, cfs.result, cfs.transport), ("failed", None, None))
                with self.assertRaises(CfsError):
                    read_gates(cfs)
                self.assertEqual((port.opened, port.closed), (1, 1))

    def test_wire_errors_and_shutdown_do_not_retry(self):
        for fault, count in (("shutdown", 0), ("stale", 0), ("partial", 1), ("timeout", 6),
                             ("duplicate", 6), ("crc", 6), ("address", 6)):
            with self.subTest(fault=fault):
                cfs, port = self.fixture()
                if fault == "shutdown":
                    cfs.clock.callback = cfs.stop
                elif fault == "stale":
                    port.pending.append((.2, port.replies[0]))
                elif fault == "partial":
                    port.partial = True
                elif fault == "timeout":
                    port.replies[5] = None
                elif fault == "duplicate":
                    port.replies[5] *= 2
                elif fault == "crc":
                    reply = port.replies[5]
                    port.replies[5] = reply[:-1] + bytes([reply[-1] ^ 1])
                else:
                    port.replies[5] = Frame(2, 0, 14, pack(">f", -12.5)).encode()
                with self.assertRaises(CfsError):
                    read_gates(cfs)
                self.assertEqual(port.writes, list(REQUESTS[:count]))
                self.assertEqual((port.opened, port.closed, cfs.transport), (1, 1, None))
                self.assertEqual(cfs.state, "stopped" if fault == "shutdown" else "failed")
                self.assertLess(cfs.clock.now(), 2.)

    def test_open_and_close_faults_leave_no_result(self):
        for fault in ("open", "close"):
            with self.subTest(fault=fault):
                cfs, port = self.fixture()
                failing_io = Mock(side_effect=OSError("unavailable"))
                if fault == "open":
                    cfs.opener = failing_io
                else:
                    port.close = failing_io
                with self.assertRaises(CfsError):
                    read_gates(cfs)
                failing_io.assert_called_once()
                self.assertEqual((cfs.state, cfs.result, cfs.transport), ("failed", None, None))
