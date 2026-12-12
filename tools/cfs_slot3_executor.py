#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Local operator entry point for the isolated slot 3 arrival observation."""

import argparse
import json
from pathlib import Path
import stat
import sys
import time

from cfs_buffer_map import assert_released, query
from klippy.extras.cfs_happy_hare.arrival_trial import SettlingLimits, Slot3ArrivalTrial
from klippy.extras.cfs_happy_hare.driver import WireProfile
from klippy.extras.cfs_happy_hare.protocol import CfsError
from klippy.extras.cfs_happy_hare.unit import Calibration, Extrusion


WITNESS = "gcode_button cfs_hub_idle_witness"
WATCH = "cfs_pc14_watch"
TRIAL_INPUTS = "cfs_pc14_watch/inputs"
INPUT_TIMEOUT = 0.10
PROFILE = WireProfile(0.35, 6.0, (0, 0, 0, 0, 0))
CALIBRATION = Calibration(
    feed_timeout=18.0, poll_interval=0.07, wheel_stall_timeout=0.35, wheel_progress_mm=0.5,
    cutter_trigger_timeout=0.2, cutter_release_timeout=0.2, cutter_release_stable=0.05,
    capture_first=Extrusion(1.0, 1.0), capture_second=Extrusion(1.0, 1.0),
    release=Extrusion(-1.0, 1.0), stage_settle=0.07,
)


class Clock:
    now = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    @staticmethod
    def wait_until(deadline):
        time.sleep(max(0, deadline - time.monotonic()))


class LiveInputs:
    def __init__(self, socket):
        self.socket = socket
        self.objects = query(socket, "objects/list")["objects"]
        self.filament = self

    def _read(self, objects):
        return query(self.socket, "objects/query", {"objects": objects})["status"]

    def _watch(self):
        state = query(self.socket, TRIAL_INPUTS, timeout=INPUT_TIMEOUT)[WATCH]
        if state["available"] is not True:
            raise CfsError("The live PC14 edge recorder is unavailable")
        return state

    @property
    def level(self):
        return self._watch()["level"]

    def checkpoint(self):
        return self._watch()["edge_count"]

    def edges_after(self, checkpoint):
        state = self._watch()
        first = state["edge_count"] - len(state["edges"])
        if not first <= checkpoint <= state["edge_count"]:
            raise CfsError("The live PC14 edge history was lost or restarted")
        return tuple(tuple(edge) for edge in state["edges"][checkpoint - first:])

    def motion_idle(self):
        if WITNESS not in self.objects:
            return False
        return self._read({WITNESS: ["state"]})[WITNESS]["state"] == "PRESSED"

    def shared_path_clear(self):
        # The trial also checks the hub sensor bank. Its operator has checked the PTFE path.
        return self.level is False

    def interlock(self):
        if any(name.casefold().startswith(("afc", "temperature_sensor cfs")) for name in self.objects):
            raise CfsError("AFC is active")
        state = query(self.socket, TRIAL_INPUTS, timeout=INPUT_TIMEOUT)
        if (state["webhooks"]["state"] != "ready" or state["print_stats"]["state"] != "standby"
                or state["virtual_sdcard"] != {"is_active": False, "file_path": None}
                or state["mmu"] != {"motion_locked": True, "cfs_serial_open": False, "cfs_read_state": "matched"}
                or any(state["stepper_enable"]["steppers"].values()) or any(state["motion_report"].values())
                or any(state[heater]["target"] for heater in ("extruder", "heater_bed"))
                or state["gcode_button Cutter"]["state"] != "RELEASED" or not state[WATCH]["available"]):
            raise CfsError("The printer lost an idle, locked or sensor precondition")
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--klippy-socket", required=True, type=Path)
    parser.add_argument("--adapter", required=True, type=Path)
    parser.add_argument("--encoder-only", action="store_true",
                        help="qualify filament arrival and settling with no claim about the hub rotor")
    parser.add_argument("--stationary-band-mm", type=float, help="measured stationary peak-to-peak band")
    parser.add_argument("--max-arrival-seconds", type=float, help="absolute deadline measured from PC14")
    parser.add_argument("--max-travel-mm", type=float, help="observed wheel span cap after reserving for cutoff run-on")
    parser.add_argument("--execute-with-operator", action="store_true",
                        help="only after a separate run approval and confirmed local cutoff operator")
    args = parser.parse_args()
    values = (args.stationary_band_mm, args.max_arrival_seconds, args.max_travel_mm)
    limits = None
    if any(value is not None for value in values):
        if not args.encoder_only or None in values:
            parser.error("Supply all three settling limits with --encoder-only")
        try:
            limits = SettlingLimits(*values)
        except ValueError as error:
            parser.error(str(error))
    if args.execute_with_operator and args.encoder_only and limits is None:
        parser.error("Encoder-only execution requires explicit stationary, time and travel limits")

    trial = None
    try:
        io = LiveInputs(args.klippy_socket)
        io.interlock()
        settings = io._read({"configfile": ["settings"]})["configfile"]["settings"]
        arrival = settings["filament_switch_sensor toolhead_sensor"]
        if arrival["switch_pin"].casefold() != "!toolhead:pc14" or str(arrival.get("insert_gcode") or "").strip():
            raise CfsError("PC14 must be configured without an insertion macro")
        unit = settings["mmu_unit cfs"]
        path = Path(unit["serial"])
        if unit["identity_mode"] != "pinned" or path != args.adapter or not path.is_symlink():
            raise CfsError("The confirmed pinned CFS and adapter are required")
        device = path.resolve(strict=True)
        if not stat.S_ISCHR(device.stat().st_mode):
            raise CfsError("The pinned adapter is not a serial device")
        assert_released(device)
        if io.level is not False:
            raise CfsError("PC14 must be clear before the trial")
        identity = tuple(bytes.fromhex(unit[name]) for name in ("expected_uid_hex", "expected_version_serial_hex"))
        trial = Slot3ArrivalTrial(str(path), identity, Clock(), PROFILE, CALIBRATION,
                                  io, io.interlock, encoder_only=args.encoder_only, settling_limits=limits)
        if not args.execute_with_operator:
            wheel = trial.check_encoder_preflight() if args.encoder_only else None
            assert_released(device)
            io.interlock()
            idle = io.motion_idle()
            print(json.dumps({"pc14": "clear", "hub_idle_confirmed": idle,
                              "ready": limits is not None if args.encoder_only else idle, "wheel": wheel,
                              "encoder_only": args.encoder_only, "motion_sent": False,
                              "serial_released": True}))
            return
        result = trial.run()
        assert_released(device)
        io.interlock()
    except (CfsError, OSError, RuntimeError, KeyError, ValueError) as error:
        cutoff_required = trial is not None and trial.motion_attempted
        reason = str(error).split(' (RX=')[0]
        if cutoff_required:
            print("Cut CFS power at the local cutoff.", file=sys.stderr, flush=True)
        print(f"Slot 3 executor stopped: {reason}", file=sys.stderr, flush=True)
        if trial is not None:
            try:
                assert_released(device)
            except (OSError, RuntimeError):
                serial_released = False
            else:
                serial_released = True
            print(json.dumps({"cutoff_required": cutoff_required, "failure": reason,
                              "serial_released": serial_released, "trace": trial.trace}), flush=True)
        parser.exit(1)
    print(json.dumps({**(result or {"stage6_completed": True, "pc14": "present"}),
                      "encoder_only": args.encoder_only,
                      "normal_motion_locked": True, "serial_released": True, "trace": trial.trace}))


if __name__ == "__main__":
    main()
