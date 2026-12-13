# SPDX-License-Identifier: GPL-3.0-only
"""Dual-switch CFS FlowGuard. The stock box owns the refill motor."""

from contextlib import contextmanager
from math import isfinite

from .protocol import CfsError, slot_mask
from .slot3_rewind import ENCODER_DISTANCE_SLOP_MM, MAX_SAMPLE_GAP, STOPPED_SPAN_MM


REFILL_LIMIT = 6
REFILL_SECONDS = 1.8
DRAW_LIMIT = 32.
RELEASE_LIMIT = 5.
COMPRESSED_RECOIL_MM = 10.
REFILL_DISTANCE_TOLERANCE_MM = RELEASE_LIMIT + ENCODER_DISTANCE_SLOP_MM
BUFFER_NAMES = ("neutral", "compressed", "tension")


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


def initial_refill_matches(draw, forward):
    return (_finite(draw) and 0 < draw <= DRAW_LIMIT and _finite(forward)
            and forward >= 1. and abs(forward - draw) <= 4. + ENCODER_DISTANCE_SLOP_MM)


class FlowGuard:
    """Happy Hare status for one stock PRINT interval. No bus or actuator."""

    def __init__(self, enabled=False):
        self.enabled = enabled
        self.watch = None
        self.active = False

    @contextmanager
    def monitor(self, watch):
        self.begin(watch)
        try:
            yield
        except BaseException as error:
            self.end(error)
            raise
        else:
            self.end()

    def begin(self, watch):
        if watch is None:
            raise CfsError("CFS FlowGuard requires a bounded refill watch")
        if self.active or (self.watch and self.watch.trigger):
            raise CfsError("FlowGuard already active or faulted")
        if self.enabled:
            self.watch = watch
            self.active = True

    def end(self, error=None):
        if self.active and error is not None and not self.watch.trigger:
            # An interrupted observation cannot diagnose a mechanical cause.
            self.watch.fault("fault", str(error))
        self.active = False

    def configure(self, enabled):
        if self.active or (self.watch and self.watch.trigger):
            raise CfsError("FlowGuard already active or faulted")
        if enabled != self.enabled:
            self.watch = None
            self.enabled = enabled

    def status(self):
        w = self.watch
        meter = dict(enabled=self.enabled, active=self.active, trigger="", reason="",
                     level=0., max_clog=0., max_tangle=0.)
        detail = dict(phase="inactive", gate=None, draw_mm=None, forward_mm=None,
                      sample_time=None, buffer=None, refills=0)
        if w:
            meter.update(trigger=w.trigger, reason=w.reason, level=w.level if self.active or w.trigger else 0.,
                         max_clog=w.max_clog, max_tangle=w.max_tangle)
            detail.update(phase="fault" if w.trigger else w.phase if self.active else "inactive",
                          gate=w.slot - 1, draw_mm=w.draw, forward_mm=w.forward,
                          sample_time=w.last_time, buffer=w.buffer, refills=w.report["refill_count"])
        # Stock HH interprets a non-null sync_feedback_enabled as permission
        # to request gear relief. This external drive has no gear stepper.
        return dict(flowguard=meter, cfs_flowguard=detail, sync_feedback_enabled=None,
                    sync_feedback_flow_rate=None, encoder=None, clog_detection_enabled=int(self.enabled))

    def describe(self):
        s = self.status()
        fg, info = s["flowguard"], s["cfs_flowguard"]
        enabled = "enabled" if self.enabled else "disabled"
        source = "SD print" if self.watch and self.watch.stream else "purge"
        msg = f"CFS FlowGuard {enabled} (stock bang-bang, {source}), {info['phase']}"
        if info["buffer"] is not None:
            msg += (f", last slot {info['gate'] + 1}, {BUFFER_NAMES[info['buffer']]}, "
                    f"draw {info['draw_mm']:.2f} mm, refills {info['refills']}")
        if fg["trigger"]:
            msg += f", {fg['trigger']}: {fg['reason']}"
        return msg


class RefillWatch:
    """Count only refills with signed travel, compression and an end to forward travel."""

    stream = False

    def __init__(self, report, start_buffer=1, *, fresh_load=False, gate=2, neutral_settle=False,
                 initial_draw=26., encoder_slop_mm=0.):
        self.report = report
        self.slot = gate + 1
        self.start_buffer = start_buffer
        self.fresh_load = fresh_load
        self.neutral_settle = neutral_settle
        self.encoder_slop_mm = encoder_slop_mm
        self.relaxed = False
        report.update(refill_count=0 if fresh_load else 1, refills=[], start_buffer=start_buffer)
        self.origin = self.peak = 0.
        # A late demand is charged to the completed draw, never added to E.
        if start_buffer == 2 and not (_finite(initial_draw) and 0 < initial_draw <= DRAW_LIMIT):
            raise CfsError("Invalid grip draw before the initial CFS refill")
        self.last_e = -initial_draw if start_buffer == 2 else 0
        self.hold = None
        self.released = start_buffer == 2
        self.waiting = start_buffer == 2
        self.tension_since = None
        self.phase = "starting"
        self.trigger = self.reason = ""
        self.level = self.max_clog = self.max_tangle = 0.
        self.buffer = self.last_time = self.wait_start = None
        self.high_e = self.draw = self.forward = 0.
        self.start_e = 0.

    def _level(self, value):
        self.level = max(-1., min(1., value))
        self.max_tangle = min(self.max_tangle, self.level)
        self.max_clog = max(self.max_clog, self.level)

    def fault(self, trigger, reason):
        if not self.trigger:
            self.trigger, self.reason = trigger, reason
            self._level({"clog": 1., "tangle": -1.}.get(trigger, 0.))

    def _trip(self, trigger, reason):
        self.fault(trigger, reason)
        raise CfsError(self.reason)

    def _timeout(self):
        if (self.tension_since is not None and self.last_time - self.tension_since >= REFILL_SECONDS - MAX_SAMPLE_GAP
                and self.peak - self.origin < 1. and self.forward - self.origin < 1. and self.hold is None):
            self._trip("tangle", f"Slot {self.slot} refill failed after tension. Possible tangle or starvation")
        self._trip("fault", f"No qualifying slot {self.slot} refill within the observation window")

    def next_step(self, e):
        return 1 if (self.start_buffer == 2 or self.fresh_load) and e - self.last_e >= 24 else 2

    def observe(self, sample, *, window_start=None):
        if self.trigger:
            raise CfsError(self.reason)
        e, wheel = sample["e"], sample["forward_mm"]
        state, now = sample["buffer"], sample["t"]
        if (type(state) is not int or state not in (0, 1, 2)
                or not all(map(_finite, (now, wheel, e)))):
            self._trip("fault", "Invalid CFS flow observation")
        if self.last_time is not None and (
                now <= self.last_time or self.stream and now - self.last_time > MAX_SAMPLE_GAP):
            self._trip("fault", "Stale CFS flow observation")
        if self.stream and self.last_time is None and (e != 0 or wheel != 0):
            self._trip("fault", "Missing CFS stream origin")
        # Retraction and re-prime to the old high point consume no new buffer.
        if not self.stream and e < self.high_e:
            self._trip("fault", "Extrusion reversed during purge")
        self.high_e = e = max(e, self.high_e)
        self.buffer, self.last_time, self.forward = state, now, wheel
        draw, delta = e - self.last_e, wheel - self.origin
        self.draw = draw
        if state != 2:
            self.tension_since = None
        elif self.tension_since is None:
            self.tension_since = now
        if (e == self.start_e and self.start_buffer != 2
                and (state != self.start_buffer or abs(delta) > STOPPED_SPAN_MM + self.encoder_slop_mm)):
            self._trip("fault", "Unexpected movement or buffer change on entering PRINT")
        # The larger attended draw requires a measured initial refill.
        # Beyond 24 mm use single millimetres with a fresh neutral check.
        allowance = 26 if self.last_e == 0 and self.start_buffer == 0 else 28
        if self.start_buffer == 2 or self.fresh_load:
            allowance = DRAW_LIMIT
        if draw > allowance:
            self._trip("fault", f"Slot {self.slot} exceeded the {allowance:g} mm draw limit before refill")
        minimum = self.peak - .25
        if not self.stream:
            if self.hold is not None and state == 1 and e == self.hold[2]:
                minimum = self.peak - COMPRESSED_RECOIL_MM
            elif self.hold is None and not self.waiting:
                # Keep the confirmed refill peak as the global limit. Use
                # its settled endpoint for the next draw and burst.
                minimum = max(self.peak - COMPRESSED_RECOIL_MM, self.origin - .25)
        if delta > 35. + ENCODER_DISTANCE_SLOP_MM or delta - draw > 25. + ENCODER_DISTANCE_SLOP_MM or wheel < minimum:
            self._trip("fault", f"Unexpected slot {self.slot} wheel travel during refill")
        self.peak = max(wheel, self.peak)
        if window_start is not None and now - window_start >= REFILL_SECONDS:
            self._timeout()
        if state != 1:
            self.released = True
        if state == 2 or delta >= 1. or draw >= allowance:
            self.waiting = True
        if self.waiting:
            if self.wait_start is None:
                self.wait_start = now if window_start is None else window_start
            age = now - self.wait_start
            if age >= REFILL_SECONDS:
                self._timeout()
            self.phase = "refill"
            self._level(-(now - self.tension_since) / REFILL_SECONDS if self.tension_since is not None else 0.)
        else:
            self.phase = "compressed" if state == 1 else "drawing"
            self._level(draw / RELEASE_LIMIT if state == 1 else 0.)
        if delta < 1. and self.hold is None:
            if state == 1 and self.released:
                self._trip("fault", "Unexpected compression without measured replenishment")
            if state == 1 and delta > STOPPED_SPAN_MM:
                self._trip("fault", "CFS continued to advance into compression")
            if state == 1 and draw > RELEASE_LIMIT:
                self._trip("clog", f"Slot {self.slot} compression did not release. Possible clog or slip")
            return not self.waiting
        if not self.released or delta > draw + REFILL_DISTANCE_TOLERANCE_MM:
            self._trip("fault", "Refill without prior buffer release or demand")
        if state != 1:
            if self.hold is None:
                return False
            if not (self.neutral_settle and state == 0 and e == self.hold[2]):
                self._trip("fault", "Compression lost during refill observation")
            self.relaxed = True
        elif self.relaxed:
            self._trip("fault", "Compression returned during neutral refill settling")
        self.phase = "settling"
        self._level(0.)
        if self.hold is None:
            self.hold = now, wheel, e
            return False
        # Compression can ease back after the drive stops. Any advance
        # beyond its recorded edge still trips before counting the refill.
        if wheel > self.hold[1] + STOPPED_SPAN_MM:
            self._trip("fault", "CFS continued to advance into compression")
        # In a stream the switch may have been read at any point in the
        # transaction. Count only time between complete observations.
        observed_until = window_start if self.stream and window_start is not None else now
        if observed_until - self.hold[0] < .5:
            return False
        # During continuous extrusion, keep all draw since the compression
        # edge for the *next* cycle. The stepped purge holds E stationary.
        edge_e = self.hold[2]
        if e - edge_e > RELEASE_LIMIT:
            self._trip("clog", f"Slot {self.slot} compression did not release. Possible clog or slip")
        if (abs(delta - (edge_e - self.last_e)) > REFILL_DISTANCE_TOLERANCE_MM
                or (not self.stream and self.report["refill_count"] >= REFILL_LIMIT)):
            self._trip("fault", "Unexpected refill distance or too many refills")
        if self.start_buffer == 2 and self.last_e < 0 and not initial_refill_matches(-self.last_e, delta):
            self._trip("fault", f"Initial refill did not match the {(-self.last_e):g} mm grip draw")
        self.report["refill_count"] += 1
        if not self.stream:
            self.report["refills"].append(dict(e=e, forward_mm=delta, peak_mm=self.peak - self.origin))
        self.origin, self.last_e, self.hold, self.released = wheel, edge_e, None, False
        self.relaxed = False
        self.waiting = False
        self.phase = "compressed"
        self.wait_start = None
        self.tension_since = None
        self.draw = e - edge_e
        return True


class PrintStream(RefillWatch):
    """Observe one coherent sample at a time from the owning print monitor.

    Historical stepper position estimates demand, never actual filament travel.
    """

    stream = True

    def __init__(self, gate, inlets, toolhead, mcu, arrival, *, initial_draw=0.):
        super().__init__({}, start_buffer=0, fresh_load=True, gate=gate)
        # A neutral switch does not mean a full buffer. The caller must carry
        # all E since the last verified purge refill into the first draw.
        if not _finite(initial_draw) or not 0 <= initial_draw < DRAW_LIMIT:
            raise CfsError("Invalid CFS draw at print handoff")
        self.initial_draw = self.draw = initial_draw
        self.last_e = -initial_draw
        self.mask = slot_mask(gate)
        if type(inlets) is not int or not 0 <= inlets <= 15 or not inlets & self.mask or arrival.level is not True:
            raise CfsError("Missing CFS print source or arrival")
        self.inlets, self.head, self.mcu, self.arrival = inlets, toolhead, mcu, arrival
        self.edge = arrival.checkpoint()
        self.extruder = toolhead.get_extruder()
        self.stepper = getattr(self.extruder, "extruder_stepper", None)
        self.motor = getattr(self.stepper, "stepper", None)
        if self.motor is None:
            raise CfsError("Missing extruder stepper history")
        self.queue = self.extruder.get_trapq()
        self.print_time = self.clock_offset = self.e0 = self.wheel0 = None
        self.started = self.compressed_min = self.net_e = None

    def sample(self, now, *, started, mode, hub, inlets, buffer, wheel):
        if self.trigger:
            raise CfsError(self.reason)
        # Compare full observation intervals. Close completion times alone
        # can hide a stale reading early in the preceding transaction.
        if (type(buffer) is not int or buffer not in (0, 1, 2)
                or not all(map(_finite, (now, started, wheel)))
                or not 0 <= now - started <= MAX_SAMPLE_GAP
                or self.started is not None and (started <= self.started or started < self.last_time
                                                 or now - self.started > MAX_SAMPLE_GAP)):
            self._trip("fault", "Stale or invalid CFS print sample")
        try:
            stamp, e = self._history(now, mode, hub, inlets)
        except CfsError as error:
            self.fault("fault", str(error))
            raise
        except Exception as error:
            # A failed Klippy callback must also latch outside monitor().
            self.fault("fault", f"CFS print history unavailable: {error}")
            raise CfsError(self.reason) from error
        if self.print_time is None:
            self.e0, self.wheel0 = e, wheel
            self.clock_offset = stamp - now
        self.print_time, self.started = stamp, started
        e, forward = e - self.e0, self.wheel0 - wheel
        self.net_e = e
        self._balance(e, forward, buffer)
        self.observe(dict(t=now, e=e, buffer=buffer, forward_mm=forward), window_start=started)

    def _history(self, now, mode, hub, inlets):
        edges = self.arrival.edges_after(self.edge)
        if (any(type(x) is not int for x in (mode, hub, inlets))
                or mode != 2 or hub != self.mask or inlets != self.inlets
                or self.arrival.level is not True or edges is None or edges):
            raise CfsError("CFS print route or switch history changed")
        if (self.head.get_extruder() is not self.extruder or self.stepper.stepper is not self.motor
                or self.extruder.extruder_stepper is not self.stepper or self.queue is None
                or self.extruder.get_trapq() is not self.queue or self.motor.get_trapq() is not self.queue):
            raise CfsError("Extruder or motion queue changed")
        stamp = self.mcu.estimated_print_time(now)
        # A slowly advancing but stale estimate can pass every adjacent
        # timestamp check. Bound total skew from the stream's first poll.
        if (not _finite(stamp) or self.print_time is not None
                and (not 0 < stamp - self.print_time <= MAX_SAMPLE_GAP
                     or abs(stamp - now - self.clock_offset) > MAX_SAMPLE_GAP)):
            raise CfsError("Missing or stale MCU print history")
        e = self.extruder.find_past_position(stamp)
        if not _finite(e):
            raise CfsError("Missing historical extrusion position")
        return stamp, e

    def _balance(self, e, forward, state):
        # Only new high-water E consumes draw. Still check the instantaneous
        # position for surplus filament during a retract or a refill.
        high = max(self.high_e, e)
        if high - e > RELEASE_LIMIT or forward - (self.initial_draw + e) > REFILL_DISTANCE_TOLERANCE_MM:
            self._trip("fault", "Excessive retraction or CFS supply during print")
        pending = self.initial_draw + high - forward
        if pending > DRAW_LIMIT:
            self._trip("fault", f"CFS print exceeded the {DRAW_LIMIT:g} mm cumulative draw limit")
        if pending >= DRAW_LIMIT:
            self.waiting = True
        if state != 1:
            self.compressed_min = None
            return
        if self.compressed_min is not None:
            if forward > self.compressed_min + STOPPED_SPAN_MM:
                self._trip("fault", "CFS continued to advance into compression")
            self.compressed_min = min(self.compressed_min, forward)
        else:
            self.compressed_min = forward
        if self.hold is not None or forward - self.origin >= 1.:
            # Compare every compression edge to the original baseline too.
            # Per-burst tolerance cannot accumulate as extra draw or slack.
            edge_e = self.hold[2] if self.hold is not None else high
            if abs(self.initial_draw + edge_e - forward) > REFILL_DISTANCE_TOLERANCE_MM:
                self._trip("fault", "Cumulative CFS refill imbalance")
            if high - edge_e > RELEASE_LIMIT:
                self._trip("clog", f"Slot {self.slot} compression did not release. Possible clog or slip")
