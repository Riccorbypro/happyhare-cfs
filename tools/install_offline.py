#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Install the read-first Klippy extras into an explicit pinned Kalico tree."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
PATCHES = ("happy-hare-c096ee2-external-cfs.patch", "happy-hare-c096ee2-read-first.patch")
MANAGED = ("mmu_machine.py", "mmu_stepper.py", "mmu", "cfs_happy_hare")
MANIFEST = ".cfs-hh-install.json"
HH_PIN = "f518164795af77ae4f558c58fb6ff82edbbea18041e1d97c6dafbb17990d6c08"
KALICO_PIN = "8a6b1a4977708be53e9609bd3a3ab80272dd0d62f89fc881e02ce4e872ca535a"
KALICO_REVISION = "10fcfc39ad218a28e73371ff7a43de58a7334a22"


def python_files(root):
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*.py"))


def hashes(root, names):
    return {name: sha256((root / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            for name in names}


def fingerprint(root, names):
    items = hashes(root, names)
    return sha256(json.dumps(items, sort_keys=True).encode("ascii")).hexdigest()


def copy_sources(source, destination, names):
    for name in names:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)


def managed_sources(extras):
    names = ["mmu_machine.py", "mmu_stepper.py"]
    for package in MANAGED[2:]:
        names.extend(f"{package}/{name}" for name in python_files(extras / package))
    return names


def check_kalico(klippy, *, read_only=False):
    if (klippy.parent / ".git").exists():
        options = {}
        if read_only:
            # Do not inherit Git tracing, alternate work trees or fetch missing objects.
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
            options.update(env=env, stderr=subprocess.PIPE)

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=klippy.parent, text=True, **options)
        if git("rev-parse", "HEAD").strip() != KALICO_REVISION:
            raise ValueError("Kalico checkout is at a different commit")
        # Check tracked paths and allow local printer add-ons outside the
        # overlay's own paths. Require pinned contents for tracked Python.
        names = [name.removeprefix("klippy/") for name in
                 git("ls-tree", "-r", "--name-only", "-z", "HEAD", "--", "klippy").split("\0")
                 if name.endswith(".py")]
    else:
        installed_paths = tuple(f"extras/{package}/" for package in MANAGED[2:])
        installed_modules = {f"extras/{name}" for name in MANAGED[:2]}
        names = [name for name in python_files(klippy)
                 if name not in installed_modules and not name.startswith(installed_paths)]
    if fingerprint(klippy, names) != KALICO_PIN:
        raise ValueError("Expected the pinned Kalico 10fcfc3 Python source tree")


def check_install(extras):
    manifest = extras / MANIFEST
    recorded = json.loads(manifest.read_text(encoding="utf-8"))
    if any((extras / name).is_symlink() for name in MANAGED):
        raise ValueError("Managed paths contain symlinks")
    for package in MANAGED[2:]:
        for path in (extras / package).rglob("*"):
            if path.is_symlink() or (path.is_file() and path.suffix != ".py"
                                    and path.parent.name != "__pycache__"):
                raise ValueError(f"Unexpected managed file: {path}")
    if hashes(extras, managed_sources(extras)) != recorded:
        raise ValueError("Installed files differ from the manifest. Preserve local edits before rollback")


def happy_hare_sources(hh):
    return sorted(("mmu_machine.py", "mmu_stepper.py",
                   *(f"mmu/{name}" for name in python_files(hh / "mmu"))))


def preflight(happy_hare, kalico):
    """Inspect only local sources. Do not stage patches or touch printer services."""
    klippy = kalico / "klippy"
    extras = klippy / "extras"
    if not extras.is_dir():
        raise ValueError("Missing klippy/extras. Use --kalico to select the Kalico source root.")
    manifest = extras / MANIFEST
    installed = manifest.exists() or manifest.is_symlink()
    if not installed and any((extras / name).exists() or (extras / name).is_symlink() for name in MANAGED):
        raise ValueError("Existing Happy Hare or CFS files conflict with this install. Preserve them and "
                         "select a clean Kalico copy with --kalico.")
    try:
        check_kalico(klippy, read_only=True)
    except (OSError, ValueError, subprocess.CalledProcessError):
        raise ValueError("Unsupported or unreadable Klipper/Kalico tree. Expected Kalico 10fcfc3 "
                         "with unchanged tracked Python sources and local Git objects.") from None
    if installed:
        try:
            if manifest.is_symlink() or not manifest.is_file():
                raise ValueError
            check_install(extras)
        except (OSError, ValueError, RecursionError):
            raise ValueError("Could not verify the existing CFS installation against its manifest. "
                             "Preserve local changes before any rollback.") from None
        return "CFS is already installed. Kalico 10fcfc3 and the existing install manifest verified."

    hh = happy_hare / "extras"
    if not (hh / "mmu").is_dir():
        raise ValueError("Missing extras/mmu. Use --happy-hare to select the Happy Hare source root.")
    try:
        if fingerprint(hh, happy_hare_sources(hh)) != HH_PIN:
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("Unsupported or incomplete Happy Hare tree. Expected Happy Hare 4.2.0 "
                         "at c096ee2 with unchanged Python sources.") from None
    if not shutil.which("git"):
        raise ValueError("Git is required to apply the local Happy Hare patches during installation.")
    return ("Supported sources found. Kalico 10fcfc3 and Happy Hare 4.2.0 c096ee2 matched. "
            "Follow the README to install into a disposable Kalico copy with --kalico and --happy-hare.")


def install(happy_hare, kalico):
    hh = happy_hare / "extras"
    klippy = kalico / "klippy"
    extras = klippy / "extras"
    hh_names = happy_hare_sources(hh)
    for name in (*MANAGED, MANIFEST):
        path = extras / name
        if path.exists() or path.is_symlink():
            raise ValueError(f"Install target already exists: {path}")
    check_kalico(klippy)
    if fingerprint(hh, hh_names) != HH_PIN:
        raise ValueError("Expected the pinned Happy Hare c096ee2 Python source tree")

    with TemporaryDirectory(prefix="cfs-hh-overlay-") as temporary:
        stage = Path(temporary)
        staged_extras = stage / "extras"
        copy_sources(hh, staged_extras, hh_names)
        for name in PATCHES:
            subprocess.run(["git", "apply", str(ROOT / "patches" / name)], cwd=stage, check=True)
        cfs = ROOT / "klippy/extras/cfs_happy_hare"
        copy_sources(cfs, staged_extras / "cfs_happy_hare", python_files(cfs))
        installed = []
        try:
            for name in MANAGED:
                src, dst = staged_extras / name, extras / name
                if src.is_dir():
                    dst.mkdir()
                    installed.append(dst)
                    copy_sources(src, dst, python_files(src))
                else:
                    with dst.open("xb") as output:
                        installed.append(dst)
                        output.write(src.read_bytes())
            manifest = extras / MANIFEST
            with manifest.open("x", encoding="utf-8") as output:
                installed.append(manifest)
                json.dump(hashes(staged_extras, managed_sources(staged_extras)), output, indent=2)
            check_install(extras)
        except Exception:
            for path in reversed(installed):
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            raise


def uninstall(extras):
    check_install(extras)
    # A stopped Klippy can also have bytecode for the copied top-level modules.
    for name in MANAGED:
        path = extras / name
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
            for cache in (extras / "__pycache__").glob(f"{path.stem}.*.pyc"):
                cache.unlink()
    (extras / MANIFEST).unlink()


def bundle(target):
    files = {"LICENSE", "README.md", "config/cfs-read-only.cfg", "config/cfs-fluidd.cfg",
             "config/cfs-klipperscreen.conf", *(f"patches/{name}" for name in PATCHES)}
    for path in ("klippy/extras/cfs_happy_hare", "tests", "tools"):
        files.update(f"{path}/{name}" for name in python_files(ROOT / path))
    for path, pattern in (("tests/fixtures", "*.json"), ("docs", "*.md")):
        files.update(file.relative_to(ROOT).as_posix() for file in (ROOT / path).rglob(pattern))
    with ZipFile(target, "x") as archive:
        for name in sorted(files):
            # Make the creator and file mode independent of the build OS.
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100600 << 16
            archive.writestr(entry, (ROOT / name).read_bytes().replace(b"\r\n", b"\n"),
                             compress_type=ZIP_DEFLATED)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    check = sub.add_parser("check", help="Check local compatibility or verify an existing install without changes")
    check.add_argument("--kalico", type=Path, help="Kalico source root (default ~/klipper)")
    check.add_argument("--happy-hare", type=Path, help="Happy Hare source root (default ~/Happy-Hare)")
    for action in ("install", "verify", "uninstall"):
        command = sub.add_parser(action)
        command.add_argument("--kalico", required=True, type=Path)
        if action == "install":
            command.add_argument("--happy-hare", required=True, type=Path)
    sub.add_parser("bundle").add_argument("target", type=Path)
    args = parser.parse_args()
    if args.action == "check":
        try:
            kalico = args.kalico.expanduser() if args.kalico else Path.home() / "klipper"
            hh = args.happy_hare.expanduser() if args.happy_hare else Path.home() / "Happy-Hare"
            print(preflight(hh.resolve(), kalico.resolve()))
        except ValueError as error:
            parser.exit(1, f"Check failed. {error}\n")
        except (OSError, RuntimeError):
            parser.exit(1, "Check failed. Cannot read local sources. Check --kalico and --happy-hare.\n")
        return
    try:
        if args.action == "install":
            install(args.happy_hare.resolve(), args.kalico.resolve())
        elif args.action == "verify":
            check_kalico(args.kalico.resolve() / "klippy")
            check_install(args.kalico.resolve() / "klippy/extras")
        elif args.action == "uninstall":
            uninstall(args.kalico.resolve() / "klippy/extras")
        else:
            bundle(args.target)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Error: {error}\n")
    print(f"CFS {args.action} complete.")


if __name__ == "__main__":
    main()
