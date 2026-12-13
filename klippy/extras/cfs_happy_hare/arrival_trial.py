# SPDX-License-Identifier: GPL-3.0-only
"""Single-gate serial executor and the isolated slot 3 observation."""

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite

from .driver import Command, Driver, Feed
from .protocol import CfsError, Frame, LinkError, Session, slot_mask
from .read_first import ADDRESS, INITIAL_QUIET, ONLINE, VERSION, ReadSerial, open_serial
from .unit import ExternalCfsUnit, Path, Selection


_READS = frozenset(frame.encode() for frame in (
    ONLINE, VERSION,
    Frame(ADDRESS, 0xFF, Command.FILAMENT_SENSORS, b"\x00"),
    Frame(ADDRESS, 0xFF, Command.FILAMENT_SENSORS, b"\x01"),
    Frame(ADDRESS, 0xFF, Command.BUFFER_STATE),
    Frame(ADDRESS, 0xFF, Command.MEASURING_WHEEL, b"\x01"),
))
_SETUP = frozenset(Frame(ADDRESS, 0xFF, command, data).encode() for command, data in (
    (Command.PRELOADING, b"\x0f\x00"),
    (Command.BOX_MODE, b"\x00\x01"),
    (Command.TIGHTEN, b"\x01"),
))
_NEXT_STAGE = {None: (Feed.START,), Feed.START: (Feed.PREPARE,),
               Feed.PREPARE: (Feed.ADVANCE,), Feed.ADVANCE: (Feed.ADVANCE, Feed.CAPTURE)}
_STAGE6_MAX_POLL_AGE = 0.25
_WHEEL_DWELL = 1.0
_WHEEL_POLL_INTERVAL = 0.1
_WHEEL_MAX_SAMPLE_GAP = 0.35
_REBOUND_QUIET_SECONDS = 0.5
_REBOUND_MAX_MM = 0.05
# Native slot 3 PETG moved back 0.2666 mm between the first two wheel
# replies, then a further 0.0292 mm. Only separate that first step when
# both samples are early and the compressed strand never advances again.
_FIRST_RECOIL_MM = .27
_TOTAL_RECOIL_MM = .30
_FIRST_RECOIL_SECONDS = .25


def _require_interlock(interlock):
    if interlock() is not True:
        raise CfsError("The supervised trial interlock is unavailable")


@dataclass(frozen=True)
class SettlingLimits:
    stationary_band_mm: float
    max_arrival_seconds: float
    max_travel_mm: float
    rebound_seconds: float = 0.

    def __post_init__(self):
        if (not all(isfinite(value) for value in (self.stationary_band_mm, self.max_arrival_seconds,
                                                  self.max_travel_mm))
                or not 0 <= self.stationary_band_mm < self.max_travel_mm
                or self.max_arrival_seconds <= _WHEEL_DWELL):
            raise ValueError("Settling needs a finite travel cap above the stationary band "
                             "and an arrival deadline longer than the dwell")
        if (not 0 <= self.rebound_seconds <= 1.5
                or (self.rebound_seconds and (self.stationary_band_mm > .003
                    or self.max_arrival_seconds > 2.5 or self.max_travel_mm > 24.1))):
            raise ValueError("Passive rebound checks require the bounded slot 3 arrival profile")


class _ArrivalTrace:
    def __init__(self, clock):
        self.clock = clock
        self.events = []
        self.deadline = None
        self.motion_attempted = False

    def record(self, event, *, at=None, **details):
        sample = {"event": event, "time": self.clock.now() if at is None else at, **details}
        self.events.append(sample)
        return sample


class _TrialDriver(Driver):
    def __init__(self, session, profile, trace):
        super().__init__(session, profile)
        self.trace = trace

    def _request(self, command, data=b"", *, motor=False, deadline=None):
        if self.trace.deadline is not None:
            deadline = min(deadline, self.trace.deadline) if deadline is not None else self.trace.deadline
        result = super()._request(command, data, motor=motor, deadline=deadline)
        if command == Command.FEED and data[1] == Feed.CAPTURE:
            self.trace.record("stage6_reply", raw=result.hex(), valid=not result)
            if result:
                raise CfsError("Invalid stage-6 reply payload")
        if command == Command.FEED and data[1] == Feed.ADVANCE:
            self._wheel_reply("stage5_reply", result)
        if command == Command.MEASURING_WHEEL and self.trace.deadline is not None:
            self._wheel_reply("wheel_reply", result)
        return result

    def _wheel_reply(self, event, result):
        sample = self.trace.record(event, raw=result.hex())
        sample["position_mm"] = self._decode_wheel(result)


class _TrialSerial(ReadSerial):
    epoch = 0  # Each observation owns a new Session and never reconnects.

    def __init__(self, path, clock, interlock, opener, *, allow_motion=True, trace=None, allow_setup=True, gate=2):
        mask = slot_mask(gate)
        self._slot = gate + 1
        self._stages = {Frame(ADDRESS, 0xFF, Command.FEED, bytes((mask, stage, 0))).encode(): stage
                        for stage in (Feed.START, Feed.PREPARE, Feed.ADVANCE, Feed.CAPTURE)}
        self._interlock = interlock
        self._allow_motion = allow_motion
        # Box-wide setup is only part of the original slot 3 observation.
        self._allow_setup = allow_setup and gate == 2
        self._trace = trace
        self._stage = None
        self._last_poll = None
        self._setup = set()
        super().__init__(path, clock, opener)

    def write(self, data):
        _require_interlock(self._interlock)
        trace = self._trace
        if trace is not None and trace.deadline is not None and self.clock.now() >= trace.deadline:
            raise LinkError(f"Slot {self._slot} settling deadline elapsed before serial dispatch")
        if data in _READS and self._stage not in (Feed.PREPARE, Feed.ADVANCE):
            pass
        elif (self._allow_motion and self._allow_setup and data in _SETUP
              and self._stage is None and data not in self._setup):
            self._setup.add(data)
            if trace is not None:
                trace.motion_attempted = True
        elif self._allow_motion and data in self._stages:
            stage = self._stages[data]
            self._advance(stage)
            if trace is not None:
                trace.motion_attempted = True
                if stage == Feed.CAPTURE:
                    trace.record("stage6_write")
        else:
            raise LinkError(f"Frame is outside the supervised slot {self._slot} sequence")
        if self.port is None or self.port.write(data) != len(data):
            raise LinkError(f"Closed adapter or partial slot {self._slot} write")

    def _advance(self, stage):
        if stage not in _NEXT_STAGE.get(self._stage, ()):
            raise LinkError(f"Repeated or out-of-order slot {self._slot} feed stage")
        now = self.clock.now()
        if stage == Feed.CAPTURE and now - self._last_poll >= _STAGE6_MAX_POLL_AGE:
            raise LinkError("Stage 6 is too late after the last active feed poll")
        if stage == Feed.ADVANCE:
            self._last_poll = now
        self._stage = stage


class _ObservationState:
    def __init__(self):
        self.selection = Selection(Path.UNKNOWN)

    def commit(self, selection):
        if selection != Selection(Path.EMPTY):
            raise CfsError("The observation cannot select a loaded tool")
        self.selection = selection

    def pause_unknown(self, _reason):
        self.selection = Selection(Path.UNKNOWN)


def _steady_wheel(driver, clock, band):
    position = driver.wheel_position()
    low = high = position
    previous = clock.now()
    deadline = previous + _WHEEL_DWELL
    while True:
        clock.sleep(min(_WHEEL_POLL_INTERVAL, max(0, deadline - clock.now())))
        value = driver.wheel_position()
        sampled = clock.now()
        if sampled - previous > _WHEEL_MAX_SAMPLE_GAP:
            raise CfsError("Gap in CFS wheel observations")
        low, high = min(low, value), max(high, value)
        if high - low > band:
            raise CfsError("Filament is moving before the observation")
        if sampled >= deadline:
            return position
        previous = sampled


class _EncoderArrivalUnit(ExternalCfsUnit):
    """Only the isolated observation uses filament evidence instead of rotor idle."""

    # The load operator can bound decreasing absolute encoder readings
    # from its pre-feed baseline. The isolated observation has neither.
    pre_edge_minimum = None
    capture_minimum = None
    encoder_slop_mm = 0.

    def _verify_empty_path(self):
        self._verify_clear_filament_path()

    def _observe_arrival(self, gate):
        super()._observe_arrival(gate)
        return self.settling_report

    def _finish_feed(self, gate, arrival):
        mask = slot_mask(gate)
        trace, limits = self.driver.trace, self.settling_limits
        edge = self._check_pc14(arrival, record_arrival=True)
        last_stage5 = [sample for sample in trace.events if sample["event"] == "stage5_reply"]
        # Once forward progress and a fresh PC14 are confirmed, finish the
        # active feed promptly. Trace quality must not delay that handoff.
        deadline = arrival_deadline = edge + limits.max_arrival_seconds
        previous = last_stage5[-1]["time"]
        trace.deadline = min(deadline, previous + _WHEEL_MAX_SAMPLE_GAP)
        self.driver.feed(gate, Feed.CAPTURE)
        before_edge = [index for index, sample in enumerate(last_stage5) if sample["time"] <= edge]
        if not before_edge:
            raise CfsError("No stage-5 wheel sample at or before PC14 arrival")
        observations = last_stage5[before_edge[-1]:]
        origin = observations[0]["position_mm"]
        # PC14 can arrive during the last stage 5 exchange. Check that
        # sample too, after the prompt stage 6 handoff and before any dwell.
        if self.pre_edge_minimum is not None and origin <= self.pre_edge_minimum:
            raise CfsError("PC14 edge too late for the permitted rewind travel")
        low = high = origin
        reverse = 0.0
        for sample in observations[1:]:
            value = sample["position_mm"]
            low, high = min(low, value), max(high, value)
            reverse = max(reverse, value - low)
        if high - low >= limits.max_travel_mm + self.encoder_slop_mm:
            raise CfsError(f"Slot {gate + 1} wheel reached the arrival travel cap before stage 6")
        if self.capture_minimum is not None and low < self.capture_minimum:
            raise CfsError(f"Slot {gate + 1} capture exceeded the measured peak travel limit")

        # The driver rejects any invalid CAPTURE reply. The transport is now
        # read-only. A longer dwell must never extend CAPTURE or allow a retry.
        window = deque()
        compressed = True
        rebound_anchor = None
        early_recoil = 0.
        previous_wheel = None
        readings = 0
        while True:
            wheel = self.driver.wheel_position()
            sampled = trace.events[-1]["time"]
            if sampled >= trace.deadline:
                raise CfsError("Gap in CFS wheel observations during settling")
            readings += 1
            if (self.capture_minimum is not None and gate == 2 and readings == 2 and compressed
                    and reverse == 0. and sampled - edge <= _FIRST_RECOIL_SECONDS
                    and _REBOUND_MAX_MM < wheel - previous_wheel <= _FIRST_RECOIL_MM + self.encoder_slop_mm):
                early_recoil = wheel - previous_wheel
                if self.encoder_slop_mm:
                    window.clear()
            if early_recoil:
                if wheel < previous_wheel:
                    raise CfsError("Renewed advance after slot 3 capture recoil")
                if wheel - low > _TOTAL_RECOIL_MM + self.encoder_slop_mm or wheel - low - early_recoil > _REBOUND_MAX_MM:
                    raise CfsError("Excessive recoil after slot 3 capture")
            previous_wheel = wheel
            low, high = min(low, wheel), max(high, wheel)
            reverse = max(reverse, wheel - low)
            if self.capture_minimum is not None and low < self.capture_minimum:
                raise CfsError(f"Slot {gate + 1} capture exceeded the measured peak travel limit")
            if high - low >= limits.max_travel_mm + self.encoder_slop_mm:
                raise CfsError(f"Slot {gate + 1} wheel reached the arrival travel cap after stage 6")
            if rebound_anchor is not None:
                # Forward feed decreases the reading. Bound cumulative changes
                # from admission, not just adjacent sample differences.
                if rebound_peak - wheel > limits.stationary_band_mm:
                    raise CfsError(f"Renewed advance during passive slot {gate + 1} rebound")
                rebound_peak = max(rebound_peak, wheel)
                if reverse - early_recoil > _REBOUND_MAX_MM or wheel - rebound_anchor > limits.stationary_band_mm:
                    raise CfsError(f"Excessive recoil during passive slot {gate + 1} rebound")
            trace.deadline = min(deadline, sampled + _WHEEL_MAX_SAMPLE_GAP)
            self._check_pc14(arrival)
            hub_mask = self.driver.connection_mask()
            trace.record("hub_mask", value=hub_mask)
            if hub_mask != mask:
                raise CfsError(f"Slot {gate + 1} hub presence was lost or another slot appeared after stage 6")
            buffer_state = self.driver.buffer_state()
            trace.record("buffer_state", value=buffer_state)
            compressed = compressed and buffer_state == 1
            if (rebound_anchor is not None or early_recoil) and not compressed:
                raise CfsError(f"Compression lost during passive slot {gate + 1} rebound")
            self._check_pc14(arrival)
            if self.clock.now() >= trace.deadline:
                raise CfsError(f"Slot {gate + 1} settling deadline elapsed before confirmation")

            window.append((sampled, wheel))
            while True:
                positions = [position for _, position in window]
                span = max(positions) - min(positions)
                # A prompt reverse settle can use the native encoder
                # allowance once hub, compression and the fresh PC14
                # edge have all been checked. Ordinary advance stays strict.
                band = limits.stationary_band_mm + (self.encoder_slop_mm if early_recoil else 0.)
                if span <= band:
                    break
                window.popleft()
            stable_since = window[0][0]
            if sampled - stable_since >= _WHEEL_DWELL:
                self.settling_report = {
                    "stage6_completed": True, "pc14": "present", "hub_mask": f"0x{mask:02x}",
                    "buffer_state": buffer_state, "wheel": wheel, "hub_idle_confirmed": False,
                    "wheel_settled_seconds": sampled - stable_since, "settled_span_mm": span,
                    "stable_since_seconds_from_pc14": stable_since - edge,
                    "max_forward_mm_from_last_pre_edge_sample": origin - low,
                    "max_reverse_excursion_mm": reverse,
                    "wheel_span_mm": high - low,
                }
                if rebound_anchor is not None:
                    self.settling_report["rebound_seconds"] = max(0., self.clock.now() - arrival_deadline)
                if early_recoil:
                    self.settling_report["capture_recoil_mm"] = early_recoil
                return
            # Allow for one gap to the next wheel reply and a second for
            # its hub/buffer replies. Decide on a complete poll before those
            # reads could straddle the original deadline. Neither gap grows.
            if (limits.rebound_seconds and rebound_anchor is None and compressed
                    and sampled + 2 * _WHEEL_MAX_SAMPLE_GAP >= arrival_deadline
                    and sampled - stable_since >= _REBOUND_QUIET_SECONDS
                    and reverse - early_recoil <= _REBOUND_MAX_MM):
                rebound_anchor, rebound_peak = wheel, max(positions)
                deadline = arrival_deadline + limits.rebound_seconds
                trace.deadline = min(deadline, sampled + _WHEEL_MAX_SAMPLE_GAP)
                trace.record("passive_rebound", wheel=wheel, quiet_seconds=sampled-stable_since)
            self.clock.wait_until(min(trace.deadline, sampled + _WHEEL_POLL_INTERVAL))
            if self.clock.now() >= deadline:
                raise CfsError(f"Slot {gate + 1} filament did not settle before the PC14 deadline")

    def _check_pc14(self, arrival, *, record_arrival=False):
        switch = self.mechanism.filament
        level = switch.level
        edges = switch.edges_after(arrival)
        for at, state in edges[0 if record_arrival else 1:]:
            self.driver.trace.record("pc14_edge", at=at, present=state)
        if level is not True or len(edges) != 1 or edges[0][1] is not True:
            raise CfsError("Filament presence was lost after arrival")
        return edges[0][0]


class Slot3ArrivalTrial:
    """Caller supplies actual PC14, idle and clearance evidence, and an operator interlock."""

    def __init__(self, path, identity, clock, profile, calibration, mechanism,
                 interlock, *, encoder_only=False, settling_limits=None, opener=open_serial):
        self._path = path
        self._clock = clock
        self._interlock = interlock
        self._opener = opener
        self._encoder_only = encoder_only
        self._used = False
        self._mechanism = mechanism
        self._state = _ObservationState()
        self._session = Session(clock, ADDRESS, *identity)
        self._trace = _ArrivalTrace(clock)
        self._settling_limits = settling_limits
        self._driver = _TrialDriver(self._session, profile, self._trace)
        unit_type = _EncoderArrivalUnit if encoder_only else ExternalCfsUnit
        self._unit = unit_type(self._driver, mechanism, self._state, calibration)
        if encoder_only:
            self._unit.settling_limits = settling_limits

    @property
    def trace(self):
        return sorted(self._trace.events, key=lambda sample: sample["time"])

    @property
    def motion_attempted(self):
        return self._trace.motion_attempted

    def run(self):
        if self._encoder_only and self._settling_limits is None:
            raise CfsError("Explicit settling limits are required before an encoder-only run")
        with self._prepare(allow_motion=True):
            result = self._unit.observe_slot3_arrival()
            return result if self._encoder_only else None

    def check_encoder_preflight(self):
        """Use a read-only adapter and consume this instance before any powered run."""
        if not self._encoder_only:
            raise CfsError("The read-only encoder preflight requires the encoder-only profile")
        with self._prepare(allow_motion=False) as wheel:
            return wheel

    @contextmanager
    def _prepare(self, *, allow_motion):
        if self._used:
            raise CfsError("The slot 3 observation has already been attempted")
        self._used = True
        _require_interlock(self._interlock)
        if not self._encoder_only and self._mechanism.motion_idle() is not True:
            raise CfsError("Independent CFS motor idle was not confirmed")
        if self._mechanism.filament.level is not False:
            raise CfsError("PC14 is not clear and available")
        transport = _TrialSerial(self._path, self._clock, self._interlock, self._opener,
                                 allow_motion=allow_motion, trace=self._trace)
        try:
            if transport.read_until(self._clock.now() + INITIAL_QUIET) is not None:
                raise LinkError("The CFS bus was not quiet before the observation")
            self._unit.reconnect(transport)
            self._unit.confirm_empty()
            if self._driver.buffer_state() != 0:
                raise CfsError("The buffer is not neutral before the observation")
            if self._encoder_only:
                if self._driver.inlet_mask() & 0x04 == 0:
                    raise CfsError("Slot 3 inlet is empty")
                start = self._mechanism.filament.checkpoint()
                band = self._settling_limits.stationary_band_mm if self._settling_limits else 0.0
                wheel = _steady_wheel(self._driver, self._clock, band)
                if (self._mechanism.filament.edges_after(start) or not self._mechanism.shared_path_clear()
                        or self._driver.connection_mask() != 0 or self._driver.buffer_state() != 0):
                    raise CfsError("Filament path changed during encoder preflight")
            else:
                wheel = self._driver.wheel_position()
                self._clock.sleep(0.2)
                if self._driver.wheel_position() != wheel:
                    raise CfsError("Filament is moving before the observation")
            yield wheel
        finally:
            try:
                transport.close()
            finally:
                self._unit.disconnect()
