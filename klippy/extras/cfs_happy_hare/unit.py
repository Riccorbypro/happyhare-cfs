# SPDX-License-Identifier: GPL-3.0-only
"""The externally driven unit and its explicit toolhead handoff boundaries."""

from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum, auto
from math import isfinite
from typing import Protocol

from .driver import Driver, Feed, Retract
from .protocol import CfsError, LinkError, Transport, slot_mask


class Path(Enum):
    UNKNOWN = auto()
    EMPTY = auto()
    LOADED = auto()


@dataclass(frozen=True)
class Selection:
    path: Path
    tool: int | None = None
    gate: int | None = None


class Phase(Enum):
    LOCKED = auto()
    IDLE = auto()
    PARK = auto()
    FEED = auto()
    CAPTURE_FIRST = auto()
    CAPTURE_SECOND = auto()
    CUT_ADVANCE = auto()
    CUT_WITHDRAW = auto()
    RETRACT_START = auto()
    RELEASE = auto()
    REEL = auto()
    PRINT_HANDOFF = auto()
    RESTORE = auto()


class Action(Enum):
    PARK = Phase.PARK
    CAPTURE_FIRST = Phase.CAPTURE_FIRST
    CAPTURE_SECOND = Phase.CAPTURE_SECOND
    CUT_ADVANCE = Phase.CUT_ADVANCE
    CUT_WITHDRAW = Phase.CUT_WITHDRAW
    RELEASE = Phase.RELEASE
    PURGE = Phase.PRINT_HANDOFF
    RESTORE = Phase.RESTORE


class Boundary(Enum):
    STAGE6_TO_CAPTURE = auto()
    RETRACT_START_TO_RELEASE = auto()


@dataclass(frozen=True)
class Extrusion:
    mm: float
    speed: float

    def __post_init__(self):
        if not isfinite(self.mm) or self.mm == 0 or not isfinite(self.speed) or self.speed <= 0:
            raise ValueError("Extrusion requires a finite distance and a positive speed")


@dataclass(frozen=True)
class Calibration:
    feed_timeout: float
    poll_interval: float
    wheel_stall_timeout: float
    wheel_progress_mm: float
    cutter_trigger_timeout: float
    cutter_release_timeout: float
    cutter_release_stable: float
    capture_first: Extrusion
    capture_second: Extrusion
    release: Extrusion
    stage_settle: float

    def __post_init__(self):
        deadlines = (
            self.feed_timeout, self.poll_interval, self.wheel_stall_timeout,
            self.wheel_progress_mm, self.cutter_trigger_timeout,
            self.cutter_release_timeout, self.cutter_release_stable,
        )
        if any(not isfinite(value) or value <= 0 for value in deadlines):
            raise ValueError("All motion confirmation deadlines and thresholds must be positive")
        if not isfinite(self.stage_settle) or self.stage_settle < 0:
            raise ValueError("Stage settle must be finite and nonnegative")
        if self.cutter_release_stable >= self.cutter_release_timeout:
            raise ValueError("Cutter stable release must fit within its deadline")
        if self.capture_first.mm <= 0 or self.capture_second.mm <= 0 or self.release.mm >= 0:
            raise ValueError("Capture advances and release retracts")


class Switch(Protocol):
    @property
    def level(self) -> bool | None: ...
    def checkpoint(self) -> int: ...
    def edges_after(self, checkpoint: int) -> tuple[tuple[float, bool | None], ...]:
        """Ordered (eventtime, level) transitions recorded after the checkpoint."""
        ...


class Mechanism(Protocol):
    filament: Switch
    cutter: Switch

    def execute(self, action: Action, extrusion: Extrusion | None,
                deadline: float | None) -> None:
        """Complete the dispatched action or raise. Capture/release are bounded moves."""
        ...

    def motion_idle(self) -> bool: ...
    def shared_path_clear(self) -> bool: ...
    def handoff_ready(self, boundary: Boundary) -> bool: ...
    def grip_checkpoint(self) -> int: ...
    def grip_confirmed_after(self, checkpoint: int) -> bool: ...


class HappyHareState(Protocol):
    ttg_map: list[int]
    selection: Selection
    is_enabled: bool

    def commit(self, selection: Selection) -> None: ...
    def pause_unknown(self, reason: str) -> None:
        """Idempotently latch unknown and pause without parking or recovery moves."""
        ...


@dataclass(frozen=True)
class AbortResult:
    acknowledged: bool
    motion_verified_idle: bool


class ExternalCfsUnit:
    def __init__(self, driver: Driver, mechanism: Mechanism, host: HappyHareState,
                 calibration: Calibration, *, execute_action=None):
        self.driver = driver
        self.mechanism = mechanism
        self.host = host
        self.cal = calibration
        self._execute_action = execute_action or mechanism.execute
        self.clock = driver.session.clock
        self._phase = Phase.LOCKED
        self._operating = False

    def permits(self, action: Action) -> bool:
        return self.driver.session.ready and self._phase is action.value

    @property
    def motion_locked(self):
        return self._phase is Phase.LOCKED or not self.driver.session.ready

    def _dispatch(self, action, extrusion=None, *, deadline=None):
        if not self.permits(action):
            raise CfsError(f"Toolhead action {action.name} is blocked in {self._phase.name}")
        try:
            self._execute_action(action, extrusion, deadline)
        except Exception as error:
            raise CfsError(f"Toolhead {action.name} failed: {error}") from error
        self._ensure_link()

    def _ensure_link(self):
        if not self.driver.session.ready:
            raise LinkError("CFS link is unverified")

    def _fail(self, reason):
        self._phase = Phase.LOCKED
        self.host.pause_unknown(str(reason))

    def disconnect(self):
        self.driver.session.disconnect()
        self._fail("CFS disconnected. Filament path and motor state are uncertain.")

    def reconnect(self, transport: Transport):
        if self._operating:
            raise CfsError("CFS operation is still in progress")
        if self._phase is not Phase.LOCKED:
            self.disconnect()
        self.driver.session.reconcile(transport, self.driver.profile.reply_timeout)

    def confirm_empty(self):
        """Explicit recovery based on fresh physical and box evidence."""
        if self._operating or self._phase is not Phase.LOCKED:
            raise CfsError("Empty-path recovery is only available while locked")
        self._operating = True
        try:
            self._ensure_link()
            self._verify_empty_path()
            self._ensure_link()
            self.host.commit(Selection(Path.EMPTY))
            self._ensure_link()
            self._phase = Phase.IDLE
        except Exception as error:
            self._fail(error)
            raise
        finally:
            self._operating = False

    def confirm_slot3_loaded(self, tool, path_verified):
        """Reconcile an occupied path for the private, unload-only trial."""
        if self._operating or self._phase is not Phase.LOCKED:
            raise CfsError("Loaded-path recovery is only available while locked")
        self._operating = True
        try:
            self._ensure_link()
            mask = slot_mask(2)
            if self.host.ttg_map[tool] != 2 or self.driver.connection_mask() != mask:
                raise CfsError("The shared hub did not confirm slot 3 only")
            if self.driver.inlet_mask() & mask == 0:
                raise CfsError("Slot 3 inlet is clear")
            self._require_level(self.mechanism.filament, True, "Filament before recovery")
            if self.mechanism.motion_idle() is not True or path_verified() is not True:
                raise CfsError("The occupied path from slot 3 and hub idle need independent confirmation")
            self._ensure_link()
            self.host.commit(Selection(Path.LOADED, tool, 2))
            self._phase = Phase.IDLE
        except Exception as error:
            self._fail(error)
            raise
        finally:
            self._operating = False

    def abort(self) -> AbortResult:
        """An explicit best-effort STOP. Keep the path locked even if idle is verified."""
        if self._operating or self._phase is not Phase.LOCKED:
            raise CfsError("Abort requires a locked unit with no request in progress")
        self._operating = True
        try:
            if not self.driver.session.ready:
                return AbortResult(False, False)
            try:
                self.driver.stop_connection_motor()
            except CfsError:
                return AbortResult(False, False)
            return AbortResult(True, self.mechanism.motion_idle() is True)
        finally:
            self._operating = False

    def change_tool(self, tool: int, *, purge: bool = True, restore: bool = True):
        self._select_tool(tool, purge, restore, allow_swap=True)

    def load(self, tool: int | None = None, *, purge: bool = True, restore: bool = True):
        if tool is None:
            tool = self.host.selection.tool
        if tool is None:
            raise CfsError("Select a Happy Hare tool or specify TOOL for MMU_LOAD")
        self._select_tool(tool, purge, restore, allow_swap=False)

    def _select_tool(self, tool, purge, restore, *, allow_swap):
        if type(tool) is not int or not 0 <= tool < len(self.host.ttg_map):
            raise ValueError("Invalid Happy Hare tool")
        gate = self.host.ttg_map[tool]
        slot_mask(gate)
        selected = self.host.selection
        if not allow_swap and selected.path is Path.LOADED and selected.gate != gate:
            raise CfsError("A different gate is loaded. Use MMU_CHANGE_TOOL for a swap")
        with self._operation():
            current = self.host.selection
            if current.path is Path.LOADED and current.gate == gate:
                self.driver.verify_print(gate)
                self._require_level(self.mechanism.filament, True, "Loaded filament")
            else:
                if current.path is Path.LOADED:
                    self._unload(current.gate)
                elif current.path is Path.EMPTY:
                    self._verify_empty_path()
                    self._park()
                    self._park_for_load()
                else:
                    raise CfsError("Unknown starting filament path")
                self._load(gate, purge, restore)
            self._ensure_link()
            self.host.commit(Selection(Path.LOADED, tool, gate))

    def unload(self, *, restore: bool = True):
        with self._operation():
            current = self.host.selection
            if current.path is Path.EMPTY:
                self._verify_empty_path()
                return
            if current.path is not Path.LOADED:
                raise CfsError("Unload requires a confirmed loaded CFS gate")
            self._unload(current.gate)
            if restore:
                self._phase = Phase.RESTORE
                self._dispatch(Action.RESTORE)
            else:
                self._leave_without_restore()
            self._ensure_link()
            self.host.commit(Selection(Path.EMPTY, current.tool, current.gate))

    @contextmanager
    def _operation(self):
        if self._operating or self._phase is not Phase.IDLE:
            raise CfsError("CFS unit is locked or busy")
        self._operating = True
        try:
            self._ensure_link()
            yield
            self._ensure_link()
        except Exception as error:
            self._fail(error)
            raise
        else:
            self._phase = Phase.IDLE
        finally:
            self._operating = False

    def observe_slot3_arrival(self):
        """Run the arrival phase only. Leave tool selection unknown and locked."""
        return self._observe_arrival(2)

    def _observe_arrival(self, gate):
        slot_mask(gate)
        if self._operating or self._phase is not Phase.IDLE:
            raise CfsError(f"Slot {gate + 1} observation requires a confirmed empty path")
        self._operating = True
        try:
            if self.host.selection.path is not Path.EMPTY:
                raise CfsError(f"Slot {gate + 1} observation requires a confirmed empty path")
            self._verify_empty_path()
            arrival = self._feed_to_arrival(gate)
        except Exception as error:
            self._fail(error)
            raise
        else:
            self._fail(f"Slot {gate + 1} arrival observation complete. Confirm the path before any further motion.")
            return arrival
        finally:
            self._operating = False

    def _require_level(self, switch, expected, label):
        if switch.level is not expected:
            level = "triggered" if expected else "clear"
            raise CfsError(f"{label} switch did not confirm {level}")

    def _verify_empty_path(self):
        self._verify_clear_filament_path()
        if self.mechanism.motion_idle() is not True:
            raise CfsError("CFS motor idle state was not confirmed")

    def _verify_clear_filament_path(self):
        box_clear = self.driver.connection_mask() == 0
        self._require_level(self.mechanism.filament, False, "Filament")
        if not box_clear or self.mechanism.shared_path_clear() is not True:
            raise CfsError("Shared filament path was not confirmed clear")

    def _park(self):
        if self.mechanism.motion_idle() is not True:
            raise CfsError("Toolhead park requires confirmed CFS motor idle")
        self._phase = Phase.PARK
        self._dispatch(Action.PARK)

    def _park_for_load(self):
        if getattr(getattr(self.mechanism, "layout", None), "k1_purge_bucket", False):
            if self.mechanism.motion_idle() is not True:
                raise CfsError("Bucket approach requires confirmed CFS motor idle")
            self._phase = Phase.PARK
            self.mechanism.park_for_load(None)
            self._ensure_link()

    def _leave_without_restore(self):
        if getattr(getattr(self.mechanism, "layout", None), "k1_purge_bucket", False):
            self._phase = Phase.RESTORE
            self.mechanism.leave_purge(None)
        discard = getattr(self.mechanism, "discard_saved_position", None)
        if discard is not None:
            discard()

    def _handoff(self, boundary, phase):
        self._ensure_link()
        if self.mechanism.handoff_ready(boundary) is not True:
            raise CfsError(f"CFS did not confirm the {boundary.name} handoff")
        self._phase = phase

    def _prepare_feed(self):
        self.driver.disable_preloading()
        self.driver.idle()
        self.clock.sleep(self.cal.stage_settle)
        self.driver.tighten(True)

    def _feed_to_arrival(self, gate):
        self._phase = Phase.FEED
        mask = slot_mask(gate)
        if self.driver.inlet_mask() & mask == 0:
            raise CfsError("CFS inlet did not detect filament in the requested gate")
        self._prepare_feed()
        wheel_origin = self.driver.wheel_position()
        self.clock.sleep(self.cal.stage_settle)
        self.driver.feed(gate, Feed.START)
        self.clock.sleep(self.cal.stage_settle)
        switch = self.mechanism.filament
        self._require_level(switch, False, "Filament before stage 4")
        arrival = switch.checkpoint()
        start = self.clock.now()
        # Between stages 4 and 6 the CFS serves stage-5 wheel samples, not normal status reads.
        self.driver.feed(gate, Feed.PREPARE, deadline=start + self.cal.feed_timeout)
        self._await_arrival(gate, arrival, start, wheel_origin)
        self._finish_feed(gate, arrival)
        return arrival

    def _finish_feed(self, gate, arrival):
        self.driver.feed(gate, Feed.CAPTURE)
        self._require_continued_presence(arrival)
        self.driver.buffer_state()
        if self.driver.connection_mask() != slot_mask(gate):
            raise CfsError("CFS did not confirm the requested feed slot")
        self._require_continued_presence(arrival)

    def _load(self, gate, purge, restore):
        arrival = self._feed_to_arrival(gate)
        if self.mechanism.motion_idle() is not True:
            raise CfsError("CFS motor idle state was not confirmed after stage 6")
        grip = self.mechanism.grip_checkpoint()
        self._handoff(Boundary.STAGE6_TO_CAPTURE, Phase.CAPTURE_FIRST)
        self._dispatch(Action.CAPTURE_FIRST, self.cal.capture_first)
        self._require_continued_presence(arrival)
        self._handoff(Boundary.STAGE6_TO_CAPTURE, Phase.CAPTURE_SECOND)
        self._dispatch(Action.CAPTURE_SECOND, self.cal.capture_second)
        self._require_continued_presence(arrival)
        if self.mechanism.grip_confirmed_after(grip) is not True:
            raise CfsError("Extruder grip lacked fresh wheel or buffer evidence")
        self._phase = Phase.FEED
        self.driver.enable_print(gate)
        self.driver.tighten(False)
        self.driver.verify_print(gate)
        self._require_continued_presence(arrival)
        if purge:
            self._phase = Phase.PRINT_HANDOFF
            self._dispatch(Action.PURGE)
            self._require_continued_presence(arrival)
        if restore:
            self._phase = Phase.RESTORE
            self._dispatch(Action.RESTORE)
            self._require_continued_presence(arrival)
        else:
            self._leave_without_restore()
            self._require_continued_presence(arrival)

    def _await_arrival(self, gate, baseline, start, wheel_origin):
        switch = self.mechanism.filament
        deadline = start + self.cal.feed_timeout
        last_progress = start
        minimum_progress = self.cal.wheel_progress_mm
        best_progress = 0.0
        while self.clock.now() < deadline:
            if best_progress >= minimum_progress and self._arrival_observed(switch, baseline, start):
                return
            wheel = self.driver.feed(gate, Feed.ADVANCE, deadline=deadline)
            progress = wheel_origin - wheel
            if progress <= best_progress - minimum_progress:
                raise CfsError("CFS stage 5 wheel moved in reverse")
            if progress >= best_progress + minimum_progress:
                best_progress = progress
                last_progress = self.clock.now()
            elif self.clock.now() - last_progress >= self.cal.wheel_stall_timeout:
                raise CfsError("CFS stage 5 wheel stalled")
            if self._arrival_observed(switch, baseline, start):
                if best_progress < minimum_progress:
                    raise CfsError("Filament arrived without forward wheel progress")
                return
            self.clock.sleep(min(self.cal.poll_interval, deadline - self.clock.now()))
        raise CfsError("No fresh filament arrival before the feed deadline")

    def _arrival_observed(self, switch, baseline, start):
        edges = switch.edges_after(baseline)
        if len(edges) == 1 and edges[0][1] is True and start <= edges[0][0] <= self.clock.now():
            self._require_level(switch, True, "Filament arrival")
            return True
        if edges or switch.level is not False:
            raise CfsError("Filament arrival was stale or lost during feed")
        return False

    def _require_continued_presence(self, arrival):
        switch = self.mechanism.filament
        self._require_level(switch, True, "Filament after arrival")
        if any(level is not True for _, level in switch.edges_after(arrival)):
            raise CfsError("Filament presence was lost after arrival")

    def _unload(self, gate):
        slot_mask(gate)
        self._require_level(self.mechanism.filament, True, "Filament before unload")
        self._require_level(self.mechanism.cutter, False, "Cutter before unload")
        self.driver.disable_preloading()
        self.driver.idle()
        self.clock.sleep(self.cal.stage_settle)
        self._park()
        self._cut()
        self._park_for_load()
        self._require_level(self.mechanism.cutter, False, "Cutter before retract START")
        self._require_level(self.mechanism.filament, True, "Filament before retract START")
        self._phase = Phase.RETRACT_START
        self.driver.retract(gate, Retract.START)
        self._require_level(self.mechanism.cutter, False, "Cutter after retract START")
        self._handoff(Boundary.RETRACT_START_TO_RELEASE, Phase.RELEASE)
        self._dispatch(Action.RELEASE, self.cal.release)
        self._require_level(self.mechanism.cutter, False, "Cutter before reel-back")
        self._phase = Phase.REEL
        self.driver.retract(gate, Retract.FINISH)
        self._verify_empty_path()
        self._require_level(self.mechanism.cutter, False, "Cutter after reel-back")

    def _cut(self):
        switch = self.mechanism.cutter
        self._require_level(switch, False, "Cutter before advance")
        baseline = switch.checkpoint()
        start = self.clock.now()
        trigger_deadline = start + self.cal.cutter_trigger_timeout
        self._phase = Phase.CUT_ADVANCE
        self._dispatch(Action.CUT_ADVANCE, deadline=trigger_deadline)
        end = self.clock.now()
        triggers = [
            when for when, level in switch.edges_after(baseline)
            if level is True and start <= when <= end
        ]
        if end > trigger_deadline or not triggers:
            raise CfsError("Cutter did not show a fresh full-depth trigger during advance")

        # A latched trigger is sufficient even if the contact bounced off before withdrawal.
        deadline = end + self.cal.cutter_release_timeout
        self._phase = Phase.CUT_WITHDRAW
        self._dispatch(Action.CUT_WITHDRAW, deadline=deadline)
        withdrawn_at = self.clock.now()
        while self.clock.now() < deadline:
            self._ensure_link()
            last_edge = switch.edges_after(baseline)[-1]
            if (switch.level is False and last_edge[1] is False
                    and triggers[-1] <= last_edge[0] <= self.clock.now()):
                stable_at = max(withdrawn_at, last_edge[0]) + self.cal.cutter_release_stable
                if self.clock.now() >= stable_at:
                    return
            self.clock.sleep(min(self.cal.poll_interval, deadline - self.clock.now()))
        raise CfsError("Cutter did not release stably after withdrawal")
