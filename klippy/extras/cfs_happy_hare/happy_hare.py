# SPDX-License-Identifier: GPL-3.0-only
"""Explicit command dispatch for the pinned Happy Hare external-unit seam."""

import re

from .protocol import CfsError


FILAMENT_COMMANDS = {
    "MMU_LOAD": "load",
    "MMU_UNLOAD": "unload",
    "MMU_RECOVER": "recover",
}


class ExternalFilamentCommands:
    """Supported Happy Hare operations for an attached, guarded external unit."""

    def __init__(self, unit):
        self.unit = unit

    def run(self, gcmd):
        if not self.unit.host.is_enabled:
            raise gcmd.error("Happy Hare is disabled")
        handler = getattr(self, FILAMENT_COMMANDS[gcmd.get_command().upper()])
        line = re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0]
        if line.count("=") != len(gcmd.get_command_parameters()):
            raise gcmd.error("Specify each Happy Hare option only once")
        try:
            handler(gcmd)
        except (CfsError, ValueError) as error:
            raise gcmd.error(str(error)) from error

    @staticmethod
    def _require_options(gcmd, allowed):
        unknown = set(gcmd.get_command_parameters()) - allowed
        if unknown:
            raise gcmd.error(f"Unsupported CFS options: {', '.join(sorted(unknown))}")

    def load(self, gcmd):
        if set(gcmd.get_command_parameters()) == {"RECOVERY_GATE", "CONFIRM"}:
            finish = getattr(self.unit, "finish_arrival", None)
            confirmation = gcmd.get("CONFIRM")
            if confirmation == "PURGE_AT_CUTOFF" and hasattr(self.unit, "finish_purge"):
                return self.unit.finish_purge(gcmd.get_int("RECOVERY_GATE", minval=2, maxval=2))
            if finish is None or confirmation not in ("ARRIVED_AT_CUTOFF", "NEUTRAL_AT_CUTOFF"):
                raise gcmd.error("Warmup continuation needs the supervised arrival confirmation")
            neutral = confirmation == "NEUTRAL_AT_CUTOFF"
            finish(gcmd.get_int("RECOVERY_GATE", minval=1 if neutral else 2, maxval=2), neutral=neutral)
            return
        self._require_options(gcmd, {"TOOL", "SKIP_PURGE", "RESTORE", "EXTRUDER_ONLY"})
        if gcmd.get_int("EXTRUDER_ONLY", 0, minval=0, maxval=1):
            raise gcmd.error("Extruder-only loading is unavailable for the external CFS")
        self.unit.load(gcmd.get_int("TOOL", None, minval=0, maxval=len(self.unit.host.ttg_map) - 1),
                       purge=not gcmd.get_int("SKIP_PURGE", 0, minval=0, maxval=1),
                       restore=bool(gcmd.get_int("RESTORE", getattr(self.unit, "default_restore", 1), minval=0, maxval=1)))

    def unload(self, gcmd):
        keys = set(gcmd.get_command_parameters())
        if keys == {"RECOVERY_GATE", "CONFIRM", "TICKET"}:
            cold = getattr(self.unit, "cold", None)
            if cold is None:
                raise gcmd.error("No pending cold rewind")
            return cold.confirm(gcmd)
        if keys == {"RECOVERY_GATE", "CONFIRM"} and gcmd.get("CONFIRM") in ("IMPORT_ARRIVAL", "IMPORT_PULL"):
            if not hasattr(self.unit, "import_arrival") or gcmd.get("RECOVERY_GATE") != "2":
                raise gcmd.error("Invalid cold arrival handoff")
            return self.unit.import_arrival(pulled=gcmd.get("CONFIRM") == "IMPORT_PULL")
        if set(gcmd.get_command_parameters()) == {"RECOVERY_GATE", "CONFIRM"}:
            recover = getattr(self.unit, "rewind_gripped", None)
            if recover is None or gcmd.get("CONFIRM") != "GRIPPED_AT_CUTOFF":
                raise gcmd.error("Occupied recovery requires a confirmed grip and a supervised cutoff")
            recover(gcmd.get_int("RECOVERY_GATE", minval=0, maxval=3))
            return
        self._require_options(gcmd, {"RESTORE", "EXTRUDER_ONLY", "SKIP_TIP"})
        if (gcmd.get_int("EXTRUDER_ONLY", 0, minval=0, maxval=1)
                or gcmd.get_int("SKIP_TIP", 0, minval=0, maxval=1)):
            raise gcmd.error("CFS unload requires the complete guarded cut and retract sequence")
        self.unit.unload(restore=bool(gcmd.get_int("RESTORE", getattr(self.unit, "default_restore", 1), minval=0, maxval=1)))

    def recover(self, gcmd):
        if set(gcmd.get_command_parameters()) != {"LOADED"}:
            raise gcmd.error("Use MMU_RECOVER LOADED=0 to verify an empty CFS path")
        if gcmd.get_int("LOADED", minval=0, maxval=1):
            confirm = getattr(self.unit, "confirm_visible_purge", None)
            if confirm is None:
                raise gcmd.error("Loaded recovery requires a verified nozzle-output record")
            return confirm()
        self.unit.confirm_empty()


class ExternalToolChange:
    def __init__(self, unit):
        self.unit = unit

    def run(self, gcmd):
        host = self.unit.host
        if not host.is_enabled:
            raise gcmd.error("Happy Hare is disabled")
        command = gcmd.get_command().strip().upper()
        direct = re.fullmatch(r"T([0-3])", command)
        if direct:
            # Kalico parses bare T2 as {"T": "2"}. Direct command objects
            # can omit that token. A second T would overwrite the first.
            line = gcmd.get_commandline().partition(";")[0].strip().upper()
            if line != command or gcmd.get_command_parameters() not in ({}, {"T": direct[1]}):
                raise gcmd.error("Use a bare T0 through T3 without operands")
        elif command == "MMU_CHANGE_TOOL":
            ExternalFilamentCommands._require_options(
                gcmd, {"TOOL", "GATE", "QUIET", "RESTORE", "SKIP_TIP", "SKIP_PURGE"})
            # Kalico keeps only the last occurrence of a key. Each supported
            # option is numeric and contributes exactly one assignment.
            line = re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0]
            if line.count("=") != len(gcmd.get_command_parameters()):
                raise gcmd.error("Specify each MMU_CHANGE_TOOL option only once")
            gcmd.get_int("QUIET", 0, minval=0, maxval=1)
        else:
            raise gcmd.error("Use MMU_CHANGE_TOOL or T0 through T3")
        if gcmd.get_int("SKIP_TIP", 0, minval=0, maxval=1):
            raise gcmd.error("The CFS unit requires a confirmed cut before unload")

        max_tool = len(host.ttg_map) - 1
        gate = gcmd.get_int("GATE", None, minval=0, maxval=3)
        tool = gcmd.get_int("TOOL", None, minval=0, maxval=max_tool)
        if sum(value is not None for value in (gate, tool, direct)) != 1:
            raise gcmd.error("Specify exactly one Happy Hare tool or gate")
        if direct:
            tool = int(direct[1])
        if gate is not None:
            candidates = [index for index, mapped in enumerate(host.ttg_map) if mapped == gate]
            if not candidates:
                raise gcmd.error(f"No Happy Hare tool is mapped to gate {gate}")
            tool = host.selection.tool if host.selection.tool in candidates else candidates[0]

        purge = not gcmd.get_int("SKIP_PURGE", 0, minval=0, maxval=1)
        restore = bool(gcmd.get_int("RESTORE", getattr(self.unit, "default_restore", 1), minval=0, maxval=1))
        try:
            self.unit.change_tool(tool, purge=purge, restore=restore)
        except (CfsError, ValueError) as error:
            raise gcmd.error(str(error)) from error
