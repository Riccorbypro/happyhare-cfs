# SPDX-License-Identifier: GPL-3.0-only
"""Read-only compatibility checks using miniature source and manifest fixtures."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import install_offline as installer


class InstallCheckTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())) / "private-home"
        self.kalico = self.home / "klipper"
        self.extras = self.kalico / "klippy/extras"
        self.extras.mkdir(parents=True)
        (self.extras / "host.py").write_bytes(b"pinned host")
        self.hh = self.home / "Happy-Hare"
        source = self.hh / "extras"
        (source / "mmu").mkdir(parents=True)
        for name in ("mmu_machine.py", "mmu_stepper.py", "mmu/core.py"):
            (source / name).write_text(name)
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(installer, "KALICO_PIN",
                                       installer.fingerprint(self.kalico / "klippy", ["extras/host.py"])))
        self.enterContext(patch.object(installer, "HH_PIN", installer.fingerprint(source, installer.python_files(source))))
        for operation in ("install", "uninstall", "bundle", "copy_sources", "TemporaryDirectory"):
            self.enterContext(patch.object(installer, operation, side_effect=AssertionError(operation)))

    def _snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None) for p in self.home.rglob("*")}

    def check(self, *options, expected=0):
        output = StringIO()
        before = self._snapshot()
        with (patch.object(sys, "argv", ["installer", "check", *map(str, options)]),
              redirect_stdout(output), redirect_stderr(output)):
            try:
                installer.main()
            except SystemExit as error:
                code = error.code
            else:
                code = 0
        report = output.getvalue()
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(code, expected, report)
        self.assertNotIn("private-home", report)
        self.assertNotIn("private-data", report)
        return report

    def test_supported_default_and_explicit_trees(self):
        for options in ((), ("--kalico", self.kalico, "--happy-hare", self.hh)):
            report = self.check(*options)
            self.assertIn("10fcfc3", report)
            self.assertIn("c096ee2", report)
            self.assertIn("install", report)

    def test_missing_paths_and_wrong_pins(self):
        for flag in ("--kalico", "--happy-hare"):
            self.assertIn(flag, self.check(flag, self.home / "absent", expected=1))
        (self.hh / "extras/mmu/core.py").write_bytes(b"private-data")
        self.assertIn("c096ee2", self.check(expected=1))
        (self.extras / "host.py").write_bytes(b"private-data")
        self.assertIn("10fcfc3", self.check(expected=1))

    def test_conflict_and_existing_manifest(self):
        (self.extras / "mmu").mkdir()
        self.assertIn("conflict", self.check(expected=1).lower())
        (self.extras / "cfs_happy_hare").mkdir()
        for name in ("mmu_machine.py", "mmu_stepper.py", "mmu/test.py", "cfs_happy_hare/test.py"):
            (self.extras / name).write_bytes(b"fixture")
        manifest = self.extras / installer.MANIFEST
        manifest.write_text(json.dumps(installer.hashes(self.extras, installer.managed_sources(self.extras))))
        report = self.check("--happy-hare", self.home / "absent")
        self.assertIn("already installed", report.lower())
        self.assertIn("verified", report.lower())
        (self.extras / "mmu/private-data.txt").write_bytes(b"private-data")
        self.assertIn("manifest", self.check(expected=1).lower())
        manifest.write_text("private-data")
        self.assertIn("manifest", self.check(expected=1).lower())

    def test_git_only_reads_local_commit_and_tree(self):
        (self.kalico / ".git").mkdir()
        with patch.object(subprocess, "check_output", side_effect=[
                installer.KALICO_REVISION, "klippy/extras/host.py\0"]) as git:
            self.check()
        self.assertEqual([call.args[0][1] for call in git.call_args_list], ["rev-parse", "ls-tree"])
        for call in git.call_args_list:
            self.assertEqual(call.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(call.kwargs["env"]["GIT_NO_LAZY_FETCH"], "1")
            self.assertEqual(call.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            self.assertIsNotNone(call.kwargs["stderr"])
        for failure in ("private-data", subprocess.CalledProcessError(1, "private-data")):
            with patch.object(subprocess, "check_output", side_effect=[failure]):
                self.assertIn("10fcfc3", self.check(expected=1))
