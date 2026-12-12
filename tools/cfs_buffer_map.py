#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Record raw address-1 CFS buffer values during a stationary manual check."""

import argparse
import json
from pathlib import Path
import socket
import stat
import subprocess
import time


def monitor(path, identity, seconds, check_idle, record, *, opener=None, clock=None,
            stop_requested=lambda: False):
    # Use the pinned, installed protocol and nonblocking Linux serial adapter.
    from klippy.extras.cfs_happy_hare.protocol import Frame, LinkError
    from klippy.extras.cfs_happy_hare.read_first import (
        ADDRESS, CONNECTIONS, INITIAL_QUIET, ONLINE, VERSION,
        ReadFirstCfs, ReadSerial, open_serial, valid_uid, valid_version,
    )

    class Clock:
        now = staticmethod(time.monotonic)

        def wait_until(self, deadline):
            time.sleep(max(0, deadline - self.now()))

    buffer_read = Frame(ADDRESS, 0xFF, 0x05)
    allowed = frozenset(frame.encode() for frame in (ONLINE, VERSION, CONNECTIONS, buffer_read))

    class BufferSerial(ReadSerial):
        def write(self, data):
            if data not in allowed:
                raise LinkError("Write is outside the stationary buffer diagnostic allowlist")
            if self.port is None or self.port.write(data) != len(data):
                raise LinkError("Closed adapter or partial serial write")

    clock = clock or Clock()
    reader = ReadFirstCfs(None, clock, path, identity)
    check_idle()
    try:
        reader.transport = BufferSerial(path, clock, opener or open_serial)
        reader._require_quiet(INITIAL_QUIET)
        if reader._query(ONLINE, valid_uid) != identity[0]:
            raise LinkError("CFS UID mismatch")
        if reader._query(VERSION, valid_version) != identity[1]:
            raise LinkError("CFS version/serial mismatch")
        if reader._query(CONNECTIONS, lambda data: len(data) == 1) != b"\x00":
            raise LinkError("The box reports a connected lane. Leave the filament path untouched")
        start = clock.now()
        while clock.now() - start < seconds and not stop_requested():
            check_idle()
            reader._require_quiet(0.05)
            data = reader._query(buffer_read, lambda reply: len(reply) == 1)
            record(clock.now() - start, data[0])
            clock.wait_until(clock.now() + 0.30)
    finally:
        reader.close()


def query(klippy_socket, method, params=None, *, timeout=3):
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.settimeout(timeout)
        stream.connect(str(klippy_socket))
        stream.settimeout(max(0.001, deadline - time.monotonic()))
        stream.sendall(json.dumps({"id": 1, "method": method, "params": params or {}}).encode() + b"\x03")
        response = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Klippy did not complete {method} before its deadline")
            stream.settimeout(remaining)
            chunk = stream.recv(4096)
            if not chunk:
                raise RuntimeError("Klippy disconnected")
            message, end, _ = chunk.partition(b"\x03")
            response.extend(message)
            if end:
                break
        reply = json.loads(response)
        if "result" not in reply:
            raise RuntimeError(f"Klippy rejected {method}")
        return reply["result"]


def assert_released(device):
    try:
        result = subprocess.run(["sudo", "-n", "/usr/bin/fuser", str(device)],
                                text=True, capture_output=True, timeout=2)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Timed out checking for CFS adapter holders") from error
    if (result.returncode, result.stdout.strip(), result.stderr.strip()) != (1, "", ""):
        raise RuntimeError("Could not verify that the CFS adapter has zero open holders")


def run_diagnostic(klippy_socket, expected_path, output, seconds):
    config = query(klippy_socket, "objects/query", {"objects": {"configfile": ["settings"]}})
    unit = config["status"]["configfile"]["settings"]["mmu_unit cfs"]
    path = Path(unit["serial"])
    if unit["identity_mode"] != "pinned" or path != expected_path:
        raise RuntimeError("Expected a pinned CFS and the confirmed adapter path")
    identity = tuple(bytes.fromhex(unit[name]) for name in ("expected_uid_hex", "expected_version_serial_hex"))
    device = path.resolve(strict=True)
    if not path.is_symlink() or not stat.S_ISCHR(device.stat().st_mode):
        raise RuntimeError("The configured adapter must resolve to the confirmed serial device")
    objects = {
        "webhooks": ["state"], "mmu": ["motion_locked", "cfs_serial_open", "cfs_read_state", "filament"],
        "print_stats": ["state"], "virtual_sdcard": ["is_active", "file_path"],
        "stepper_enable": ["steppers"], "toolhead": ["position", "print_time"],
        "motion_report": ["live_velocity", "live_extruder_velocity"],
        "extruder": ["target"], "heater_bed": ["target"],
        "filament_switch_sensor toolhead_sensor": ["filament_detected", "enabled"],
        "gcode_button Cutter": ["state"],
    }
    baseline = None

    def check_idle():
        nonlocal baseline
        state = query(klippy_socket, "objects/query", {"objects": objects})["status"]
        if baseline is None:
            baseline = state["toolhead"]
        expected_mmu = {"motion_locked": True, "cfs_serial_open": False, "cfs_read_state": "matched",
                        "filament": "Unknown"}
        checks = {
            "Klippy Ready": state["webhooks"]["state"] == "ready",
            "CFS locked, closed and pinned": state["mmu"] == expected_mmu,
            "print standby": state["print_stats"]["state"] == "standby",
            "virtual SD idle": state["virtual_sdcard"] == {"is_active": False, "file_path": None},
            "unchanged toolhead position and queue": state["toolhead"] == baseline,
            "Klippy steppers disabled": not any(state["stepper_enable"]["steppers"].values()),
            "zero toolhead and extruder velocity": not any(state["motion_report"].values()),
            "heaters off": not any(state[heater]["target"] for heater in ("extruder", "heater_bed")),
            "arrival enabled and clear": state["filament_switch_sensor toolhead_sensor"] ==
            {"filament_detected": False, "enabled": True},
            "cutter released": state["gcode_button Cutter"]["state"] == "RELEASED",
        }
        failed = [name for name, passed in checks.items() if not passed]
        if failed:
            raise RuntimeError("Stationary check lost: " + ", ".join(failed))

    names = query(klippy_socket, "objects/list")["objects"]
    if any(name.casefold().startswith("afc") for name in names):
        raise RuntimeError("AFC is active")
    assert_released(device)
    previous = None
    with output.open("x", encoding="utf-8", buffering=1) as evidence:
        def record(elapsed, value):
            nonlocal previous
            evidence.write(json.dumps({"elapsed_s": round(elapsed, 3), "buffer_raw": value}) + "\n")
            if value != previous:
                print(f"{elapsed:.2f}s buffer byte 0x{value:02x}", flush=True)
                previous = value

        try:
            monitor(str(path), identity, seconds, check_idle, record,
                    stop_requested=output.with_suffix(".done").exists)
        finally:
            assert_released(device)
    check_idle()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--klippy-socket", type=Path, required=True)
    parser.add_argument("--adapter", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds", type=int, required=True, choices=range(1, 241), metavar="1–240")
    args = parser.parse_args()
    try:
        run_diagnostic(args.klippy_socket, args.adapter, args.output, args.seconds)
    except Exception as error:
        parser.exit(1, f"BUFFER CHECK STOPPED: {str(error).split(' (RX=')[0]}\n")


if __name__ == "__main__":
    main()
