# SPDX-License-Identifier: GPL-3.0-only
"""Shared non-moving Happy Hare controls for Fluidd and KlipperScreen."""

from pathlib import Path
import re

from ..mmu.mmu_constants import GATE_AVAILABLE, GATE_EMPTY, GATE_UNKNOWN, TOOL_GATE_UNKNOWN
from ..mmu.mmu_utils import MmuColorUtils
from .filament_progress import stranded_arrival
from .gate_profiles import load_mapping, load_profiles, parse_map, save_mapping, save_profiles, screen_profile
from .gate_snapshot import read_gates
from .flowguard import BUFFER_NAMES
from .protocol import CfsError
from .unit import Path as FilamentPath, Selection
from . import ui_reports


COMMANDS = {
    "MMU_HOME": "Check the virtual CFS selector without moving XYZ or filament",
    "MMU_ENCODER": "Report the cached CFS wheel reading without resetting it",
    "MMU_SENSORS": "Report cached CFS switches and local input levels without opening the adapter",
    "MMU_CHECK_GATE": "Read the pinned CFS inlet, hub, buffer and wheel sensors without moving",
    "MMU_CHECK_GATES": "Refresh all four CFS gates without moving",
    "MMU_NFC": "Show last RFID result or read one CFS cache with GATE=0..3 without spinning",
    "MMU_SELECT": "Select a CFS gate in the MMU panel without moving filament",
    "MMU_GATE_MAP": "Show or edit CFS gate profiles without changing sensor status or heater targets",
    "MMU_SLICER_TOOL_MAP": "Show the manual assignments or begin a Fluidd tool map update",
    "MMU_REMAP_TTG": "Show or change a manual tool assignment",
    "MMU_TTG_MAP": "Show, save or reset the manual CFS tool map",
    "MMU_ENDLESS_SPOOL": "Save gate groups with the Fluidd map, without automatic substitution",
    "MMU_STATS": "Report MMU checks and supervised command counts since startup",
    "MMU_PAUSE": "Lock the CFS path without parking or automatic recovery",
    "MMU_FLOWGUARD": "Show or enable CFS bang-bang monitoring for native purge and print",
    "MMU_SYNC_FEEDBACK": "Show stock CFS dual-switch feedback without moving the drive",
}
MAP_COMMANDS = ("MMU_SLICER_TOOL_MAP", "MMU_TTG_MAP", "MMU_ENDLESS_SPOOL", "MMU_REMAP_TTG")
SNAPSHOT_SECONDS = 120.
FIELDS = {"name": "gate_filament_name", "material": "gate_material", "color": "gate_color",
          "temp": "gate_temperature", "spool_id": "gate_spool_id", "speed_override": "gate_speed_override"}


class GatePanel:
    """Keep UI intent, sensor presence and confirmed physical selection distinct."""

    def __init__(self, host, profiles=None):
        self.host = host
        self.opening = self.other_dialog = False
        self.clear()
        self.defaults = {attr: list(getattr(host.gate_maps, attr)) for attr in FIELDS.values()}
        # A fresh HH map has blank material and a generic extruder target.
        # Populate only those placeholders. Saved rows always take priority.
        for gate, (material, temp) in (profiles or {}).items():
            if (not self.defaults["gate_material"][gate]
                    and self.defaults["gate_temperature"][gate] == int(host.p.default_extruder_temp)):
                self.defaults["gate_material"][gate] = material
                self.defaults["gate_temperature"][gate] = temp
        config_file = host.printer.get_start_args().get("config_file")
        self.path = Path(config_file).absolute().with_name("cfs-gate-profiles.json") if config_file else None
        self.rows = load_profiles(self.path) if self.path else {}
        self._publish_profiles()
        self.map_path = self.path.with_name("cfs-tool-map.json") if self.path else None
        self._publish_mapping(*(load_mapping(self.map_path) if self.map_path else (None, None)))
        self.counts = dict(checks=0, read_errors=0, map_saves=0, loads=0, unloads=0, incomplete=0)
        self.counts_reset = False
        self.print_map_blocked = False
        if host.print_enabled:
            host.gcode.register_output_handler(self._map_parse_error)
        host.printer.register_event_handler("gcode:command_error", self._discard_edit)

    def begin(self, title):
        if self.other_dialog:
            raise CfsError("Close the other printer dialog before confirming an MMU action")
        self.opening = True
        try:
            self.host.gcode.respond_info("action:prompt_begin " + title)
        finally:
            self.opening = False

    def clear(self):
        self.target = TOOL_GATE_UNKNOWN
        self.target_tool = None
        self.snapshot = None
        self.pending = None

    def _publish_mapping(self, mapping, groups):
        maps = self.host.gate_maps
        maps.ttg_map = list(mapping if mapping is not None else self.host.p.default_ttg_map)
        maps.endless_spool_groups = list(groups if groups is not None else self.host.p.default_endless_spool_groups)
        # Fluidd checks these flags with a strict numeric comparison to zero.
        maps.endless_spool_enabled = 0
        self.mapping, self.groups = mapping, groups

    @staticmethod
    def _four(value):
        if not re.fullmatch(r"[0-3](,[0-3]){3}", value):
            raise CfsError("Expected four comma-separated CFS gate numbers from 0 to 3")
        return [int(n) for n in value.split(",")]

    def _map_parse_error(self, message):
        # Pinned Kalico rejects broken quoting before calling the command
        # handler. The generic gcode:command_error event has no command name.
        if message.startswith("!! Malformed command '"):
            match = re.match(r"!! Malformed command '([A-Za-z_]+)\b", message)
            if match and match[1].upper() in MAP_COMMANDS:
                self._block_loaded_map()

    def _block_loaded_map(self):
        # Fluidd submits print/start separately, without waiting for the edit
        # result. A reactor yield or command error must NOT clear this flag.
        if self.host.print_enabled and self.host.native.print_source is not None:
            self.print_map_blocked = True

    def _mapping(self, gcmd, keys, pending):
        # Fluidd sends three lines in one synchronous script. Publish neither
        # list until both validate. Discard incomplete edits on reactor yield.
        path = self.host.selection.path
        empty = self.host.native and path == FilamentPath.EMPTY
        loaded = self.host.print_enabled and path == FilamentPath.LOADED
        if not loaded and (self.map_path is None or (path != FilamentPath.UNKNOWN and not empty)):
            raise CfsError("CFS tool mapping needs a config directory and no loaded path")
        cmd = gcmd.get_command()
        if cmd == "MMU_REMAP_TTG":
            cmd = "MMU_TTG_MAP"
        if re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys):
            raise CfsError("Specify each mapping option only once")
        if pending is None and not loaded and cmd == "MMU_ENDLESS_SPOOL" and "ENABLE" in keys:
            if gcmd.get("ENABLE").lower() not in ("0", "false"):
                raise CfsError("Automatic gate switching is locked. A separate tool map save may already have applied.")
            if keys == {"ENABLE"}:
                gcmd.respond_info("Automatic gate switching is already disabled.")
                return
        if (pending is None and cmd == "MMU_SLICER_TOOL_MAP" and keys == {"SKIP_AUTOMAP"}
                and gcmd.get("SKIP_AUTOMAP") in ("0", "1")):
            self.pending = []
            self.host.reactor.register_callback(self._discard_edit)
            return
        # Happy Hare KlipperScreen submits two independent requests. Each
        # changes only its own list and never enables automatic gate changes.
        if (not loaded and pending is None and cmd in MAP_COMMANDS[1:]
                and keys - {"QUIET"} == {"RESET"} and gcmd.get("RESET") == "1"):
            gcmd.get_int("QUIET", 0, minval=0, maxval=1)
            mapping, groups = (None, self.groups) if cmd == "MMU_TTG_MAP" else (self.mapping, None)
        elif pending == [] and cmd == "MMU_TTG_MAP" and keys == {"MAP", "QUIET"} and gcmd.get("QUIET") == "1":
            self.pending = self._four(gcmd.get("MAP"))
            return
        elif pending and cmd == "MMU_ENDLESS_SPOOL" and keys == {"GROUPS", "QUIET"} and gcmd.get("QUIET") == "1":
            mapping, groups = pending, self._four(gcmd.get("GROUPS"))
            if loaded:
                if mapping != self.host.ttg_map or groups != self.host.gate_maps.endless_spool_groups:
                    raise CfsError("Unload before changing tool assignments or gate groups")
                self.print_map_blocked = False
                return
        elif loaded:
            raise CfsError("While loaded, submit the complete unchanged Fluidd tool map and gate groups")
        elif pending is None and cmd == "MMU_TTG_MAP" and keys - {"QUIET"} == {"TOOL", "GATE"}:
            gcmd.get_int("QUIET", 0, minval=0, maxval=1)
            tool = gcmd.get_int("TOOL", minval=0, maxval=3)
            mapping, groups = list(self.host.ttg_map), self.groups
            mapping[tool] = gcmd.get_int("GATE", minval=0, maxval=3)
        elif (pending is None and cmd == "MMU_TTG_MAP" and
              re.fullmatch(r"MMU_TTG_MAP MAP=[0-3](,[0-3]){3} QUIET=1", gcmd.get_commandline())):
            mapping, groups = self._four(gcmd.get("MAP")), self.groups
        elif (pending is None and cmd == "MMU_ENDLESS_SPOOL" and keys == {"GROUPS", "QUIET", "ENABLE"}
              and gcmd.get("QUIET") == "1"):
            mapping, groups = self.mapping, self._four(gcmd.get("GROUPS"))
        else:
            raise CfsError("Use the Fluidd tool map editor or MMU_TTG_MAP RESET=1. Automatic switching is locked.")
        save_mapping(self.map_path, mapping, groups)
        self._publish_mapping(mapping, groups)
        self.print_map_blocked = False
        self.target = TOOL_GATE_UNKNOWN
        self.target_tool = None
        if empty:
            self.host.commit(Selection(FilamentPath.EMPTY), keep_snapshot=True)
        self.counts["map_saves"] += 1
        if not self.host.native and self.host.ttg_map != [0, 1, 2, 3]:
            gcmd.respond_info("Manual map saved. Supervised slot 3 requires the 0,1,2,3 map.")
        elif mapping is None and cmd == "MMU_TTG_MAP":
            gcmd.respond_info("Restored configured tool assignments. Gate groups unchanged.")
        elif cmd == "MMU_TTG_MAP" and "TOOL" in keys and gcmd.get("QUIET", "0") == "0":
            gcmd.respond_info(ui_reports.mapping(self.host, False))

    def _discard_edit(self, eventtime=None):
        self.pending = None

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

    def _require_idle(self, *, check=False, diagnostic=False):
        host = self.host
        host._require_slot3_host_idle()
        eligible = self._can_read() if check else host._slot3_trial.state == "unavailable"
        if host.pause_resume.is_paused:
            if not (diagnostic and host.native and host.native.failed and not host.flowguard.active):
                raise CfsError("CFS paused. Only idle native gate diagnostics are available")
            now = host.reactor.monotonic()
            printed, estimated, empty = host.printer.lookup_object("toolhead").check_busy(now)
            if (not empty or not printed < estimated
                    or host.printer.lookup_object("idle_timeout").get_status(now)["state"] not in ("Idle", "Ready")
                    or any(host.printer.lookup_object(obj).get_status(now)["target"] != 0
                           for obj in ("extruder", "heater_bed"))):
                raise CfsError("Paused gate checks need a stationary printer with heaters off")
        if (not eligible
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
            keys = set(gcmd.get_command_parameters())
            if self.host.command_help(gcmd):
                return
            if command == "MMU_NFC" and keys <= {"DETAILS"}:
                gcmd.get_int("DETAILS", 0, minval=0, maxval=1)
                current = self.status(self.host.reactor.monotonic())["cfs_gates"]
                gcmd.respond_info(self._rfid_report(current.get("rfid")))
                return
            if (command in ("MMU_SENSORS", "MMU_ENCODER") or command == "MMU_GATE_MAP" and keys <= {"DETAILS"}
                    or command in ("MMU_TTG_MAP", "MMU_REMAP_TTG", "MMU_SLICER_TOOL_MAP") and keys <= {"DETAIL"}
                    or command == "MMU_ENDLESS_SPOOL" and not keys):
                self._report(gcmd, command, keys)
                return
            pending, self.pending = self.pending, None
            if command in ("MMU_FLOWGUARD", "MMU_SYNC_FEEDBACK"):
                if re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys):
                    raise CfsError("Specify each FlowGuard option only once")
                if "UNIT" in keys:
                    unit = gcmd.get("UNIT").lower()
                    if unit not in ("0", "all", self.host.mmu_machine.units[0].name.lower()):
                        raise CfsError("Unknown CFS unit")
                    keys.remove("UNIT")
                if keys:
                    if command != "MMU_FLOWGUARD" or keys != {"ENABLE"} or gcmd.get("ENABLE") not in ("0", "1"):
                        raise CfsError("Only MMU_FLOWGUARD ENABLE=0 or ENABLE=1 is supported")
                    self._require_idle()
                    native = self.host.native
                    if not native or native.current or native.failed:
                        raise CfsError("FlowGuard settings require an idle, healthy native CFS controller")
                    self.host.flowguard.configure(gcmd.get("ENABLE") == "1")
                if command == "MMU_SYNC_FEEDBACK":
                    state = self.status(self.host.reactor.monotonic())["sync_feedback_state"]
                    gcmd.respond_info(f"CFS dual switches: {state or 'no fresh sample'}. Stock drive, no gear sync.")
                gcmd.respond_info(self.host.flowguard.describe())
                return
            if command == "MMU_PAUSE":
                if keys and (keys != {"FORCE_IN_PRINT"} or gcmd.get("FORCE_IN_PRINT") != "1"):
                    raise CfsError("Use MMU_PAUSE without arguments")
                return self.host.pause(gcmd)
            if command == "MMU_STATS":
                if keys == {"RESET"} and gcmd.get("RESET") == "1":
                    self._require_idle(check=True)
                    self.counts = dict.fromkeys(self.counts, 0)
                    self.counts_reset = True
                elif keys and (keys != {"SHOWCOUNTS"} or gcmd.get("SHOWCOUNTS") != "1"):
                    raise CfsError("Use MMU_STATS SHOWCOUNTS=1")
                gcmd.respond_info(self._stats())
                return
            if command in MAP_COMMANDS:
                self._block_loaded_map()
            diagnostic = command in ("MMU_CHECK_GATE", "MMU_CHECK_GATES")
            self._require_idle(check=diagnostic or command == "MMU_RECOVER", diagnostic=diagnostic)
            if (self.host.native and self.host.native.empty_prompt
                    and command not in ("MMU_CHECK_GATE", "MMU_CHECK_GATES")):
                raise CfsError("Close the empty-path prompt before changing the MMU selection or map")
            if command in MAP_COMMANDS:
                self._mapping(gcmd, keys, pending)
            elif command == "MMU_NFC":
                if keys != {"GATE"} or re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != 1:
                    raise CfsError("Use MMU_NFC GATE=0..3 for a single cached tag read")
                self._check(gcmd, rfid_gate=gcmd.get_int("GATE", minval=0, maxval=3))
            elif command == "MMU_RECOVER":
                self._recover(gcmd, keys)
            elif command == "MMU_HOME":
                self._home(gcmd, keys)
            elif command == "MMU_GATE_MAP":
                self._edit(gcmd, keys)
            elif command == "MMU_SELECT":
                if re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys):
                    raise CfsError("Specify each selection option only once")
                quiet = gcmd.get_int("QUIET", 0, minval=0, maxval=1)
                tool = None
                if keys - {"QUIET"} == {"GATE"}:
                    gate = gcmd.get_int("GATE", minval=0, maxval=3)
                elif keys - {"QUIET"} == {"TOOL"} and (self.host.native or quiet):
                    tool = gcmd.get_int("TOOL", minval=0, maxval=3)
                    gate = self.host.ttg_map[tool]
                else:
                    raise CfsError("Use MMU_SELECT GATE=0..3 for a non-moving selection")
                if self.host.native:
                    self.host.native.select(gate, tool)
                self.target = gate
                if self.host.native and gate not in self.host.native.gates:
                    gcmd.respond_info(f"CFS slot {gate+1} selected for display only. Motion disabled for this gate.")
                elif not quiet:
                    gcmd.respond_info(f"CFS slot {self.target+1} selected in the panel. Filament path unchanged.")
            elif diagnostic:
                self._check_targets(gcmd, keys)
            else:
                raise CfsError("Use MMU_CHECK_GATE or MMU_CHECK_GATES without arguments")
        except (CfsError, OSError, ImportError) as error:
            raise gcmd.error(str(error)) from error

    def _home(self, gcmd, keys):
        host = self.host
        if (keys - {"UNIT", "SKIP_HOMED", "TOOL"}
                or re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys)
                or gcmd.get("UNIT", "0").lower() not in ("0", "all", host.mmu_machine.units[0].name.lower())):
            raise CfsError("Use MMU_HOME [UNIT=ALL] [SKIP_HOMED=1] [TOOL=0..3]")
        tool = gcmd.get_int("TOOL", None, minval=0, maxval=3)
        if gcmd.get_int("SKIP_HOMED", 0, minval=0, maxval=1) and host.native and not host.locked():
            gcmd.respond_info("Virtual selector already homed. Selection unchanged.")
            return
        if tool is not None and (not host.native or host.selection.path == FilamentPath.LOADED):
            raise CfsError("Cannot select a tool while loaded or without a native selector")
        self._check(gcmd)
        if tool is not None:
            gate = host.ttg_map[tool]
            host.native.select(gate, tool)
            self.target = gate
        gcmd.respond_info("Virtual selector checked. No XYZ homing or filament motion.")
        if host.selection.path == FilamentPath.UNKNOWN:
            gcmd.respond_info("Path unknown. Motion stays locked until independent path verification.")
            if host.native:
                host.native.offer_empty(self.snapshot)

    def _check_targets(self, gcmd, keys):
        if re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys):
            raise CfsError("Specify each gate check option only once")
        quiet = gcmd.get_int("QUIET", 0, minval=0, maxval=1)
        selectors = keys - {"QUIET"}
        if not selectors or (selectors == {"ALL"} and gcmd.get("ALL") == "1"):
            return self._check(gcmd)
        if len(selectors) != 1 or gcmd.get_command() != "MMU_CHECK_GATE":
            raise CfsError("Choose one of GATE, GATES, TOOL, TOOLS or ALL=1")
        key = selectors.pop()
        value = gcmd.get(key)
        # KlipperScreen sends the unknown sentinel until the first selection.
        if (key == "GATE" and value == "-1" and quiet and self.target == TOOL_GATE_UNKNOWN
                and self.host.selection.gate is None):
            return self._check(gcmd)
        if (key not in ("GATE", "GATES", "TOOL", "TOOLS")
                or not re.fullmatch(r"[0-3](,[0-3]){0,3}" if key.endswith("S") else r"[0-3]", value)):
            raise CfsError("Use CFS gates or tools numbered 0 to 3")
        numbers = [int(i) for i in value.split(",")]
        if len(set(numbers)) != len(numbers):
            raise CfsError("Specify each gate or tool only once")
        gates = sorted({self.host.ttg_map[i] if key.startswith("TOOL") else i for i in numbers})
        # All inlet and hub bits come from one snapshot, including tool aliases.
        self._check(gcmd, gates[0] if len(gates) == 1 else None)
        if not quiet and key != "GATE":
            levels = self.snapshot["inlet_present"]
            gcmd.respond_info(", ".join(f"Gate {g} inlet {'present' if levels[g] else 'clear'}" for g in gates))

    def _report(self, gcmd, command, keys):
        if re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys):
            raise CfsError("Specify each report option only once")
        now = self.host.reactor.monotonic()
        if command == "MMU_SENSORS":
            result = ui_reports.sensors(self.host, self.status(now), gcmd)
        elif command == "MMU_GATE_MAP":
            details = gcmd.get_int("DETAILS", 0, minval=0, maxval=1)
            result = ui_reports.gates(self.host, self.status(now), details)
        elif command == "MMU_ENCODER":
            if (keys - {"UNIT", "QUIET"}
                    or gcmd.get("UNIT", "0").lower() not in ("0", "all", self.host.mmu_machine.units[0].name.lower())):
                raise CfsError("Use MMU_ENCODER [UNIT=0] [QUIET=1]. CFS encoder resets are unavailable.")
            quiet = gcmd.get_int("QUIET", 0, minval=0, maxval=1)
            sample = self.status(now)["cfs_gates"]
            result = "No fresh encoder reading. Use MMU_CHECK_GATES."
            if sample:
                result = f"CFS wheel {sample['wheel']:.6f} mm, sampled {int(now-sample['captured_at'])} s ago."
                if not quiet:
                    result += " A single reading cannot establish a motor stop."
        elif command in ("MMU_TTG_MAP", "MMU_SLICER_TOOL_MAP", "MMU_REMAP_TTG"):
            result = ui_reports.mapping(self.host, gcmd.get_int("DETAIL", 0, minval=0, maxval=1))
            if command == "MMU_SLICER_TOOL_MAP":
                result = "Manual assignments. Slicer automapping disabled.\n" + result
        else:
            result = f"Automatic gate switching disabled. Gate groups {self.host.gate_maps.endless_spool_groups}"
        gcmd.respond_info(result)

    def _edit(self, gcmd, keys):
        if self.path is None:
            raise CfsError("Missing printer config directory for CFS profiles")
        quiet = gcmd.get_int("QUIET", 0, minval=0, maxval=1)
        if keys - {"QUIET"} == {"MAP"}:
            updated = {**self.rows, **parse_map(gcmd.get("MAP"))}
        elif keys == {"GATE", "COLOR", "MATERIAL", "AVAILABLE", "SPOOLID", "QUIET"} and quiet:
            gate = gcmd.get_int("GATE", minval=0, maxval=3)
            gcmd.get_int("AVAILABLE", minval=-1, maxval=2)
            base = {field: getattr(self.host.gate_maps, attr)[gate] for field, attr in FIELDS.items()}
            color = gcmd.get("COLOR").lower()
            updated = {**self.rows, gate: screen_profile(
                base, MmuColorUtils.W3C_COLORS.get(color, color).lstrip("#"),
                gcmd.get("MATERIAL"), gcmd.get_int("SPOOLID"))}
        elif keys - {"QUIET"} == {"RESET"} and gcmd.get_int("RESET") == 1:
            updated = {}
        else:
            raise CfsError("Use the Fluidd gate editor or MMU_GATE_MAP RESET=1")
        save_profiles(self.path, updated)
        self.rows = updated
        self._publish_profiles()
        if not quiet:
            gcmd.respond_info("CFS gate profiles saved. Sensor readings and heater targets unchanged.")

    def _stats(self):
        since = "reset" if self.counts_reset else "Klippy startup"
        return f"Happy Hare MMU since {since}. " + ", ".join(f"{k}={v}" for k, v in self.counts.items())

    def _loaded_slot(self):
        selection = self.host.selection
        if (selection.path == FilamentPath.LOADED and selection.gate in range(4)
                and self.host._motion is None and not (self.host.native and self.host.native.current)):
            return selection.gate + 1
        return None

    def route(self):
        host = self.host
        parts = ["Path " + host.selection.path.name.lower()]
        if host.native and host.selection.path == FilamentPath.EMPTY and not host.native.xyz_homed():
            parts.append("Home XYZ before loading")
        slot = self._loaded_slot()
        if slot is not None:
            parts.append(f"Loaded CFS slot {slot}")
        for key, title, labels in (
            ("toolhead_runout_pin", "Arrival", ("clear", "present")),
            ("cutter_pin", "Cutter", ("released", "triggered")),
            ("bypass_runout_pin", "Bypass", ("clear", "present")),
        ):
            if key in host.cfs_inputs:
                level = host.cfs_inputs[key].level
                parts.append(title + " " + ("unknown" if level is None else labels[level]))
        return ". ".join(parts) + "."

    def _recover(self, gcmd, keys):
        # Fluidd also offers a manual loaded/unloaded override. A declaration
        # can only be compared with an independently verified button result.
        tool = None
        if keys:
            if re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys):
                raise CfsError("Specify each recovery option only once")
            if keys not in ({"TOOL", "GATE"}, {"TOOL", "GATE", "LOADED"}):
                raise CfsError("CFS motion locked. Use Recover for a read-only check.")
            tool = gcmd.get_int("TOOL", minval=0, maxval=3)
            gate = gcmd.get_int("GATE", minval=0, maxval=3)
            if self.host.ttg_map[tool] != gate:
                raise CfsError("The tool does not map to that gate")
            if "LOADED" in keys:
                path = (FilamentPath.EMPTY, FilamentPath.LOADED)[gcmd.get_int("LOADED", minval=0, maxval=1)]
                s = self.host.selection
                # The screen sends LOADED=0 even for Unknown. This can
                # offer an independent check, never confirm on its own.
                offer = self.host.native and s.path == FilamentPath.UNKNOWN and path == FilamentPath.EMPTY
                if not offer and (not (self.host._fluidd or self.host.native)
                                  or (s.tool, s.gate, s.path) != (tool, gate, path)):
                    raise CfsError("CFS motion locked. Recover cannot override an unverified path.")
        self._check(gcmd)
        gcmd.respond_info("Read-only recovery check. No path, pause or permit was set.")
        if keys and self.snapshot["hub_gate"] not in (-1, gate):
            raise CfsError("The shared hub is occupied by another slot")
        if self.host.native:
            self.host.native.offer_empty(self.snapshot, tool)

    @staticmethod
    def _rfid_report(tag):
        if not tag:
            return "No recent CFS RFID result. Use MMU_NFC GATE=0..3 to read one slot."
        label = f"CFS RFID slot {tag['gate']+1} (gate {tag['gate']})"
        if tag["state"] == "empty":
            return f"{label} inlet clear. Skipped the tag read."
        if tag["state"] != "cached":
            return f"{label} reported {tag['state']}. No cached colour available."
        return (f"{label} cached colour #{tag['color']}, material code {tag['material_code']}. "
                "Tag age unknown. Profile unchanged.")

    def _check(self, gcmd, checked_gate=None, *, rfid_gate=None):
        self.snapshot = None
        diagnostic = gcmd.get_command() in ("MMU_CHECK_GATE", "MMU_CHECK_GATES")
        air = self.host.air if diagnostic else None
        if air:
            air.clear()
        try:
            reading = read_gates(self.host.hardware, internal_air=bool(air), rfid_gate=rfid_gate)
            self._require_idle(check=True, diagnostic=diagnostic)
            if self.host.native and not self.host.native.failed:
                self.host.native.check_snapshot(reading)
            elif self.host._fluidd:
                self.host._fluidd.check_snapshot(reading)
        except CfsError:
            self.counts["read_errors"] += 1
            self.clear()
            raise
        if air:
            air.observe(reading.pop("box_state"), self.host.reactor.monotonic())
        self.counts["checks"] += 1
        if checked_gate is not None:
            reading["checked_gate"] = checked_gate
        self.publish(reading)
        if self.host.pause_resume.is_paused:
            gcmd.respond_info("Gate diagnostics only. Pause and motion lock remain in effect.")
        gcmd.respond_info(self.route())
        gcmd.respond_info(self.describe(self.host.reactor.monotonic()))

    def publish(self, reading):
        self.snapshot = self.sample(reading)

    def sample(self, reading):
        now = self.host.reactor.monotonic()
        inlet, hub = reading["inlet_mask"], reading["hub_mask"]
        # Occupied means a strand is detected at an inlet or in the hub.
        # A hub bit alone can be the tail of a spool. No bit proves grip.
        return dict(reading, captured_at=now, expires_at=now+SNAPSHOT_SECONDS,
                    inlet_present=[bool(inlet & (1 << i)) for i in range(4)],
                    hub_gate=hub.bit_length()-1,
                    buffer_name=("neutral", "compression", "tension")[reading["buffer"]])

    def describe(self, eventtime):
        air = " " + self.host.air.describe(eventtime) if self.host.air else ""
        reading = self.status(eventtime)["cfs_gates"]
        if not reading:
            return "No fresh CFS readings. Use MMU_CHECK_GATES to refresh." + air
        slots = ", ".join(str(i+1) for i, present in enumerate(reading["inlet_present"]) if present) or "none"
        route = str(reading["hub_gate"] + 1) if reading["hub_gate"] >= 0 else "empty"
        age = int(eventtime - reading["captured_at"])
        label = "Motion locked" if self.host.locked() else "Manual commands ready"
        tag = " " + self._rfid_report(reading["rfid"]) if "rfid" in reading else ""
        return (f"CFS occupied inlets: {slots}. Hub: {route}. Buffer: {reading['buffer_name']}. "
                f"Wheel: {reading['wheel']:.6f} mm. Sample age: {age} s. {label}.{air}{tag}")

    def status(self, eventtime):
        # Never open the adapter on a status subscription, restart or timer.
        native = self.host.native
        move = native.current if native and not native.failed else None
        current = move.display if move else self.snapshot
        if (self.host._motion is not None or not self._can_read()
                or self.host.cfs.state not in ("unread", "matched")):
            current = None
        if current and not current["captured_at"] <= eventtime < current["expires_at"]:
            current = None
        gate = self.host.selection.gate
        if gate is None:
            gate = self.target
        if native and native.current and native.current.gate is not None:
            gate = native.current.gate
        elif native and "toolhead_runout_pin" in self.host.cfs_inputs:
            held = stranded_arrival(native, self.host.cfs_inputs["toolhead_runout_pin"])
            if held is not None:
                gate = held["gate"]
        # A checked channel or a single occupied hub can identify an inlet
        # for the diagram without selecting a tool or claiming a loaded path.
        if current and gate not in range(4):
            gate = current.get("checked_gate", current["hub_gate"])
            if gate not in range(4) and native and len(native.gates) == 1:
                gate = native.gates[0]
        gates = [GATE_UNKNOWN] * 4
        sensors = dict(mmu_pre_gate=None, mmu_gate=None, filament_compression=None, filament_tension=None)
        if "toolhead_runout_pin" in self.host.cfs_inputs:
            sensors["toolhead"] = self.host.cfs_inputs["toolhead_runout_pin"].level
        feedback = None
        if self.host.native:
            feedback = "inactive" if self.host.flowguard.enabled else "disabled"
        if current:
            if gate in range(4):
                sensors["mmu_pre_gate"] = current["inlet_present"][gate]
            if move and move.route_in_transition():
                # Never carry a prior hub or buffer reading across a feed,
                # retract or PRINT-to-IDLE transition.
                gates = [GATE_AVAILABLE if present else GATE_UNKNOWN for present in current["inlet_present"]]
                current = None
        if current:
            mask = current["inlet_mask"] | current["hub_mask"]
            gates = [GATE_AVAILABLE if mask & (1 << i) else GATE_EMPTY for i in range(4)]
            current = dict(current, inlet_present=current["inlet_present"].copy())
            if "rfid" in current:
                current["rfid"] = current["rfid"].copy()
            sensors.update(mmu_gate=bool(current["hub_mask"]), filament_compression=current["buffer"] == 1,
                           filament_tension=current["buffer"] == 2)
            feedback = BUFFER_NAMES[current["buffer"]]
        monitor = self.host.flowguard
        if monitor.active and monitor.watch.phase != "idle_check" and monitor.watch.buffer is not None:
            state = monitor.watch.buffer
            sensors.update(filament_compression=state == 1, filament_tension=state == 2)
            feedback = BUFFER_NAMES[state]
        # v4 KlipperScreen and Fluidd use different names for the same switches.
        sensors.update(mmu_entry=sensors["mmu_pre_gate"], mmu_shared_exit=sensors["mmu_gate"],
                       mmu_exit=bool(current["hub_mask"] & (1 << gate)) if current and gate in range(4) else None)
        return {"gate_status": gates, "cfs_gates": current or {}, "cfs_selected_gate": self.target,
                "cfs_loaded_slot": self._loaded_slot(),
                "cfs_print_map_blocked": self.print_map_blocked,
                "cfs_sensor_gate": gate,
                "sensors": sensors, "sync_feedback_state": feedback, "spoolman_support": "off",
                "cfs_counts": self.counts.copy()}
