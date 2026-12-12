# SPDX-License-Identifier: GPL-3.0-only
"""Machine-coordinate service limits using a synthetic K1 route and toolhead."""

from dataclasses import replace
import unittest

from klippy.extras.cfs_happy_hare.protocol import CfsError
from klippy.extras.cfs_happy_hare.toolhead_config import ToolheadConfig
from klippy.extras.cfs_happy_hare.unit import Action, Extrusion
import test_k1_route


class Config(dict):
    getboolean = getfloat = getfloatlist = dict.get
    error = ValueError


def layout(**options):
    config = Config(toolhead_runout_pin="arrival", cutter_pin="cutter", k1_purge_bucket=True,
                    safe_y=285., cut_start_position=(39., 290.), cut_position=(39., 302.),
                    purge_position=(188., 303.5), service_min=(39., 75., 45.), service_max=(188., 303.5, 90.))
    config.update(options)
    return ToolheadConfig.read(config)


class ServiceLimitsTests(unittest.TestCase):
    def setUp(self):
        self.rig = test_k1_route.K1RouteTests()
        self.rig.setUp()
        self.adapter = self.rig.adapter
        self.adapter.layout = layout()

    def test_paired_increasing_finite_xyz(self):
        self.assertEqual(layout(service_min=None, service_max=None), test_k1_route.LAYOUT)
        for key, value in (("service_min", None), ("service_max", None), ("service_min", (1., 2.)),
                           ("service_max", (200., 305., 90., 0.)), ("service_max", (200., 305., float("inf"))),
                           ("service_min", (float("nan"), 75., 45.)), ("service_min", (188., 75., 45.)),
                           ("service_max", (188., 303.5, 42.)), ("safe_z", 91.), ("safe_y", 74.),
                           ("cut_start_position", (38., 290.)), ("cut_position", (39., 304.)),
                           ("purge_position", (188., 303.5, 44.))):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                layout(**{key: value})

    def test_entire_route_checked_before_lift_or_cutter_approach(self):
        for alternative in (layout(service_min=(-3., 75., 45.)), layout(service_max=(188., 303.5, 301.)),
                            replace(layout(), cut_position=(39., 304.)),
                            replace(layout(), purge_position=(188., 303.5, 95.))):
            with self.subTest(alternative=alternative):
                self.adapter.layout = alternative
                self.adapter.cutter.observe(0., False)
                with self.assertRaises(CfsError):
                    self.adapter.execute(Action.CUT_ADVANCE, None, None)
                with self.assertRaises(CfsError):
                    self.adapter.park_for_load(None)
                self.assertEqual(self.rig.events, [])

    def test_start_and_dynamic_target_outside_box_never_clamped(self):
        for xyz in ((38., 75., 4.), (100., 74., 45.), (100., 75., 90.1), (100., 75., -11.)):
            with self.subTest(xyz=xyz):
                self.rig.position[:3] = xyz
                with self.assertRaises(CfsError):
                    self.adapter._bucket_position(None)
                with self.assertRaises(CfsError):
                    self.adapter.park_for_load(None)
        self.rig.position[:3] = (100., 75., 4.)
        for point in ((189., 75.), (100., 65.), (188., 285., 41.), (100., 200., 92.), (100., 75., float("nan"))):
            with self.subTest(point=point), self.assertRaises(CfsError):
                self.adapter._move_to(point, None)
        self.assertEqual(self.rig.events, [])

    def test_low_start_lifts_first_and_only_restores_after_safe_exit(self):
        self.adapter.execute(Action.PARK, None, None)
        self.adapter.park_for_load(None)
        self.adapter.execute(Action.RESTORE, None, None)
        self.assertEqual(self.rig.events, [(100., 75., 45., 0.), "wait",
                                           (188., 75., 45., 0.), (188., 303.5, 45., 0.), "wait",
                                           (188., 285., 45., 0.), "wait", ("sleep", 1.),
                                           (100., 285., 45., 0.), (100., 75., 45., 0.), "wait",
                                           (100., 75., 4., 0.), "wait"])

    def test_service_floor_cannot_lower_k1_clearance_or_existing_height(self):
        self.adapter.layout = layout(service_min=(39., 75., 0.))
        self.adapter.park_for_load(None)
        self.assertEqual(self.rig.events[:2], [(100., 75., 40., 0.), "wait"])
        self.rig.events.clear()
        self.rig.position[:3] = (39., 290., 90.)
        self.adapter.layout = layout(purge_position=(188., 303.5, 45.))
        self.adapter.park_for_load(None)
        self.adapter.leave_purge(None)
        self.assertEqual(self.rig.events, [(39., 285., 90., 0.), (188., 285., 90., 0.),
                                           (188., 303.5, 90., 0.), "wait", (188., 285., 90., 0.),
                                           "wait", ("sleep", 1.)])

    def test_missing_lift_blocks_xy_and_low_park_blocks_extrusion(self):
        self.rig.on_wait = lambda: self.rig.position.__setitem__(2, 42.)
        with self.assertRaisesRegex(CfsError, "vertical lift"):
            self.adapter.park_for_load(None)
        self.assertEqual(self.rig.events, [(100., 75., 45., 0.), "wait"])
        self.rig.position[:3] = (188., 303.5, 42.)
        with self.assertRaisesRegex(CfsError, "parking"):
            self.adapter.execute(Action.CAPTURE_FIRST, Extrusion(1., 1.), None)
        self.assertEqual(self.rig.position[3], 0.)
