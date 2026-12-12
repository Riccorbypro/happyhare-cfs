#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Evaluate a supervised CFS buffer-grip trace using local files only."""

import argparse
from dataclasses import dataclass
from itertools import groupby, pairwise
import json
from math import isfinite
from pathlib import Path


PHASES = ("baseline", "feed", "capture", "tension", "compression")
K1_MAX_TRIAL_SLOT = 3
PREREQUISITES = (
    "pinned_identity", "afc_disabled", "exclusive_bus", "mapped_with_motors_idle",
    "path_checked_free_before_capture", "motion_limits_enforced_by_actuators",
    "independent_motor_idle_observation",
)
BUFFER_PATH = {
    "baseline": ("neutral",),
    "feed": ("neutral",),
    "capture": ("neutral",),
    "tension": ("neutral", "tension"),
    "compression": ("tension", "neutral", "compression"),
}


class InsufficientEvidence(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InsufficientEvidence(message)


def is_number(value):
    return type(value) in (float, int) and isfinite(value)


@dataclass(frozen=True)
class Sample:
    phase: str
    time_s: float
    buffer_raw: int
    arrival: bool
    arrival_edges: int
    connection_mask: int
    cfs_idle: bool
    extruder_idle: bool
    extruder_holding: bool
    cutter_released: bool
    cfs_filament_mm: float
    inlet_mark_mm: float
    outlet_mm: float

    def __post_init__(self):
        require(self.phase in PHASES, "Unknown phase")
        require(all(is_number(v) for v in (self.time_s, self.cfs_filament_mm,
                                           self.inlet_mark_mm, self.outlet_mm)),
                "Missing or invalid witness measurement")
        require(type(self.arrival_edges) is int and self.arrival_edges >= 0, "Invalid arrival edge counter")
        require(type(self.buffer_raw) is int and 0 <= self.buffer_raw <= 255, "Invalid buffer byte")
        require(type(self.connection_mask) is int and 0 <= self.connection_mask <= 15, "Invalid connection mask")
        require(all(type(v) is bool for v in (self.arrival, self.cfs_idle, self.extruder_idle,
                                              self.extruder_holding, self.cutter_released)),
                "Missing independent switch or drive observation")


@dataclass(frozen=True)
class Limits:
    max_sample_gap_s: float
    stable_s: float
    minimum_measured_motion_mm: float
    max_drift_mm: float
    max_stop_latency_s: float
    max_stop_overrun_mm: float
    max_seconds: dict
    max_mm: dict

    def __post_init__(self):
        require(set(self.max_seconds) == set(PHASES), "Every phase needs a time budget")
        require(set(self.max_mm) == set(PHASES[1:]), "Every actuation phase needs a travel budget")
        values = (self.max_sample_gap_s, self.stable_s, self.minimum_measured_motion_mm,
                  self.max_drift_mm, self.max_stop_latency_s, self.max_stop_overrun_mm,
                  *self.max_seconds.values(), *self.max_mm.values())
        require(all(is_number(v) and v > 0 for v in values), "Limits must be finite and positive")
        require(self.max_drift_mm < self.minimum_measured_motion_mm,
                "Witness motion must be distinguishable from allowed drift")
        require(self.max_sample_gap_s < self.stable_s < min(self.max_seconds.values()),
                "Sampling interval, stable window and deadlines are inconsistent")
        require(self.minimum_measured_motion_mm < min(self.max_mm.values()),
                "Travel limits must allow measurable motion")
        require(self.max_stop_latency_s < min(self.max_seconds.values())
                and self.max_stop_overrun_mm < min(self.max_mm.values()),
                "Stop budgets must fit within the phase budgets")


def stable_window(samples, state_is_good, seconds, label):
    """Require a continuous good suffix. Return the first sample of that suffix."""
    start = None
    for sample in samples:
        if not state_is_good(sample):
            start = None
        elif start is None:
            start = sample
    require(start is not None and samples[-1].time_s - start.time_s >= seconds,
            f"{label}: missing stable end state or independent stop")
    return start


def span(samples, name):
    values = [getattr(sample, name) for sample in samples]
    return max(values) - min(values)


def evaluate(record):
    """Return the observed grip evidence, or reject an incomplete or unsafe trace."""
    origin = record["source"]
    require(origin in ("synthetic", "supervised"), "Specify synthetic or supervised source")
    prerequisites = record["prerequisites"]
    for item in PREREQUISITES:
        require(prerequisites.get(item) is True, f"Unverified prerequisite: {item}")
    require(isinstance(record["setup_notes"], str) and record["setup_notes"].strip(),
            "Record the buffer calibration, witness locations and independent idle method")
    lane = record["lane"]
    require(type(lane) is int and 0 <= lane <= 3, "Select exactly one lane from 0 through 3")
    require(origin != "supervised" or lane + 1 == K1_MAX_TRIAL_SLOT,
            f"The K1 Max supervised trial is restricted to physical slot {K1_MAX_TRIAL_SLOT}")
    mask = 1 << lane
    mapping = record["buffer_mapping"]
    require(set(mapping) == {"neutral", "tension", "compression"}
            and all(type(v) is int and 0 <= v <= 255 for v in mapping.values())
            and len(set(mapping.values())) == 3, "Buffer positions need three distinct mapped bytes")
    buffer_state = {v: k for k, v in mapping.items()}
    limits = Limits(**record["limits"])
    samples = [Sample(**sample) for sample in record["samples"]]
    groups = [(phase, list(group)) for phase, group in groupby(samples, key=lambda s: s.phase)]
    require(tuple(phase for phase, _ in groups) == PHASES, "Phases are missing, duplicated or out of order")
    for prev, sample in pairwise(samples):
        gap = sample.time_s - prev.time_s
        require(0 < gap <= limits.max_sample_gap_s, "Stale, missing or reordered sample")
        require(sample.arrival_edges - prev.arrival_edges == int(prev.arrival != sample.arrival),
                "Arrival edge counter and levels disagree")
    require(all(s.cutter_released for s in samples), "Unexpected cutter activation")
    require(all(s.buffer_raw in buffer_state for s in samples), "Unmapped buffer reading")
    require(all(s.connection_mask in (0, mask) for s in samples), "Unexpected or multiple connected lanes")

    baseline, feed, capture, tension, compression = (group for _, group in groups)
    require(all(s.connection_mask == 0 and not s.arrival and s.cfs_idle and s.extruder_idle for s in baseline),
            "Baseline requires a clear path sensor, no connected lane and both drives idle")
    require(feed[-1].arrival and feed[-1].arrival_edges == baseline[-1].arrival_edges + 1,
            "Feed did not produce one fresh arrival edge")
    first_arrival = next(i for i, s in enumerate(samples) if s.arrival)
    require(all(s.arrival and s.connection_mask == mask for s in samples[first_arrival:]),
            "Arrival dropped or the selected lane was lost")
    require(all(s.extruder_idle for s in feed + tension + compression),
            "Extruder moved during a CFS phase")
    require(all(s.cfs_idle for s in capture), "CFS moved during extruder capture")
    require(capture[-1].extruder_holding and all(s.extruder_holding for s in tension + compression),
            "Extruder holding state lost during the grip probe")
    require(span(tension + compression, "inlet_mark_mm") <= limits.max_drift_mm
            and abs(capture[-1].inlet_mark_mm - tension[0].inlet_mark_mm) <= limits.max_drift_mm,
            "Filament slipped at the extruder inlet during the grip probe")
    require(span(tension + compression, "outlet_mm") <= limits.max_drift_mm
            and abs(capture[-1].outlet_mm - tension[0].outlet_mm) <= limits.max_drift_mm,
            "Filament moved downstream of the gears during the grip probe")

    measured = {}
    previous_end = None
    for phase, group in groups:
        first, last = group[0], group[-1]
        require(first.cfs_idle and first.extruder_idle, f"{phase}: previous drive has not stopped")
        if previous_end is not None:
            for channel in ("cfs_filament_mm", "inlet_mark_mm", "outlet_mm"):
                require(abs(getattr(first, channel) - getattr(previous_end, channel)) <= limits.max_drift_mm,
                        f"{phase}: witness moved between phases")
        previous_end = last
        require(last.time_s - first.time_s <= limits.max_seconds[phase], f"{phase}: deadline exceeded")
        levels = tuple(key for key, _ in groupby(buffer_state[s.buffer_raw] for s in group))
        require(levels == BUFFER_PATH[phase], f"{phase}: expected {BUFFER_PATH[phase]}, observed {levels}")
        # Once a stop condition was observed there can be no second actuation.
        active_drive = "extruder_idle" if phase == "capture" else "cfs_idle"
        pattern = tuple(key for key, _ in groupby(getattr(s, active_drive) for s in group))
        require(pattern == ((True,) if phase == "baseline" else (True, False, True)),
                f"{phase}: expected a single independently observed bounded movement")
        end_level = BUFFER_PATH[phase][-1]
        end = stable_window(
            group, lambda s: s.cfs_idle and s.extruder_idle and buffer_state[s.buffer_raw] == end_level
            and (s.arrival or phase == "baseline"),
            limits.stable_s, phase,
        )
        channel = "outlet_mm" if phase == "capture" else "cfs_filament_mm"
        quiet_channel = "cfs_filament_mm" if phase == "capture" else "outlet_mm"
        require(span(group, quiet_channel) <= limits.max_drift_mm, f"{phase}: movement on the stationary side")
        quiet = [s for s in group if s.time_s >= end.time_s]
        require(span(quiet, channel) <= limits.max_drift_mm, f"{phase}: witness moved after stop")
        if phase == "baseline":
            require(span(group, channel) <= limits.max_drift_mm, "Filament moved at baseline")
            continue
        if phase in ("feed", "tension", "compression"):
            trigger = next(s for s in group if s.arrival and buffer_state[s.buffer_raw] == end_level)
            # Include movement recorded after the event, including coast or
            # slip before the independently observed stop.
            after_trigger = [s for s in group if s.time_s >= trigger.time_s]
            require(end.time_s - trigger.time_s <= limits.max_stop_latency_s
                    and span(after_trigger, channel) <= limits.max_stop_overrun_mm,
                    f"{phase}: stop latency or travel after the trigger exceeded its budget")
        direction = -1 if phase == "tension" else 1
        travel = direction * (getattr(last, channel) - getattr(first, channel))
        require(limits.minimum_measured_motion_mm <= travel
                and span(group, channel) <= limits.max_mm[phase],
                f"{phase}: missing measured movement in the intended direction or travel limit exceeded")
        for left, right in pairwise(group):
            require(direction * (getattr(right, channel) - getattr(left, channel)) >= -limits.max_drift_mm,
                    f"{phase}: witness moved in the opposite direction")
        measured[phase] = round(travel, 3)
    return {"source": origin, "slot": lane + 1, "lane": lane, "verdict": "buffer response supports grip",
            "measured_travel_mm": measured, "motion_enable": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="Local JSON evidence file")
    args = parser.parse_args()
    try:
        print(json.dumps(evaluate(json.loads(args.trace.read_text(encoding="utf-8"))), indent=2))
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"GRIP NOT VERIFIED: {error}\n")


if __name__ == "__main__":
    main()
