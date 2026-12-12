# SPDX-License-Identifier: GPL-3.0-only
"""The non-moving subset of Fluidd's Happy Hare gate controls."""

from pathlib import Path

from ..mmu.mmu_constants import GATE_AVAILABLE, GATE_EMPTY, GATE_UNKNOWN, TOOL_GATE_UNKNOWN
from .gate_profiles import load_profiles, parse_map, save_profiles
from .gate_snapshot import read_gates
from .protocol import CfsError


COMMANDS = {
    "MMU_CHECK_GATE": "Read the pinned CFS inlet, hub, buffer and wheel sensors without moving",
    "MMU_CHECK_GATES": "Refresh all four CFS gates without moving",
    "MMU_SELECT": "Select a CFS gate in the MMU panel without moving filament",
    "MMU_GATE_MAP": "Edit CFS gate profiles without changing sensor status or heater targets",
}
SNAPSHOT_SECONDS = 120.
FIELDS = {"name": "gate_filament_name", "material": "gate_material", "color": "gate_color",
          "temp": "gate_temperature", "spool_id": "gate_spool_id", "speed_override": "gate_speed_override"}


class GatePanel:
    """Keep UI intent, sensor presence and confirmed physical selection distinct."""

    def __init__(self, host):
        self.host = host
        self.clear()
        self.defaults = {attr: list(getattr(host.gate_maps, attr)) for attr in FIELDS.values()}
        config_file = host.printer.get_start_args().get("config_file")
        self.path = Path(config_file).absolute().with_name("cfs-gate-profiles.json") if config_file else None
        self.rows = load_profiles(self.path) if self.path else {}
        self._publish_profiles()

    def clear(self):
        self.target = TOOL_GATE_UNKNOWN
        self.snapshot = None

    def _publish_profiles(self):
        # The native gate map owns the published arrays. Replace the lists so
        # Moonraker's previous status remains an independent snapshot.
        maps = self.host.gate_maps
        for field, attr in FIELDS.items():
            column = self.defaults[attr].copy()
            for gate, row in self.rows.items():
                column[gate] = row[field]
            setattr(maps, attr, column)
        maps.update_gate_color_rgb()

    def _can_read(self):
        trial = self.host._slot3_trial
        return (trial.state == "unavailable" or
                (trial.state == "complete" and self.host._fluidd is not None and not trial.busy))

    def _require_idle(self, *, check=False):
        host = self.host
        host._require_slot3_host_idle()
        eligible = self._can_read() if check else host._slot3_trial.state == "unavailable"
        if (host.pause_resume.is_paused or not eligible
                or host.cfs.state not in ("unread", "matched")
                or host.hardware.motion_transport is not None):
            raise CfsError("CFS gate controls require an idle, locked controller without a trial")
        stats = host.printer.lookup_object("print_stats", None)
        if stats is not None and stats.get_status(host.reactor.monotonic())["state"] not in (
                "standby", "complete", "cancelled"):
            raise CfsError("Wait for the printer to be idle before using the CFS gate panel")

    def command(self, gcmd):
        try:
            command = gcmd.get_command()
            self._require_idle(check=command in ("MMU_CHECK_GATE", "MMU_CHECK_GATES"))
            keys = set(gcmd.get_command_parameters())
            if command == "MMU_GATE_MAP":
                self._edit(gcmd, keys)
            elif command == "MMU_SELECT":
                if keys != {"GATE"}:
                    raise CfsError("Use MMU_SELECT GATE=0..3 for a non-moving selection")
                self.target = gcmd.get_int("GATE", minval=0, maxval=3)
                gcmd.respond_info(f"CFS slot {self.target+1} selected in the panel. Filament path unchanged.")
            elif command in ("MMU_CHECK_GATE", "MMU_CHECK_GATES") and not keys:
                self._check(gcmd)
            else:
                raise CfsError("Use MMU_CHECK_GATE or MMU_CHECK_GATES without arguments")
        except (CfsError, OSError, ImportError) as error:
            raise gcmd.error(str(error)) from error

    def _edit(self, gcmd, keys):
        if self.path is None:
            raise CfsError("Missing printer config directory for CFS profiles")
        quiet = gcmd.get_int("QUIET", 0, minval=0, maxval=1)
        if keys - {"QUIET"} == {"MAP"}:
            updated = {**self.rows, **parse_map(gcmd.get("MAP"))}
        elif keys - {"QUIET"} == {"RESET"} and gcmd.get_int("RESET") == 1:
            updated = {}
        else:
            raise CfsError("Use the Fluidd gate editor or MMU_GATE_MAP RESET=1")
        save_profiles(self.path, updated)
        self.rows = updated
        self._publish_profiles()
        if not quiet:
            gcmd.respond_info("CFS gate profiles saved. Sensor readings and heater targets unchanged.")

    def _check(self, gcmd):
        self.snapshot = None
        try:
            reading = read_gates(self.host.hardware)
            self._require_idle(check=True)
            if self.host._fluidd:
                self.host._fluidd.check_snapshot(reading)
        except CfsError:
            self.clear()
            raise
        now = self.host.reactor.monotonic()
        inlet, hub = reading["inlet_mask"], reading["hub_mask"]
        # Occupied means a strand is detected at an inlet or in the hub.
        # A hub bit alone can be the tail of a spool. No bit proves grip.
        self.snapshot = dict(reading, captured_at=now, expires_at=now+SNAPSHOT_SECONDS,
                             inlet_present=[bool(inlet & (1 << i)) for i in range(4)],
                             hub_gate=hub.bit_length()-1,
                             buffer_name=("neutral", "compression", "tension")[reading["buffer"]])
        gcmd.respond_info(self.describe(now))

    def describe(self, eventtime):
        reading = self.status(eventtime)["cfs_gates"]
        if not reading:
            return "No fresh CFS readings. Use MMU_CHECK_GATES to refresh."
        slots = ", ".join(str(i+1) for i, present in enumerate(reading["inlet_present"]) if present) or "none"
        route = str(reading["hub_gate"] + 1) if reading["hub_gate"] >= 0 else "empty"
        age = int(eventtime - reading["captured_at"])
        return (f"CFS occupied inlets: {slots}. Hub: {route}. Buffer: {reading['buffer_name']}. "
                f"Wheel: {reading['wheel']:.6f} mm. Sample age: {age} s. Motion locked.")

    def status(self, eventtime):
        # Never open the adapter on a status subscription, restart or timer.
        current = self.snapshot
        if (self.host._motion is not None or not self._can_read()
                or self.host.cfs.state not in ("unread", "matched")):
            current = None
        if current and not current["captured_at"] <= eventtime < current["expires_at"]:
            current = None
        if current:
            mask = current["inlet_mask"] | current["hub_mask"]
            gates = [GATE_AVAILABLE if mask & (1 << i) else GATE_EMPTY for i in range(4)]
            current = dict(current, inlet_present=current["inlet_present"].copy())
        else:
            gates = [GATE_UNKNOWN] * 4
        return {"gate_status": gates, "cfs_gates": current or {}, "cfs_selected_gate": self.target}
