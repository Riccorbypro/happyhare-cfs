# SPDX-License-Identifier: GPL-3.0-only
"""Strict one-gate print link against a scheduled in-memory serial endpoint."""

from struct import pack
import unittest

from klippy.extras.cfs_happy_hare.print_link import PrintLink
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, LinkError, ReplyTimeout
from klippy.extras.cfs_happy_hare.read_first import INITIAL_QUIET, ReadFirstCfs
from klippy.extras.cfs_happy_hare.slot3_rewind import MAX_SAMPLE_GAP
from test_read_first import Clock, Endpoint, TX, UID, VERSION


def wire(fn, payload=b""):
    return Frame(1, 0xff, fn, payload).encode()


MODE, HUB, INLET, BUFFER, WHEEL = SAMPLE = (
    wire(10), wire(8, b"\x01"), wire(8, b"\x00"), wire(5), wire(14, b"\x01"))
IDLE = wire(4, b"\x00\x01")


class PrintPort(Endpoint):
    def __init__(self, gate, inlets):
        super().__init__(Clock())
        self.mode = 0
        self.enter = wire(4, bytes((1 << gate, 0)))
        self.payload = {TX[0]: UID, TX[1]: VERSION, HUB: bytes((1 << gate,)), INLET: bytes((inlets,)),
                        BUFFER: b"\x00", WHEEL: pack(">f", -22.125), self.enter: b"", IDLE: b""}
        self.delay = .01
        self.fault = None
        self.active = True

    def write(self, data):
        assert not self.closed
        self.writes.append(data)
        if data in (self.enter, IDLE):
            self.mode = 2 if data == self.enter else 0
        payload = self.payload.get(MODE, bytes((0, 0, 0, self.mode))) if data == MODE else self.payload[data]
        reply = Frame(1, 0, data[4], payload).encode()
        if self.fault == "partial":
            return len(data) - 1
        if self.fault == "missing":
            return len(data)
        if self.fault == "replay":
            reply += reply
        if self.fault == "crc":
            reply = reply[:-1] + bytes((reply[-1] ^ 1,))
        self.pending.extend(((self.clock.now()+self.delay/2, reply[:4]),
                             (self.clock.now()+self.delay, reply[4:])))
        return len(data)


class PrintLinkTests(unittest.TestCase):
    def fixture(self, gate=2, inlets=15, *, pins=(UID, VERSION)):
        port = PrintPort(gate, inlets)
        hw = ReadFirstCfs(None, port.clock, "fixture", pins, opener=port.open)
        link = PrintLink(hw, gate, inlets, lambda: port.active)
        self.addCleanup(link.close)
        return link, port

    def test_exact_frames_for_four_routes(self):
        for gate in range(4):
            with self.subTest(gate=gate):
                mask = 1 << gate
                link, port = self.fixture(gate, mask)
                self.assertFalse(link.attempted or link.can_idle or port.opened)
                link.open()
                self.assertGreaterEqual(port.clock.now(), INITIAL_QUIET)
                self.assertEqual(port.writes, list(TX[:2]))
                self.assertEqual(link.observe(0)["mode"], 0)
                start = port.clock.now()
                self.assertEqual(link.enter(), dict(started=start, mode=2, hub=mask, inlets=mask,
                                                    buffer=0, wheel=-22.125))
                self.assertTrue(link.can_idle and link.attempted)
                with self.assertRaises(CfsError):
                    link.enter()
                port.payload[BUFFER] = b"\x02"
                self.assertEqual(link.observe(2)["buffer"], 2)
                port.active = False
                link.idle()
                self.assertFalse(link.can_idle)
                port.active = True
                self.assertEqual(link.observe(0)["mode"], 0)
                for action in (link.idle, link.enter, link.open):
                    with self.assertRaises(CfsError):
                        action()
                link.close()
                link.close()
                self.assertTrue(link.attempted)
                self.assertEqual((port.opened, port.closed), (1, 1))
                self.assertEqual(port.writes, [*TX[:2], *SAMPLE, port.enter, *SAMPLE, *SAMPLE, IDLE, *SAMPLE])

    def test_bad_identity_and_stale_bytes_never_arm(self):
        for pins, stale in ((None, False), ((UID, b"113 different"), False),
                            ((bytes(range(12)), VERSION), False), ((UID, VERSION), True)):
            link, port = self.fixture(pins=pins)
            if stale:
                port.pending.append((.2, b"old"))
            for action in (link.open, link.open, link.enter, link.idle):
                with self.assertRaises(CfsError):
                    action()
            self.assertFalse(link.attempted or link.can_idle)
            self.assertEqual(port.opened, port.closed)
            self.assertEqual(port.writes, list(TX[:len(port.writes)]))
            if stale or pins is None:
                self.assertFalse(port.writes)

    def test_preflight_requires_fresh_matching_route(self):
        for value in (False, 16, 0, 3, -1, 4.0):
            with self.assertRaises(CfsError):
                PrintLink(None, 2, value, lambda: True)
        for fault in ("stale", "route", "cancel"):
            link, port = self.fixture()
            link.open()
            if fault == "stale":
                link.observe(0)
                port.clock.time += .5
            elif fault == "route":
                port.payload[HUB] = b"\x08"
            else:
                port.active = False
            with self.assertRaises(CfsError):
                link.enter()
            self.assertNotIn(port.enter, port.writes)
            self.assertFalse(link.attempted)

    def test_faulted_sample_allows_only_one_cleanup_idle(self):
        for frame, payload in ((MODE, bytes(4)), (MODE, b"\x02"), (HUB, b"\x06"), (HUB, b"\x10"),
                               (INLET, b"\x04"), (INLET, b"\x0f\x00"), (BUFFER, b"\x03"),
                               (WHEEL, b""), (WHEEL, pack(">f", float("inf"))),
                               (WHEEL, pack(">f", float("nan")))):
            with self.subTest(frame=frame, payload=payload):
                link, port = self.fixture()
                link.open()
                link.enter()
                port.payload[frame] = payload
                with self.assertRaises(CfsError):
                    link.observe(2)
                with self.assertRaises(CfsError):
                    link.observe(2)
                self.assertTrue(link.can_idle)
                port.active = False
                link.idle()
                self.assertFalse(link.can_idle)
                self.assertEqual(port.writes.count(IDLE), 1)

    def test_deadline_covers_entire_sample_and_print_entry(self):
        for entering in (True, False):
            link, port = self.fixture()
            link.open()
            link.observe(0)
            if not entering:
                link.enter()
            port.delay = .08
            started = port.clock.now()
            with self.assertRaises(ReplyTimeout):
                link.enter() if entering else link.observe(2)
            self.assertAlmostEqual(port.clock.now() - started, MAX_SAMPLE_GAP)
            self.assertTrue(link.attempted)
            self.assertFalse(link.can_idle)
            self.assertNotIn(IDLE, port.writes)

    def test_ambiguous_print_never_retries_or_writes_idle(self):
        for fault in ("partial", "missing", "replay", "crc"):
            link, port = self.fixture()
            link.open()
            link.observe(0)
            port.fault = fault
            with self.assertRaises(LinkError):
                link.enter()
            self.assertTrue(link.attempted)
            self.assertFalse(link.can_idle)
            for action in (link.enter, link.idle, link.open):
                with self.assertRaises(CfsError):
                    action()
            self.assertEqual(port.writes, [*TX[:2], *SAMPLE, port.enter])

    def test_print_and_idle_payloads_and_separate_mode_verification(self):
        for fault in ("print_payload", "idle_payload", "lost_idle", "still_printing"):
            with self.subTest(fault=fault):
                link, port = self.fixture()
                link.open()
                if fault == "print_payload":
                    port.payload[port.enter] = b"\x00"
                    with self.assertRaisesRegex(CfsError, "PRINT response"):
                        link.enter()
                    self.assertTrue(link.can_idle)
                    link.idle()
                else:
                    link.enter()
                    if fault == "idle_payload":
                        port.payload[IDLE] = b"\x00"
                    if fault == "lost_idle":
                        port.fault = "missing"
                    if fault == "still_printing":
                        link.idle()
                        port.mode = 2
                        with self.assertRaisesRegex(CfsError, "box mode"):
                            link.observe(0)
                    else:
                        with self.assertRaises(CfsError):
                            link.idle()
                self.assertFalse(link.can_idle)
                with self.assertRaises(CfsError):
                    link.idle()
                self.assertEqual(port.writes.count(IDLE), 1)
                self.assertEqual(port.writes.count(port.enter), 1)

    def test_cancellation_during_print_and_shutdown_during_read(self):
        link, port = self.fixture()
        link.open()
        link.observe(0)
        port.clock.callback = lambda: setattr(port, "active", False)
        with self.assertRaises(CfsError):
            link.enter()
        self.assertTrue(link.can_idle)
        link.idle()
        self.assertEqual(port.writes[-2:], [port.enter, IDLE])
        link, port = self.fixture()
        link.open()
        link.enter()
        port.clock.callback = link.close
        with self.assertRaises(LinkError):
            link.observe(2)
        self.assertFalse(link.can_idle)
        self.assertEqual(port.closed, 1)
        self.assertNotIn(IDLE, port.writes)
