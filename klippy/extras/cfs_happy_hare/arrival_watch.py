# SPDX-License-Identifier: GPL-3.0-only
"""Passive Klippy edge history for the existing K1 Max toolhead sensor."""

from collections import deque

from .protocol import CfsError


class ToolheadArrivalWatch:
    def __init__(self, printer, sensor_name="toolhead_sensor"):
        self._reactor = printer.get_reactor()
        self._sensor_name = sensor_name
        self._sensor = printer.lookup_object(f"filament_switch_sensor {sensor_name}")
        self._edge_count = 0
        self._events = deque(maxlen=32)
        self._connected = True
        printer.register_event_handler("filament:insert", self._insert)
        printer.register_event_handler("filament:runout", self._runout)
        for event in ("klippy:disconnect", "klippy:shutdown", "gcode:request_restart"):
            printer.register_event_handler(event, self._disconnect)

    @property
    def level(self):
        if not self._available():
            return None
        return self._sensor.get_status(self._reactor.monotonic())["filament_detected"]

    def checkpoint(self):
        return self._edge_count

    def edges_after(self, checkpoint):
        first_retained = self._edge_count - len(self._events)
        if not self._available() or not first_retained <= checkpoint <= self._edge_count:
            raise CfsError("Toolhead arrival edge history is unavailable")
        return tuple(self._events)[checkpoint - first_retained:]

    def _available(self):
        # The pinned Kalico helper updates the level even while suppressing events.
        helper = self._sensor.runout_helper
        return (self._connected and helper.sensor_enabled
                and self._reactor.monotonic() >= helper.min_event_systime)

    def _insert(self, eventtime, name):
        self._record(eventtime, name, True)

    def _runout(self, eventtime, name):
        self._record(eventtime, name, False)

    def _record(self, eventtime, name, present):
        if self._connected and name == self._sensor_name:
            self._events.append((eventtime, present))
            self._edge_count += 1

    def _disconnect(self, *_args):
        self._connected = False
