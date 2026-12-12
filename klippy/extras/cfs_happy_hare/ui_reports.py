# SPDX-License-Identifier: GPL-3.0-only
"""Passive Happy Hare reports for the CFS. Never acquire a serial session."""

from .protocol import CfsError


COMMAND_HELP = {
    "MMU_HELP": "List the CFS command set and current motion lock",
    "MMU_STATUS": "Show selection, path and controller status",
    "MMU_LOAD": "Load and purge from a verified empty path with an enabled gate",
    "MMU_UNLOAD": "Cut and rewind a loaded strand, or offer a cold rewind after a verified interrupted arrival",
    "MMU_CHANGE_TOOL": "Change a mapped tool through the guarded CFS sequence (also T0 to T3)",
    "MMU_RECOVER": "Check the shared path. Confirm empty only after inspecting the path.",
}
PARAMETERS = {
    "MMU_HELP": "[CMD=MMU_name] [PARAMS=1] [ALL=1]",
    "MMU_STATUS": "[DETAIL=1] [SHOWCONFIG=1]",
    "MMU_HOME": "[UNIT=ALL] [TOOL=0..3] [SKIP_HOMED=1]",
    "MMU_CHECK_GATE": "[GATE=n | TOOL=n | GATES=0,1 | TOOLS=0,1 | ALL=1] [QUIET=1]",
    "MMU_CHECK_GATES": "[QUIET=1]",
    "MMU_SELECT": "GATE=n | TOOL=n [QUIET=1]",
    "MMU_ENCODER": "[UNIT=0] [QUIET=1]",
    "MMU_SENSORS": "[UNIT=0] [SENSOR=name]",
    "MMU_GATE_MAP": "[DETAILS=1 | RESET=1]",
    "MMU_TTG_MAP": "[DETAIL=1 | TOOL=n GATE=n | RESET=1]",
    "MMU_SLICER_TOOL_MAP": "[DETAIL=1]",
    "MMU_REMAP_TTG": "[DETAIL=1 | TOOL=n GATE=n | RESET=1]",
    "MMU_STATS": "[SHOWCOUNTS=1 | RESET=1]",
    "MMU_FLOWGUARD": "[ENABLE=0 | ENABLE=1]",
    "MMU_LOAD": "[TOOL=n]",
    "MMU_CHANGE_TOOL": "TOOL=n | GATE=n",
    "MMU_RECOVER": "[TOOL=n GATE=n]",
}


def _state(value):
    return "unknown" if value is None else "triggered" if value else "open"


def sensors(host, panel, gcmd):
    unit = host.mmu_machine.units[0].name.lower()
    if (set(gcmd.get_command_parameters()) - {"SENSOR", "UNIT"}
            or gcmd.get("UNIT", "0").lower() not in ("0", "all", unit)):
        raise CfsError("Use MMU_SENSORS [UNIT=0] [SENSOR=name]. CFS switches cannot be disabled.")
    name = gcmd.get("SENSOR", None)
    values = panel["sensors"].copy()
    sample = panel["cfs_gates"]
    for gate in range(4):
        for switch, field in (("entry", "inlet_mask"), ("exit", "hub_mask")):
            values[f"mmu_{switch}_{gate}"] = bool(sample[field] & (1 << gate)) if sample else None
    for pin, label in (("cutter_pin", "cutter"), ("bypass_runout_pin", "bypass")):
        if pin in host.cfs_inputs:
            values[label] = host.cfs_inputs[pin].level
    if name is not None:
        key = name.lower().removeprefix(unit + ":")
        if key not in values:
            raise CfsError("Unknown CFS sensor. Use MMU_SENSORS to list names.")
        return f"{key}={_state(values[key])}"
    return "\n".join(f"{key}={_state(value)}" for key, value in values.items())


def gates(host, panel, details):
    maps = host.gate_maps
    lines = []
    for gate, status in enumerate(panel["gate_status"]):
        presence = {-1: "unknown", 0: "empty", 1: "present"}[status]
        material = maps.gate_material[gate] or "unlabelled"
        temp = maps.gate_temperature[gate]
        line = f"Gate {gate} (slot {gate+1}) {presence}, {material}"
        if details:
            enabled = host.native and gate in host.native.gates
            name = maps.gate_filament_name[gate] or "unnamed"
            color = maps.gate_color[gate] or "unknown"
            line += (f", {name}, color={color}, profile_temp={temp}, spool_id={maps.gate_spool_id[gate]}, "
                     f"native={'enabled' if enabled else 'disabled'}")
        lines.append(line)
    return "\n".join(lines)


def mapping(host, detail):
    lines = []
    maps = host.gate_maps
    for tool, gate in enumerate(host.ttg_map):
        line = f"T{tool} -> gate {gate}"
        if detail:
            line += f" (slot {gate+1}, {maps.gate_material[gate] or 'unlabelled'}, group {maps.endless_spool_groups[gate]})"
        lines.append(line)
    return "\n".join(lines)


def configuration(host):
    layout = host.toolhead_config
    gates = list(host.native.gates) if host.native else []
    return (f"Native gates {gates}, FlowGuard enabled={host.flowguard.enabled}, SD enabled={host.print_enabled}\n"
            f"safe_z={layout.safe_z}, safe_y={layout.safe_y}, "
            f"service_min={layout.service_min}, service_max={layout.service_max}\n"
            f"cut_start_position={layout.cut_start_position}, cut_position={layout.cut_position}, "
            f"purge_position={layout.purge_position}")
