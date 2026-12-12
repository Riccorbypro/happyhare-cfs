# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic PC14 deadline fault. No hardware or real identity is needed."""

from copy import deepcopy
import json
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from klippy.extras.cfs_happy_hare import arrival_handoff as handoff
from klippy.extras.cfs_happy_hare.protocol import CfsError
from klippy.extras.cfs_happy_hare.warmup_recovery import identity_tag, incident_path


_IDENTITY = (b"synthetic", b"113.fixture")


def _wheel(event, when, value):
    raw = struct.pack(">f", value)
    return dict(event=event, time=when, raw=raw.hex(), position_mm=struct.unpack(">f", raw)[0])


def _record():
    edge = 13.5
    trace = [dict(event="baseline", time=5., wheel=500., buffer=0, inlets=14),
             dict(event="start_reply", time=9., raw="00"), dict(event="prepare_reply", time=10., raw="")]
    trace.extend(_wheel("stage5_reply", 10.03+i*.04, 175.-8*i) for i in range(88))
    trace.extend([dict(event="pc14_edge", time=edge, present=True), dict(event="stage6_write", time=13.516),
                  dict(event="stage6_reply", time=13.601, valid=True, raw="")])
    for i in range(22):
        t = 13.616+i*.11
        trace.extend([_wheel("wheel_reply", t, -530.+i*.25/21),
                      dict(event="hub_mask", time=t+.009, value=4),
                      dict(event="buffer_state", time=t+.017, value=1)])
    cycle = dict(operation="load", stage="feed", source_gate=2, target_gate=2, cleared=True,
                 commands=[], finish_wheel=500.)
    load = dict(motion_attempted=True, cycle=cycle, trace=trace, arrival={}, grip={}, nozzle={},
                capture={}, grip_samples=[], capture_samples=[])

    def snapshot(y, wheel):
        state = dict(stepper_enable=dict(steppers=dict(extruder=False)),
                     extruder=dict(target=0., temperature=32.), heater_bed=dict(target=0.),
                     toolhead=dict(position=[188., y, 40., 0.]), pause_resume=dict(is_paused=True),
                     print_stats=dict(state="standby"))
        mmu = dict(filament="Unknown", cfs_serial_open=False, cfs_faulted=True, motion_locked=True,
                   is_paused=True, reason_for_pause="Slot 3 filament did not settle before the PC14 deadline",
                   cfs_gates=dict(hub_mask=4, inlet_mask=14, buffer=1, wheel=wheel),
                   cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False), cfs_load=deepcopy(load))
        watch = dict(available=True, level=True, edge_count=1, edges=[[edge, True]])
        return dict(state=state, mmu=mmu, watch=watch)

    return dict(recorded=time.time()-2., identity=identity_tag(_IDENTITY),
                fault=snapshot(303.5, -529.75), exit=snapshot(285., -529.74))


class HandoffTests(unittest.TestCase):
    def test_legacy_travel_fault_requires_full_quiet_dwell_and_verified_exit(self):
        data = _record()
        for name in ("fault", "exit"):
            mmu = data[name]["mmu"]
            mmu["reason_for_pause"] = "Missing stable compression or unexpected slot 3 travel or sensors"
            load = mmu["cfs_load"]
            load["trace"][0].update(buffer=2, wheel=513.1)
            load["cycle"]["finish_wheel"] = 513.1
            trace = load["trace"]
            first_wheel = next(i for i, event in enumerate(trace) if event["event"] == "wheel_reply")
            del trace[first_wheel + 33:]
            for i in range(first_wheel, len(trace), 3):
                trace[i] = _wheel("wheel_reply", trace[i]["time"], -530.)
        data["fault"]["mmu"]["cfs_gates"] = {}
        data["exit"]["mmu"]["cfs_gates"]["wheel"] = -529.995
        _, result = handoff._validate(data, _IDENTITY, time.time())
        self.assertTrue(result["settled_travel_fault"])
        for fault in ("short", "overtravel", "hub", "gear"):
            with self.subTest(fault=fault):
                invalid = deepcopy(data)
                load = invalid["fault"]["mmu"]["cfs_load"]
                invalid["exit"]["mmu"]["cfs_load"] = load
                if fault == "short":
                    del load["trace"][-3:]
                elif fault == "overtravel":
                    load["trace"][0]["wheel"] = load["cycle"]["finish_wheel"] = 514.1
                elif fault == "hub":
                    invalid["exit"]["mmu"]["cfs_gates"]["hub_mask"] = 2
                elif fault == "gear":
                    invalid["fault"]["state"]["stepper_enable"]["steppers"]["extruder"] = True
                with self.assertRaises(CfsError):
                    handoff._validate(invalid, _IDENTITY, time.time())

    def test_recover_one_verified_pull_for_finish_only(self):
        prior = _record()
        samples = [deepcopy(prior["exit"]) for _ in range(2)]
        for index, sample in enumerate(samples):
            state, mmu, watch = sample["state"], sample["mmu"], sample["watch"]
            state.update(webhooks=dict(state="ready"), virtual_sdcard=dict(is_active=False, file_path=None))
            state["toolhead"].update(homed_axes="", position=[0.] * 4, print_time=0., estimated_print_time=31.)
            mmu.update(reason_for_pause="START signed reverse travel outside 1 to 32 mm",
                       ttg_map=[0, 1, 2, 3], print_state="pause_locked")
            mmu["cfs_gates"].update(buffer=2, wheel=-494.46, captured_at=25. + 2*index)
            mmu["cfs_sensor_levels"]["toolhead_runout_pin"] = False
            watch.update(level=False, edges=[[19., False]])
        evidence = dict(arrival=prior, after_start=samples, observed_stop=True, recorded=time.time())
        _, result = handoff._validate_pulled(evidence, _IDENTITY, time.time())
        self.assertAlmostEqual(result["reverse_mm"], 35.28)
        self.assertEqual((result["gate"], result["buffer"]), (2, 2))
        for change in ({"buffer": 0}, {"wheel": -493.}, {"wheel": -495.}, {"hub_mask": 8}, {"captured_at": 25.}):
            with self.subTest(change=change):
                broken = deepcopy(evidence)
                broken["after_start"][1]["mmu"]["cfs_gates"].update(change)
                with self.assertRaises(CfsError):
                    handoff._validate_pulled(broken, _IDENTITY, time.time())

    def test_only_pre_update_arrival_evidence_is_returned(self):
        edge, result = handoff._validate(_record(), _IDENTITY, time.time())
        self.assertEqual(edge, 13.5)
        self.assertEqual(result, dict(gate=2, tool=2, travel=1029.75, wheel=-529.74, inlets=14, buffer=1))

    def invalid(self, cases):
        for path, bad in cases:
            with self.subTest(field=path):
                data = _record()
                node = data
                if path.startswith("load."):
                    node = data["fault"]["mmu"]["cfs_load"]
                    data["exit"]["mmu"]["cfs_load"] = node
                *parts, field = path.removeprefix("load.").split(".")
                for name in parts:
                    node = node[int(name)] if isinstance(node, list) else node[name]
                node[int(field) if isinstance(node, list) else field] = bad
                with self.assertRaises(CfsError):
                    handoff._validate(data, _IDENTITY, time.time())

    def test_fresh_unchanged_cold_state_both_sides_of_exit(self):
        self.invalid([
            ("recorded", time.time()-1801.), ("recorded", time.time()+100.), ("recorded", float("nan")),
            ("identity", identity_tag((b"other", _IDENTITY[1]))), ("exit.mmu.cfs_load", {})])
        for phase in ("fault", "exit"):
            self.invalid([(phase+"."+field, value) for field, value in [
                ("state.stepper_enable.steppers.extruder", True), ("state.extruder.temperature", 50.),
                ("state.extruder.target", 260.), ("state.heater_bed.target", 40.), ("state.toolhead.position.3", 1.),
                ("state.toolhead.position.1", 300.), ("state.print_stats.state", "printing"),
                ("state.pause_resume.is_paused", False), ("mmu.motion_locked", False),
                ("mmu.cfs_faulted", False), ("mmu.filament", "Loaded"), ("mmu.is_paused", False),
                ("mmu.ttg_map", [0, 2, 1, 3]),
                ("mmu.cfs_serial_open", True), ("mmu.reason_for_pause", "Other stop"),
                ("mmu.cfs_sensor_levels.cutter_pin", True), ("mmu.cfs_sensor_levels.toolhead_runout_pin", False),
                ("mmu.cfs_gates.hub_mask", 5), ("mmu.cfs_gates.inlet_mask", 15), ("mmu.cfs_gates.buffer", 0),
                ("mmu.cfs_gates.wheel", -529.76), ("mmu.cfs_gates.wheel", -529.69),
                ("watch.available", False), ("watch.level", False), ("watch.edge_count", 2),
                ("watch.edges", [[13.51, True]]), ("watch.edges", [[13.5, False]])]])

    def test_reject_other_operations_extrusion_and_trace_corruption(self):
        self.invalid([
            ("load.motion_attempted", False), ("load.grip", {"extruded_mm": 1}), ("load.grip_samples", [{}]),
            ("load.capture", {"attempted_mm": 0}), ("load.capture_samples", [{}]), ("load.nozzle", {"e": 1}),
            ("load.arrival", {"stage6_completed": True}), ("load.cycle.operation", "change"),
            ("load.cycle.source_gate", None), ("load.cycle.target_gate", 1), ("load.cycle.stage", "grip"),
            ("load.cycle.commands", ["MMU_LOAD"]), ("load.cycle.cleared", False), ("load.cycle.finish_wheel", 501.),
            ("load.trace.0.inlets", 15), ("load.trace.0.buffer", 2), ("load.trace.1.raw", ""),
            ("load.trace.2.raw", "00"), ("load.trace.3.raw", "12345678"), ("load.trace.4.time", 10.8),
            ("load.trace.90", _wheel("stage5_reply", 13.51, -540.)), ("load.trace.91.present", False),
            ("load.trace.92.event", "stage6_reply"), ("load.trace.93.valid", False),
            ("load.trace.93.raw", "00"), ("load.trace.94.position_mm", float("nan")),
            ("load.trace.95.value", 0), ("load.trace.96.value", 0), ("load.trace.-1.time", 16.1),
            ("load.trace.94", _wheel("wheel_reply", 13.616, -530.5)),
            ("load.trace.97", _wheel("wheel_reply", 13.726, -529.))])

    def test_successful_settling_is_not_this_incident(self):
        data = _record()
        trace = data["fault"]["mmu"]["cfs_load"]["trace"]
        for row in trace[-36::3]:
            row.update(_wheel("wheel_reply", row["time"], -529.75))
        data["exit"]["mmu"]["cfs_load"]["trace"] = trace
        with self.assertRaises(CfsError):
            handoff._validate(data, _IDENTITY, time.time())


@unittest.skipUnless(os.name == "posix", "Needs Linux owner, permissions and directory descriptors")
class PrivateReceiptTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        home = Path(root.name)
        patcher = patch.object(Path, "home", return_value=home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.directory = home / ".cfs-happy-hare"
        self.directory.mkdir(mode=0o700)
        self.path = self.directory / "arrival-handoff.json"
        self.path.write_text(json.dumps(_record()))
        self.path.chmod(0o600)
        self.marker = incident_path(self.directory, 13.5)

    def test_spend_physical_edge_once_even_if_receipt_is_reissued(self):
        self.assertEqual(handoff.consume(_IDENTITY)["travel"], 1029.75)
        self.assertTrue(self.marker.is_file())
        self.path.write_text(json.dumps(_record()))
        with self.assertRaises(CfsError):
            handoff.consume(_IDENTITY)

    def test_private_file_and_directory_required_before_spending(self):
        def reject():
            with self.assertRaises(CfsError):
                handoff.consume(_IDENTITY)
            self.assertFalse(self.marker.exists())

        self.directory.chmod(0o755)
        reject()
        self.directory.chmod(0o700)
        self.path.chmod(0o644)
        reject()
        self.path.chmod(0o600)
        with patch.object(os, "getuid", return_value=os.getuid()+1):
            reject()
        os.utime(self.path, (time.time()-1801,)*2)
        reject()
        self.path.write_text("bad json")
        reject()
        self.path.write_bytes(b"x"*262145)
        reject()
        self.path.write_text(json.dumps(_record()))
        sibling = self.directory / "alias"
        os.link(self.path, sibling)
        reject()
        self.path.unlink()
        self.path.symlink_to(sibling)
        reject()
