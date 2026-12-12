#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Prepare a bounded, single-tool CFS SD file without contacting a printer."""

import argparse
from hashlib import sha256
import os
from pathlib import Path
import sys
from types import SimpleNamespace

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from klippy.extras.cfs_happy_hare.gate_profiles import _target
from klippy.extras.cfs_happy_hare.print_job import prepare_job, validate_filename
from klippy.extras.cfs_happy_hare.protocol import CfsError


def _create(path, data):
    """Exclusively create the requested file in an existing, unlinked directory."""
    validate_filename(path.name)
    if os.name == "nt" and path.is_reserved():
        raise CfsError("Reserved SD filename")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with _target(path) as (name, directory):
        fd = os.open(name, flags, 0o600, dir_fd=directory)
        created = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            # A failed write must not leave a truncated job ready to select.
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if os.path.samestat(created, current):
                os.unlink(name, dir_fd=directory)
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Insert M400 barriers into G90, M83, then uppercase G0/G1 moves. "
                    "Use complete ASCII lines. No moves are split or changed.",
        allow_abbrev=False)
    parser.add_argument("source", type=Path, help="input G-code")
    parser.add_argument("output", type=Path, help="new SD file, must not exist")
    parser.add_argument("--x-min", type=float, default=0., help="minimum X in mm (default 0)")
    parser.add_argument("--x-max", type=float, required=True, help="maximum X in mm")
    parser.add_argument("--y-min", type=float, default=0., help="minimum Y in mm (default 0)")
    parser.add_argument("--safe-y", type=float, required=True, help="maximum safe print Y in mm")
    parser.add_argument("--z-max", type=float, required=True, help="maximum Z in mm (minimum 0)")
    args = parser.parse_args(argv)
    geometry = dict(axis_minimum=(args.x_min, args.y_min, 0.),
                    axis_maximum=(args.x_max, args.safe_y, args.z_max))
    try:
        data, net, added = prepare_job(args.source, SimpleNamespace(safe_y=args.safe_y), geometry)
        _create(args.output, data)
    except (CfsError, OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Created {args.output} ({len(data)} bytes), inserted {added} M400 lines, net E {net} mm")
    print(f"SHA256 {sha256(data).hexdigest()}")


if __name__ == "__main__":
    main()
