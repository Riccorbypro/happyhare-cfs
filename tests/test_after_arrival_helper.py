# SPDX-License-Identifier: GPL-3.0-only
"""Offline recovery of one failed MMU cycle after stage 6."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import call, patch

from tools import cfs_load_operator as helper


class AfterArrivalTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(TemporaryDirectory()))
        self.source = self.home / "failed.json"
        self.used = self.home / "failed.json.after_arrival-used"
        self.proof = self.home / ".cfs-hh-attended-after_arrival"
        self.output = self.home / "recovered.json"
        self.flags = ["after_arrival", "--loaded-at-cutoff", "--watching-both-stops",
                      "--from-arrival", str(self.source), "--output", str(self.output)]
        self.now = time.time()
        self.mmu = dict(motion_locked=True, cfs_serial_open=False, cfs_slot3_trial="failed",
            reason_for_pause="Slot 3 settling deadline elapsed before confirmation",
            filament="Unknown", tool=-1, gate=-1, ttg_map=[0, 1, 2, 3],
            cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False),
            cfs_load=dict(arrival={}, grip={}, nozzle={}, motion_attempted=True,
                trace=[dict(event="stage6_write"), dict(event="stage6_reply", valid=True, raw="")],
                cycle=dict(stage="feed", cleared=True, commands=["MMU_UNLOAD RESTORE=0", "MMU_LOAD TOOL=2 RESTORE=0"])))
        self.failure = dict(complete=False, mmu=self.mmu)
        self.checks = [dict(recorded=self.now - age,
            printer=dict(cfs_pc14_watch=dict(available=True, level=True, edge_count=2,
                                             edges=[[10., False], [25., True]])),
            reading=dict(hub_mask=4, inlet_mask=15, buffer=1, pc14_present=True, wheel_span=0., wheel=-267.309967))
            for age in (7., 4., 1.)]
        self.files = {self.source: (self.now - 10., self.failure)}
        for name, check in zip(("after-stage6-0.json", "after-stage6-1.json", "settled-after-exit.json"), self.checks):
            self.files[self.home / name] = check["recorded"], check
        final = deepcopy(self.mmu)
        final.update(cfs_slot3_trial="complete", filament="Loaded", tool=2, gate=2, reason_for_pause="")
        final["cfs_load"].update(arrival=dict(stage6_completed=True, pc14="present", hub_mask="0x04"),
            grip=dict(neutral=True, extruded_mm=1), nozzle=dict(idle_ack=True, idle_verified=True))
        final["cfs_load"]["cycle"].update(stage="complete", output_confirmed=True)
        self.state = dict(mmu=final, extruder=dict(target=0), heater_bed=dict(target=0), webhooks=dict(state="ready"),
            print_stats=dict(state="standby"), pause_resume=dict(is_paused=False),
            motion_report=dict(live_velocity=0., live_extruder_velocity=0.),
            virtual_sdcard=dict(is_active=False, file_path=None))
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        self.preflight = stack.enter_context(patch.object(helper, "_preflight"))
        stack.enter_context(patch.object(helper, "assert_released"))
        stack.enter_context(patch.object(helper, "_status", return_value=self.state))
        self.private = stack.enter_context(patch.object(helper, "_private_record", side_effect=self.files.__getitem__))
        self.query = stack.enter_context(patch.object(helper, "query", side_effect=self.rpc))
        self.lose_reply = False

    def rpc(self, sock, method, params, *, timeout=3):
        if method == "cfs_load/attend":
            self.assertEqual(params["operation"], "AFTER_ARRIVAL")
            self.assertEqual(params["proof"], self.proof.read_text())
            self.assertEqual(params["confirmation"], "LOADED_AT_CUTOFF")
            self.assertEqual(params["supervision"], "WATCHING_BOTH_STOPS")
            if "--from-draw" in self.flags or "--from-partial-grip" in self.flags:
                self.assertEqual(params["neutral_at_cutoff"], "NEUTRAL_AT_CUTOFF")
                key = "draw_record" if "--from-draw" in self.flags else "partial_grip_record"
            else:
                key = "arrival_record"
            self.assertEqual({k for k in params if k.endswith("_record")}, {key})
            self.assertEqual(json.loads(params[key]),
                             dict(recorded=self.now - 10., mmu=self.mmu, checks=self.checks))
            return {"accepted": True, "permit": "b" * 32}
        self.assertEqual(method, "cfs_load/run_cycle")
        self.assertEqual(params, {"permit": "b" * 32, "operation": "AFTER_ARRIVAL"})
        self.assertEqual(timeout, 600)
        self.assertTrue(self.used.is_file() and self.proof.is_file())
        if self.lose_reply:
            raise TimeoutError()
        return {"complete": True}

    def cli(self, *flags):
        out = io.StringIO()
        with (patch.object(sys, "argv", ["helper", "--klippy-socket", "fixture", *flags]),
              redirect_stdout(out), redirect_stderr(io.StringIO())):
            code = helper.main()
        self.assertNotIn("b" * 32, out.getvalue())
        return code, json.loads(out.getvalue())

    def recover(self):
        return helper.run_local(None, "AFTER_ARRIVAL", from_arrival=self.source, watching_both_stops=True)

    def test_exact_recovery_dispatch_and_loaded_output(self):
        self.assertEqual(self.cli(*self.flags), (0, self.state["mmu"]))
        self.assertNotIn("neutral_at_cutoff", self.query.call_args_list[0].args[2])
        self.assertEqual(json.loads(self.output.read_text()), self.state["mmu"])
        self.assertEqual(self.private.call_args_list, [call(path) for path in self.files])
        self.assertFalse(self.proof.exists())
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            self.recover()
        self.assertEqual(self.query.call_count, 2)

    def neutral_result(self):
        load = self.state["mmu"]["cfs_load"]
        load["cycle"].update(after_arrival=True, neutral_at_cutoff=True)
        load["grip"].update(neutral=False, neutral_to_tension=True, extruded_mm=18)
        load["nozzle"].update(start_buffer=2, previous_mm=0, commanded_mm=132, buffer=0,
                              forward_mm=138., refill_count=5, refills=[
                                  dict(e=e, forward_mm=28. if e else 26.) for e in (0, 28, 56, 84, 112)])
        return load

    def test_neutral_opt_in_shares_the_single_arrival_permit(self):
        load = self.neutral_result()
        self.assertEqual(self.cli(*self.flags, "--neutral-at-cutoff"), (0, self.state["mmu"]))
        self.assertEqual(self.query.call_args_list[0].args[2]["neutral_at_cutoff"], "NEUTRAL_AT_CUTOFF")
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            self.recover()
        with self.assertRaises(ValueError):
            helper.run_local(None, "MMU_CYCLE", neutral_at_cutoff=True)
        load["nozzle"]["refills"][0]["e"] = 1
        with self.assertRaises(ValueError):
            helper._check_cycle(self.state["mmu"])

    def partial_grip(self, *, draw=False):
        final = self.neutral_result()
        self.flags[self.flags.index("--from-arrival")] = "--from-draw" if draw else "--from-partial-grip"
        self.flags.append("--neutral-at-cutoff")
        self.mmu["reason_for_pause"] = "The PETG temperature left its capture band"
        load = self.mmu["cfs_load"]
        load["cycle"].update(stage="grip", after_arrival=True, neutral_at_cutoff=True,
                             commands=["MMU_LOAD TOOL=2 RESTORE=0"])
        load["arrival"].update(stage6_completed=True, settled_after_deadline=True, pc14="present", hub_mask="0x04")
        load["grip"].update(extruded_mm=3, neutral=False, neutral_to_tension=False)
        names = ("thermal-hold.json", "thermal-exit.json")
        if draw:
            self.mmu["reason_for_pause"] = "CFS wheel changed during gear capture"
            load["cycle"].update(partial_grip_mm=3, partial_commands=["MMU_LOAD TOOL=2 RESTORE=0"])
            load["grip"]["extruded_mm"] = 7
            final["cycle"]["prior_draw_mm"] = 7
            final["grip"].update(extruded_mm=28, draw_span_mm=.016, wheel_span=.003)
            final["nozzle"]["commanded_mm"] = 122
            names = ("gear-hold-0.json", "gear-hold-1.json", "gear-hold-2.json", "gear-exit.json")
        self.checks = [deepcopy(self.checks[0]) for _ in names]
        self.files.clear()
        self.files[self.source] = self.now - 10., self.failure
        for i, (name, check) in enumerate(zip(names, self.checks)):
            check["recorded"] = self.now - 8. + i * 2.
            check["printer"]["cfs_pc14_watch"].update(edge_count=0, edges=[])
            check["reading"]["buffer"] = 0
            self.files[self.home / name] = check["recorded"], check
        args = dict(watching_both_stops=True, neutral_at_cutoff=True)
        args["from_draw" if draw else "from_partial_grip"] = self.source
        return args

    def test_draw_uses_only_the_exact_four_stationary_checks_and_one_permit(self):
        args = self.partial_grip(draw=True)
        self.assertEqual(self.cli(*self.flags), (0, self.state["mmu"]))
        self.assertEqual(self.private.call_args_list, [call(path) for path in self.files])
        self.assertTrue(self.used.is_file())
        self.assertFalse(self.proof.exists())
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            helper.run_local(None, "AFTER_ARRIVAL", **args)
        self.assertEqual(self.query.call_count, 2)

    def test_draw_rejects_combined_sources_and_missing_neutral(self):
        args = self.partial_grip(draw=True)
        for extra in ("--from-arrival", "--from-partial-grip"):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                self.cli(*self.flags, extra, str(self.source))
        with self.assertRaises(SystemExit):
            self.cli(*self.flags[:-1])
        for bad in (dict(from_arrival=self.source), dict(from_partial_grip=self.source), dict(neutral_at_cutoff=False)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                helper.run_local(None, "AFTER_ARRIVAL", **dict(args, **bad))
        self.preflight.assert_not_called()
        self.query.assert_not_called()

    def test_draw_rejects_inconsistent_stop_or_any_wheel_movement(self):
        args = self.partial_grip(draw=True)
        load = self.mmu["cfs_load"]
        for part, key, value in (
            (self.mmu, "reason_for_pause", "The PETG temperature left its capture band"),
            (load["cycle"], "partial_grip_mm", 2), (load["cycle"], "partial_commands", []),
            (load["grip"], "extruded_mm", 6), (load["grip"], "neutral_to_tension", True),
            (load, "nozzle", {"commanded_mm": 0}), (self.checks[2], "recorded", self.now - 9.),
            (self.checks[0]["reading"], "wheel_span", .00001), (self.checks[1]["reading"], "wheel", -267.309968),
            (self.checks[2]["reading"], "buffer", 2), (self.checks[3]["printer"]["cfs_pc14_watch"], "edge_count", 1),
        ):
            with self.subTest(key=key), patch.dict(part, {key: value}), self.assertRaises(ValueError):
                helper.run_local(None, "AFTER_ARRIVAL", **args)
        self.query.assert_not_called()
        self.assertFalse(self.used.exists() or self.proof.exists())

    def test_draw_limits_are_cumulative_and_apply_only_to_the_7_mm_recovery(self):
        self.partial_grip(draw=True)
        mmu = self.state["mmu"]
        load = mmu["cfs_load"]
        for steps in (7, 8, 28, 29):
            with (self.subTest(steps=steps), patch.dict(load["grip"], extruded_mm=steps),
                  patch.dict(load["nozzle"], commanded_mm=150 - steps)):
                if steps in (8, 28):
                    helper._check_cycle(mmu)
                else:
                    with self.assertRaises(ValueError):
                        helper._check_cycle(mmu)
        for part, key, value in (("cycle", "prior_draw_mm", 6), ("grip", "wheel_span", .00301),
                                 ("grip", "wheel_span", -.001), ("grip", "draw_span_mm", .01601),
                                 ("grip", "draw_span_mm", -.001), ("nozzle", "commanded_mm", 123)):
            with self.subTest(key=key, value=value), patch.dict(load[part], {key: value}), self.assertRaises(ValueError):
                helper._check_cycle(mmu)

    def test_partial_grip_dispatch_once_with_thermal_observations(self):
        args = self.partial_grip()
        self.assertEqual(self.cli(*self.flags), (0, self.state["mmu"]))
        self.assertEqual(self.private.call_args_list, [call(path) for path in self.files])
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            helper.run_local(None, "AFTER_ARRIVAL", **args)
        self.assertTrue(self.used.is_file())
        self.assertFalse(self.proof.exists())
        self.assertEqual(self.query.call_count, 2)

    def test_partial_grip_needs_neutral_consent_and_exclusive_input(self):
        args = self.partial_grip()
        with self.assertRaises(SystemExit):
            self.cli(*self.flags, "--from-arrival", str(self.source))
        with self.assertRaises(SystemExit):
            self.cli(*self.flags[:-1])
        for bad in (dict(from_arrival=self.source), dict(neutral_at_cutoff=False), dict(watching_both_stops=False)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                helper.run_local(None, "AFTER_ARRIVAL", **dict(args, **bad))
        self.preflight.assert_not_called()
        self.query.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_partial_grip_rejects_wrong_failure_or_changed_path(self):
        args = self.partial_grip()
        load = self.mmu["cfs_load"]
        check = self.checks[1]
        fields = dict(failure=self.failure, mmu=self.mmu, load=load, cycle=load["cycle"], grip=load["grip"],
                      arrival=load["arrival"], check=check, watch=check["printer"]["cfs_pc14_watch"],
                      reading=check["reading"])
        for part, key, value in (
            ("failure", "complete", True), ("mmu", "reason_for_pause", "Other failure"),
            ("cycle", "stage", "purge"), ("cycle", "after_arrival", False), ("cycle", "neutral_at_cutoff", False),
            ("cycle", "commands", []), ("grip", "extruded_mm", 4), ("grip", "neutral", True),
            ("grip", "neutral_to_tension", True), ("arrival", "stage6_completed", False),
            ("load", "nozzle", {"commanded_mm": 0}), ("check", "recorded", self.now - 9.),
            ("watch", "edge_count", 1), ("watch", "edges", [[3., False]]), ("watch", "level", False),
            ("watch", "available", False), ("reading", "hub_mask", 8), ("reading", "inlet_mask", 11),
            ("reading", "pc14_present", False), ("reading", "wheel_span", .004),
            ("reading", "wheel", -267.5), ("reading", "buffer", 1),
        ):
            with self.subTest(part=part, key=key), patch.dict(fields[part], {key: value}), self.assertRaises(ValueError):
                helper.run_local(None, "AFTER_ARRIVAL", **args)
        self.files[self.source] = self.now - 1801., self.failure
        with self.assertRaises(ValueError):
            helper.run_local(None, "AFTER_ARRIVAL", **args)
        self.query.assert_not_called()
        self.assertFalse(self.proof.exists() or self.used.exists())

    def test_lost_reply_leaves_record_consumed_and_no_retry(self):
        self.lose_reply = True
        code, diagnostic = self.cli(*self.flags)
        self.assertEqual(code, 1)
        self.assertFalse(diagnostic["complete"])
        self.assertFalse(self.proof.exists())
        with self.assertRaisesRegex(RuntimeError, "already been consumed"):
            self.recover()
        self.assertEqual(self.query.call_count, 2)

    def test_output_without_loaded_selection_is_not_success(self):
        self.state["mmu"]["tool"] = -1
        with self.assertRaises(ValueError):
            self.recover()
        self.assertTrue(self.used.exists())

    def test_reject_ineligible_stop_or_inconsistent_observations(self):
        for part, key, value in (
            ("failure", "complete", True), ("mmu", "reason_for_pause", "Other failure"),
            ("mmu", "cfs_slot3_trial", "complete"), ("mmu", "motion_locked", False),
            ("cycle", "stage", "grip"), ("cycle", "commands", ["MMU_LOAD TOOL=2 RESTORE=0"]),
            ("load", "arrival", {"stage6_completed": True}), ("load", "grip", {"neutral": False}),
            ("load", "nozzle", {"commanded_mm": 1}), ("load", "trace", []),
            ("reply", "valid", False), ("reply", "raw", "04"), ("levels", "cutter_pin", True),
            ("check", "recorded", self.now - 9.), ("check", "recorded", self.now + 10.),
            ("watch", "available", False), ("watch", "level", False), ("watch", "edge_count", 3),
            ("watch", "edges", [[10., False], [30., True]]), ("reading", "hub_mask", 2),
            ("reading", "inlet_mask", 7), ("reading", "buffer", 0), ("reading", "pc14_present", False),
            ("reading", "wheel_span", .004), ("reading", "wheel", -267.5),
        ):
            with self.subTest(part=part, key=key):
                load = self.mmu["cfs_load"]
                check = self.checks[1]
                fields = dict(failure=self.failure, mmu=self.mmu, cycle=load["cycle"], load=load,
                    reply=load["trace"][1], levels=self.mmu["cfs_sensor_levels"], check=check,
                    watch=check["printer"]["cfs_pc14_watch"], reading=check["reading"])
                with patch.dict(fields[part], {key: value}), self.assertRaises(ValueError):
                    self.recover()
        self.files[self.source] = self.now - 1850., self.failure
        with self.assertRaises(ValueError):
            self.recover()
        self.query.assert_not_called()
        self.assertFalse(self.proof.exists() or self.used.exists())

    def test_supervision_and_input_are_mandatory(self):
        for option in ("--from-arrival", "--watching-both-stops", "--loaded-at-cutoff", "--output"):
            flags = self.flags.copy()
            i = flags.index(option)
            del flags[i:i + (2 if option in ("--from-arrival", "--output") else 1)]
            with self.subTest(option=option), self.assertRaises(SystemExit):
                self.cli(*flags)
        with self.assertRaises(ValueError):
            helper.run_local(None, "AFTER_ARRIVAL", from_arrival=self.source)
        self.preflight.assert_not_called()
        self.query.assert_not_called()

    def test_final_output_uses_only_recovery_credential(self):
        prompt = dict(pending=True, stage="OUTPUT", challenge="e" * 32, seconds_remaining=12.)
        self.query.side_effect = lambda sock, method, params=None: (
            prompt if method == "cfs_rewind/stop_prompt" else {"accepted": True})
        self.private.side_effect = None
        self.private.return_value = time.time(), "d" * 64
        args = ["confirm", "--after-arrival", "--challenge", prompt["challenge"], "--stage"]
        for other in ("--after-pull", "--mmu-cycle"):
            with self.assertRaises(SystemExit):
                self.cli(*args, "OUTPUT", "--answer", "PURGED", other)
        self.assertEqual(self.cli(*args, "OUTPUT", "--answer", "STOPPED"), (1, {"accepted": False}))
        prompt["stage"] = "ARRIVAL"
        self.assertEqual(self.cli(*args, "ARRIVAL", "--answer", "ABORT"), (1, {"accepted": False}))
        self.private.assert_not_called()
        prompt["stage"] = "OUTPUT"
        for answer in ("PURGED", "ABORT"):
            self.assertEqual(self.cli(*args, "OUTPUT", "--answer", answer), (0, {"accepted": True}))
            self.private.assert_called_with(self.proof, credential=True)
            self.query.assert_called_with(Path("fixture"), "cfs_rewind/confirm_stop",
                dict(stage="OUTPUT", answer=answer, challenge=prompt["challenge"], proof="d" * 64))
