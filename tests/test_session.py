# SPDX-License-Identifier: GPL-3.0-only
import unittest

from klippy.extras.cfs_happy_hare.protocol import Frame, LinkError, ReplyTimeout, Session

from sim import SimClock, SimTransport, UID, VERSION_SERIAL


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock()
        self.session = Session(self.clock, 1, UID, VERSION_SERIAL)
        self.data = b"box-state"
        self.transport = SimTransport(self.clock, self.reply)
        self.session.reconcile(self.transport, 0.2)

    def reply(self, request):
        payload = {0xA2: UID, 0x14: VERSION_SERIAL}.get(request.function, self.data)
        return Frame(request.address, 0, request.function, payload)

    def test_filters_stale_echo_foreign_address_and_wrong_function(self):
        transport = self.transport
        transport.enqueue(Frame(1, 0, 0x0A, b"queued stale").encode())
        transport.enqueue(Frame(2, 0, 0x0A, b"foreign box").encode(), 0.001)
        transport.enqueue(Frame(1, 0, 0x08, b"unrelated").encode(), 0.002)
        transport.enqueue(Frame(1, 255, 0x0A).encode(), 0.003)
        transport.enqueue(b"line noise", 0.004)
        self.assertEqual(self.session.request(0x0A, b"", 0.2), self.data)

    def test_timeout_keeps_a_late_same_function_response_out_of_next_request(self):
        old = self.transport
        old.delay = 0.3
        self.data = b"old"
        with self.assertRaises(ReplyTimeout):
            self.session.request(0x0A, b"", 0.2)
        with self.assertRaisesRegex(LinkError, "fresh"):
            self.session.reconcile(old, 0.2)
        with self.assertRaisesRegex(LinkError, "unverified"):
            self.session.request(0x0A, b"", 0.2)
        self.assertEqual(len(old.sent), 3)

        new = SimTransport(self.clock, self.reply)
        self.session.reconcile(new, 0.2)
        self.clock.sleep(0.3)
        self.assertEqual(len(old.received), 1)
        self.data = b"new"
        self.assertEqual(self.session.request(0x0A, b"", 0.2), b"new")
        with self.assertRaisesRegex(LinkError, "fresh"):
            self.session.reconcile(old, 0.2)
        self.assertTrue(self.session.ready)

    def test_two_replies_or_a_partial_stale_frame_quarantine_link(self):
        matching = Frame(1, 0, 0x0A).encode()
        self.transport.enqueue(matching + matching, 0.001)
        with self.assertRaisesRegex(LinkError, "Multiple replies"):
            self.session.request(0x0A, b"", 0.2)
        self.assertFalse(self.session.ready)
        new = SimTransport(self.clock, self.reply)
        self.session.reconcile(new, 0.2)
        new.enqueue(matching[:4])
        with self.assertRaisesRegex(LinkError, "Partial stale"):
            self.session.request(0x0A, b"", 0.2)
        self.assertEqual(len(new.sent), 2)
        self.assertFalse(self.session.ready)

    def test_reentrant_request_is_never_dispatched(self):
        def reenter():
            with self.assertRaisesRegex(LinkError, "already in flight"):
                self.session.request(0x08, b"\x01", 0.2)

        self.clock.schedule(0.005, reenter)
        self.assertEqual(self.session.request(0x0A, b"", 0.2), self.data)
        self.assertNotIn(0x08, [request.function for request in self.transport.sent])

    def test_identity_mismatch_even_when_version_prefix_matches(self):
        for wrong_uid in (True, False):
            with self.subTest(wrong_uid=wrong_uid):
                def wrong_identity(request):
                    fn = request.function
                    payload = {0xA2: b"other box" if wrong_uid else UID, 0x14: b"113;OTHER"}
                    return Frame(request.address, 0, fn, payload[fn])

                replacement = SimTransport(self.clock, wrong_identity)
                with self.assertRaisesRegex(LinkError, "mismatch"):
                    self.session.reconcile(replacement, 0.2)
                self.assertFalse(self.session.ready)
                sent = [request.function for request in replacement.sent]
                self.assertEqual(sent, [0xA2] if wrong_uid else [0xA2, 0x14])

    def test_transport_disconnect_invalidates_link(self):
        self.clock.schedule(0.005, lambda: setattr(self.transport, "offline", True))
        with self.assertRaisesRegex(LinkError, "transport disconnected"):
            self.session.request(0x0A, b"", 0.2)
        self.assertFalse(self.session.ready)
