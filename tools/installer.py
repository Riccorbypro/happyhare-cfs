#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Install Happy Hare CFS from local sources. No service, network or printer commands."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import install_offline as overlay


ACTIONS = ("check", "install", "verify", "uninstall")


def defaults():
    home = Path.home()
    kalico = next((home / name for name in ("klipper", "kalico")
                   if (home / name / "klippy/extras").is_dir()), home / "klipper")
    return kalico, home / "Happy-Hare", home / "printer_data/config"


def options():
    kalico, hare, config = defaults()
    parser = argparse.ArgumentParser(prog="./installer.sh", description=__doc__,
                                     epilog="Run without arguments for guided setup. See docs/installer.md.")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--kalico", type=Path, default=kalico, help="Kalico checkout (~/klipper or ~/kalico)")
    parser.add_argument("--happy-hare", type=Path, default=hare, help="Happy Hare checkout (~/Happy-Hare)")
    parser.add_argument("--config-dir", type=Path, default=config, help="Printer config folder (~/printer_data/config)")
    parser.add_argument("--migrate-links", action="store_true",
                        help="Allow reversible migration of exact pinned Happy Hare links during check or install")
    if len(sys.argv) > 1:
        args = parser.parse_args()
        if args.migrate_links and args.action not in ("check", "install"):
            parser.error("--migrate-links is only used for check or install")
        return args, False

    print("Happy Hare CFS  |  Local setup")
    print("1  Check compatibility\n2  Install\n3  Verify\n4  Uninstall")
    choice = input("Choose 1-4 or press Enter to exit  ").strip()
    if not choice:
        raise SystemExit(0)
    if choice not in ("1", "2", "3", "4"):
        parser.error("Choose one of the four menu options")
    args = parser.parse_args([ACTIONS[int(choice) - 1]])
    print("Press Enter to accept each suggested directory.")
    args.kalico = Path(input(f"Kalico [{kalico}]  ").strip() or kalico)
    if args.action in ("install", "check"):
        args.happy_hare = Path(input(f"Happy Hare [{hare}]  ").strip() or hare)
        args.config_dir = Path(input(f"Printer config [{config}]  ").strip() or config)
        # In guided mode we show the migration plan before asking to write.
        args.migrate_links = True
    return args, True


def check_config(folder):
    for path in (folder.parent.parent, folder.parent, folder):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Refusing a linked or invalid config folder at {path}. Check --config-dir.")
    if not folder.parent.parent.is_dir():
        raise ValueError("Missing printer config directory. Select an existing folder with --config-dir.")
    existing = []
    for name in overlay.TEMPLATES:
        path = folder / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Refusing a link or non-file at {path}. Preserve it and check --config-dir.")
        if path.exists():
            existing.append(name)
    if existing and len(existing) != len(overlay.TEMPLATES):
        raise ValueError("Partial CFS config found. Preserve your files and select a clean folder or restore all four.")
    return bool(existing)


def install_templates(folder):
    # Publish the entry file last. Hard links preserve exclusive creation
    # and let us undo only our own writes if a destination appears mid-copy.
    created = []
    try:
        for directory in (folder.parent, folder):
            if not directory.exists():
                directory.mkdir(mode=0o700)
                created.append(directory)
        with TemporaryDirectory(dir=folder, prefix=".cfs-") as stage:
            staged = Path(stage)
            for name in overlay.TEMPLATES:
                (staged / name).write_bytes((overlay.ROOT / "config" / name).read_bytes())
                (staged / name).chmod(0o600)
            linked = []
            try:
                for name in reversed(overlay.TEMPLATES):
                    os.link(staged / name, folder / name)
                    linked.append(name)
            except BaseException:
                for name in reversed(linked):
                    target = folder / name
                    if not target.is_symlink() and target.exists() and target.samefile(staged / name):
                        target.unlink()
                raise
    except BaseException:
        for directory in reversed(created):
            if not any(directory.iterdir()):
                directory.rmdir()
        raise


def run(args, guided):
    kalico = args.kalico.expanduser().resolve()
    extras = kalico / "klippy/extras"
    print(f"Kalico   {kalico}")
    if args.action in ("verify", "uninstall"):
        if args.action == "verify":
            overlay.check_kalico(kalico / "klippy", read_only=True)
        previous = overlay.check_install(extras)
        if args.action == "verify":
            print("Verified Kalico 10fcfc3 and all installed CFS files.")
            if previous:
                print("Verified the saved Happy Hare links and their pinned sources.")
            return
        print("This removes the verified CFS overlay and leaves printer configuration in place.")
        if previous:
            print("The original Happy Hare links will be restored.")
        if guided and input("With Klippy stopped, uninstall? [y/N]  ").strip().lower() not in ("y", "yes"):
            return
        overlay.uninstall(extras)
        print("Uninstalled. Review all includes before manually restarting Klippy.")
        return

    hare = args.happy_hare.expanduser().resolve()
    config = args.config_dir.expanduser().absolute() / "mmu/cfs"
    print(f"Happy Hare   {hare}\nPrinter config   {config}")
    report = overlay.preflight(hare, kalico, migrate_links=args.migrate_links)
    if (extras / overlay.MANIFEST).exists():
        if args.action == "install":
            raise ValueError("CFS is already installed. Use verify or uninstall before reinstalling.")
        print(report)
        return
    exists = check_config(config)
    print("Supported local sources matched Kalico 10fcfc3 and Happy Hare 4.2.0 c096ee2.")
    if (extras / "mmu_machine.py").is_symlink():
        print("Install will save the matching Happy Hare links for restoration on uninstall.")
    print("The four existing CFS files will be preserved." if exists else "Install will create four templates with motion locked.")
    if args.action == "check":
        print("Check passed. No files changed.")
        return
    print("Use a stopped Klippy tree. Check for wildcard includes before any restart.")
    if guided and input("Install the files? [y/N]  ").strip().lower() not in ("y", "yes"):
        return
    overlay.install(hare, kalico, migrate_links=args.migrate_links)
    try:
        if not check_config(config):
            if exists:
                raise ValueError("The printer config changed during installation. Check the target directory.")
            install_templates(config)
    except BaseException:
        overlay.uninstall(extras)
        raise
    print("Installed and verified the overlay. Printer configuration includes and services are unchanged.")
    print(f"Review {config} and docs/read-handshake.md before adding [include mmu/cfs/mmu.cfg].")


if __name__ == "__main__":
    try:
        run(*options())
    except (EOFError, KeyboardInterrupt):
        sys.exit("Setup interrupted. Run ./installer.sh check to inspect the current state.")
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Setup failed. {error}")
