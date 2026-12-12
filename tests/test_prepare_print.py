# SPDX-License-Identifier: GPL-3.0-only
"""Offline preparation and strict revalidation of bounded CFS SD jobs."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from klippy.extras.cfs_happy_hare.print_job import MAX_BYTES, load_job
from klippy.extras.cfs_happy_hare.protocol import CfsError
from tools.prepare_print import main


TOOL = Path(__file__).resolve().parents[1] / "tools" / "prepare_print.py"
LIMITS = ["--x-max", "205", "--safe-y", "191", "--z-max", "202"]
BASE = b"G90\nM83\nG1 X205 Y191 Z202 E2 F1200\n"


class PreparePrintTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.source = self.root / "source.gcode"
        self.output = self.root / "new job.gcode"

    def load(self, path):
        sd = SimpleNamespace(sdcard_dirname=str(self.root))
        geometry = dict(axis_minimum=(0., 0., 0.), axis_maximum=(205., 210., 202.))
        return load_job(sd, path.name, None, SimpleNamespace(safe_y=191.), geometry)

    def reject(self, data, limits=LIMITS):
        self.source.write_bytes(data)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            main([str(self.source), str(self.output), *limits])
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.source.read_bytes(), data)
        self.assertFalse(self.output.exists())

    def test_cli_preserves_every_input_byte_and_reports_exact_digest(self):
        data = (b"; first\r\nG90\r\nM83 ; relative\r\nG0 X10 Y100 Z.2 F1200\r\n"
                b"G1 X11 E1.5\r\nG1 E-.5\r\nG1 E.50\r\n; travel\r\n"
                b"  G1 X+12.0 E.000000001 ; tiny\r\n")
        self.source.write_bytes(data)
        result = subprocess.run([sys.executable, "-B", str(TOOL), self.source.name, self.output.name, *LIMITS],
                                cwd=self.root, text=True, capture_output=True, check=True)
        expected = data.replace(b"  G1 X", b"M400\r\n  G1 X") + b"M400\r\n"
        self.assertEqual(self.output.read_bytes(), expected)
        self.assertEqual(self.source.read_bytes(), data)
        self.assertIn(sha256(expected).hexdigest(), result.stdout)
        self.assertIn("inserted 2 M400", result.stdout)
        self.assertEqual(set(self.root.iterdir()), {self.source, self.output})
        with self.load(self.output) as checked:
            self.assertEqual(checked.net_e, 1.500000001)
        with self.assertRaises(CfsError):
            self.load(self.source)

    def test_reverse_budget_and_explicit_barriers_are_independent(self):
        data = BASE + b"M400 ; existing\nG1 E-1.2\nG1 E1\nG1 E-1.1\nG1 E1.3\nM400\n; end\n"
        self.source.write_bytes(data)
        with redirect_stdout(StringIO()):
            main([str(self.source), str(self.output), *LIMITS])
        expected = data.replace(b"G1 E-1.1", b"M400\nG1 E-1.1")
        self.assertEqual(self.output.read_bytes(), expected)
        again = self.root / "again.gcode"
        with redirect_stdout(StringIO()):
            main([str(self.output), str(again), *LIMITS])
        self.assertEqual(again.read_bytes(), expected)
        with self.load(again) as checked:
            self.assertEqual(checked.net_e, 2.)

    def test_outstanding_retraction_rejected_by_helper_and_strict_sd_reader(self):
        data = BASE + b"M400\nG1 E-.000000001\nM400\n"
        self.reject(data)
        with self.assertRaisesRegex(CfsError, "outstanding retraction"):
            self.load(self.source)

    def test_no_interpolation_or_budget_refunds(self):
        for tail in (b"G1 X20 E2.000000001\n", b"G1 E-2.000000001\nG1 E2\nG1 E.1\n",
                     b"G1 E-1.5\nM400\nG1 E-.6\nM400\nG1 E2\nG1 E.1\n",
                     b"G1 E2\n"*74 + b"G1 E-.1\nG1 E.1\n"):
            with self.subTest(tail=tail[:40]):
                self.reject(BASE + tail)
        self.reject(BASE + b"\n"*(MAX_BYTES - len(BASE)))

    def test_no_silent_repair_of_unknown_commands_or_input_modes(self):
        for line in (b"START_PRINT", b"G28", b"G91", b"M82", b"M83", b"G90", b"T0", b"G92 E0",
                     b"M400 S1", b"g1 x20", b"G1 E1 E1", b"G1 X1e2", b"G0 F0 X10", b"G1 X5\rG1 E1",
                     b"; INTERRUPT", b"; \xff"):
            with self.subTest(line=line):
                self.reject(BASE + line + b"\n")
        for data in (BASE[:-1], BASE[4:], BASE.replace(b"M83", b"M82")):
            self.reject(data)

    def test_explicit_bounds_and_optional_minima(self):
        for move in (b"X-1", b"Y-1", b"Z-.1", b"X205.1", b"Y191.1", b"Z202.1"):
            self.reject(BASE + b"G0 " + move + b"\n")
        for limits in (LIMITS[2:], LIMITS[:-2], LIMITS[:2] + LIMITS[4:],
                       ["--x-max", "inf", *LIMITS[2:]], [*LIMITS, "--y-min", "nan"]):
            self.reject(BASE, limits)
        data = BASE + b"G0 X-1 Y-2\n"
        self.source.write_bytes(data)
        with redirect_stdout(StringIO()):
            main([str(self.source), str(self.output), *LIMITS, "--x-min", "-1", "--y-min", "-2"])
        self.assertEqual(self.output.read_bytes(), data + b"M400\n")

    def test_exclusive_creation_and_write_failure(self):
        self.source.write_bytes(BASE)
        self.output.write_bytes(b"keep")
        for target in (self.output, self.source, self.root / ".hidden", self.root / "missing" / "job"):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main([str(self.source), str(target), *LIMITS])
        self.assertEqual(self.output.read_bytes(), b"keep")
        self.assertEqual(self.source.read_bytes(), BASE)
        self.output = self.root / "partial.gcode"
        with patch("os.fsync", side_effect=OSError("write failure")):
            self.reject(BASE)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"source.gcode", "new job.gcode"})

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_output_never_follows_links(self):
        self.source.write_bytes(BASE)
        link = self.root / "alias"
        link.symlink_to(self.root, target_is_directory=True)
        self.output.symlink_to(self.root / "new.gcode")
        for target in (link / "new.gcode", self.output):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main([str(self.source), str(target), *LIMITS])
        self.assertFalse((self.root / "new.gcode").exists())


if __name__ == "__main__":
    unittest.main()
