# SPDX-License-Identifier: GPL-3.0-only
"""Evidence checks for the offline supervised buffer-grip trial."""

import json
from pathlib import Path
import unittest

from tools.buffer_grip_trial import InsufficientEvidence, evaluate


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "buffer_grip_synthetic.json"


class BufferGripTests(unittest.TestCase):
    def setUp(self):
        self.record = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def phase(self, name):
        return [s for s in self.record["samples"] if s["phase"] == name]

    def reject(self, message):
        with self.assertRaisesRegex(InsufficientEvidence, message):
            evaluate(self.record)

    def test_fresh_tension_then_neutral_then_compression_supports_grip(self):
        result = evaluate(self.record)
        self.assertEqual(result["source"], "synthetic")
        self.assertEqual(result["slot"], 3)
        self.assertEqual(result["measured_travel_mm"],
                         {"feed": 12.25, "capture": 2, "tension": 2.25, "compression": 4.25})
        self.assertFalse(result["motion_enable"])

    def test_supervised_trial_rejects_other_slots_even_if_mask_matches(self):
        self.record["source"] = "supervised"
        self.assertEqual(evaluate(self.record)["slot"], 3)
        for lane in (0, 1, 3):
            with self.subTest(lane=lane):
                self.record["lane"] = lane
                for sample in self.record["samples"]:
                    if sample["connection_mask"]:
                        sample["connection_mask"] = 1 << lane
                self.reject("restricted to physical slot 3")

    def test_direction_is_determined_by_calibration_rather_than_raw_byte(self):
        self.record["buffer_mapping"] = {"neutral": 5, "tension": 12, "compression": 31}
        for sample in self.record["samples"]:
            sample["buffer_raw"] = {0: 5, 1: 31, 2: 12}[sample["buffer_raw"]]
        self.assertEqual(evaluate(self.record)["verdict"], "buffer response supports grip")

    def test_unmapped_or_ambiguous_endpoint_fails(self):
        self.record["buffer_mapping"]["compression"] = 2
        self.reject("distinct mapped bytes")

    def test_requires_fresh_return_through_neutral(self):
        self.phase("compression")[2]["buffer_raw"] = 2
        self.reject("observed .*tension.*compression")

    def test_capture_must_move_filament_downstream_of_gears(self):
        for phase in ("capture", "tension", "compression"):
            for sample in self.phase(phase):
                sample["outlet_mm"] = 0
        self.reject("capture: missing measured movement")

    def test_material_slip_with_arrival_still_present_fails(self):
        self.phase("tension")[3]["inlet_mark_mm"] += 0.45
        self.reject("Filament slipped")

    def test_arrival_drop_hidden_between_samples_is_rejected(self):
        for sample in self.phase("tension") + self.phase("compression"):
            sample["arrival_edges"] += 2
        self.reject("edge counter and levels disagree")

    def test_arrival_loss_and_wrong_slot_are_rejected(self):
        feed = self.phase("feed")
        feed[3]["connection_mask"] = 0
        self.reject("selected lane was lost")
        feed[3]["connection_mask"] = 3
        self.reject("Unexpected or multiple connected lanes")

    def test_stale_samples_and_cutter_activation_are_rejected(self):
        sample = self.phase("compression")[1]
        sample["time_s"] += 0.25
        self.reject("Stale, missing or reordered")
        sample["time_s"] -= 0.25
        sample["cutter_released"] = False
        self.reject("Unexpected cutter activation")

    def test_acknowledgement_cannot_stand_in_for_independent_stop(self):
        self.record["prerequisites"]["independent_motor_idle_observation"] = False
        self.reject("Unverified prerequisite")
        self.record["prerequisites"]["independent_motor_idle_observation"] = True
        for sample in self.phase("tension")[3:]:
            sample["cfs_idle"] = False
        self.reject("tension: expected a single independently observed bounded movement")

    def test_retry_and_overrun_are_rejected(self):
        phase = self.phase("compression")
        phase[5]["cfs_idle"] = False
        self.reject("compression: expected a single")
        phase[5]["cfs_idle"] = True
        for sample in phase[4:]:
            sample["cfs_filament_mm"] += 1
        self.reject("compression: stop latency or travel")

    def test_travel_and_time_limits_are_applied_to_each_phase(self):
        self.record["limits"]["max_mm"]["compression"] = 4.1
        self.reject("compression: missing measured movement in the intended direction or travel limit exceeded")
        self.record["limits"]["max_mm"]["compression"] = 8.0
        self.record["limits"]["max_seconds"]["compression"] = 1.6
        self.reject("compression: deadline exceeded")


if __name__ == "__main__":
    unittest.main()
