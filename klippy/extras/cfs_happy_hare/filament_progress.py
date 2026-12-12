# SPDX-License-Identifier: GPL-3.0-only
"""Display-only native filament travel from the existing CFS observations."""

from typing import NamedTuple

from .load_operator import MAX_FEED_MM


class Progress(NamedTuple):
    position: str | None = None
    distance: float = 0.
    percent: int = -1


def stranded_arrival(native, sensor):
    """A later switch edge invalidates even a return to the present level."""
    held = native.stranded
    if (held is not None and native.current is None and sensor.level is True
            and sensor.checkpoint() == held["checkpoint"]):
        return held
    return None


def native_progress(native, sensor):
    """Return intermediate diagram markers only. The path owner commits Loaded."""
    held = stranded_arrival(native, sensor)
    if held is not None:
        return Progress("toolhead", held["travel"])
    move = native.current
    if move is not None and move is native.cold:
        return Progress(distance=-sum(s.get("reverse_mm", 0.) for s in move.observations.values()))
    if native.failed or move is None:
        return Progress()
    stage = move.cycle["stage"]
    distance = move.panel_travel()
    if stage in ("grip", "purge", "exited") or (stage == "feed" and move.result):
        if (move.result and move.checkpoint is not None and sensor.level is True
                and sensor.checkpoint() == move.checkpoint):
            gripped = stage in ("purge", "exited") and move.grip
            return Progress("extruder" if gripped else "toolhead", move.result["forward_mm"])
        return Progress()
    if stage != "feed":
        # No samples during the autonomous rewind. Show only measured travel.
        return Progress(distance=distance)

    events = move.trace.events
    if len(events) < 3 or events[2]["event"] != "prepare_reply" or events[2]["raw"] != "":
        return Progress()
    if sensor.level is True:
        # The feed records the qualified rising edge before the stage 6 write.
        # Keep showing the switch through settling, without implying gear grip.
        if (move.clear_checkpoint is not None and sensor.checkpoint() == move.clear_checkpoint + 1
                and any(e["event"] == "pc14_edge" and e["present"] for e in events)):
            return Progress("toolhead", distance)
        return Progress()
    if sensor.level is not False or sensor.checkpoint() != move.clear_checkpoint:
        return Progress()
    # The diagnostic travel bound supplies a scale, never an arrival signal.
    if distance <= 0:
        return Progress("start", distance, 0)
    return Progress("bowden", distance, min(99, round(100 * distance / MAX_FEED_MM)))
