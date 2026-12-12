# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the slot 3 load helper with synthetic local records and no printer."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import cfs_load_operator as helper


class PrimeHelperTests(unittest.TestCase):
    def setUp(self):
        self.previous = {
            "cfs_slot3_trial": "failed",
            "reason_for_pause": "No settled compression refill from the stopped tension state",
            "cfs_sensor_levels": {"toolhead_runout_pin": True},
            "cfs_load": {"nozzle": dict(commanded_mm=0, previous_mm=26, idle_ack=True, idle_verified=False)},
        }
        self.settled = {
            "recorded": 1001., "quiet": True,
            "reading": dict(pc14_present=True, hub_mask=4, inlet_mask=15, buffer=1, wheel=-25.64, wheel_span=0.),
            "modes": [dict(mode=0, hub=4, buffer=1, wheel=-25.64) for _ in range(2)],
        }

    def stopped_prime(self):
        previous, settled = deepcopy(self.previous), deepcopy(self.settled)
        previous["reason_for_pause"] = "No qualifying slot 3 refill within the observation window"
        samples = [dict(e=e, buffer=0, forward_mm=.014 * e / 26, t=1.34 * e / 2) for e in range(0, 27, 2)]
        samples += [dict(samples[-1], t=1.34 * 13 + .083 * n) for n in range(1, 23)]
        previous["cfs_load"]["nozzle"].update(commanded_mm=26, start_buffer=0, refill_count=1,
                                              refills=[], samples=samples)
        settled.update(no_edges=True, prior=dict(recorded=995., reading=dict(settled["reading"], buffer=0,
                                                                             wheel=-25.618)))
        for reading in [settled["reading"], *settled["modes"]]:
            reading.update(buffer=2, wheel=-25.633)
        return previous, settled

    def test_prime_preserves_both_earlier_starts_and_accepts_only_verified_tension(self):
        previous, settled = self.stopped_prime()
        neutral = deepcopy(self.settled)
        neutral.update(no_edges=True, compressed=self.settled)
        for reading in [neutral["reading"], *neutral["modes"]]:
            reading.update(buffer=0)
        for name, before, after in (("continuation", self.previous, self.settled),
                                    ("continuation", self.previous, neutral), ("prime", previous, settled)):
            with self.subTest(name=name, buffer=after["reading"]["buffer"]):
                with patch.object(helper, "_private_record", side_effect=[(1000., before), (1002., after)]):
                    payload = helper._load_record(Path(name + ".json"), "PRIME")
                    self.assertEqual(json.loads(payload), dict(recorded=1000., mmu=before, settled=after))
        for before, after in ((self.previous, settled), (previous, neutral), (previous, self.settled)):
            with patch.object(helper, "_private_record", side_effect=[(1000., before), (1002., after)]):
                with self.assertRaises(ValueError):
                    helper._load_record(Path("prime.json"), "PRIME")

    def test_prime_rejects_inconsistent_second_stop(self):
        for target, key, bad in (
            ("nozzle", "commanded_mm", 0), ("nozzle", "previous_mm", 0), ("nozzle", "start_buffer", 1),
            ("nozzle", "refill_count", 2), ("nozzle", "refills", [{}]), ("nozzle", "samples", []),
            ("settled", "no_edges", False), ("settled", "prior", None), ("prior", "recorded", 1001.),
            ("prior_read", "pc14_present", False), ("prior_read", "buffer", 2),
            ("prior_read", "hub_mask", 0), ("prior_read", "inlet_mask", 11), ("prior_read", "wheel_span", .1),
            ("mode", "buffer", 0), ("mode", "mode", 2),
        ):
            with self.subTest(target=target, key=key):
                previous, settled = self.stopped_prime()
                fields = {"nozzle": previous["cfs_load"]["nozzle"], "settled": settled,
                          "prior": settled["prior"], "prior_read": settled["prior"]["reading"],
                          "mode": settled["modes"][1]}
                fields[target][key] = bad
                with patch.object(helper, "_private_record", side_effect=[(1000., previous), (1002., settled)]):
                    with self.assertRaises(ValueError):
                        helper._load_record(Path("prime.json"), "PRIME")

    def test_prime_rejects_wrong_trial_or_insufficient_settling(self):
        for target, key, bad in (
            ("mmu", "reason_for_pause", "Other error"), ("mmu", "cfs_slot3_trial", "complete"),
            ("nozzle", "commanded_mm", 1), ("nozzle", "previous_mm", 0),
            ("nozzle", "idle_ack", False), ("nozzle", "idle_verified", True),
            ("sensor", "toolhead_runout_pin", False), ("settled", "quiet", False),
            ("settled", "recorded", 999.), ("settled", "modes", []),
            ("reading", "pc14_present", False), ("reading", "hub_mask", 5),
            ("reading", "inlet_mask", 11), ("reading", "buffer", 2), ("reading", "wheel_span", .01),
            ("second", "mode", 2), ("second", "hub", 0), ("second", "buffer", 0), ("second", "wheel", -27.),
        ):
            with self.subTest(target=target, field=key):
                previous, settled = deepcopy(self.previous), deepcopy(self.settled)
                fields = {"mmu": previous, "nozzle": previous["cfs_load"]["nozzle"],
                          "sensor": previous["cfs_sensor_levels"], "settled": settled,
                          "reading": settled["reading"], "second": settled["modes"][1]}
                fields[target][key] = bad
                with patch.object(helper, "_private_record", side_effect=[(1000., previous), (1002., settled)]):
                    with self.assertRaises(ValueError):
                        helper._load_record(Path("continuation.json"), "PRIME")

    def test_prime_uses_own_marker_even_if_reply_is_lost(self):
        self._check_marker("continuation.json", "nozzle.json.continue-used", self.previous, self.settled)
        self._check_marker("prime.json", "continuation.json.prime-used", *self.stopped_prime())

    def _loaded(self):
        return dict(cfs_slot3_trial="complete", motion_locked=True, cfs_serial_open=False,
                    cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False),
                    cfs_load=dict(arrival=dict(stage6_completed=True), grip=dict(extruded_mm=2, neutral=True),
                                  nozzle=dict(commanded_mm=96, previous_mm=52, idle_ack=True, idle_verified=True,
                                              buffer=0, refill_count=5)))

    def test_roundtrip_requires_the_complete_verified_prime(self):
        for target, key, bad in (
            ("mmu", "cfs_slot3_trial", "failed"), ("mmu", "motion_locked", False),
            ("mmu", "cfs_serial_open", True), ("levels", "toolhead_runout_pin", False),
            ("levels", "cutter_pin", True), ("arrival", "stage6_completed", False),
            ("grip", "extruded_mm", 1), ("grip", "neutral", False),
            ("nozzle", "commanded_mm", 94), ("nozzle", "previous_mm", 26),
            ("nozzle", "idle_ack", False), ("nozzle", "idle_verified", False),
            ("nozzle", "buffer", 2), ("nozzle", "refill_count", 4),
        ):
            with self.subTest(target=target, field=key):
                mmu = self._loaded()
                fields = dict(mmu=mmu, levels=mmu["cfs_sensor_levels"], **mmu["cfs_load"])
                fields[target][key] = bad
                with patch.object(helper, "_private_record", return_value=(1000., mmu)):
                    with self.assertRaises(ValueError):
                        helper._load_record(Path("prime.json"), "ROUNDTRIP")
        self._check_marker("prime.json", "prior.json.prime-used", self._loaded(), None)

    def test_after_pull_needs_only_a_cut_and_start_with_subsequent_quiet_tension(self):
        previous = self._loaded()
        previous.update(cfs_slot3_trial="failed", reason_for_pause="Unexpected wheel travel or sample gap after retract")
        previous["cfs_load"] = dict(arrival={}, grip={}, nozzle={}, cycle=dict(
            stage="pull", baseline=-131.25042724609375, released_before_cut=True, full_depth=True,
            released_after_cut=True, start_seconds=.541623917))
        settled = deepcopy(self.settled)
        settled["no_edges"] = True
        for reading in [settled["reading"], *settled["modes"]]:
            reading.update(buffer=2, wheel=-120.408)
        for target, key, bad in (
            ("mmu", "cfs_slot3_trial", "complete"), ("mmu", "reason_for_pause", "other"),
            ("load", "arrival", {"stage6_completed": True}), ("cycle", "stage", "reel"),
            ("cycle", "released_before_cut", False), ("cycle", "full_depth", False),
            ("cycle", "released_after_cut", False), ("cycle", "start_seconds", 0),
            ("cycle", "gear_release_mm", 12), ("cycle", "finish_seconds", 1),
            ("cycle", "baseline", -120.), ("settled", "quiet", False), ("settled", "no_edges", False),
            ("settled", "recorded", 999.), ("reading", "pc14_present", False),
            ("reading", "buffer", 1), ("reading", "hub_mask", 0), ("mode", "mode", 2),
        ):
            with self.subTest(target=target, key=key):
                mmu, pulled = deepcopy(previous), deepcopy(settled)
                fields = dict(mmu=mmu, load=mmu["cfs_load"], cycle=mmu["cfs_load"]["cycle"], settled=pulled,
                              reading=pulled["reading"], mode=pulled["modes"][0])
                fields[target][key] = bad
                with patch.object(helper, "_private_record", side_effect=[(1000., mmu), (1002., pulled)]):
                    with self.assertRaises(ValueError):
                        helper._load_record(Path("roundtrip.json"), "AFTER_PULL")
        self._check_marker("roundtrip.json", "prime.json.roundtrip-used", previous, settled, after_pull=True)

    def _check_marker(self, filename, prior, previous, settled, *, after_pull=False):
        if after_pull:
            operation, confirmation, key, seconds = "AFTER_PULL", "QUIET_AT_CUTOFF", "pull_record", 960
        elif settled is None:
            operation, confirmation, key, seconds = "ROUNDTRIP", "LOADED_AT_CUTOFF", "loaded_record", 960
        else:
            operation, confirmation, key, seconds = "PRIME", "AT_CUTOFF", "refill_record", 350
        for lose_reply in (True, False):
            with self.subTest(source=filename, timeout=lose_reply), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                source = home / filename
                prior_marker = home / prior
                prior_marker.touch()
                used = home / (filename + "." + operation.lower() + "-used")
                proof = home / (".cfs-hh-attended-" + operation.lower())
                requests = []
                source_arg = {"AFTER_PULL": "from_pull", "ROUNDTRIP": "from_prime", "PRIME": "from_refill"}[operation]
                source_args = {source_arg: source}
                payload = dict(recorded=1000., mmu=previous)
                if settled is not None:
                    payload["settled"] = settled

                def query(sock, method, params, *, timeout=3):
                    requests.append(method)
                    if method == "cfs_load/attend":
                        self.assertEqual(params["operation"], operation)
                        self.assertEqual(params["confirmation"], confirmation)
                        self.assertEqual(params["proof"], proof.read_text())
                        self.assertEqual(json.loads(params[key]), payload)
                        return {"accepted": True, "permit": "a" * 32}
                    self.assertEqual(method, "gcode/script")
                    self.assertEqual(timeout, seconds)
                    self.assertEqual(params["script"], f"CFS_SUPERVISED_TRIAL OP={operation} PERMIT=" + "a" * 32)
                    self.assertTrue(used.exists())
                    if lose_reply:
                        raise TimeoutError

                sibling = "pulled.json" if after_pull else "settled.json"
                records = {source: (1000., previous), home / sibling: (1002., settled)}
                state = dict(mmu=dict(motion_locked=True, cfs_serial_open=False, cfs_slot3_trial="complete",
                                      cfs_load={"nozzle": {"idle_verified": True}}),
                             motion_report=dict(live_velocity=0., live_extruder_velocity=0.),
                             extruder=dict(target=0), heater_bed=dict(target=0), webhooks=dict(state="ready"),
                             print_stats=dict(state="standby"), pause_resume=dict(is_paused=False),
                             virtual_sdcard=dict(is_active=False, file_path=None))
                with (patch.object(Path, "home", return_value=home), patch.object(helper, "_preflight"),
                      patch.object(helper, "_private_record", side_effect=records.__getitem__),
                      patch.object(helper, "query", side_effect=query), patch.object(helper, "assert_released"),
                      patch.object(helper, "_status", return_value=state)):
                    if lose_reply:
                        with self.assertRaises(TimeoutError):
                            helper.run_local(None, operation, **source_args)
                    else:
                        self.assertEqual(helper.run_local(None, operation, **source_args), state["mmu"])
                    with self.assertRaisesRegex(RuntimeError, "already been consumed"):
                        helper.run_local(None, operation, **source_args)
                self.assertFalse(proof.exists())
                self.assertTrue(used.exists() and prior_marker.exists())
                self.assertEqual(requests, ["cfs_load/attend", "gcode/script"])

    def test_roundtrip_operator_prompt_requires_a_fresh_explicit_answer(self):
        self._check_prompts([], ".cfs-hh-attended-roundtrip")
        self._check_prompts(["--after-pull"], ".cfs-hh-attended-after_pull")

    def _check_prompts(self, options, marker_name):
        proof = "f" * 64
        for stage, answer in (("START", "STOPPED"), ("FINISH", "ABORT"), ("ARRIVAL", "STOPPED")):
            with self.subTest(stage=stage):
                prompt = dict(pending=True, stage=stage, challenge="a" * 32, seconds_remaining=33., proof=proof)
                replies = []

                def query(sock, method, params=None):
                    if method == "cfs_rewind/stop_prompt":
                        self.assertIsNone(params)
                        return prompt.copy()
                    self.assertEqual(method, "cfs_rewind/confirm_stop")
                    replies.append(params)
                    prompt["pending"] = False
                    return {"accepted": True, "proof": proof}

                def cli(*args):
                    output = io.StringIO()
                    argv = ["helper", "--klippy-socket", "unused", *args]
                    with patch.object(sys, "argv", argv), redirect_stdout(output):
                        code = helper.main()
                    self.assertNotIn(proof, output.getvalue())
                    return code, json.loads(output.getvalue())

                with (patch.object(helper, "query", side_effect=query),
                      patch.object(helper, "_private_record", return_value=(1000., proof)) as marker):
                    self.assertEqual(cli("status")[1]["challenge"], prompt["challenge"])
                    self.assertFalse(replies)
                    marker.assert_not_called()
                    flags = ["confirm", *options, "--stage", stage, "--answer", answer, "--challenge"]
                    self.assertEqual(cli(*flags, "b" * 32), (1, {"accepted": False}))
                    self.assertFalse(replies)
                    self.assertEqual(cli(*flags, prompt["challenge"]), (0, {"accepted": True}))
                    self.assertEqual(cli(*flags, prompt["challenge"]), (1, {"accepted": False}))
                    self.assertEqual(marker.call_args.args[0].name, marker_name)
                    self.assertEqual(replies, [dict(stage=stage, challenge=prompt["challenge"],
                                                    answer=answer, proof=proof)])
