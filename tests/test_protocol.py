# SPDX-License-Identifier: GPL-3.0-only
import json
import unittest
from pathlib import Path

from klippy.extras.cfs_happy_hare.protocol import Frame, FrameParser, crc8, slot_mask


class FrameTests(unittest.TestCase):
    def test_crc_check_vector_and_all_slot_masks(self):
        self.assertEqual(crc8(b"123456789"), 0xF4)
        self.assertEqual([slot_mask(slot) for slot in range(4)], [1, 2, 4, 8])
        for slot in (-1, 4, True):
            with self.assertRaises(ValueError):
                slot_mask(slot)

    def test_replay_every_chunk_size(self):
        fixture = Path(__file__).parent / "fixtures" / "k1c_wire_examples.json"
        trace = json.loads(fixture.read_text(encoding="utf-8"))
        for entry in trace["frames"]:
            frame = Frame(
                entry["address"], entry["status"], entry["function"],
                bytes.fromhex(entry["data"]),
            )
            raw = bytes.fromhex(entry["wire"])
            self.assertEqual(frame.encode(), raw)
            for size in range(1, len(raw) + 1):
                parser = FrameParser()
                frames = []
                for i in range(0, len(raw), size):
                    frames.extend(parser.feed(raw[i:i + size]))
                self.assertEqual(frames, [frame])

    def test_noise_bad_crc_and_concatenated_frames(self):
        first = Frame(1, 0, 0x08, b"\x04")
        second = Frame(1, 0, 0x14, b"113,SYNTHETIC")
        corrupt = first.encode()[:-1] + bytes([first.encode()[-1] ^ 0x80])
        parser = FrameParser()
        self.assertEqual(parser.feed(b"noise\xf7\x01\x02" + corrupt[:4]), [])
        self.assertEqual(
            parser.feed(corrupt[4:] + first.encode() + second.encode()), [first, second]
        )

    def test_valid_payload_can_contain_a_complete_frame(self):
        nested = Frame(1, 0, 0x10).encode()
        outer = Frame(1, 0, 0x14, nested + b"tail")
        parser = FrameParser()
        self.assertEqual(parser.feed(outer.encode()[:-4]), [])
        self.assertEqual(parser.feed(outer.encode()[-4:]), [outer])
