# SPDX-License-Identifier: GPL-3.0-only
"""Dual-switch CFS FlowGuard. The stock box owns the refill motor."""

from contextlib import contextmanager
from math import isfinite

from .protocol import CfsError, slot_mask
from .slot3_rewind import MAX_SAMPLE_GAP, STOPPED_SPAN_MM


REFILL_LIMIT = 6
REFILL_SECONDS = 1.8
DRAW_LIMIT = 32.
RELEASE_LIMIT = 5.
BUFFER_NAMES = ("neutral", "compressed", "tension")


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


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
        msg = f"CFS FlowGuard {enabled} (stock bang-bang, native purge only), {info['phase']}"
        if info["buffer"] is not None:
            msg += (f", last slot {info['gate'] + 1}, {BUFFER_NAMES[info['buffer']]}, "
                    f"draw {info['draw_mm']:.2f} mm, refills {info['refills']}")
        if fg["trigger"]:
            msg += f", {fg['trigger']}: {fg['reason']}"
        return msg


class RefillWatch:
    """Count only refills with signed travel, compression and an end to forward travel."""

    stream = False

    def __init__(self, report, start_buffer=1, *, fresh_load=False, gate=2):
        self.report = report
        self.slot = gate + 1
        self.start_buffer = start_buffer
        self.fresh_load = fresh_load
        report.update(refill_count=0 if fresh_load else 1, refills=[], start_buffer=start_buffer)
        self.origin = self.peak = 0.
        # A late demand is charged to the completed draw, never added to E.
        self.last_e = -26 if start_buffer == 2 else 0
        self.hold = None
        self.released = start_buffer == 2
        self.waiting = start_buffer == 2
        self.tension_since = None
        self.phase = "starting"
        self.trigger = self.reason = ""
        self.level = self.max_clog = self.max_tangle = 0.
        self.buffer = self.last_time = self.wait_start = None
        self.high_e = self.draw = self.forward = 0.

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
        if e == 0 and self.start_buffer != 2 and (state != self.start_buffer or abs(delta) > STOPPED_SPAN_MM):
            self._trip("fault", "Unexpected movement or buffer change on entering PRINT")
        # The larger attended draw requires a measured initial refill.
        # Beyond 24 mm use single millimetres with a fresh neutral check.
        allowance = 26 if self.last_e == 0 and self.start_buffer == 0 else 28
        if self.start_buffer == 2 or self.fresh_load:
            allowance = DRAW_LIMIT
        if draw > allowance:
            self._trip("fault", f"Slot {self.slot} exceeded the {allowance:g} mm draw limit before refill")
        if delta > 35 or delta - draw > 25 or wheel < self.peak - .25:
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
        if not self.released or delta > draw + 5.:
            self._trip("fault", "Refill without prior buffer release or demand")
        if state != 1:
            if self.hold is not None:
                self._trip("fault", "Compression lost during refill observation")
            return False
        self.phase = "settling"
        self._level(0.)
        if self.hold is None:
            self.hold = now, wheel, e
            return False
        # The wheel backed off 0.065 mm after the observed burst. Reject
        # continued forward drive. Require a separate full dwell in IDLE.
        if wheel > self.hold[1] + STOPPED_SPAN_MM:
            self._trip("fault", "CFS continued to advance into compression")
        if now - self.hold[0] < .5:
            return False
        # During continuous extrusion, keep all draw since the compression
        # edge for the *next* cycle. The stepped purge holds E stationary.
        edge_e = self.hold[2]
        if e - edge_e > RELEASE_LIMIT:
            self._trip("clog", f"Slot {self.slot} compression did not release. Possible clog or slip")
        if abs(delta - (edge_e - self.last_e)) > 5. or (not self.stream and self.report["refill_count"] >= REFILL_LIMIT):
            self._trip("fault", "Unexpected refill distance or too many refills")
        if self.last_e < 0 and not 24. <= delta <= 28.:
            self._trip("fault", "Initial refill did not match the prior 26 mm draw")
        self.report["refill_count"] += 1
        if not self.stream:
            self.report["refills"].append(dict(e=e, forward_mm=delta, peak_mm=self.peak - self.origin))
        self.origin, self.last_e, self.hold, self.released = wheel, edge_e, None, False
        self.waiting = False
        self.phase = "compressed"
        self.wait_start = None
        self.tension_since = None
        self.draw = e - edge_e
        return True


class PrintStream(RefillWatch):
    """Offline continuous-print observer. No timer, serial port or G-code entry.

    The caller supplies one coherent set of verified CFS observations. Only
    the simulator currently owns a print stream. Historical stepper position
    estimates extruder demand, never actual movement of the filament.
    """

    stream = True

    def __init__(self, gate, inlets, toolhead, mcu, arrival):
        super().__init__({}, start_buffer=0, fresh_load=True, gate=gate)
        self.mask = slot_mask(gate)
        if type(inlets) is not int or not 0 <= inlets <= 15 or not inlets & self.mask or arrival.level is not True:
            raise CfsError("Missing CFS print source or arrival")
        self.inlets, self.head, self.mcu, self.arrival = inlets, toolhead, mcu, arrival
        self.edge = arrival.checkpoint()
        self.extruder = toolhead.get_extruder()
        self.stepper = getattr(self.extruder, "extruder_stepper", None)
        if self.stepper is None:
            raise CfsError("Missing extruder stepper history")
        self.queue = self.extruder.get_trapq()
        self.print_time = self.e0 = self.wheel0 = None

    def sample(self, now, *, started, mode, hub, inlets, buffer, wheel):
        if self.trigger:
            raise CfsError(self.reason)
        if (not all(map(_finite, (now, started, wheel)))
                or not 0 <= now - started <= MAX_SAMPLE_GAP
                or self.last_time is not None and started < self.last_time):
            self._trip("fault", "Stale or invalid CFS print sample")
        if (any(type(x) is not int for x in (mode, hub, inlets))
                or mode != 2 or hub != self.mask or inlets != self.inlets
                or self.arrival.level is not True or self.arrival.edges_after(self.edge)):
            self._trip("fault", "CFS print route or switch history changed")
        if (self.head.get_extruder() is not self.extruder or self.stepper is None
                or self.extruder.extruder_stepper is not self.stepper or self.queue is None
                or self.extruder.get_trapq() is not self.queue or self.stepper.stepper.get_trapq() is not self.queue):
            self._trip("fault", "Extruder or motion queue changed")
        stamp = self.mcu.estimated_print_time(now)
        if (not _finite(stamp) or self.print_time is not None
                and not 0 < stamp - self.print_time <= MAX_SAMPLE_GAP):
            self._trip("fault", "Missing or stale MCU print history")
        e = self.extruder.find_past_position(stamp)
        if not _finite(e):
            self._trip("fault", "Missing historical extrusion position")
        if self.print_time is None:
            self.e0, self.wheel0 = e, wheel
        self.print_time = stamp
        self.observe(dict(t=now, e=e-self.e0, buffer=buffer, forward_mm=self.wheel0-wheel))
