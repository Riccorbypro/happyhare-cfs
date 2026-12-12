# SPDX-License-Identifier: GPL-3.0-only
"""Read a supervised rewind prompt and submit an explicit operator observation."""

import argparse
import json
import os
from pathlib import Path
from secrets import token_hex

from cfs_buffer_map import assert_released, query


MARKER = Path.home() / ".cfs-hh-attended-rewind"


def run_local(sock, *, previous=None, verify=None):
    names = query(sock, "objects/list")["objects"]
    if any(name.casefold().startswith("afc") for name in names):
        raise RuntimeError("AFC is active")
    settings = query(sock, "objects/query", {"objects": {"configfile": ["settings"]}})
    unit = settings["status"]["configfile"]["settings"]["mmu_unit cfs"]
    if unit["identity_mode"] != "pinned" or unit["hardware_backend"] != "klippy":
        raise RuntimeError("The attended rewind requires a pinned Klippy CFS")
    device = Path(unit["serial"]).resolve(strict=True)
    assert_released(device)
    proof = token_hex(32)
    fd = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as marker:
            marker.write(proof)
        params = {"proof": proof}
        if previous is not None:
            record = json.loads(previous.read_text())
            if not isinstance(record, dict) or not record:
                raise ValueError("Need the paused START record for FINISH")
            params["start_record"] = json.dumps(record)
        if verify is not None:
            params.update(finish_record=verify.read_text(), observation="STOPPED")
            if not query(sock, "cfs_rewind/verify", params, timeout=20)["accepted"]:
                raise RuntimeError("The parked path could not be verified")
        else:
            result = query(sock, "cfs_rewind/attend", params)
            if not result["accepted"]:
                raise RuntimeError("No attended slot 3 permit issued")
            command = "CFS_SUPERVISED_TRIAL OP=REWIND PERMIT=" + result["permit"]
            query(sock, "gcode/script", {"script": command}, timeout=430)
    finally:
        MARKER.unlink(missing_ok=True)
    assert_released(device)
    return query(sock, "objects/query", {"objects": {
        "mmu": ["filament", "cfs_slot3_trial", "cfs_rewind", "motion_locked", "cfs_serial_open"]}})["status"]["mmu"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--klippy-socket", required=True, type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status")
    verify = commands.add_parser("verify", help="Verify the parked path with reads only after a stopped rewind")
    verify.add_argument("--finish-record", required=True, type=Path)
    verify.add_argument("--observed-clean-stop", required=True, action="store_true")
    run = commands.add_parser("attend", help="Request one supervised slot 3 rewind, then wait for reports")
    run.add_argument("--pc14-only-at-cutoff", action="store_true", required=True,
                     help="Operator confirms the strand never entered the gears and is attending the CFS cutoff")
    run.add_argument("--finish-after-start", type=Path, help="Use the paused START evidence. Forbid START.")
    confirm = commands.add_parser("confirm")
    confirm.add_argument("--stage", required=True, choices=("BASELINE", "START", "FREE_END", "FINISH_ONLY", "FINISH"))
    confirm.add_argument("--challenge", required=True)
    confirm.add_argument("--answer", required=True, choices=("STOPPED", "RECOVER", "CONTINUE", "ABORT"))
    args = parser.parse_args()
    try:
        if args.action == "attend":
            result = run_local(args.klippy_socket, previous=args.finish_after_start)
        elif args.action == "verify":
            result = run_local(args.klippy_socket, verify=args.finish_record)
        elif args.action == "status":
            result = query(args.klippy_socket, "cfs_rewind/stop_prompt")
        else:
            params = {"stage": args.stage, "challenge": args.challenge, "answer": args.answer}
            if MARKER.exists():
                params["proof"] = MARKER.read_text()
            result = query(args.klippy_socket, "cfs_rewind/confirm_stop", params)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("accepted") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
