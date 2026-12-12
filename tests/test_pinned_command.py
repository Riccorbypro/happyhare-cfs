# SPDX-License-Identifier: GPL-3.0-only
"""Run the actual pinned command registry and G-code argument class with a simulated MMU."""

from hashlib import sha256
from importlib import import_module
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import klippy
import klippy.extras
from klippy.extras.cfs_happy_hare.happy_hare import ExternalToolChange
from klippy.extras.cfs_happy_hare.unit import Action, Path as FilamentPath, Selection

from sim import Rig

PATCH = Path(__file__).resolve().parents[1] / "patches" / "happy-hare-c096ee2-external-cfs.patch"
HH_FILES = {
    "extras/mmu/commands/mmu_change_tool.py": "96924c4d22b22099338b980cff2538bc465668b97fcf0c008c0b788551a97000",
    "extras/mmu/commands/mmu_base_command.py": "1630329fe08e2ae29f192f5b8c270bf21acfe5623190d01d9db891f3b02da130",
}
KALICO_FILES = {
    "klippy/gcode.py": "d5d90f3e71c0e0af092bd73f4a2f7a2c725aa867dc798926791d2c498ce7cf96",
    "klippy/mathutil.py": "2731edcd60b6c34a2c92e6a94d80d04e54b576883951af265aff93d90b395b43",
    "klippy/queuelogger.py": "1a6703bf2b08f0be72b2d2de4e35bfaa4e545c56f8545c18093ce85131b0d13f",
}


def check_sources(root, digests):
    for name, expected in digests.items():
        content = (root / name).read_bytes().replace(b"\r\n", b"\n")
        if sha256(content).hexdigest() != expected:
            raise AssertionError(f"Pinned source mismatch: {root / name}")


class MockGcode:
    def __init__(self):
        self.commands = {}

    def register_command(self, name, command, desc):
        self.commands[name] = command

    def respond_info(self, *args):
        pass

    def respond_raw(self, *args):
        pass


class PinnedCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hh_source = os.environ.get("CFS_HH_SOURCE")
        kalico_source = os.environ.get("CFS_KALICO_SOURCE")
        if not hh_source or not kalico_source:
            raise unittest.SkipTest("Set CFS_HH_SOURCE and CFS_KALICO_SOURCE for pinned integration")
        hh = Path(hh_source).resolve()
        kalico = Path(kalico_source).resolve()
        check_sources(hh, HH_FILES)
        check_sources(kalico, KALICO_FILES)

        directory = cls.enterClassContext(TemporaryDirectory(prefix="cfs-hh-command-"))
        temporary = Path(directory)
        # Use the upstream discovery code with only the command under test
        # present. Other commands import Klipper rails and unrelated extras.
        extras = (
            "__init__.py", "commands/__init__.py", "mmu_constants.py", "mmu_utils.py",
            "unit/__init__.py", "unit/mmu_calibrator.py",
        )
        for name in (*HH_FILES, *(f"extras/mmu/{item}" for item in extras)):
            target = temporary / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(hh / name, target)
        subprocess.run(["git", "apply", "--check", str(PATCH)], cwd=temporary, check=True)
        subprocess.run(["git", "apply", str(PATCH)], cwd=temporary, check=True)
        cls.enterClassContext(patch.object(
            klippy.extras, "__path__", [*klippy.extras.__path__, str(temporary / "extras")],
        ))
        cls.enterClassContext(patch.object(
            klippy, "__path__", [*klippy.__path__, str(kalico / "klippy")],
        ))
        registry = import_module("klippy.extras.mmu.commands").COMMAND_REGISTRY
        gcode = import_module("klippy.gcode")
        cls.command_class = registry["MmuChangeToolCommand"]
        cls.gcode_class = gcode.GCodeCommand
        cls.dispatch_class = gcode.GCodeDispatch
        cls.command_error = gcode.CommandError

    def setUp(self):
        self.rig = Rig()
        self.host = self.rig.host
        self.host.gcode = MockGcode()
        self.host.printer = object()
        self.host.log_to_file = lambda *_: None
        self.host.log_error = lambda message: self.rig.log.append(("hh error", message))
        self.host.external_cfs_toolchange = ExternalToolChange(self.rig.unit)
        # The surrogate intentionally has no selector, calibration, or gear/machine APIs.
        self.command_class(self.host)

    def dispatch(self, params=None, command="MMU_CHANGE_TOOL"):
        params = params or {}
        commandline = " ".join([command, *(f"{key}={value}" for key, value in params.items())])
        gcmd = self.gcode_class(self.host.gcode, command, commandline, params, False)
        self.host.gcode.commands["MMU_CHANGE_TOOL"](gcmd)

    def kalico(self):
        dispatch = self.dispatch_class(Mock())
        dispatch.register_command("T2", self.host.external_cfs_toolchange.run)
        dispatch.register_command("MMU_CHANGE_TOOL", self.host.gcode.commands["MMU_CHANGE_TOOL"])
        dispatch._handle_ready()
        return dispatch

    def test_registered_command_loads_and_swaps_with_happy_hare_gate_map(self):
        self.dispatch({"TOOL": "0", "SKIP_PURGE": "1", "RESTORE": "0"})
        self.assertEqual(self.host.selection, Selection(FilamentPath.LOADED, 0, 2))
        self.assertNotIn(Action.PURGE, [entry[1] for entry in self.rig.log if entry[0] == "move"])
        self.dispatch({"GATE": "1"})
        self.assertEqual(self.host.selection, Selection(FilamentPath.LOADED, 3, 1))
        self.dispatch(command="T1")
        self.assertEqual(self.host.selection, Selection(FilamentPath.LOADED, 1, 0))
        dispatch = self.kalico()
        for line, tool, gate in (("t2 ; slicer comment", 2, 3),
                                 ("MMU_CHANGE_TOOL TOOL=1 QUIET=1 ; slot=1", 1, 0),
                                 ("MMU_CHANGE_TOOL GATE=2 QUIET=0", 0, 2)):
            with self.subTest(line=line):
                dispatch.run_script_from_command(line)
                self.assertEqual(self.host.selection, Selection(FilamentPath.LOADED, tool, gate))

    def test_error_through_registered_command_pauses_without_stock_recovery(self):
        self.dispatch({"TOOL": "0"})
        self.rig.log.clear()
        self.rig.faults.cutter_trigger = "missing"
        with self.assertRaisesRegex(self.command_error, "full-depth"):
            self.dispatch({"TOOL": "1"})
        self.assertTrue(self.host.paused)
        self.assertEqual(self.host.selection, Selection(FilamentPath.UNKNOWN))
        self.assertEqual([e[1] for e in self.rig.log if e[0] == "move"],
                         [Action.PARK, Action.CUT_ADVANCE])
        log = self.rig.log[:]
        with self.assertRaisesRegex(self.command_error, "locked or busy"):
            self.dispatch({"TOOL": "2"})
        self.assertEqual(self.rig.log, log)

    def test_ambiguous_parameters_or_unsafe_bypass_dispatch_no_motion(self):
        for params in ({"GATE": "1", "TOOL": "0"}, {"TOOL": "0", "SKIP_TIP": "1"},
                       {"TOOL": "0", "SLICER_PURGE": "3.4"}, {"TOOL": "4"}):
            with self.subTest(params=params), self.assertRaises(self.command_error):
                self.dispatch(params)
        dispatch = self.kalico()
        with patch.object(dispatch, "_respond_error"):
            for line in ("T2 X1", "T2 T2", "T2 T3", "T2 SKIP_PURGE=1", "T2 QUIET=1",
                         "MMU_CHANGE_TOOL TOOL=0 TOOL=2", "MMU_CHANGE_TOOL TOOL=2 SKIP_TIP=1 SKIP_TIP=0",
                         "MMU_CHANGE_TOOL TOOL=2 QUIET=-1", "MMU_CHANGE_TOOL GATE=1 QUIET=2",
                         "MMU_CHANGE_TOOL TOOL=2 QUIET=maybe", "MMU_CHANGE_TOOL TOOL=2 FORCE=1",
                         "MMU_CHANGE_TOOL TOOL=2 BYPASS=1", "MMU_CHANGE_TOOL TOOL=2 STANDALONE=1",
                         "MMU_CHANGE_TOOL TOOL=2 EXTRUDER_ONLY=1", "MMU_CHANGE_TOOL TOOL=2 NEXT_POS=0,0"):
                with self.subTest(line=line), self.assertRaises(self.command_error):
                    dispatch.run_script_from_command(line)
        self.assertEqual(self.rig.log, [])

    def test_stock_command_without_hook_still_runs_stock_disabled_check(self):
        del self.host.external_cfs_toolchange
        self.host.is_enabled = False
        self.dispatch({"TOOL": "0"})
        self.assertIn("MMU is disabled", self.rig.log[0][1])
