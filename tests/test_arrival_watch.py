# SPDX-License-Identifier: GPL-3.0-only
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.arrival_watch import ToolheadArrivalWatch
from klippy.extras.cfs_happy_hare.protocol import CfsError


class Printer:
    def __init__(self):
        self.time = 10.0
        self.present = False
        self.helper = SimpleNamespace(sensor_enabled=True, min_event_systime=0)
        self.sensor = SimpleNamespace(
            runout_helper=self.helper,
            get_status=lambda _time: {"filament_detected": self.present},
        )
        self.handlers = {}

    def get_reactor(self):
        return SimpleNamespace(monotonic=lambda: self.time)

    def lookup_object(self, name):
        assert name == "filament_switch_sensor toolhead_sensor"
        return self.sensor

    def register_event_handler(self, name, callback):
        self.handlers[name] = callback

    def signal(self, present, eventtime, name="toolhead_sensor"):
        if name == "toolhead_sensor":
            self.present = present
        event = "filament:insert" if present else "filament:runout"
        self.handlers[event](eventtime, name)


class ArrivalWatchTests(unittest.TestCase):
    def setUp(self):
        self.printer = Printer()
        self.watch = ToolheadArrivalWatch(self.printer)

    def test_records_a_brief_dropout_between_samples(self):
        start = self.watch.checkpoint()
        self.printer.signal(True, 1.0)
        self.printer.signal(True, 2.0, "other_sensor")
        self.printer.signal(False, 3.0)
        self.printer.signal(True, 4.0)
        self.assertIs(self.watch.level, True)
        self.assertEqual(self.watch.edges_after(start), ((1.0, True), (3.0, False), (4.0, True)))
        self.assertEqual(self.watch.edges_after(start + 2), ((4.0, True),))

    def test_refuses_disabled_suppressed_or_disconnected_sensor(self):
        start = self.watch.checkpoint()
        self.printer.helper.sensor_enabled = False
        self.assertIsNone(self.watch.level)
        with self.assertRaises(CfsError):
            self.watch.edges_after(start)
        self.printer.helper.sensor_enabled = True
        self.printer.helper.min_event_systime = self.printer.time + 1
        self.assertIsNone(self.watch.level)
        with self.assertRaises(CfsError):
            self.watch.edges_after(start)
        self.printer.time += 2
        self.printer.handlers["klippy:disconnect"]()
        self.assertIsNone(self.watch.level)
        with self.assertRaises(CfsError):
            self.watch.edges_after(start)

    def test_refuses_checkpoint_older_than_retained_events(self):
        start = self.watch.checkpoint()
        for index in range(33):
            self.printer.signal(index % 2 == 0, float(index))
        with self.assertRaises(CfsError):
            self.watch.edges_after(start)
        self.assertEqual(len(self.watch.edges_after(start + 1)), 32)
