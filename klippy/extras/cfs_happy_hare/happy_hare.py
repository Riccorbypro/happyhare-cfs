# SPDX-License-Identifier: GPL-3.0-only
"""Explicit command dispatch for the pinned Happy Hare external-unit seam."""

import re

from .protocol import CfsError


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
