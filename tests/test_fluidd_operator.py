# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the local Fluidd operator with synthetic Klippy state and no serial device."""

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
from test_fluidd_evidence import loaded, paired, unloaded
from test_mmu_cycle import history


LOAD, UNLOAD = "FLUIDD_LOAD", "FLUIDD_UNLOAD"
COMMAND = {LOAD: "MMU_LOAD TOOL=2 RESTORE=0", UNLOAD: "MMU_UNLOAD RESTORE=0"}
CONFIRM = {LOAD: "CLEAR_AT_CUTOFF", UNLOAD: "LOADED_AT_CUTOFF"}


def finished(operation):
    return loaded() if operation == LOAD else unloaded()


class FluiddOperatorTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(TemporaryDirectory()))
        # Allow for filesystem timestamp rounding when immediately opening
        # synthetic credentials. Production still rejects future timestamps.
        stack.enter_context(patch.object(helper.time, "time", return_value=time.time() + 2.))
        self.source, self.output = self.home / "loaded.json", self.home / "unloaded.json"
        self.operation = UNLOAD
        self.write(paired())
        self.state = dict(mmu=finished(UNLOAD), extruder=dict(target=0), heater_bed=dict(target=0),
                          print_stats=dict(state="standby"), pause_resume=dict(is_paused=False),
                          virtual_sdcard=dict(is_active=False, file_path=None), webhooks=dict(state="ready"),
                          motion_report=dict(live_velocity=0., live_extruder_velocity=0.))
        self.reply = {"complete": True}
        self.calls = []
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.object(helper, "assert_released"))
        self.query = stack.enter_context(patch.object(helper, "query", side_effect=self.rpc))
        self.preflight = stack.enter_context(patch.object(helper, "_preflight"))
        if os.name != "posix":
            # Keep actual file contents and timestamps, emulating just POSIX
            # ownership and private permissions for the Windows test runner.
            fstat = os.fstat
            stack.enter_context(patch.object(os, "fstat", side_effect=lambda fd: SimpleNamespace(
                st_mode=stat.S_IFREG | 0o600, st_uid=1, st_mtime=fstat(fd).st_mtime)))
            stack.enter_context(patch.object(os, "getuid", return_value=1, create=True))
            for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
                stack.enter_context(patch.object(os, flag, 0, create=True))

    def write(self, data):
        self.source.write_text(json.dumps(data))
        self.source.chmod(0o600)

    @property
    def used(self):
        suffix = ".mmu_cycle-used" if self.operation == UNLOAD else ".fluidd_load-used"
        return self.source.with_name(self.source.name + suffix)

    @property
    def marker(self):
        return self.home / (".cfs-hh-attended-" + self.operation.lower())

    def rpc(self, sock, method, params, *, timeout=3):
        if method == "objects/query":
            return {"status": self.state}
        self.assertEqual(method, "cfs_fluidd/attend")
        self.calls.append(params["operation"])
        self.assertEqual(timeout, 900)
        self.assertTrue(self.used.is_file() and self.marker.is_file())
        if os.name == "posix":
            for path in (self.used, self.marker, self.output):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertRegex(self.marker.read_text(), "^[0-9a-f]{64}$")
        self.assertEqual(params, dict(operation=self.operation, confirmation=CONFIRM[self.operation],
                     supervision="WATCHING_BOTH_STOPS", proof=self.marker.read_text(),
                     record=json.dumps(dict(recorded=self.source.stat().st_mtime, mmu=json.loads(self.source.read_text())))))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def flags(self):
        return [self.operation.lower(), "--" + CONFIRM[self.operation].lower().replace("_", "-"),
                "--watching-both-stops", "--from-unload" if self.operation == LOAD else "--from-cycle",
                str(self.source), "--output", str(self.output)]

    def cli(self, *args):
        out = io.StringIO()
        with (patch.object(sys, "argv", ["helper", "--klippy-socket", "fixture", *args]),
              redirect_stdout(out), redirect_stderr(io.StringIO())):
            code = helper.main()
        return code, json.loads(out.getvalue())

    def test_paired_cycle_to_unload_load_and_back(self):
        for n, self.operation in enumerate((UNLOAD, LOAD, UNLOAD)):
            self.state["mmu"] = finished(self.operation)
            self.assertEqual(self.cli(*self.flags()), (0, self.state["mmu"]))
            self.assertEqual(json.loads(self.output.read_text()), self.state["mmu"])
            self.assertFalse(self.marker.exists())
            self.assertTrue(self.used.is_file())
            self.source, self.output = self.output, self.home / f"next-{n}.json"
        self.assertEqual(self.calls, [UNLOAD, LOAD, UNLOAD])

    def test_recent_after_pull_history_and_shared_cycle_consumption(self):
        self.write(history())
        self.assertEqual(self.cli(*self.flags())[0], 0)
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            helper.run_local(None, "MMU_CYCLE", from_cycle=self.source, watching_both_stops=True)
        self.assertEqual(self.calls, [UNLOAD])

    def test_renaming_or_reformatting_a_consumed_record_cannot_rearm(self):
        self.assertEqual(self.cli(*self.flags())[0], 0)
        other = self.home / "copy.json"
        other.write_text(json.dumps(json.loads(self.source.read_text()), indent=2, sort_keys=True))
        other.chmod(0o600)
        for operation in (UNLOAD, "MMU_CYCLE"):
            with self.assertRaisesRegex(RuntimeError, "already been consumed"):
                helper.run_local(None, operation, from_cycle=other, watching_both_stops=True)
        self.assertEqual(self.calls, [UNLOAD])

    def test_mandatory_supervision_and_source_flags(self):
        for self.operation in (UNLOAD, LOAD):
            for start, stop in ((1, 2), (2, 3), (3, 5), (5, 7)):
                with self.assertRaises(SystemExit):
                    self.cli(*(self.flags()[:start] + self.flags()[stop:]))
            source = {"from_unload" if self.operation == LOAD else "from_cycle": self.source}
            for kwargs in (source, dict(watching_both_stops=True), dict(source, watching_both_stops=1)):
                with self.assertRaises(ValueError):
                    helper.run_local(None, self.operation, **kwargs)
        self.preflight.assert_not_called()
        self.query.assert_not_called()

    def test_bad_or_stale_history_fails_before_consumption(self):
        for self.operation in (UNLOAD, LOAD):
            source = finished(LOAD if self.operation == UNLOAD else UNLOAD)
            for age in (1805., -60.):
                self.write(source)
                stamp = time.time() - age
                os.utime(self.source, (stamp, stamp))
                with self.assertRaises(RuntimeError):
                    helper._load_record(self.source, self.operation)
            for prior in (finished(self.operation), dict(complete=False, mmu=source),
                          dict(source, cfs_slot3_trial="failed"), dict(source, motion_locked=False)):
                self.write(prior)
                with self.assertRaises(ValueError):
                    helper._load_record(self.source, self.operation)
            self.assertFalse(self.used.exists() or self.marker.exists())
        self.query.assert_not_called()

    def test_failed_dispatch_or_final_checks_do_not_create_reusable_history(self):
        for n, reply in enumerate((TimeoutError(), {"complete": 1}, {"complete": False, "reason": "stopped"},
                                   {"complete": True})):
            self.source, self.output = self.home / f"loaded-{n}", self.home / f"result-{n}"
            sample = finished(LOAD)
            sample["cfs_load"]["cycle"]["completed_at"] -= n
            self.write(sample)
            self.reply = reply
            if isinstance(reply, dict) and reply.get("complete") is True:
                self.state["motion_report"]["live_velocity"] = 1.
            code, data = self.cli(*self.flags())
            self.assertEqual((code, data), (1, dict(complete=False, mmu=self.state["mmu"])))
            with self.assertRaises(ValueError):
                helper._load_record(self.output, LOAD)
            self.assertTrue(self.used.is_file())
            self.assertFalse(self.marker.exists())
            with self.assertRaisesRegex(RuntimeError, "already been consumed"):
                helper.run_local(None, UNLOAD, from_cycle=self.source, watching_both_stops=True)
        self.assertEqual(self.calls, [UNLOAD] * 4)

    def test_sync_failure_prevents_dispatch(self):
        with patch.object(os, "fsync", side_effect=OSError("sync failed")), self.assertRaises(OSError):
            helper.run_local(None, UNLOAD, from_cycle=self.source, watching_both_stops=True)
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.used.is_file())
        self.query.assert_not_called()

    def test_command_selection_sensor_and_physical_confirmation_must_agree(self):
        for op in (LOAD, UNLOAD):
            other = UNLOAD if op == LOAD else LOAD
            fields = [("mmu", "gate", 1), ("mmu", "tool", -1), ("mmu", "filament", "Unknown"),
                      ("mmu", "cfs_slot3_trial", "failed"), ("mmu", "cfs_serial_open", True),
                      ("cycle", "stage", "exited"), ("cycle", "operation", other), ("cycle", "cleared", False),
                      ("cycle", "commands", [COMMAND[other]]), ("cycle", "commands", list(COMMAND.values())),
                      ("levels", "toolhead_runout_pin", op == UNLOAD), ("levels", "cutter_pin", True)]
            if op == LOAD:
                fields.extend([("cycle", "output_confirmed", False), ("nozzle", "idle_verified", False)])
            else:
                fields.append(("cycle", "stop_confirmed", False))
                fields.extend(("load", field, {"unexpected": True}) for field in ("arrival", "grip", "nozzle"))
            for part, key, value in fields:
                mmu = finished(op)
                load = mmu["cfs_load"]
                dict(mmu=mmu, load=load, levels=mmu["cfs_sensor_levels"], **load)[part][key] = value
                with self.subTest(op=op, key=key), self.assertRaises(ValueError):
                    helper._check_fluidd(mmu, op)

    def test_confirm_matches_only_the_expected_challenge_and_proof(self):
        prompt = dict(pending=True, seconds_remaining=20., challenge="b" * 32)
        for self.operation, stage, answer in ((UNLOAD, "FINISH", "STOPPED"), (LOAD, "OUTPUT", "PURGED")):
            self.marker.write_text("d" * 64)
            self.marker.chmod(0o600)
            prompt["stage"] = stage
            args = ["confirm", "--" + self.operation.lower().replace("_", "-"), "--stage", stage,
                    "--challenge", prompt["challenge"], "--answer"]
            self.query.side_effect = lambda *a: prompt
            bad = "STOPPED" if answer == "PURGED" else "PURGED"
            self.assertEqual(self.cli(*args, bad), (1, {"accepted": False}))
            prompt["stage"] = args[3] = "START"
            self.assertEqual(self.cli(*args, "ABORT"), (1, {"accepted": False}))
            with self.assertRaises(SystemExit):
                self.cli(*args, "ABORT", "--mmu-cycle")
            prompt["stage"] = args[3] = stage
            for allowed in (answer, "ABORT"):
                self.query.side_effect = [prompt, {"accepted": True}]
                self.assertEqual(self.cli(*args, allowed), (0, {"accepted": True}))
                self.query.assert_called_with(Path("fixture"), "cfs_rewind/confirm_stop",
                    dict(stage=stage, challenge=prompt["challenge"], answer=allowed, proof="d" * 64))


class FluiddPreflightTests(unittest.TestCase):
    def test_requires_selected_or_confirmed_slot_and_cold_idle_printer(self):
        mmu = finished(UNLOAD)
        mmu.update(cfs_selected_gate=2, cfs_confirmed_gate=-1,
                   gate_material=["", "", "PETG", ""], gate_temperature=[0, 0, 260, 0])
        unit = dict(identity_mode="pinned", hardware_backend="klippy", k1_purge_bucket=True,
                    safe_z=40., safe_y=285., purge_position=[188., 303.5], serial="fixture")
        state = dict(mmu=mmu, extruder=dict(target=0, temperature=35.), heater_bed=dict(target=0),
                     idle_timeout=dict(state="Ready"), motion_report=dict(live_velocity=0., live_extruder_velocity=0.),
                     webhooks=dict(state="ready"), print_stats=dict(state="standby"),
                     pause_resume=dict(is_paused=False), virtual_sdcard=dict(is_active=False, file_path=None),
                     configfile=dict(settings={"mmu_unit cfs": unit}),
                     toolhead=dict(homed_axes="xyz", axis_minimum=[0]*3, axis_maximum=[310]*3))
        adapter = SimpleNamespace(stat=lambda: SimpleNamespace(st_mode=stat.S_IFCHR))
        with (patch.object(helper, "query") as query, patch.object(helper, "assert_released") as released,
              patch.object(Path, "resolve", return_value=adapter), patch.object(Path, "is_symlink", return_value=True)):
            for op in (LOAD, UNLOAD):
                mmu["cfs_sensor_levels"]["toolhead_runout_pin"] = op == UNLOAD
                mmu.update(cfs_selected_gate=2, cfs_confirmed_gate=-1)
                for part, key, value in (
                    ("mmu", "gate", 0), ("mmu", "cfs_selected_gate", -1), ("mmu", "motion_locked", False),
                    ("mmu", "cfs_serial_open", True), ("mmu", "gate_material", ["PETG", "", "PLA", ""]),
                    ("mmu", "gate_temperature", [0, 0, 250, 0]), ("mmu", "ttg_map", [0, 1, 2, 2]),
                    ("levels", "toolhead_runout_pin", op == LOAD), ("levels", "cutter_pin", True),
                    ("extruder", "temperature", 51.), ("extruder", "temperature", 0.), ("extruder", "target", 260),
                    ("heater_bed", "target", 60), ("toolhead", "homed_axes", "xy"), ("print_stats", "state", "busy"),
                    ("idle_timeout", "state", "Printing"), ("motion_report", "live_velocity", 2.),
                    ("motion_report", "live_extruder_velocity", .01), ("mmu", "cfs_slot3_trial", "failed"),
                    ("webhooks", "state", "shutdown"), ("virtual_sdcard", "file_path", "job.gcode"),
                    ("virtual_sdcard", "is_active", True), ("pause_resume", "is_paused", True),
                ):
                    wrong = deepcopy(state)
                    dict(wrong, levels=wrong["mmu"]["cfs_sensor_levels"])[part][key] = value
                    query.side_effect = [{"objects": []}, {"status": wrong}]
                    with self.subTest(op=op, key=key), self.assertRaises(RuntimeError):
                        helper._preflight(None, op)
                query.side_effect = [{"objects": ["AFC"]}]
                with self.assertRaises(RuntimeError):
                    helper._preflight(None, op)
                for selected, confirmed in ((2, -1), (-1, 2)):
                    mmu.update(cfs_selected_gate=selected, cfs_confirmed_gate=confirmed)
                    query.side_effect = [{"objects": []}, {"status": state}]
                    self.assertIs(helper._preflight(None, op), adapter)
                    fields = query.call_args.args[2]["objects"]
                    self.assertIn("temperature", fields["extruder"])
                    self.assertTrue({"cfs_selected_gate", "cfs_confirmed_gate", "gate_material",
                                     "gate_temperature"} <= set(fields["mmu"]))
            self.assertEqual(released.call_count, 4)
