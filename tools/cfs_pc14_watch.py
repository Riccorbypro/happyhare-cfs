# SPDX-License-Identifier: GPL-3.0-only
"""Optional passive Klippy extra. It exposes no serial or motion operations."""

from .cfs_happy_hare.arrival_watch import ToolheadArrivalWatch
from .cfs_happy_hare.protocol import CfsError


class Pc14Watch:
    def __init__(self, config):
        self._printer = config.get_printer()
        self._watch = None
        self._printer.register_event_handler("klippy:connect", self._connect)
        self._printer.lookup_object("webhooks").register_endpoint(
            "cfs_pc14_watch/inputs", self._report_inputs,
        )

    def _connect(self):
        self._watch = ToolheadArrivalWatch(self._printer)

    def get_status(self, _eventtime):
        if self._watch is None or self._watch.level is None:
            return {"available": False, "level": None, "edge_count": 0, "edges": []}
        count = self._watch.checkpoint()
        try:
            edges = self._watch.edges_after(max(0, count - 16))
        except CfsError:
            return {"available": False, "level": None, "edge_count": count, "edges": []}
        return {"available": True, "level": self._watch.level, "edge_count": count, "edges": edges}

    def _report_inputs(self, request):
        # The stock objects/query timer can consume most of the stage-6 deadline.
        now = self._printer.get_reactor().monotonic()
        result = {"cfs_pc14_watch": self.get_status(now),
                  "webhooks": {"state": self._printer.get_state_message()[1]}}
        fields = {
            "mmu": ("motion_locked", "cfs_serial_open", "cfs_read_state"),
            "print_stats": ("state",),
            "virtual_sdcard": ("is_active", "file_path"),
            "stepper_enable": ("steppers",),
            "motion_report": ("live_velocity", "live_extruder_velocity"),
            "extruder": ("target",),
            "heater_bed": ("target",),
            "gcode_button Cutter": ("state",),
        }
        for name, keys in fields.items():
            obj = self._printer.lookup_object(name, None)
            if obj is not None:
                status = obj.get_status(now)
                result[name] = {key: status[key] for key in keys}
        request.send(result)


def load_config(config):
    return Pc14Watch(config)
