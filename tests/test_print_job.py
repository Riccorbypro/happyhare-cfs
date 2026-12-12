# SPDX-License-Identifier: GPL-3.0-only
"""Offline validation of the bounded Kalico virtual SD job snapshot."""

from hashlib import sha256
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from klippy.extras.cfs_happy_hare.print_job import MAX_BYTES, load_job
from klippy.extras.cfs_happy_hare.protocol import CfsError


JOB = (b"; Test line\r\nG90\r\n\r\nM83 ; relative E\r\nG0 X10.1 Y285 Z0.3 F1200\r\n"
       b"G1 X20 E1.75\r\nG1 E-.25 F120\r\nM400\r\nG1 E.25\r\nM400\r\n; end\r\n")


def job(moves):
    return f"G90\nM83\n{moves}\nM400\n".encode("ascii")


class PrintJobTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "test line.gcode"
        self.sd = SimpleNamespace(sdcard_dirname=str(self.root))
        self.geometry = dict(axis_minimum=(-2., -2., -10., 0.), axis_maximum=(306., 306., 300., 0.))
        self.layout = SimpleNamespace(safe_y=285.)

    def load(self, data=JOB):
        self.path.write_bytes(data)
        return load_job(self.sd, self.path.name, sha256(data).hexdigest(), self.layout, self.geometry)

    def test_snapshot_preserves_bytes_size_name_and_net_without_reopening(self):
        self.path.write_bytes(JOB)
        with load_job(self.sd, "/" + self.path.name, sha256(JOB).hexdigest(), self.layout, self.geometry) as stream:
            self.path.write_bytes(b"M112\n")
            self.assertIsInstance(stream, io.StringIO)
            self.assertEqual(stream.name, str(self.path))
            self.assertEqual(stream.sha256, sha256(JOB).hexdigest())
            self.assertEqual((stream.size, stream.tell(), stream.net_e), (len(JOB), 0, 1.75))
            self.assertEqual(stream.read().encode("ascii"), JOB)
            stream.seek(JOB.index(b"G1"))
            self.assertEqual(stream.readline(), "G1 X20 E1.75\r\n")

    def test_digest_is_lowercase_and_over_exact_bytes(self):
        self.path.write_bytes(JOB)
        for digest in (sha256(JOB.replace(b"\r", b"")).hexdigest(), sha256(JOB).hexdigest().upper(),
                       "0" * 64, "a" * 63, "0" * 64 + "\n", "", False, 0, b"a" * 64):
            with self.subTest(digest=digest), self.assertRaises(CfsError):
                load_job(self.sd, self.path.name, digest, self.layout, self.geometry)

    def test_standard_mode_snapshot_matches_virtual_sd_dispatch_offsets(self):
        for ending in (b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                # Split the CRLF pair at Kalico's 8192-byte read boundary.
                prefix = (b";" + b"x" * (255 - len(ending)) + ending) * 31
                data = prefix + b";" + b"y" * 254 + ending + JOB.replace(b"\r\n", ending)
                self.path.write_bytes(data)
                with load_job(self.sd, self.path.name, None, self.layout, self.geometry) as stream:
                    self.path.write_bytes(b"M112\n")
                    self.assertEqual(stream.sha256, sha256(data).hexdigest())
                    self.assertEqual((stream.size, stream.net_e), (len(data), 1.75))
                    # virtual_sdcard.work_handler splits only on LF and
                    # adds one byte to each dispatched line's encoded length.
                    position, partial = 0, ""
                    while chunk := stream.read(8192):
                        lines = (partial + chunk).split("\n")
                        partial = lines.pop()
                        for line in lines:
                            next_position = position + len(line.encode()) + 1
                            self.assertEqual(data[position:next_position], line.encode() + b"\n")
                            position = next_position
                    self.assertEqual((position, partial), (len(data), ""))

    def test_standard_mode_keeps_job_and_path_limits(self):
        for data in (b"\n" * MAX_BYTES + JOB, JOB[:-1], b"; INTERRUPT\n" + JOB, JOB + b"T1\nM400\n",
                     job("G1 X10 Y286 E1 F1200"), job("G1 E2.1 F120"), job("G1 E2 F120\nM400\n" * 76)):
            self.path.write_bytes(data)
            with self.subTest(start=data[:25]), self.assertRaises(CfsError):
                load_job(self.sd, self.path.name, None, self.layout, self.geometry)
        self.path.write_bytes(JOB)
        with self.assertRaises(CfsError):
            load_job(self.sd, "./" + self.path.name, None, self.layout, self.geometry)

    def test_root_regular_files_only(self):
        self.path.write_bytes(JOB)
        (self.root / "sub").mkdir()
        for name in ("../test line.gcode", "./test line.gcode", "sub/../test line.gcode", "//test line.gcode",
                     "sub", "missing.gcode", "C:\\file", "test line.gcode:stream", "a\x00b", "", None):
            with self.subTest(name=name), self.assertRaises(CfsError):
                load_job(self.sd, name, sha256(JOB).hexdigest(), self.layout, self.geometry)
        with patch("os.path.samestat", return_value=False), self.assertRaises(CfsError):
            self.load()

    @unittest.skipUnless(os.name == "posix", "POSIX special files and directory descriptors")
    def test_rejects_file_and_directory_links_and_fifo(self):
        self.path.write_bytes(JOB)
        (self.root / "link.gcode").symlink_to(self.path)
        (self.root / "alias").symlink_to(self.root, target_is_directory=True)
        os.mkfifo(self.root / "pipe.gcode")
        for directory, name in ((self.root, "link.gcode"), (self.root / "alias", self.path.name),
                                (self.root, "pipe.gcode")):
            self.sd.sdcard_dirname = str(directory)
            with self.subTest(name=name), self.assertRaises(CfsError):
                load_job(self.sd, name, sha256(JOB).hexdigest(), self.layout, self.geometry)

    def test_file_line_and_encoding_limits(self):
        prefix = b";" + b"a" * 255 + b"\n"
        self.assertEqual(self.load(prefix + JOB).size, len(prefix + JOB))
        for data in (b"", b";" + prefix + JOB, b"\n" * (MAX_BYTES + 1 - len(JOB)) + JOB,
                     b";\xff\n" + JOB, b";\x00\n" + JOB, b";\rX\n" + JOB, JOB[:-1],
                     b"; INTERRUPT\n" + JOB, b"; interrupt\n" + JOB):
            with self.subTest(size=len(data), start=data[:20]), self.assertRaises(CfsError):
                self.load(data)

    def test_requires_exact_modes_and_drained_end(self):
        for data in (JOB.replace(b"G90", b"G91"), JOB.replace(b"M83", b"M82"),
                     JOB.replace(b"G90", b"M83").replace(b"M83 ;", b"G90 ;"),
                     JOB.replace(b"G90", b"G90 X1"), JOB.replace(b"M400", b"M400 S0"),
                     JOB + b"G1 X10\n", JOB + b"M83\n", b"\nG90\nM83\nM400\n"):
            with self.subTest(data=data), self.assertRaises(CfsError):
                self.load(data)

    def test_no_other_commands_or_ambiguous_words(self):
        for line in ("M25", "G28", "G91", "G92 E0", "M220 S200", "T0", "MMU_LOAD", "PAUSE",
                     "SDCARD_LOOP_BEGIN COUNT=0", "START_PRINT", "N1 G1 X0 *4", "#include", "g1 X1",
                     "G1X1", "G1 X2Y2", "G1 E1E1", "G1 X1 X2", "G1 X1 F60 F60", "G1 Xnan",
                     "G0 X1e2", "G1 F+inf", "G1 Z1.2.3", "G1", "G1 Y", "G1 A2", "G1 X2 M112",
                     "G1 X2\tY2", "G1 X{printer.toolhead.position.x}", "G1 E0.0000000001"):
            with self.subTest(line=line), self.assertRaises(CfsError):
                self.load(job("G1 X10 E.5 F600\n" + line))

    def test_geometry_and_feed_limits_apply_to_all_moves(self):
        self.assertEqual(self.load(job("G0 X-2 Y-2 Z300 F6000\nG1 X306 Y285 Z0.2 E1 F60")).net_e, 1.)
        for move in ("G1 X1 E1", "G1 X-2.01 E1 F600", "G1 X306.01 E1 F600", "G1 E1 F600\nG0 Y285.01",
                     "G1 Y-3 E1 F600", "G1 Z-.01 E1 F600", "G1 Z301 E1 F600", "G1 E1 F6001",
                     "G0 X1 F0\nG1 E1 F600", "G1 E1 F-1", "G1 E1 F59"):
            with self.subTest(move=move), self.assertRaises(CfsError):
                self.load(job(move))
        for safe_y in (None, float("nan"), 310., -3., True):
            self.layout.safe_y = safe_y
            with self.subTest(safe_y=safe_y), self.assertRaises(CfsError):
                self.load()
        self.layout.safe_y = 285.
        for bad in ((), (1, 2), (float("inf"), 300, 300), (False, 300, 300), (-3, 300, 300)):
            self.geometry["axis_maximum"] = bad
            with self.subTest(axis_maximum=bad), self.assertRaises(CfsError):
                self.load()

    def test_budget_is_exact_and_retractions_cannot_refund_it(self):
        many = "G1 E2 F120\nM400\n" * 75
        self.assertEqual(self.load(job(many)).net_e, 150.)
        self.assertEqual(self.load(job("G1 E.1 F120\n" * 20)).net_e, 2.)
        for moves in (many + "G1 E.000000001", "G1 E2.000000001 F120", "G1 E1 F120\nG1 E1.1",
                      "G1 E1.5 F120\nG1 E-1\nG1 E1", "G1 E-1 F120\nM400\nG1 E-1.1\nM400\nG1 E2\nM400\nG1 E2",
                      "G1 E-2.1 F120\nM400\nG1 E2\nM400\nG1 E2", "G1 E1 F120\nG1 E-1", "G1 E-.1 F120"):
            with self.subTest(moves=moves[-50:]), self.assertRaises(CfsError):
                self.load(job(moves))


if __name__ == "__main__":
    unittest.main()
