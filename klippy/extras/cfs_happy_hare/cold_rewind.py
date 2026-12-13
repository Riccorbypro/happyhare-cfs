# SPDX-License-Identifier: GPL-3.0-only
"""Cold, supervised return from an interrupted manual feed. No toolhead actions."""

from math import isfinite
from secrets import token_hex

from .arrival_trial import _steady_wheel
from .driver import Retract, WireProfile
from .load_operator import PROFILE, _CAPTURE_PEAK_MM
from .nozzle_trial import NozzleDriver
from .protocol import CfsError, slot_mask
from .read_first import REPLY_TIMEOUT
from .roundtrip import _connected, _print_job_runout, _route, _settle, _UnloadSerial
from .slot3_rewind import ENCODER_DISTANCE_SLOP_MM, STOPPED_SPAN_MM
from .unit import Path, Selection


class ColdRewind:
    """Each operation returns to the G-code loop before the next user decision."""

    operation = "cold_rewind"
    destination = None
    encoder_slop_mm = ENCODER_DISTANCE_SLOP_MM

    @classmethod
    def from_failure(cls, native, move, error):
        # Only a complete arrival sequence whose *observation* expired.
        # No lost ACK, cancellation, gear step, warmup or print can qualify.
        gate = move.gate
        if (gate is None or not move.feed or move.loaded or move.interrupted or move.cycle["stage"] != "feed"
                or move.result or move.capture or move.grip or move.nozzle or move.heating or move.cutting
                or move.operation not in ("load", "change") or move.clear_checkpoint is None
                or str(error) not in (f"Slot {gate+1} filament did not settle before the PC14 deadline",
                                      f"Slot {gate+1} settling deadline elapsed before confirmation")):
            return None
        try:
            trace = [e for e in move.trace.events if e["event"] != "passive_rebound"]
            events = [e["event"] for e in trace]
            i = events.index("pc14_edge")
            tail = trace[i+3:]
            if (i < 4 or events[:3] != ["baseline", "start_reply", "prepare_reply"]
                    or events[3:i] != ["stage5_reply"]*(i-3)
                    or events[i:i+3] != ["pc14_edge", "stage6_write", "stage6_reply"]
                    or not trace[i+2]["valid"] or len(tail) < 6
                    or events[i+3:] != ["wheel_reply", "hub_mask", "buffer_state"]*(len(tail)//3)
                    or not all(e["value"] == slot_mask(gate) for e in tail[1::3])
                    or not all(e["value"] == 1 for e in tail[2::3])
                    or move.filament.level is not True or move.stationary() != move.feed_station
                    or tuple(move.filament.edges_after(move.clear_checkpoint)) != ((trace[i]["time"], True),)):
                return None
            points = [e["position_mm"] for e in tail[::3]]
            travel = trace[0]["wheel"] - points[-1]
            capture_cap = _CAPTURE_PEAK_MM + cls.encoder_slop_mm
            if (not 950. <= travel <= capture_cap or trace[0]["wheel"] - min(points) > capture_cap
                    or max(points) - min(points) > .5):
                return None
            evidence = dict(gate=gate, tool=move.destination, travel=travel, wheel=points[-1],
                            inlets=move.expected_inlets, buffer=1, checkpoint=move.filament.checkpoint())
            return cls(native, evidence)
        except (CfsError, ValueError, KeyError, IndexError):
            return None

    def __init__(self, native, evidence, *, pulled=False):
        self.native, self.host = native, native.host
        self.arrival = evidence
        self.gate = evidence["gate"]
        self.mask = slot_mask(self.gate)
        self.expected_inlets = evidence["inlets"]
        self.filament = self.host.cfs_inputs["toolhead_runout_pin"]
        self.clock = self.host.hardware.clock
        self.head = self.host.printer.lookup_object("toolhead")
        self.station = self._station()
        self.mapping = tuple(self.host.ttg_map)
        self.created = self.clock.now()
        self.stage = "START"
        self.ticket = self.started = self.pull = None
        self.edge = evidence["checkpoint"]
        self.interrupted = False
        self.cycle = {"stage": "checking"}
        self.observations = {}
        self.imported_pull = pulled
        if pulled:
            self.stage = "FINISH"
            self.reference = self.pull = evidence["wheel"]
            self.buffer = evidence["buffer"]
            self.observations["START"] = {"reverse_mm": evidence["reverse_mm"]}

    def _status(self, name):
        obj = self.host.printer.lookup_object(name, None)
        if obj is None:
            raise CfsError(f"Missing {name} for cold rewind")
        return obj.get_status(self.clock.now())

    def _station(self):
        printed, estimated, empty = self.head.check_busy(self.clock.now())
        position = tuple(self.head.get_position())
        if not empty or not printed < estimated or len(position) != 4 or not all(map(isfinite, position)):
            raise CfsError("Cold rewind requires a stationary printer")
        return printed, position

    def _guard(self):
        h, n = self.host, self.native
        sd = h.printer.lookup_object("virtual_sdcard", None)
        bypass = h.cfs_inputs.get("bypass_runout_pin")
        key = h.hardware.legacy_inputs.get("toolhead_runout_pin")
        hot = self._status("extruder")
        if (n.cold is not self or not n.failed or self.interrupted or self.clock.now() - self.created > 1800.
                or h.printer.is_shutdown() or not h.is_enabled or h.panel.other_dialog
                or h.print_job or h.flowguard.active or h._motion or h.hardware.motion_transport
                or not h.pause_resume.is_paused or not h.pause_resume.pause_command_sent or h.pause_resume.sd_paused
                or h.psm.print_state != "pause_locked" or self._station() != self.station
                or self._status("print_stats")["state"] != "standby"
                or self._status("idle_timeout")["state"] not in ("Ready", "Idle")
                or (sd and (sd.current_file is not None or sd.is_active()))
                or self._status("heater_bed")["target"] or hot["target"] or not 0 < hot["temperature"] <= 50.
                or h.cfs.state not in ("unread", "matched") or h.cfs_inputs["cutter_pin"].level is not False
                or (bypass and bypass.level is not False)
                or (key and (not self._status(key)["enabled"] or self._status(key)["check_on_print_start"]))
                or self.gate not in n.gates or tuple(h.ttg_map) != self.mapping
                or self.mapping[self.arrival["tool"]] != self.gate or not self.expected_inlets & self.mask):
            raise CfsError("Cold rewind lost the original paused, cold, stationary path")
        edges = tuple(self.filament.edges_after(self.arrival["checkpoint"]))
        if self.imported_pull:
            if self.filament.level is not False or edges:
                raise CfsError("The cleared arrival switch changed after the recovered START")
            return
        if (self.filament.level is not (not edges)
                or (edges and (self.started is None or len(edges) != 1 or edges[0][1] is not False
                               or not self.started <= edges[0][0] <= self.clock.now()))):
            raise CfsError("The arrival switch changed outside the cold rewind")

    def _active(self):
        if self.native.current is not self or self.clock.now() >= self.deadline:
            raise CfsError("Cold rewind interrupted or expired")
        self._guard()
        return True

    def prompt(self):
        h = self.host
        h.panel._require_idle(check=True, diagnostic=True)
        self._guard()
        if self.filament.checkpoint() != self.edge:
            raise CfsError("The arrival switch changed while waiting for confirmation")
        text, label = {
            "START": ("Confirm an untouched, ungripped tip, seated tube, quiet CFS and free spool. "
                      "Stay at the cutoff. Cut power for binding, grinding, slack, wrong spool or drive over 7 seconds.",
                      "At cutoff, short pull"),
            "FINISH": ("Did the short pull stop cleanly? Stay at the cutoff. Cut power for binding, "
                       "grinding, loose loops, wrong spool or drive over 30 seconds.", "Quiet, finish rewind"),
            "VERIFY": ("Confirm the spool took up cleanly and stopped on its own. "
                       "Confirm the tube is empty and nozzle clear for your next load.", "Quiet, verify empty"),
        }[self.stage]
        h.panel.begin(f"Cold rewind of CFS slot {self.gate+1}")
        self.ticket = token_hex(8)
        self.expires = self.clock.now() + 120.
        cmd = f"MMU_UNLOAD RECOVERY_GATE={self.gate} CONFIRM={self.stage} TICKET={self.ticket}"
        for part in ("text " + text, "footer_button Cancel|RESPOND TYPE=command MSG=action:prompt_end|secondary",
                     f"footer_button {label}|{cmd}|primary", "show"):
            h.gcode.respond_info("action:prompt_" + part)

    def confirm(self, gcmd):
        h, n = self.host, self.native
        if (not self.ticket or gcmd.get("RECOVERY_GATE") != str(self.gate)
                or gcmd.get("TICKET") != self.ticket or gcmd.get("CONFIRM") != self.stage
                or self.clock.now() >= self.expires):
            raise CfsError("No matching confirmation. Open Unload for the current cold rewind step")
        self.ticket = None
        h.gcode.respond_info("action:prompt_end")
        h.panel._require_idle(check=True, diagnostic=True)
        self._guard()
        if self.filament.checkpoint() != self.edge:
            raise CfsError("The arrival switch changed during operator confirmation")
        # Never hold the script mutex while waiting for a dialog answer.
        self.cycle["stage"] = "checking"
        n.current = self
        self.deadline = self.clock.now() + 55.
        h.panel.clear()
        try:
            with _print_job_runout(self):
                self._exchange()
            self._active()
        except BaseException as error:
            h.pause_unknown(str(error))
            if isinstance(error, (OSError, ImportError)):
                raise CfsError("Cold rewind link failed. No automatic retry") from error
            raise
        finally:
            n.current = None
        if self.stage == "DONE":
            # Only the original manual fault can reach here. No RESUME,
            # position restoration, homing or print continuation.
            h.pause_resume.cmd_CLEAR_PAUSE(gcmd)
            h.psm.set_read_only_print_state("ready")
            n.cold = None
            n.failed = False
            n.anchor = self.edge, self.reference, self.station[1][3]
            h.commit(Selection(Path.EMPTY, self.arrival["tool"], self.gate), keep_snapshot=True)
            h.panel.counts["unloads"] += 1
            h.gcode.respond_info("Cold rewind verified empty. No print resumed.")
        else:
            self.prompt()

    def _exchange(self):
        band = STOPPED_SPAN_MM + self.encoder_slop_mm
        hub = 0 if self.stage == "VERIFY" else self.mask
        buffers = (self.arrival["buffer"],) if self.stage == "START" else (self.buffer,)
        link = _UnloadSerial(self)
        with _connected(self, link) as session:
            driver = NozzleDriver(session, WireProfile(REPLY_TIMEOUT, 30., PROFILE.feed_args))
            _route(self, driver, hub, buffers)
            wheel = _steady_wheel(driver, self.clock, band)
            _route(self, driver, hub, buffers)
            if self.stage == "START":
                if not -band <= wheel-self.arrival["wheel"] <= .05 + self.encoder_slop_mm:
                    raise CfsError("Wheel changed since arrival")
                link.armed = True
                driver.idle()
                self.clock.sleep(.3)
                _route(self, driver, hub, buffers)
                self._stroke(driver, link, wheel, Retract.START)
            elif abs(wheel-self.reference) > band:
                raise CfsError("Filament moved between cold rewind observations")
            elif self.stage == "FINISH":
                self._stroke(driver, link, wheel, Retract.FINISH)
            else:
                self.reference = wheel
                self.stage = "DONE"
            self.edge = self.filament.checkpoint()
            self._active()
        self.host.panel.publish(dict(inlet_mask=self.expected_inlets, hub_mask=0 if self.stage in ("VERIFY", "DONE")
                                     else self.mask, buffer=self.buffer, wheel=self.reference))

    def _stroke(self, driver, link, origin, stroke):
        start = stroke == Retract.START
        self.cycle["stage"] = "pull" if start else "reel"
        if (self.filament.checkpoint() != self.edge
                or abs(driver.wheel_position() - origin) > STOPPED_SPAN_MM + self.encoder_slop_mm):
            raise CfsError("The filament path changed before retract")
        self._active()
        sent = self.clock.now()
        if start:
            self.started = sent
        link.armed = True
        if driver.retract(self.gate, stroke, deadline=sent+(7. if start else 30.)):
            raise CfsError("Unexpected CFS retract reply")
        self.observations[stroke.name] = {"seconds": self.clock.now()-sent}
        hub = self.mask if start else 0
        self.reference = _settle(self, driver, hub, (0, 2), pull_from=origin if start else None,
                                 allow_clear_tip=start and self.arrival.get("settled_travel_fault") is True)
        self.buffer = _route(self, driver, hub, (0, 2))
        self.observations[stroke.name]["reverse_mm"] = self.reference-origin
        if start:
            self.pull = self.reference
            self.stage = "FINISH"
        else:
            if (not 950. <= self.reference-origin <= 1120. + self.encoder_slop_mm
                    or self.filament.level is not False):
                raise CfsError("Rewind did not verify travel and a fresh toolhead clear")
            self.stage = "VERIFY"
