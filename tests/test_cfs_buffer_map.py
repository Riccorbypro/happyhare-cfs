# SPDX-License-Identifier: GPL-3.0-only
"""Check wire boundaries of the stationary manual buffer reader."""

import unittest

from klippy.extras.cfs_happy_hare.protocol import Frame, LinkError
from test_read_first import Clock, REPLIES, TX, UID, VERSION
from tools.cfs_buffer_map import monitor


class Endpoint:
    def __init__(self, raw=2, mask=0):
        self.writes = []
        self.closed = False
        self.reply = b""
        self.raw = raw
        self.mask = mask

    def open(self, path):
        return self

    def close(self):
        self.closed = True

    def write(self, data):
        self.writes.append(data)
        if data == TX[0]:
            self.reply = REPLIES[0]
        elif data == TX[1]:
            self.reply = REPLIES[1]
        elif data == TX[2]:
            self.reply = Frame(1, 0, 0x08, bytes((self.mask,))).encode()
        elif data.hex() == "f70103ff0571":
            self.reply = Frame(1, 0, 0x05, bytes((self.raw,))).encode()
        else:
            raise AssertionError(f"Unexpected wire request: {data.hex()}")
        return len(data)

    def read(self, size):
        reply, self.reply = self.reply, b""
        return reply


class BufferMapTests(unittest.TestCase):
    def run_monitor(self, port, expected=(UID, VERSION), health=lambda: None):
        samples = []
        monitor("/dev/never-opened", expected, 1, health, lambda _, raw: samples.append(raw),
                opener=port.open, clock=Clock())
        return samples

    def test_fixed_address_only_and_raw_state_not_inferred(self):
        port = Endpoint(raw=3)
        samples = self.run_monitor(port)
        self.assertEqual(port.writes[:3], list(TX))
        self.assertEqual(port.writes[3:], [bytes.fromhex("f70103ff0571")] * len(samples))
        self.assertGreater(len(samples), 1)
        self.assertEqual(set(samples), {3})
        self.assertTrue(port.closed)

    def test_connected_lane_rejects_manual_probe_before_first_buffer_read(self):
        port = Endpoint(mask=4)
        with self.assertRaisesRegex(LinkError, "connected lane"):
            self.run_monitor(port)
        self.assertEqual(port.writes, list(TX))
        self.assertTrue(port.closed)

    def test_identity_mismatch_closes_after_first_read(self):
        port = Endpoint()
        with self.assertRaisesRegex(LinkError, "UID mismatch"):
            self.run_monitor(port, expected=(UID[::-1], VERSION))
        self.assertEqual(port.writes, [TX[0]])
        self.assertTrue(port.closed)

    def test_idle_guard_is_rechecked_and_closes_on_loss(self):
        port = Endpoint()

        def health():
            if len(port.writes) > 3:
                raise RuntimeError("stationary state lost")

        with self.assertRaisesRegex(RuntimeError, "stationary state lost"):
            self.run_monitor(port, health=health)
        self.assertEqual(len(port.writes), 4)
        self.assertTrue(port.closed)


if __name__ == "__main__":
    unittest.main()
