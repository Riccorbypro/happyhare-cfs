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
        self._require_options(gcmd, {"TOOL", "SKIP_PURGE", "RESTORE", "EXTRUDER_ONLY"})
        if gcmd.get_int("EXTRUDER_ONLY", 0, minval=0, maxval=1):
            raise gcmd.error("Extruder-only loading is unavailable for the external CFS")
        self.unit.load(gcmd.get_int("TOOL", None, minval=0, maxval=len(self.unit.host.ttg_map) - 1),
                       purge=not gcmd.get_int("SKIP_PURGE", 0, minval=0, maxval=1),
                       restore=bool(gcmd.get_int("RESTORE", 1, minval=0, maxval=1)))

    def unload(self, gcmd):
        self._require_options(gcmd, {"RESTORE", "EXTRUDER_ONLY", "SKIP_TIP"})
        if (gcmd.get_int("EXTRUDER_ONLY", 0, minval=0, maxval=1)
                or gcmd.get_int("SKIP_TIP", 0, minval=0, maxval=1)):
            raise gcmd.error("CFS unload requires the complete guarded cut and retract sequence")
        self.unit.unload(restore=bool(gcmd.get_int("RESTORE", 1, minval=0, maxval=1)))

    def recover(self, gcmd):
        if set(gcmd.get_command_parameters()) != {"LOADED"} or gcmd.get_int("LOADED", minval=0, maxval=1):
            raise gcmd.error("Use MMU_RECOVER LOADED=0 to verify an empty CFS path")
        self.unit.confirm_empty()


class ExternalToolChange:
    def __init__(self, unit):
        self.unit = unit

    def run(self, gcmd):
        host = self.unit.host
        if not host.is_enabled:
            raise gcmd.error("Happy Hare is disabled")
        for option in ("NEXT_POS", "SLICER_PURGE", "SLICER_RETRACTION", "SLICER_FW_RETRACTION"):
            if gcmd.get(option, None) is not None:
                raise gcmd.error(f"{option} is unavailable in the offline CFS command")
        if gcmd.get_int("SKIP_TIP", 0, minval=0, maxval=1):
            raise gcmd.error("The CFS unit requires a confirmed cut before unload")

        max_tool = len(host.ttg_map) - 1
        gate = gcmd.get_int("GATE", None, minval=0, maxval=3)
        tool = gcmd.get_int("TOOL", None, minval=0, maxval=max_tool)
        direct = re.fullmatch(r"T(\d{1,3})", gcmd.get_command().strip(), re.IGNORECASE)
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
        restore = bool(gcmd.get_int("RESTORE", 1, minval=0, maxval=1))
        try:
            self.unit.change_tool(tool, purge=purge, restore=restore)
        except (CfsError, ValueError) as error:
            raise gcmd.error(str(error)) from error
