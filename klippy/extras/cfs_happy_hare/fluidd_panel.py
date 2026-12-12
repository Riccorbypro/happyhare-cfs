# SPDX-License-Identifier: GPL-3.0-only
"""A shared action prompt for Fluidd and Happy Hare KlipperScreen."""

from .protocol import CfsError


def _requirements(panel):
    host = panel.host
    maps = host.gate_maps
    if host.ttg_map != [0, 1, 2, 3]:
        return "Slot 3 requires T0-T3 mapped to gates 0,1,2,3."
    if maps.gate_material[2].upper() != "PETG" or maps.gate_temperature[2] != 260:
        return "Slot 3 requires the verified PETG profile at 260 C."
    if host._slot3_trial.state == "unavailable" and panel.target != 2:
        return "Highlight slot 3 to request supervision."
    return "Waiting for a verified starting record and a local supervisor at both stops."


def _slot_buttons(panel, gates):
    yield "button_group_start"
    for i, status in enumerate(gates):
        label = {1: "in", 0: "empty", -1: "?"}[status]
        color = "primary" if i == panel.target else "secondary"
        yield f"button Slot {i+1} {label}|CFS_PANEL VIEW=SLOT{i+1}|{color}"
    yield "button_group_end"


def _body(panel, status, view):
    host = panel.host
    trial = host._slot3_trial
    if trial.state == "running":
        op = host._fluidd
        verb = op.verb
        yield f"text Slot 3 only. {verb.title()} at 260 C. Stay at both stops."
        yield f"button {verb.title()} slot 3|MMU_{verb}|warning"
        yield "text A separate confirmation is required. Closing this view leaves the button timer running."
        return
    yield "text Snapshot. " + panel._route()
    if view == "STATS":
        yield "text " + panel._stats()
    elif view == "MAP":
        yield "text " + "   ".join(f"T{t} to slot {g+1}" for t, g in enumerate(host.ttg_map))
        yield "text Gate groups " + ", ".join(map(str, host.gate_maps.endless_spool_groups)) + ". Auto-switch off."
    else:
        yield "text " + panel.describe(host.reactor.monotonic())
    if trial.state == "unavailable":
        yield from _slot_buttons(panel, status["gate_status"])
    yield "text " + _requirements(panel)
    yield "button_group_start"
    yield "button Read gates|CFS_PANEL VIEW=CHECK|primary"
    yield "button Tool map|CFS_PANEL VIEW=MAP|secondary"
    yield "button Stats|CFS_PANEL VIEW=STATS|secondary"
    yield "button_group_end"


def show(panel, gcmd, view):
    """UI buttons are fixed strings. Never interpolate profile text or a permit."""
    host = panel.host
    trial = host._slot3_trial
    if trial.state == "running" and not (host._fluidd and host._fluidd.phase == "button"):
        raise CfsError("A supervised operation already owns the dialog")
    if view == "CLOSE":
        panel.close()
        return
    if panel.other_dialog:
        raise CfsError("Close the other printer dialog before opening CFS controls")
    if trial.state == "running":
        if view != "HOME":
            raise CfsError("Use the current slot 3 prompt")
        host._fluidd.check_button_wait()
    else:
        panel._require_idle(check=True)
        if view == "CHECK":
            panel._check(gcmd)
        elif view in ("SLOT1", "SLOT2", "SLOT3", "SLOT4"):
            panel._require_idle()
            panel.target = int(view[-1]) - 1
        elif view not in ("HOME", "STATS", "MAP"):
            raise CfsError("Unknown CFS panel view")
    status = panel.status(host.reactor.monotonic())
    lines = list(_body(panel, status, view))
    panel.close()
    panel.begin("Happy Hare CFS")
    panel.visible = object()
    if trial.state != "running":
        panel.expire_dialog()
    for part in (*lines, "footer_button Close|CFS_PANEL VIEW=CLOSE|secondary", "show"):
        host.gcode.respond_info("action:prompt_" + part)
