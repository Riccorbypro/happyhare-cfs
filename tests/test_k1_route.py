# SPDX-License-Identifier: GPL-3.0-only
"""Exercise K1 chute approach, toolhead handoffs and egress without printer I/O."""

from dataclasses import replace
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.klippy_backend import KlippyToolhead
from klippy.extras.cfs_happy_hare.protocol import CfsError
from klippy.extras.cfs_happy_hare.toolhead_config import ToolheadConfig
from klippy.extras.cfs_happy_hare.unit import Action, Extrusion


LAYOUT = ToolheadConfig("arrival", "cutter", None, (39., 290.), (39., 302.),
                        (188., 303.5), 40., 285., True)


class K1RouteTests(unittest.TestCase):
    def setUp(self):
        self.position = [100., 75., 4., 0.]
        self.status = dict(homed_axes="xyz", axis_minimum=(-2., -2., -10.), axis_maximum=(306., 306., 300.))
        self.events = []
        self.allowed = True
        self.time = 0.
        self.on_wait = self.on_sleep = None
        head = SimpleNamespace(get_position=lambda: self.position, get_status=lambda t: self.status,
                               get_extruder=lambda: SimpleNamespace(get_heater=lambda: SimpleNamespace(can_extrude=True)),
                               wait_moves=self.wait, manual_move=self.move)
        self.adapter = KlippyToolhead(head, self, LAYOUT, {}, permit_motion=lambda: self.allowed,
                                      xy_speed=100., z_speed=10., purge=Extrusion(5., 1.))

    def move(self, target, speed):
        for axis, value in enumerate(target):
            if value is not None:
                self.position[axis] = value
        self.events.append(tuple(self.position))

    def wait(self):
        self.events.append("wait")
        if self.on_wait:
            self.on_wait()

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.events.append(("sleep", seconds))
        self.time += seconds
        if self.on_sleep:
            self.on_sleep()

    def test_clearance_only_park_then_bucket_before_capture(self):
        self.adapter.execute(Action.PARK, None, None)
        self.assertEqual(self.events, [(100., 75., 40., 0.), "wait"])
        for action in (Action.CAPTURE_FIRST, Action.CAPTURE_SECOND, Action.PURGE):
            with self.assertRaises(CfsError):
                self.adapter.execute(action, Extrusion(1., 1.), None)
        self.assertEqual(self.position, [100., 75., 40., 0.])
        self.adapter.park_for_load(None)
        self.assertEqual([v for v in self.events if v != "wait"],
                         [(100., 75., 40., 0.), (188., 75., 40., 0.), (188., 303.5, 40., 0.)])
        self.adapter.execute(Action.CAPTURE_FIRST, Extrusion(1., 1.), None)
        self.adapter.execute(Action.PURGE, None, None)
        self.assertEqual(self.position, [188., 303.5, 40., 6.])

    def test_alternative_geometry_never_lowers_higher_z_for_explicit_point(self):
        self.adapter.layout = replace(LAYOUT, purge_position=(148., 225.3, 45.), safe_y=215.)
        self.position[:3] = [30., 219., 87.]
        self.adapter.park_for_load(None)
        self.assertEqual([v for v in self.events if v != "wait"],
                         [(30., 215., 87., 0.), (148., 215., 87., 0.), (148., 225.3, 87., 0.)])
        self.adapter.leave_purge(None)
        self.assertEqual(self.position, [148., 215., 87., 0.])
        self.assertEqual(self.events[-2:], ["wait", ("sleep", 1.)])
        after_exit = self.events.copy()
        self.adapter.leave_purge(None)
        self.assertEqual(self.events, after_exit)

    def test_low_same_x_return_requires_straight_exit_wait_and_settle_before_lowering(self):
        self.position[0] = 188.
        self.adapter.execute(Action.PARK, None, None)
        self.adapter.park_for_load(None)
        self.events.clear()
        self.adapter.execute(Action.RESTORE, None, None)
        self.assertEqual(self.events, [(188., 285., 40., 0.), "wait", ("sleep", 1.),
                                       (188., 75., 40., 0.), "wait", (188., 75., 4., 0.), "wait"])

    def test_abort_or_home_loss_during_clearance_prevents_xy(self):
        for fault in ("permit", "home"):
            with self.subTest(fault=fault):
                self.setUp()
                def interrupt():
                    if fault == "permit":
                        self.allowed = False
                    else:
                        self.status["homed_axes"] = "xy"
                self.on_wait = interrupt
                with self.assertRaises(CfsError):
                    self.adapter.park_for_load(None)
                self.assertEqual(self.events, [(100., 75., 40., 0.), "wait"])

    def test_settle_fault_never_continues_to_saved_xy_or_z(self):
        for fault in ("permit", "home", "deadline", "drift"):
            with self.subTest(fault=fault):
                self.setUp()
                self.adapter.execute(Action.PARK, None, None)
                self.adapter.park_for_load(None)
                self.events.clear()
                def interrupt():
                    if fault == "permit":
                        self.allowed = False
                    elif fault == "home":
                        self.status["homed_axes"] = "xz"
                    elif fault == "drift":
                        self.position[1] += 1.
                self.on_sleep = interrupt
                with self.assertRaises(CfsError):
                    self.adapter.execute(Action.RESTORE, None, 0.75 if fault == "deadline" else None)
                self.assertEqual(self.events, [(188., 285., 40., 0.), "wait", ("sleep", 1.)])

    def test_invalid_bucket_route_rejected_before_any_motion(self):
        for layout in (replace(LAYOUT, safe_y=None), replace(LAYOUT, safe_y=304.),
                       replace(LAYOUT, safe_y=-3.), replace(LAYOUT, purge_position=None),
                       replace(LAYOUT, purge_position=(310., 300.)), replace(LAYOUT, safe_z=39.9)):
            with self.subTest(layout=layout):
                self.adapter.layout = layout
                with self.assertRaises(CfsError):
                    self.adapter.park_for_load(None)
                self.assertEqual(self.events, [])

    def test_refuse_low_rear_restore(self):
        self.position[1] = 295.
        self.adapter.execute(Action.PARK, None, None)
        self.adapter.park_for_load(None)
        with self.assertRaisesRegex(CfsError, "rear"):
            self.adapter.execute(Action.RESTORE, None, None)
        self.assertGreaterEqual(self.position[2], 40.)

    def test_non_k1_keeps_ordinary_capture_and_purge_behavior(self):
        self.adapter.layout = replace(LAYOUT, k1_purge_bucket=False, safe_y=None, safe_z=3.)
        self.adapter.park_for_load(None)
        self.adapter.leave_purge(None)
        self.assertEqual(self.events, [])
        self.adapter.execute(Action.CAPTURE_FIRST, Extrusion(1., 1.), None)
        self.assertEqual(self.position, [100., 75., 4., 1.])
        self.adapter.execute(Action.PURGE, None, None)
        self.assertEqual(self.position, [188., 303.5, 4., 6.])
