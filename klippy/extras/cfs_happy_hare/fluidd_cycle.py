# SPDX-License-Identifier: GPL-3.0-only
"""One native Fluidd button in an independently authorized slot 3 session."""

import json
from math import isfinite
from secrets import token_hex
import time

from .klippy_backend import KlippyToolhead
from .load_operator import AttendedLoad, PETG_TARGET
from .mmu_cycle import (EMPTY, LOAD, LOADED, UNLOAD, SupervisedCycle, _arrival_ok,
                        _full_prime, cycle_wheel)
from .protocol import CfsError
from .rewind_operator import AttendedSupervisor
from .roundtrip import Observation, _print_job_runout, _prompt, _reload, _source
from .slot3_rewind import QUIET_SECONDS, STOPPED_SPAN_MM
from .slot3_trial import FLUIDD_STEPS
from .unit import Path, Selection


CONFIRM = "CFS_FLUIDD_CONFIRM"
BUTTON_SECONDS = 90.
CONFIRM_SECONDS = 30.
CUT = ("released_before_cut", "full_depth", "released_after_cut")


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _quiet(window, wheel):
    return (all(_number(window[k]) for k in ("seconds", "span_mm", "wheel"))
            and window["seconds"] >= QUIET_SECONDS and 0 <= window["span_mm"] <= STOPPED_SPAN_MM
            and abs(window["wheel"] - wheel) <= STOPPED_SPAN_MM)


def prior_path(operation, record, layout):
    """Accept only the opposite completed operation, never a panel indication."""
    try:
        loading = operation == "FLUIDD_LOAD"
        state = _source(record, layout, history=True, present=not loading)
        if not 0 <= time.time() - state["recorded"] <= 1800.:
            raise CfsError("Expected a fresh slot 3 receipt")
        return path_wheel(operation, state["mmu"])
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError) as error:
        raise CfsError("Malformed slot 3 receipt") from error


def path_wheel(operation, mmu):
    """Validate the same evidence in the operator helper and inside Klippy."""
    try:
        loading = operation == "FLUIDD_LOAD"
        levels = mmu["cfs_sensor_levels"]
        if not (operation in FLUIDD_STEPS and mmu["motion_locked"] is True and mmu["cfs_serial_open"] is False
                and mmu["ttg_map"] == [0, 1, 2, 3] and mmu["cfs_slot3_trial"] == "complete"
                and levels["cutter_pin"] is False and levels["toolhead_runout_pin"] is (not loading)):
            raise CfsError("Invalid recorded slot 3 state")
        load = mmu["cfs_load"]
        cycle = load["cycle"]
        if not loading and "operation" not in cycle:
            # The historic AFTER_PULL never issued an MMU command pair or
            # recorded the later OUTPUT prompt. Do not mix receipt formats.
            if ("continued" in cycle and (cycle["continued"] is not True or mmu["filament"] != "Unknown"
                    or any(k in cycle for k in ("commands", "after_arrival", "output_confirmed")))):
                raise CfsError("Inconsistent prior slot 3 continuation")
            if not _number(cycle["start_mm"]):
                raise CfsError("Invalid prior slot 3 pull")
            return cycle_wheel(mmu)
        wheel = cycle["final_wheel"]
        if not (mmu["tool"] == mmu["gate"] == 2 and "continued" not in cycle and "after_arrival" not in cycle
                and _number(cycle["completed_at"]) and 0 <= time.time() - cycle["completed_at"] <= 1800.
                and load["motion_attempted"] is True and cycle["stage"] == "complete"
                and cycle["cleared"] is True and _number(wheel)
                and _quiet(cycle["windows"]["final"], wheel)):
            raise CfsError("Incomplete or unverified Fluidd result")
        if loading:
            finish = cycle["finish_wheel"]
            valid = (mmu["filament"] == "Unloaded" and cycle["operation"] == "FLUIDD_UNLOAD"
                     and cycle["commands"] == [UNLOAD] and cycle["stop_confirmed"] is True
                     and not any(k in cycle for k in ("output_confirmed", "grip_anchor", "previous_commands"))
                     and load["arrival"] == load["grip"] == load["nozzle"] == {}
                     and all(_number(cycle[k]) for k in ("start_mm", "start_wheel", "finish_wheel", "finish_mm"))
                     and all(cycle[k] is True for k in CUT) and 1. <= cycle["start_mm"] <= 32.
                     and cycle["gear_release_mm"] == 12. and 950. <= cycle["finish_mm"] <= 1120.
                     and abs(finish - cycle["start_wheel"] - cycle["finish_mm"]) <= STOPPED_SPAN_MM
                     and _quiet(cycle["windows"]["FINISH"], finish) and abs(wheel-finish) <= STOPPED_SPAN_MM)
        else:
            valid = (mmu["filament"] == "Loaded" and cycle["operation"] == "FLUIDD_LOAD"
                     and cycle["commands"] == [LOAD] and cycle["output_confirmed"] is True
                     and not any(k in cycle for k in (*CUT, "stop_confirmed", "previous_commands", "start_mm", "finish_mm"))
                     and _arrival_ok(load["arrival"], cycle["grip_anchor"])
                     and _full_prime(load["grip"], load["nozzle"])
                     and abs(wheel - (cycle["grip_anchor"] - load["nozzle"]["forward_mm"])) <= .05)
        if valid:
            return wheel
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError) as error:
        raise CfsError("Malformed slot 3 receipt") from error
    raise CfsError("No verified starting path for this slot 3 action")


class FluiddOperation(AttendedLoad):
    """The local client stays connected through the button, motion and witness.

    Fluidd sends bare G-code indistinguishable from a macro. The prompt ID
    correlates clicks only. It is public and never substitutes for local proof.
    """

    def __init__(self, host):
        super().__init__(host)
        self.phase = "checking"
        self.challenge = None
        self.invalidated = False

    def _cold(self):
        host = self.host
        self._guard()
        sd = host.printer.lookup_object("virtual_sdcard", None)
        if (not host.is_enabled or host.panel.other_dialog or host.hardware.motion_transport is not None
                or (sd is not None and (sd.current_file is not None or sd.is_active()))
                or self._status("idle_timeout")["state"] not in ("Idle", "Ready")
                or not 0 < self._status("extruder")["temperature"] <= 50.
                or host.gate_maps.gate_material[2].upper() != "PETG"
                or host.gate_maps.gate_temperature[2] != PETG_TARGET
                or tuple(self.head.get_position()) != self.origin
                or self.filament.level is not (not self.loading)
                or self.filament.edges_after(self.initial_edge)):
            raise CfsError("Slot 3 needs a stationary cold printer, unchanged PC14 and the 260 C PETG profile")

    def _reserve(self, request):
        host = self.host
        host._require_slot3_host_idle()
        op = self.operation = request.get_str("operation", "")
        self.loading = op == "FLUIDD_LOAD"
        self.line = LOAD if self.loading else UNLOAD
        self.verb = "LOAD" if self.loading else "UNLOAD"
        proof = request.get_str("proof", "")
        expected = "CLEAR_AT_CUTOFF" if self.loading else "LOADED_AT_CUTOFF"
        if (op not in FLUIDD_STEPS or request.get_str("confirmation", "") != expected
                or request.get_str("supervision", "") != "WATCHING_BOTH_STOPS"
                or not AttendedSupervisor._authorized(proof, op.lower())):
            raise CfsError("Missing local Fluidd supervision at both stops")
        self._cycle_client = request.get_client_connection()
        self._witness_proof = proof
        hw = host.hardware
        self.head, self.filament = hw.toolhead_adapter.toolhead, hw.toolhead_adapter.filament
        self.origin = tuple(self.head.get_position())
        self.initial_edge = self.filament.checkpoint()
        self._cold()
        record = request.get_str("record", "")
        self.starting_wheel = prior_path(op, record, hw.layout)
        receipt = json.loads(record)
        self.recorded = min(receipt["recorded"], receipt["mmu"]["cfs_load"]["cycle"].get(
            "completed_at", receipt["recorded"]))
        self.initial = EMPTY if self.loading else LOADED
        old = host._fluidd
        if old is None:
            if (host._slot3_trial.state != "unavailable" or host.panel.target != 2
                    or host.selection != Selection(Path.UNKNOWN)):
                raise CfsError("Select gate 2 on a fresh controller before arming slot 3")
        else:
            checkpoint = old.clear_checkpoint if self.loading else old.checkpoint
            if (host._slot3_trial.state != "complete" or old.operation == op
                    or host.selection != self.initial or checkpoint != self.initial_edge
                    or old.cycle != receipt["mmu"]["cfs_load"]["cycle"]):
                raise CfsError("The receipt no longer matches the previous Fluidd action")
        if self.loading:
            self.clear_checkpoint = self.initial_edge
            self.cycle.update(cleared=True, finish_wheel=self.starting_wheel)
        else:
            self.checkpoint = self.initial_edge
        self.cycle.update(operation=op, stage="checking")
        host._fluidd = self
        try:
            return host._offer_slot3_trial(op, self, deadline=self.clock.now() + 810.)
        except BaseException:
            host._fluidd = old
            raise

    def attend(self, request):
        try:
            with self.host.gcode.get_mutex():
                token = self._reserve(request)
            # No reactor pause between offer and consumption. The trial owns
            # the bus throughout, but button clicks need the G-code mutex.
            try:
                self.host._slot3_trial.run(self.operation, token)
            except BaseException:
                self.host.panel.counts["incomplete"] += 1
                raise
            self.host.panel.counts["loads" if self.loading else "unloads"] += 1
        except (CfsError, OSError, ImportError, self.host.gcode.error, KeyError, AttributeError,
                TypeError, ValueError, IndexError) as error:
            reason = str(error) if isinstance(error, CfsError) else "Check slot 3 supervision and printer state"
            request.send(dict(complete=False, reason=reason))
            return
        finally:
            self._witness_proof = self._cycle_client = None
        request.send(dict(complete=True))

    def path_unchanged(self):
        checkpoint = self.checkpoint if self.loading else self.clear_checkpoint
        if (self.host.cfs.state in ("stopped", "failed") or checkpoint is None
                or self.filament.level is not self.loading or self.filament.checkpoint() != checkpoint):
            self.invalidated = True
        return not self.invalidated

    def check_snapshot(self, reading):
        # A subsequent gate check can invalidate a completed action. It
        # cannot establish or restore a path on its own.
        if (not self.path_unchanged() or reading["hub_mask"] != (4 if self.loading else 0)
                or reading["inlet_mask"] != 15 or reading["buffer"] not in ((0,) if self.loading else (0, 2))
                or abs(reading["wheel"] - self.cycle["final_wheel"]) > (.05 if self.loading else STOPPED_SPAN_MM)):
            self.host.commit(Selection(Path.UNKNOWN))
            raise CfsError("Slot 3 changed after the supervised action. Check the path before continuing.")

    def ui_status(self):
        state = self.host._slot3_trial.state
        if state != "running":
            outcome = self.host.selection.path
            action = {Path.UNKNOWN: "Path unknown", Path.EMPTY: "Unloaded", Path.LOADED: "Loaded"}[outcome]
            return {"action": "Idle" if state == "complete" else "Unknown",
                    "cfs_fluidd": {"operation": self.operation, "phase": state, "message": action + " - locked"}}
        stage = self.cycle["stage"]
        action = {"button": "Click " + self.verb.title(), "confirm": "Confirm " + self.verb.title(),
                  "checking": "Checking path"}.get(self.phase)
        if not action:
            action = {"OUTPUT": "Witness purge", "FINISH": "Witness stop"}.get(stage, stage)
        message = "Slot 3 - " + action
        return {"action": "Idle" if self.phase == "button" else message,
                "cfs_fluidd": {"operation": self.operation, "phase": self.phase, "message": message}}

    def _waiting(self):
        self._active()
        self._cold()
        if (self.host.selection != self.initial or self.clock.now() >= self.expires
                or not 0 <= time.time() - self.recorded <= 1800.):
            raise CfsError("Expired or invalid slot 3 prompt")

    def dismiss(self):
        if self.challenge is not None and self.phase == "confirm":
            self.challenge = None
            self.phase = "cancelled"

    def _end_prompt(self):
        if self.challenge:
            self.challenge = None
            self.host.gcode.respond_info("action:prompt_end")

    def check_button_wait(self):
        try:
            self._waiting()
        except CfsError:
            self.phase = "cancelled"
            self._end_prompt()
            raise

    def button(self, gcmd):
        if self.phase not in ("button", "confirm"):
            raise CfsError("No slot 3 button is available")
        line = gcmd.get_commandline()
        if self.phase == "confirm" and line == self.cancel_line:
            self.phase = "cancelled"
            self._end_prompt()
            return
        self.check_button_wait()
        if self.phase == "button" and line == "MMU_" + self.verb and not gcmd.get_command_parameters():
            self.host.panel.close()
            self.phase = "confirm"
            self.expires = min(self.expires, self.clock.now() + CONFIRM_SECONDS)
            self.challenge = token_hex(16)
            self.start_line = f"{CONFIRM} ACTION={self.verb} ID={self.challenge}"
            self.cancel_line = f"{CONFIRM} ACTION=CANCEL ID={self.challenge}"
            detail = "Feed, grip and purge" if self.loading else "Cut, release and rewind"
            self.host.panel.begin(f"{self.verb.title()} slot 3 only?")
            for part in (f"text {detail} at 260 C. Stay at both stops. Keep hands clear.",
                         f"footer_button Cancel|{self.cancel_line}|secondary",
                         f"footer_button {self.verb.title()} slot 3|{self.start_line}|warning", "show"):
                self.host.gcode.respond_info("action:prompt_" + part)
            return
        if self.phase != "confirm" or line != self.start_line:
            raise CfsError("Expected the current slot 3 button or confirmation")
        self.phase = "confirmed"
        self._end_prompt()

    def run(self, op, deadline):
        adapter = KlippyToolhead(self.head, self.clock, self.host.hardware.layout, self.host.hardware.inputs,
                                 permit_motion=self._active, xy_speed=60., z_speed=10.)
        cycle = _ButtonCycle(self, adapter, deadline)
        try:
            with self.host.gcode.get_mutex():
                cycle.preflight()
                self.host.commit(self.initial)
                self.expires = self.clock.now() + BUTTON_SECONDS
                self.phase = "button"
                self.host.gcode.respond_info(
                    f"Slot 3 ready. Use {self.verb.title()} in Fluidd or KlipperScreen within 90 seconds.")
            while self.phase in ("button", "confirm"):
                self._waiting()
                self.clock.wait_until(min(self.expires, self.clock.now() + .1))
            if self.phase != "confirmed":
                raise CfsError("Fluidd slot 3 cancelled")
            with self.host.gcode.get_mutex():
                self._waiting()
                self.phase = "running"
                cycle.execute()
                self.host.gcode.respond_info(f"Slot 3 {self.verb.lower()} complete. Normal motion remains locked.")
        finally:
            self._end_prompt()


class _ButtonCycle(SupervisedCycle):
    """One registered HH command only. Preserve the paired cycle's hardware checks."""

    def _clear(self):
        owner = self.owner
        if (owner.clear_checkpoint is None or owner.filament.level is not False
                or owner.filament.edges_after(owner.clear_checkpoint)):
            raise CfsError("PC14 did not stay clear for slot 3")

    def _empty_window(self, name, wheel):
        self._clear()
        result = self._read_path(name, wheel, hub=0, buffers=(0, 2))
        self._clear()
        return result

    def preflight(self):
        owner = self.owner
        owner._cold()
        self.check_geometry()
        if owner.loading:
            self.baseline = self._empty_window("initial", owner.starting_wheel)
        else:
            self.baseline = self._read_loaded("initial", owner.starting_wheel, tolerance=.05)
        owner._cold()

    def execute(self):
        owner, host = self.owner, self.host
        self.check_geometry()
        with _print_job_runout(owner):
            host._dispatch_cycle_command(owner.line, self)
        owner._active()
        if self.report["commands"] != [owner.line]:
            raise CfsError("The slot 3 command did not complete")
        if owner.loading:
            if self.report["stage"] != "exited":
                raise CfsError("The purge bucket exit did not complete")
            _prompt(owner, Observation.OUTPUT, self.deadline)
            final = self._read_loaded("final", owner.nozzle["idle_wheel"])
            self.report.update(output_confirmed=True)
            selection = LOADED
        else:
            if host.selection != EMPTY or self.report.get("cleared") is not True:
                raise CfsError("The unloaded path was not verified")
            # No reload. Require the operator to witness clean take-up and
            # power-on silence before releasing the hopper.
            host.commit(Selection(Path.UNKNOWN))
            self._clear()
            _prompt(owner, Observation.FINISH, self.deadline)
            finish = self.report["finish_wheel"]
            self._empty_window("stopped", finish)
            owner.parked = None
            self.adapter.leave_purge(self.deadline)
            final = self._empty_window("final", finish)
            self.report.update(stop_confirmed=True)
            selection = EMPTY
        owner._active()
        self.report.update(stage="complete", final_wheel=final, completed_at=time.time())
        host.commit(selection)

    def load(self, tool, *, purge, restore):
        owner = self.owner
        if (not owner.loading or self.report["commands"] or self.host.selection != EMPTY
                or tool != 2 or self.host.ttg_map[2] != 2 or not purge or restore):
            raise CfsError("Expected one slot 3 load from the verified unloaded path")
        self.report["commands"].append(LOAD)
        self._empty_window("before_park", self.baseline)
        owner._cold()
        self.adapter.park_for_load(self.deadline)
        owner.parked = tuple(owner.head.get_position()[:3])
        self._clear()
        _reload(owner, self.adapter, self.deadline, check_boundary=self._boundary)
        self.verify_prime()
