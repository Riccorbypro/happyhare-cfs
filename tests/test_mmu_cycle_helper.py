# SPDX-License-Identifier: GPL-3.0-only
"""Offline tests of the private, single-use MMU cycle client."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import cfs_load_operator as helper


def completed_cycle(*, continued):
    return dict(motion_locked=True, cfs_serial_open=False, cfs_slot3_trial="complete",
        filament="Unknown" if continued else "Loaded", tool=-1 if continued else 2, gate=-1 if continued else 2,
        ttg_map=[0, 1, 2, 3], cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False),
        cfs_load=dict(cycle=dict(stage="complete", cleared=True, continued=continued, output_confirmed=not continued),
                      arrival=dict(stage6_completed=True, pc14="present", hub_mask="0x04"),
                      grip=dict(extruded_mm=1, neutral=True), nozzle=dict(idle_ack=True, idle_verified=True)))


class CycleHelperTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(TemporaryDirectory()))
        self.source = self.home / "previous.json"
        self.output = self.home / "next.json"
        self.used = self.home / "previous.json.mmu_cycle-used"
        self.proof = self.home / ".cfs-hh-attended-mmu_cycle"
        self.flags = ["mmu_cycle", "--loaded-at-cutoff", "--watching-both-stops",
                      "--from-cycle", str(self.source), "--output", str(self.output)]
        self.prior = completed_cycle(continued=True)
        self.recorded = time.time() - 86400.
        self.state = dict(mmu=completed_cycle(continued=False), extruder=dict(target=0), heater_bed=dict(target=0),
            motion_report=dict(live_velocity=0., live_extruder_velocity=0.), webhooks=dict(state="ready"),
            print_stats=dict(state="standby"), pause_resume=dict(is_paused=False),
            virtual_sdcard=dict(is_active=False, file_path=None))
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        self.preflight = stack.enter_context(patch.object(helper, "_preflight"))
        stack.enter_context(patch.object(helper, "assert_released"))
        self.status = stack.enter_context(patch.object(helper, "_status", return_value=self.state))
        self.query = stack.enter_context(patch.object(helper, "query", side_effect=self.server))
        self.private = stack.enter_context(patch.object(helper, "_private_record",
                                                        return_value=(self.recorded, self.prior)))
        self.reply = {"complete": True}
        self.calls = []

    def server(self, sock, method, params, *, timeout=3):
        self.calls.append(method)
        if method == "cfs_load/attend":
            self.assertEqual(params["operation"], "MMU_CYCLE")
            self.assertEqual(params["confirmation"], "LOADED_AT_CUTOFF")
            self.assertEqual(params["supervision"], "WATCHING_BOTH_STOPS")
            self.assertEqual(params["proof"], self.proof.read_text())
            self.assertEqual(json.loads(params["loaded_record"]), dict(recorded=self.recorded, mmu=self.prior))
            return {"accepted": True, "permit": "a" * 32}
        self.assertEqual(method, "cfs_load/run_cycle")
        self.assertEqual(params, {"permit": "a" * 32})
        self.assertEqual(timeout, 960)
        self.assertTrue(self.used.is_file() and self.proof.is_file())
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def cli(self, *flags):
        out = io.StringIO()
        with (patch.object(sys, "argv", ["helper", "--klippy-socket", "fixture", *flags]),
              redirect_stdout(out), redirect_stderr(io.StringIO())):
            code = helper.main()
        self.assertNotIn("a" * 32, out.getvalue())
        return code, json.loads(out.getvalue())

    def run_cycle(self):
        return helper.run_local(None, "MMU_CYCLE", from_cycle=self.source, watching_both_stops=True)

    def test_after_pull_then_native_cycle_history(self):
        self.assertEqual(self.cli(*self.flags), (0, self.state["mmu"]))
        self.private.assert_called_once_with(self.source, cycle_history=True)
        self.status.assert_called_once_with(Path("fixture"), verify_idle=True)
        self.assertFalse(self.proof.exists())
        self.assertEqual(self.calls, ["cfs_load/attend", "cfs_load/run_cycle"])
        self.prior = json.loads(self.output.read_text())
        self.assertEqual(self.prior, self.state["mmu"])
        self.private.return_value = self.recorded, self.prior
        self.source, self.used = self.output, self.home / "next.json.mmu_cycle-used"
        self.assertEqual(self.run_cycle(), self.state["mmu"])
        self.assertEqual(self.calls, ["cfs_load/attend", "cfs_load/run_cycle"] * 2)
        self.assertFalse(self.proof.exists())

    def test_require_supervision_and_both_files(self):
        for missing in ("--loaded-at-cutoff", "--watching-both-stops", "--from-cycle", "--output"):
            flags = self.flags.copy()
            index = flags.index(missing)
            del flags[index:index + (2 if missing in ("--from-cycle", "--output") else 1)]
            with self.subTest(flag=missing), self.assertRaises(SystemExit):
                self.cli(*flags)
        for kwargs in ({"from_cycle": self.source}, {"watching_both_stops": True},
                       {"from_cycle": self.source, "watching_both_stops": 1}):
            with self.assertRaises(ValueError):
                helper.run_local(None, "MMU_CYCLE", **kwargs)
        self.preflight.assert_not_called()
        self.query.assert_not_called()

    def test_reject_incomplete_history_and_unconfirmed_final_selection(self):
        for part, key, value in (
            ("mmu", "motion_locked", False), ("mmu", "cfs_serial_open", True),
            ("mmu", "cfs_slot3_trial", "failed"), ("mmu", "ttg_map", [2, 1, 0, 3]),
            ("cycle", "stage", "pull"), ("cycle", "cleared", False), ("cycle", "continued", False),
            ("arrival", "stage6_completed", False), ("arrival", "pc14", "clear"), ("arrival", "hub_mask", "0x08"),
            ("grip", "neutral", False), ("grip", "extruded_mm", 0), ("nozzle", "idle_ack", False),
            ("nozzle", "idle_verified", False), ("levels", "toolhead_runout_pin", False),
            ("levels", "cutter_pin", True),
        ):
            with self.subTest(part=part, key=key):
                prior = deepcopy(self.prior)
                fields = dict(mmu=prior, levels=prior["cfs_sensor_levels"], **prior["cfs_load"])
                fields[part][key] = value
                self.private.return_value = self.recorded, prior
                with self.assertRaises(ValueError):
                    self.run_cycle()
        self.query.assert_not_called()
        for key, value in (("tool", 0), ("gate", 1), ("filament", "Unknown")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                helper._check_cycle(dict(self.state["mmu"], **{key: value}))
        self.state["mmu"]["cfs_load"]["cycle"]["output_confirmed"] = False
        with self.assertRaises(ValueError):
            helper._check_cycle(self.state["mmu"])
        self.assertFalse(self.used.exists() or self.proof.exists())

    def test_ambiguous_dispatch_never_retries_or_creates_usable_history(self):
        self.reply = TimeoutError()
        code, diagnostic = self.cli(*self.flags)
        self.assertEqual(code, 1)
        self.assertFalse(diagnostic["complete"])
        self.assertEqual(json.loads(self.output.read_text()), diagnostic)
        self.assertTrue(self.used.is_file())
        self.assertFalse(self.proof.exists())
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            self.run_cycle()
        self.assertEqual(self.calls, ["cfs_load/attend", "cfs_load/run_cycle"])

    def test_sync_failure_blocks_dispatch(self):
        with patch.object(os, "fsync", side_effect=OSError("sync failed")), self.assertRaises(OSError):
            self.run_cycle()
        self.assertEqual(self.calls, ["cfs_load/attend"])
        self.assertTrue(self.used.is_file())
        self.assertFalse(self.proof.exists())

    def test_complete_requires_positive_reply_and_loaded_state(self):
        self.reply = {"complete": 1}
        with self.assertRaises(RuntimeError):
            self.run_cycle()
        self.status.assert_not_called()
        self.reply = {"complete": True}
        self.source, self.used = self.home / "other.json", self.home / "other.json.mmu_cycle-used"
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            self.run_cycle()
        # A distinct completed cycle can be considered, but a positive
        # reply still needs the matching physical result.
        self.prior["cfs_load"]["cycle"]["baseline"] = -131.25
        self.state["mmu"] = self.prior
        with self.assertRaises(ValueError):
            self.run_cycle()
        self.assertFalse(self.proof.exists())

    def test_only_final_output_can_use_cycle_proof(self):
        prompt = dict(pending=True, stage="OUTPUT", challenge="b" * 32, seconds_remaining=10.)
        self.query.side_effect = lambda sock, method, params=None: (
            prompt if method == "cfs_rewind/stop_prompt" else {"accepted": True})
        self.private.return_value = time.time(), "c" * 64
        self.assertEqual(self.cli("status"), (0, prompt))
        args = ["confirm", "--challenge", prompt["challenge"], "--stage"]
        for stage, answer, flags in (("OUTPUT", "PURGED", []), ("OUTPUT", "ABORT", ["--after-pull"]),
                                     ("START", "PURGED", []), ("OUTPUT", "STOPPED", ["--mmu-cycle"]),
                                     ("FINISH", "ABORT", ["--mmu-cycle"]), ("ARRIVAL", "STOPPED", ["--mmu-cycle"])):
            prompt["stage"] = stage
            self.assertEqual(self.cli(*args, stage, "--answer", answer, *flags), (1, {"accepted": False}))
        with self.assertRaises(SystemExit):
            self.cli(*args, "OUTPUT", "--answer", "PURGED", "--mmu-cycle", "--after-pull")
        self.private.assert_not_called()
        prompt["stage"] = "OUTPUT"
        for answer in ("PURGED", "ABORT"):
            self.assertEqual(self.cli(*args, "OUTPUT", "--answer", answer, "--mmu-cycle"), (0, {"accepted": True}))
            self.private.assert_called_with(self.proof, credential=True)
            self.query.assert_called_with(Path("fixture"), "cfs_rewind/confirm_stop",
                dict(stage="OUTPUT", answer=answer, challenge=prompt["challenge"], proof="c" * 64))


class HistoryFileTests(unittest.TestCase):
    def test_age_exception_only_for_private_history_and_never_for_proofs(self):
        # Model POSIX file metadata even when running the offline tests on Windows.
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=1, st_mtime=time.time() - 86400.)
        local = SimpleNamespace(open=os.open, fstat=lambda fd: info, getuid=lambda: 1, O_NOFOLLOW=0, O_NONBLOCK=0)
        with TemporaryDirectory() as directory, patch.object(helper, "os", local):
            source = Path(directory) / "record"
            source.write_text("{}")
            self.assertEqual(helper._private_record(source, cycle_history=True), (info.st_mtime, {}))
            for flags in ({}, {"credential": True}, {"credential": True, "cycle_history": True}):
                with self.assertRaises(RuntimeError):
                    helper._private_record(source, **flags)
            for field, value in (("st_mode", stat.S_IFREG | 0o644), ("st_uid", 2), ("st_mtime", time.time() + 60.)):
                with patch.object(info, field, value), self.assertRaises(RuntimeError):
                    helper._private_record(source, cycle_history=True)
