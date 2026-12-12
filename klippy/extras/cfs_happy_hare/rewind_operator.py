# SPDX-License-Identifier: GPL-3.0-only
"""Stage-specific operator acknowledgements on Klippy's local API."""

from dataclasses import dataclass
import json
from math import isfinite
import os
from pathlib import Path
from secrets import compare_digest, token_hex
import stat
import time

from .driver import WireProfile
from .protocol import CfsError
from .read_first import REPLY_TIMEOUT
from .rewind_check import verify_parked
from .slot3_rewind import AttendedRewind
from .unit import Path as FilamentPath, Selection


def _previous_start(record):
    """Accept a recent snapshot of a stopped, successful START interrupted before FINISH."""
    if record == "":
        return None
    entry = json.loads(record)
    status = entry["status"]["mmu"]
    measurements = status["cfs_rewind"]
    before, start = measurements["baseline"], measurements["start"]
    if not (0 <= time.time() - entry["recorded"] <= 1800
            and status["cfs_slot3_trial"] == "failed" and status["motion_locked"] is True
            and status["cfs_serial_open"] is False and status["filament"] == "Unknown"
            and status["reason_for_pause"] == "The PC14 rewind transition was missing, stale or reversed"
            and set(measurements) == {"baseline", "start"} and start["status"] == 0
            and before["pc14"] is True and start["pc14"] is True
            and before["inlet"] == start["inlet"] and before["hub"] == start["hub"] == 4
            and before["buffer"] == 0 and start["buffer"] == 2 and isfinite(start["wheel"])
            and 0 < start["wheel_delta"] == start["wheel"] - before["wheel"]):
        raise CfsError("Ineligible prior START record")
    if "settled_after_buffer_contact" in entry:
        # A witnessed manual buffer movement invalidated the first window.
        # Require a separately recorded, stationary, still-retracted position
        # and an exact match on the new exclusive session. Keep both records.
        settled = entry["settled_after_buffer_contact"]
        if not (settled["pc14_present"] is True and settled["hub_mask"] == start["hub"]
                and settled["inlet_mask"] == start["inlet"] and settled["buffer"] == start["buffer"]
                and settled["wheel_span"] == 0 and before["wheel"] < settled["wheel"] <= start["wheel"]):
            raise CfsError("Inconsistent path after manual buffer contact")
        return {"wheel": settled["wheel"], "inlet": settled["inlet_mask"]}
    return start


class AttendedSupervisor:
    """Only a local host operator can offer a single PC14-only rewind."""

    def __init__(self, host):
        self.host = host
        self.proof = None
        self.observations = {}

    def prepare(self, request):
        proof = request.get_str("proof")
        try:
            self.host._require_slot3_host_idle()
            if (self.host._slot3_trial.state != "unavailable" or not self.safe_to_continue()
                    or self.host.hardware.toolhead_adapter.filament.level is not True
                    or not self._authorized(proof)):
                raise CfsError("Attended rewind unavailable")
            clock = self.host.hardware.clock
            deadline = clock.now() + 420.
            # No feed is allowed on the REWIND wire. No extruder calibration
            # or machine-controlled cutoff is supplied by this supervisor.
            profile = WireProfile(REPLY_TIMEOUT, AttendedRewind.finish_timeout, (0, 0, 0, 0, 0))
            prior = _previous_start(request.get_str("start_record", ""))
            setup = AttendedRewind(self.arrival_only_verified, self.confirm_stop, self.observations, prior)
            permit = self.host._offer_hardware_slot3_trial(
                "REWIND", profile, None, self, rewind=setup, deadline=deadline)
        except (CfsError, OSError, ValueError, TypeError, KeyError, OverflowError):
            request.send({"accepted": False})
            return
        self.proof = proof
        self.deadline = deadline
        request.send({"accepted": True, "permit": permit})

    def verify(self, request):
        """Read-only CFS verification. This method cannot issue a permit."""
        host, trial = self.host, self.host._slot3_trial
        try:
            with host.gcode.get_mutex():
                host._require_slot3_host_idle()
                if (trial.state != "unavailable" or not self.safe_to_continue()
                        or request.get_str("observation") != "STOPPED"
                        or not self._authorized(request.get_str("proof"))):
                    raise CfsError("Verification unavailable")
                entry = json.loads(request.get_str("finish_record"))
                state = entry["status"]["mmu"]
                if not (0 <= time.time() - entry["recorded"] <= 1800
                        and state["motion_locked"] is True and state["cfs_serial_open"] is False
                        and state["cfs_slot3_trial"] == "failed" and state["filament"] == "Unknown"
                        and state["ttg_map"] == list(host.ttg_map) and state["ttg_map"].count(2) == 1
                        and state["reason_for_pause"] in (
                            "FINISH needs fresh reverse travel followed by a stationary wheel",
                            "The wheel changed while waiting for operator confirmation",
                            "The rewind wheel did not stay within its stationary band")):
                    raise CfsError("Expected a recent parked wheel verification fault")
                observations = state["cfs_rewind"]
                verified = verify_parked(host.hardware, host.hardware.toolhead_adapter.filament, observations)
                host._require_slot3_host_idle()
                if trial.state != "unavailable" or not self.safe_to_continue():
                    raise CfsError("Lost idle state while verifying rewind")
                self.observations.update(verified=verified)
                trial.state = "reconciled"
                host.commit(Selection(FilamentPath.EMPTY, state["ttg_map"].index(2), 2))
        except (CfsError, OSError, ValueError, TypeError, KeyError, OverflowError):
            request.send({"accepted": False})
            return
        request.send({"accepted": True})

    @staticmethod
    def _authorized(proof, operation="rewind"):
        # The SSH-side helper creates this private, short-lived capability.
        # Webhooks or console commands by themselves cannot grant a permit.
        if len(proof) != 64 or not proof.isascii():
            return False
        if operation not in ("rewind", "arrival", "grip", "nozzle", "continue", "prime", "roundtrip", "after_pull",
                             "mmu_cycle", "after_arrival", "fluidd_load", "fluidd_unload"):
            return False
        path = Path.home() / (".cfs-hh-attended-" + operation)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and 0 <= time.time() - info.st_mtime <= 10.
                    and compare_digest(os.read(fd, 65), proof.encode()))
        finally:
            os.close(fd)

    def arrival_only_verified(self):
        return self.proof is not None

    def loaded_path_verified(self):
        return False

    def safe_to_continue(self):
        host = self.host
        now = host.hardware.clock.now()

        def status(name):
            obj = host.printer.lookup_object(name, None)
            return obj.get_status(now) if obj is not None else {}

        cutter = host.cfs_inputs.get("cutter_pin")
        steppers = status("stepper_enable").get("steppers")
        return (host._motion is None and not host.pause_resume.is_paused
                and host.cfs.state not in ("stopped", "reading", "failed")
                and status("print_stats").get("state") == "standby"
                and status("idle_timeout").get("state") in ("Idle", "Ready")
                and all(status(name).get("target") == 0 for name in ("extruder", "heater_bed"))
                and bool(steppers) and not any(steppers.values())
                and (cutter is None or cutter.level is False))

    def confirm_stop(self, stage):
        trial = self.host._slot3_trial
        clock = self.host.hardware.clock
        return self.host._rewind_operator.wait(
            stage, min(self.deadline, clock.now() + 120.),
            lambda: trial.state == "running" and self.safe_to_continue(), proof=self.proof)


@dataclass
class _StopRequest:
    stage: str
    challenge: str
    deadline: float
    proof: str | None = None
    answer: str | None = None


def _positive(stage):
    return {"FREE_END": "RECOVER", "FINISH_ONLY": "CONTINUE", "OUTPUT": "PURGED"}.get(stage, "STOPPED")


class RewindOperator:
    def __init__(self, clock):
        self.clock = clock
        self._request = None

    def register(self, webhooks):
        webhooks.register_endpoint("cfs_rewind/stop_prompt", self._get_prompt)
        webhooks.register_endpoint("cfs_rewind/confirm_stop", self._confirm)

    def wait(self, stage, deadline, active, *, proof=None):
        if self._request is not None or not active() or deadline <= self.clock.now():
            return False
        request = _StopRequest("BASELINE" if stage is None else stage.name, token_hex(16), deadline, proof)
        self._request = request
        try:
            while self._request is request and active() and self.clock.now() < deadline:
                if request.answer is not None:
                    return request.answer == _positive(request.stage)
                self.clock.wait_until(min(deadline, self.clock.now() + 0.1))
            return False
        finally:
            if self._request is request:
                self._request = None

    def cancel(self):
        self._request = None

    def _get_prompt(self, request):
        prompt = self._request
        if prompt is None or prompt.answer is not None or self.clock.now() >= prompt.deadline:
            request.send({"pending": False})
        else:
            request.send({"pending": True, "stage": prompt.stage, "challenge": prompt.challenge,
                          "seconds_remaining": prompt.deadline - self.clock.now()})

    def _confirm(self, request):
        stage = request.get_str("stage")
        challenge = request.get_str("challenge")
        answer = request.get_str("answer")
        prompt = self._request
        if prompt is not None and prompt.proof is not None:
            supplied = request.get_str("proof")
            if not supplied.isascii() or not compare_digest(supplied, prompt.proof):
                request.send({"accepted": False})
                return
        positive = _positive(stage)
        if (prompt is None or prompt.answer is not None or self.clock.now() >= prompt.deadline
                or (stage, challenge) != (prompt.stage, prompt.challenge) or answer not in (positive, "ABORT")):
            request.send({"accepted": False})
            return
        prompt.answer = answer
        request.send({"accepted": True})
