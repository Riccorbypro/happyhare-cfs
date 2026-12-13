# SPDX-License-Identifier: GPL-3.0-only
"""Native Happy Hare display projection with a synthetic switch and wheel."""

from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.filament_progress import Progress, native_progress
from klippy.extras.cfs_happy_hare.native import NativeCommands, _NativeMove
from klippy.extras.cfs_happy_hare.toolhead_config import ConfiguredSwitch
from klippy.extras.cfs_happy_hare.unit import Path, Selection


class FilamentProgressTests(unittest.TestCase):
    def setUp(self):
        self.sensor = ConfiguredSwitch()
        self.sensor.observe(0., False)
        hardware = SimpleNamespace(clock=SimpleNamespace(now=lambda: 0.),
                                   toolhead_adapter=SimpleNamespace(toolhead=None))
        host = SimpleNamespace(hardware=hardware, flowguard=None, ttg_map=[0, 1, 2, 3],
                               cfs_inputs={"toolhead_runout_pin": self.sensor},
                               gate_maps=SimpleNamespace(gate_material=["PETG"]*4, gate_temperature=[260]*4))
        self.native = NativeCommands(host, (2,))
        self.move = self.native.current = _NativeMove(self.native, "load", Selection(Path.EMPTY), 2, 2)
        self.move.clear_checkpoint = self.sensor.checkpoint()
        self.move.cycle["stage"] = "feed"
        self.record = self.move.trace.record
        self.record("baseline", wheel=-130.)
        self.record("start_reply", raw="00")

    def progress(self):
        return native_progress(self.native, self.sensor)

    def test_feed_progress_uses_measured_distance_without_predicting_arrival(self):
        self.assertEqual(self.progress(), Progress())
        self.record("prepare_reply", raw="")
        self.assertEqual(self.progress(), Progress("start", 0., 0))
        for distance, percent in ((104.3, 10), (521.5, 50), (1042.5, 99)):
            self.record("stage5_reply", position_mm=-130.-distance)
            result = self.progress()
            self.assertAlmostEqual(result.distance, distance)
            self.assertEqual((result.position, result.percent), ("bowden", percent))
            self.assertEqual(self.progress(), result)
        self.native.failed = True
        self.assertEqual(self.progress(), Progress())

    def test_feed_progress_uses_the_configured_gate_ceiling(self):
        self.native.feed_limits[2] = 1250.
        self.record("prepare_reply", raw="")
        self.record("stage5_reply", position_mm=-630.)
        self.assertEqual(self.progress(), Progress("bowden", 500., 40))

    def test_fresh_switch_then_continued_presence_and_grip(self):
        self.record("prepare_reply", raw="")
        self.record("stage5_reply", position_mm=-1150.)
        self.sensor.observe(1., True)
        self.assertEqual(self.progress(), Progress())  # The feed has not accepted the edge.
        self.record("pc14_edge", present=True)
        self.record("stage6_write")
        self.assertEqual(self.progress(), Progress("toolhead", 1020.))
        self.record("wheel_reply", position_mm=-1151.)
        self.assertEqual(self.progress(), Progress("toolhead", 1021.))
        self.move.checkpoint = self.sensor.checkpoint()
        self.move.result = dict(forward_mm=1021.)
        self.move.cycle["stage"] = "grip"
        self.assertEqual(self.progress(), Progress("toolhead", 1021.))
        self.move.grip = dict(neutral=True, extruded_mm=2)
        for stage in ("purge", "exited"):
            self.move.cycle["stage"] = stage
            self.assertEqual(self.progress(), Progress("extruder", 1021.))
        self.sensor.observe(2., False)
        self.sensor.observe(3., True)
        self.assertEqual(self.progress(), Progress())

    def test_pause_marker_needs_a_specific_uninterrupted_arrival(self):
        self.native.failed = True
        self.native.current = None
        self.sensor.observe(1., True)
        self.assertEqual(self.progress(), Progress())
        held = dict(gate=2, tool=2, checkpoint=self.sensor.checkpoint(), travel=1022.)
        self.native.cold = SimpleNamespace(stage="START", arrival=held)
        self.assertEqual(self.progress(), Progress("toolhead", 1022.))
        self.native.current = self.native.cold
        self.native.cold.observations = {"START": {"seconds": 1.}}
        self.assertEqual(self.progress(), Progress())
        self.native.cold.observations["START"]["reverse_mm"] = 15.
        self.assertEqual(self.progress(), Progress(distance=-15.))
        self.native.current = None
        self.native.cold.stage = "FINISH"
        self.assertEqual(self.progress(), Progress())
        self.native.cold.stage = "START"
        self.sensor.observe(2., False)
        self.assertEqual(self.progress(), Progress())
        self.sensor.observe(3., True)
        self.assertEqual(self.progress(), Progress())

    def test_no_interpolation_or_previous_travel_during_rewind_or_at_idle(self):
        self.move.cycle.update(stage="pull")
        self.assertEqual(self.progress(), Progress())
        self.move.cycle.update(stage="reel", start_mm=12.)
        self.assertEqual(self.progress(), Progress(distance=-12.))
        self.move.cycle.update(finish_mm=1029.)
        self.assertEqual(self.progress(), Progress(distance=-1041.))
        self.native.last, self.native.current = self.move, None
        self.assertEqual(self.progress(), Progress())
