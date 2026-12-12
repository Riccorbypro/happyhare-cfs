# SPDX-License-Identifier: GPL-3.0-only
"""Drive the actual read-only protocol and serial adapter with scheduled fake bytes."""

import unittest

from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame
from klippy.extras.cfs_happy_hare.read_first import ReadFirstCfs, ReadSerial


# A2/14 TX are upstream K1C captured requests. 08 uses the documented
# connection-bank selector. Every reply and its timing here are synthetic.
TX = tuple(bytes.fromhex(data) for data in ("f7010300a2da", "f70103ff1406", "f70104ff0801dc"))
UID = b"\x01\x00" + bytes(range(1, 13))
VERSION = b"113 DEMO-01234"
REPLIES = (Frame(1, 0, 0xA2, UID).encode(), Frame(1, 0, 0x14, VERSION).encode(),
           Frame(1, 0, 0x08, b"\x05").encode())


class Clock:
    def __init__(self):
        self.time = 0.0
        self.callback = None

    def now(self):
        return self.time

    def monotonic(self):
        return self.time

    def wait_until(self, deadline):
        assert deadline > self.time
        self.time = deadline
        if self.callback:
            callback, self.callback = self.callback, None
            callback()

    pause = wait_until


class Endpoint:
    def __init__(self, clock, replies=REPLIES):
        self.clock = clock
        self.replies = replies
        self.writes = []
        self.pending = []
        self.opened = 0
        self.closed = 0
        self.partial = False

    def open(self, path):
        self.opened += 1
        return self

    def close(self):
        self.closed += 1

    def read(self, length):
        if self.pending and self.pending[0][0] <= self.clock.now():
            return self.pending.pop(0)[1]
        return b""

    def write(self, data):
        assert self.closed == 0
        index = len(self.writes)
        self.writes.append(data)
        assert data == TX[index], (data.hex(), TX[index].hex())
        if self.partial:
            return len(data) - 1
        reply = self.replies[index]
        if isinstance(reply, bytes):
            reply = [(0.010, reply[:4]), (0.020, reply[4:])]
        self.pending.extend((self.clock.now() + delay, chunk) for delay, chunk in reply if chunk)
        return len(data)


class ReadFirstTests(unittest.TestCase):
    def fixture(self, replies=REPLIES, pins=None):
        clock = Clock()
        endpoint = Endpoint(clock, replies)
        session = ReadFirstCfs(None, clock, "/dev/fixture-cfs", pins, opener=endpoint.open)
        return clock, endpoint, session

    def test_discover_and_pinned_reads_close_and_stay_motion_locked(self):
        for mode, pins, state in (("DISCOVER", None, "discovered"), ("PINNED", (UID, VERSION), "matched")):
            with self.subTest(mode=mode):
                clock, port, session = self.fixture(pins=pins)
                self.assertEqual(port.opened, 0)
                with self.assertRaisesRegex(CfsError, "requires MODE"):
                    session.run("OTHER")
                result = session.run(mode)
                self.assertEqual((result.uid, result.version_serial, result.connection_mask), (UID, VERSION, 5))
                self.assertEqual((session.state, port.writes, port.closed), (state, list(TX), 1))
                self.assertGreaterEqual(clock.now(), 1.15)
                self.assertLess(clock.now(), 2)
                with self.assertRaisesRegex(CfsError, "motion locked"):
                    session.change_tool(0)
                with self.assertRaisesRegex(CfsError, "already attempted"):
                    session.run(mode)
                self.assertEqual(port.opened, 1)

    def test_binary_allowlist_blocks_address_assignment_motor_and_status_variants(self):
        _, port, session = self.fixture()
        adapter = ReadSerial(session.path, session.clock, port.open)
        denied = [Frame(0xFE, 0, 0xA1, b"\xfe\xfe"), Frame(1, 0, 0xA0, UID),
                  Frame(2, 0, 0xA2), Frame(1, 0xFF, 0xA2),
                  Frame(1, 0xFF, 8, b"\x00"), Frame(1, 0xFF, 0x0A)]
        denied += [Frame(1, 0xFF, func) for func in (4, 7, 0x0B, 0x0D, 0x0F, 0x10, 0x11)]
        for wire in [*(frame.encode() for frame in denied), TX[0] + TX[1], b"", TX[0][:-1]]:
            with self.subTest(wire=wire.hex()), self.assertRaisesRegex(CfsError, "read allowlist"):
                adapter.write(wire)
        adapter.close()
        self.assertEqual(port.writes, [])

    def test_stale_traffic_before_first_write_refuses_even_partial_bytes(self):
        clock, port, session = self.fixture()
        port.pending = [(0.2, REPLIES[0][:3])]
        with self.assertRaisesRegex(CfsError, "quiet window"):
            session.run("DISCOVER")
        self.assertLess(clock.now(), 1)
        self.assertEqual((port.writes, port.closed, session.result), ([], 1, None))

    def test_faults_quarantine_without_followup_queries(self):
        cases = [
            ("CRC", REPLIES[0][:-1] + b"\x00"),
            ("header or address", Frame(2, 0, 0xA2, UID).encode()),
            ("reply function", Frame(1, 0, 0x14, VERSION).encode()),
            ("status 0x03", Frame(1, 3, 0xA2, UID).encode()),
            ("reply payload", TX[0]),  # Local echo has zero UID bytes.
            ("reply payload", Frame(1, 0, 0xA2, bytes(12)).encode()),
            ("extra bytes", [(0.010, REPLIES[0] * 2)]),
            ("quiet window", [(0.010, REPLIES[0]), (0.037, REPLIES[0])]),
            ("timed out", [(0.36, REPLIES[0])]),
            ("timed out", [(0.01, REPLIES[0][:-1])]),
            ("timed out", []),
        ]
        for error, reply in cases:
            with self.subTest(error=error, reply=reply):
                _, port, session = self.fixture((reply, *REPLIES[1:]))
                with self.assertRaisesRegex(CfsError, error):
                    session.run("DISCOVER")
                self.assertEqual(session.state, "failed")
                self.assertEqual((port.writes, port.closed, session.result), ([TX[0]], 1, None))
                with self.assertRaisesRegex(CfsError, "already attempted"):
                    session.run("DISCOVER")

    def test_payload_validation_and_full_identity_comparison(self):
        cases = [
            ((UID[::-1], VERSION), REPLIES, "UID mismatch", 1),
            ((UID, b"113 DIFFERENT"), REPLIES, "version/serial mismatch", 2),
            (None, (REPLIES[0], Frame(1, 0, 0x14, b"114 DEMO").encode()), "reply payload", 2),
            (None, (REPLIES[0], REPLIES[1], Frame(1, 0, 0x08, b"\x10").encode()), "reply payload", 3),
            (None, (REPLIES[0], [(0.01, REPLIES[0])]), "reply function", 2),
        ]
        for pins, replies, error, count in cases:
            with self.subTest(error=error):
                _, port, session = self.fixture(replies, pins)
                with self.assertRaisesRegex(CfsError, error):
                    session.run("PINNED" if pins else "DISCOVER")
                self.assertEqual(port.writes, list(TX[:count]))
                self.assertEqual(port.closed, 1)

    def test_partial_write_and_shutdown_never_retry(self):
        _, port, session = self.fixture()
        port.partial = True
        with self.assertRaisesRegex(CfsError, "Partial CFS serial write"):
            session.run("DISCOVER")
        self.assertEqual((port.writes, port.closed), ([TX[0]], 1))
        clock, port, session = self.fixture()
        clock.callback = session.stop
        with self.assertRaisesRegex(CfsError, "serial closed"):
            session.run("DISCOVER")
        self.assertEqual((session.state, port.writes, port.closed), ("stopped", [], 1))
