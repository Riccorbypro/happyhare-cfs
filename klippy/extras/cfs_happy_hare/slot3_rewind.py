# SPDX-License-Identifier: GPL-3.0-only
"""Stock box-only recovery from PC14. The supervisor owns the physical cutoff."""

from dataclasses import dataclass
from enum import Enum, auto
from math import isfinite
from typing import Callable

from .driver import Retract
from .protocol import CfsError, StatusError


SLOT3 = 0x04
QUIET_SECONDS = 1.0
POLL_SECONDS = 0.1
MAX_SAMPLE_GAP = 0.35
# The largest change observed on the K1 Max between first reply and the later stopped
# samples was 0.00232 mm. Compare the entire span, never just adjacent pairs.
STOPPED_SPAN_MM = 0.003
ENCODER_DISTANCE_SLOP_MM = 3.


class OperatorDecision(Enum):
    FREE_END = auto()
    FINISH_ONLY = auto()


@dataclass(frozen=True)
class AttendedRewind:
    """Cold stock reel-back under direct observation at a manual power cutoff.

    These are host response deadlines. The firmware owns the stroke and
    sensor endpoint. No host callback can cut power or limit in-flight travel.
    """

    arrival_only_verified: Callable[[], bool]
    confirm_drive_stopped: Callable[[Retract | OperatorDecision | None], bool]
    observations: dict
    previous_start: dict | None = None
    start_timeout = 7.0
    finish_timeout = 30.0
    stationary_band_mm = STOPPED_SPAN_MM


@dataclass(frozen=True)
class RewindQualification:
    """Observe the strand and arm a cutoff independent of the host and RS-485.

    The callbacks must return synchronously. The cutoff must enforce the
    qualified travel/time envelope even while the CFS serves no status reads.
    The idle witness must observe the drive independently of the filament
    wheel. An operator witness, if supplied, receives the completed stage
    (None for the initial baseline) and confirms that the drive is quiet.
    The values below bound host requests and observations.
    """

    arrival_only_verified: Callable[[], bool]
    arm_cutoff: Callable[[], bool]
    trip_cutoff: Callable[[], None]
    disarm_cutoff: Callable[[], None]
    start_timeout: float
    finish_timeout: float
    stationary_band_mm: float
    max_reverse_mm: float
    confirm_drive_stopped: Callable[[Retract | None], bool] | None = None

    def __post_init__(self):
        values = (self.start_timeout, self.finish_timeout, self.stationary_band_mm, self.max_reverse_mm)
        if (not all(isfinite(value) for value in values) or min(self.start_timeout, self.finish_timeout) <= 0
                or not 0 <= self.stationary_band_mm < self.max_reverse_mm):
            raise ValueError("The rewind needs qualified time and wheel limits")


def rewind_from_pc14(driver, mechanism, clock, setup, arm_cutoff):
    attended = isinstance(setup, AttendedRewind)
    previous = setup.previous_start if attended else None
    expected_buffer = 0 if previous is None else 2
    inlet = driver.inlet_mask()
    if not inlet & SLOT3 or driver.connection_mask() != SLOT3:
        raise CfsError("Slot 3 must be the single occupied hub path before rewind")
    if mechanism.filament.level is not True or setup.arrival_only_verified() is not True:
        raise CfsError("The slot 3 strand at PC14 must be verified clear of the extruder gears")
    arrival = mechanism.filament.checkpoint()
    band = setup.stationary_band_mm
    started = None

    def confirm_idle(stage):
        if setup.confirm_drive_stopped is None:
            confirmed = mechanism.motion_idle()
        else:
            confirmed = setup.confirm_drive_stopped(stage)
        if confirmed is not True:
            raise CfsError("Independent CFS drive idle was not confirmed")

    def verify_path(*, before=False, clear=False):
        if setup.confirm_drive_stopped is None:
            confirm_idle(None)
        edges = mechanism.filament.edges_after(arrival)
        expected_level = not edges
        if ((edges and (len(edges) != 1 or edges[0][1] is not False or started is None
                        or not started <= edges[0][0] <= clock.now()))
                or mechanism.filament.level is not expected_level
                or (before and not expected_level) or (clear and expected_level)):
            raise CfsError("The PC14 rewind transition was missing, stale or reversed")

    def quiet_wheel(check, reference=None):
        check()
        first = driver.wheel_position()
        check()
        start = previous = clock.now()
        low, high = (first, first) if reference is None else (min(first, reference), max(first, reference))
        if high - low > band:
            raise CfsError("The wheel changed while waiting for operator confirmation")
        while previous - start < QUIET_SECONDS:
            clock.sleep(POLL_SECONDS)
            check()
            position = driver.wheel_position()
            check()
            sampled = clock.now()
            if sampled - previous > MAX_SAMPLE_GAP:
                raise CfsError("A gap invalidated the rewind wheel observations")
            low, high = min(low, position), max(high, position)
            if high - low > band:
                raise CfsError("The rewind wheel did not stay within its stationary band")
            previous = sampled
        return low, high

    def snapshot(stage, sent=None):
        # Record the reply and the first post-reply readings *before* the
        # human pause. Repeat the sensor checks when the operator responds.
        record = setup.observations[stage] = {}
        if sent is not None:
            record["reply_seconds"] = round(clock.now() - sent, 3)
        record["inlet"] = driver.inlet_mask()
        record["hub"] = driver.connection_mask()
        record["buffer"] = driver.buffer_state()
        record["wheel"] = driver.wheel_position()
        record["pc14"] = mechanism.filament.level
        edges = mechanism.filament.edges_after(arrival)
        if started is not None and edges:
            record["pc14_clear_after_motion_s"] = round(edges[0][0] - started, 3)
        record["wheel_delta"] = record["wheel"] - setup.observations["baseline"]["wheel"]
        verify_path(before=stage == "baseline", clear=stage == "finish")
        if record["inlet"] != inlet or record["hub"] != (0 if stage == "finish" else SLOT3):
            raise CfsError("Unexpected inlet or hub during attended rewind")
        if stage == "baseline" and record["buffer"] != expected_buffer:
            raise CfsError("The buffer does not match the requested rewind phase")
        if stage == "start" and (record["wheel_delta"] < 0 or record["buffer"] == 1):
            raise CfsError("Unexpected forward movement or compression after START")
        return record["wheel"]

    def start_rewind():
        recover = False
        try:
            if driver.retract(2, Retract.START, deadline=started + setup.start_timeout):
                raise CfsError("Unexpected retract START reply payload")
        except StatusError as error:
            # Only the ungripped, attended path can investigate a buffer timeout.
            # Neither a missing reply nor a generic fault permits recovery.
            if not attended or error.reply.status != 0x13 or error.reply.data:
                raise
            recover = True

        if attended:
            post_start = snapshot("start", started)
            setup.observations["start"]["status"] = 0x13 if recover else 0
            if recover:
                verify_path(clear=True)
                if post_start <= baseline_high + band:
                    raise CfsError("No reverse travel after START tension error")
                quiet_wheel(lambda: verify_path(clear=True), post_start)
        confirm_idle(OperatorDecision.FREE_END if recover else Retract.START)
        verify_path()
        if driver.inlet_mask() != inlet or driver.connection_mask() != SLOT3:
            raise CfsError("Slot 3 lost its expected route before retract FINISH")
        if setup.confirm_drive_stopped is None:
            start_low = start_high = driver.wheel_position()
        else:
            start_low, start_high = quiet_wheel(verify_path, post_start if attended else None)
        if attended:
            if recover:
                # Explicit operator decision for a free strand. Clear the latched
                # error once and revalidate the route. Never repeat START.
                verify_path(clear=True)
                driver.idle()
            current = driver.wheel_position()
            if (driver.buffer_state() == 1 or driver.inlet_mask() != inlet
                    or driver.connection_mask() != SLOT3 or max(current, start_high) - min(current, start_low) > band):
                raise CfsError("The slot 3 path changed while waiting for FINISH")
            verify_path()
        elif start_low < baseline_low - band or start_high - baseline_low >= setup.max_reverse_mm:
            raise CfsError("The wheel left the qualified travel envelope before retract FINISH")
        return start_low, start_high

    if attended:
        initial = snapshot("baseline")
        if previous is not None and (initial != previous["wheel"] or inlet != previous["inlet"]):
            raise CfsError("The wheel or inlet mask changed since the recorded START")
    confirm_idle(None if previous is None else OperatorDecision.FINISH_ONLY)
    baseline_low, baseline_high = quiet_wheel(lambda: verify_path(before=True), initial if attended else None)
    if attended:
        if driver.buffer_state() != expected_buffer:
            raise CfsError("Buffer changed during operator confirmation")
    else:
        arm_cutoff(setup)
    verify_path(before=True)
    # Only the captured idle/START/FINISH sequence can dispatch. No legacy
    # unload, cutter, extruder, feed, or connection-motor request is used.
    driver.idle()
    if driver.inlet_mask() != inlet or driver.connection_mask() != SLOT3:
        raise CfsError("Slot 3 lost its expected route before retract")
    if attended:
        current = driver.wheel_position()
        if (driver.buffer_state() != expected_buffer
                or max(current, baseline_high) - min(current, baseline_low) > band):
            raise CfsError("The slot 3 path changed before retract")
    verify_path(before=True)
    started = clock.now()
    start_low, start_high = start_rewind() if previous is None else (baseline_low, baseline_high)
    finishing = clock.now()
    if attended:
        setup.observations["dispatch"] = {"finish_requested": True}
    if driver.retract(2, Retract.FINISH, deadline=finishing + setup.finish_timeout):
        raise CfsError("Unexpected retract FINISH reply payload")

    if attended:
        post_finish = snapshot("finish", finishing)
    confirm_idle(Retract.FINISH)

    def verify_parked():
        verify_path(clear=True)
        # The attended path uses the measured hub masks, PC14 edge and
        # continued clearance below. It has no separate machine witness.
        if not attended and mechanism.shared_path_clear() is not True:
            raise CfsError("The shared path did not confirm clearance after rewind")

    verify_parked()
    if driver.inlet_mask() != inlet or driver.connection_mask() != 0:
        raise CfsError("The inlet changed or the shared hub did not clear after rewind")
    final_low, final_high = quiet_wheel(verify_parked, post_finish if attended else None)
    if attended:
        if final_low <= start_high + band:
            raise CfsError("FINISH needs fresh reverse travel followed by a stationary wheel")
        setup.observations["finish"]["wheel_span"] = final_high - final_low
    elif (final_low <= baseline_high + band or final_low < start_low - band
          or final_high - baseline_low >= setup.max_reverse_mm):
        raise CfsError("The rewind did not confirm bounded reverse travel")
    if driver.inlet_mask() != inlet or driver.connection_mask() != 0:
        raise CfsError("The inlet or hub changed during the stationary observation")
    verify_parked()
