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
TEMPLATES = ("mmu.cfg", "mmu_hardware_cfs.cfg", "mmu_macro_vars.cfg", "mmu_parameters_cfs.cfg")
PATCHES = ("happy-hare-c096ee2-external-cfs.patch", "happy-hare-c096ee2-read-first.patch")
MANAGED = ("mmu_machine.py", "mmu_stepper.py", "mmu", "cfs_happy_hare")
MANIFEST = ".cfs-hh-install.json"
LINK_BACKUP = ".cfs-hh-previous-links"
# These upstream modules are outside the overlay. On archive fixtures allow
# only the same unmodified, linked modules as Happy Hare's pinned Makefile.
HH_AUXILIARY = {
    "extras/mmu_servo.py": "39836d143154f23821a7038691fcd36e74ced4a43aa66aa23e76294d6ea21d0f",
    "extras/mmu_led_effect.py": "8e24d41ee5a7b240291a2d397881af712bd2ccf8e474c1675974a1da38b65820",
}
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
    if klippy.is_symlink() or (klippy / "extras").is_symlink():
        raise ValueError("Select a Kalico tree with real klippy and extras directories")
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
        installed_paths = tuple(f"extras/{package}/" for package in (*MANAGED[2:], LINK_BACKUP))
        installed_modules = {f"extras/{name}" for name in MANAGED[:2]}
        for name, digest in HH_AUXILIARY.items():
            if (klippy / name).is_symlink() and hashes(klippy, [name])[name] == digest:
                installed_modules.add(name)
        names = [name for name in python_files(klippy)
                 if name not in installed_modules and not name.startswith(installed_paths)]
    if fingerprint(klippy, names) != KALICO_PIN:
        raise ValueError("Expected the pinned Kalico 10fcfc3 Python source tree")


def check_install(extras):
    manifest = extras / MANIFEST
    if not manifest.is_file() or manifest.is_symlink() or extras.is_symlink() or extras.parent.is_symlink():
        raise ValueError("Missing or unsafe CFS install manifest or target")
    recorded = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(recorded, dict):
        raise ValueError("Invalid CFS install manifest")
    previous = recorded.pop("previous_links", None)
    backup = extras / LINK_BACKUP
    if previous is not None:
        if (not isinstance(previous, dict) or not isinstance(previous.get("source"), str)
                or not backup.is_dir() or backup.is_symlink()
                or {item.name for item in backup.iterdir()} != set(MANAGED[:3])
                or previous != linked_hare(backup, extras, Path(previous["source"]))):
            raise ValueError("Happy Hare link backup has changed. Preserve the backup before rollback.")
    elif backup.exists() or backup.is_symlink():
        raise ValueError("Unexpected Happy Hare link backup")
    if any((extras / name).is_symlink() for name in MANAGED):
        raise ValueError("Managed paths contain symlinks")
    for package in MANAGED[2:]:
        for path in (extras / package).rglob("*"):
            if path.is_symlink() or not (path.is_dir() or path.is_file() and (
                    path.suffix == ".py" or (path.parent.name == "__pycache__" and path.suffix == ".pyc"))):
                raise ValueError(f"Unexpected managed file: {path}")
    if hashes(extras, managed_sources(extras)) != recorded:
        raise ValueError("Installed files differ from the manifest. Preserve local edits before rollback")
    return previous


def happy_hare_sources(hh):
    return sorted(("mmu_machine.py", "mmu_stepper.py",
                   *(f"mmu/{name}" for name in python_files(hh / "mmu"))))


def linked_hare(tree, extras, hh):
    """Accept only the pinned files, either individually linked or with one mmu directory link."""
    names = happy_hare_sources(hh)
    if not hh.is_absolute() or fingerprint(hh, names) != HH_PIN:
        raise ValueError("Keep the pinned Happy Hare c096ee2 source checkout in place for rollback.")
    if (tree / "mmu").is_symlink():
        names = MANAGED[:3]
    else:
        # Preserve bytecode in the moved original tree along with the links.
        parents = {Path(name).parent for name in names}
        for child in (tree / "mmu").rglob("*"):
            relative = child.relative_to(tree)
            if relative.as_posix() in names:
                continue
            if not child.is_symlink():
                if child.is_dir() and (relative in parents or (
                        child.name == "__pycache__" and relative.parent in parents)):
                    continue
                if child.is_file() and child.parent.name == "__pycache__" and child.suffix == ".pyc":
                    continue
            raise ValueError("Unexpected files in the Happy Hare link tree. Preserve the existing installation.")
    links = {}
    for name in names:
        link = tree / name
        if not link.is_symlink():
            raise ValueError("Conflicting Happy Hare files. Migration requires a full set of links.")
        target = os.readlink(link)
        expected = hh / name
        # Relative links in the backup are relative to their original location.
        original = (extras / name).parent / target
        if original.resolve(strict=True) != expected or expected.resolve(strict=True) != expected:
            raise ValueError("A Happy Hare link points outside the selected pinned checkout.")
        links[name] = target
    return {"source": str(hh), "links": links}


def preflight(happy_hare, kalico, *, migrate_links=False):
    """Inspect only local sources. Do not stage patches or touch printer services."""
    klippy = kalico / "klippy"
    extras = klippy / "extras"
    if not extras.is_dir():
        raise ValueError("Missing klippy/extras. Use --kalico to select the Kalico source root.")
    manifest = extras / MANIFEST
    installed = manifest.exists() or manifest.is_symlink()
    occupied = {name for name in (*MANAGED, LINK_BACKUP)
                if (extras / name).exists() or (extras / name).is_symlink()}
    if not installed and occupied and (not migrate_links or occupied != set(MANAGED[:3])):
        raise ValueError("Existing Happy Hare or CFS files conflict with this install. Use a clean --kalico "
                         "tree or ./installer.sh check --migrate-links for a matching Happy Hare installation.")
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
    if occupied:
        linked_hare(extras, extras, hh)
        return "Kalico 10fcfc3 and Happy Hare 4.2.0 c096ee2 matched. Existing links can be backed up and restored."
    return ("Supported sources found. Kalico 10fcfc3 and Happy Hare 4.2.0 c096ee2 matched. "
            "Follow the README to install into a disposable Kalico copy with --kalico and --happy-hare.")


def install(happy_hare, kalico, *, migrate_links=False):
    hh = happy_hare / "extras"
    klippy = kalico / "klippy"
    extras = klippy / "extras"
    hh_names = happy_hare_sources(hh)
    if (extras / MANIFEST).exists() or (extras / MANIFEST).is_symlink():
        raise ValueError("CFS install target already exists. Verify or uninstall it first.")
    preflight(happy_hare, kalico, migrate_links=migrate_links)

    with TemporaryDirectory(prefix="cfs-hh-overlay-") as temporary:
        stage = Path(temporary)
        staged_extras = stage / "extras"
        copy_sources(hh, staged_extras, hh_names)
        if fingerprint(staged_extras, hh_names) != HH_PIN:
            raise ValueError("Happy Hare changed during staging")
        for name in PATCHES:
            subprocess.run(["git", "apply", str(ROOT / "patches" / name)], cwd=stage, check=True)
        cfs = ROOT / "klippy/extras/cfs_happy_hare"
        copy_sources(cfs, staged_extras / "cfs_happy_hare", python_files(cfs))
        installed, saved = [], []
        recorded = hashes(staged_extras, managed_sources(staged_extras))
        backup = extras / LINK_BACKUP
        created_backup = False
        try:
            if migrate_links and (extras / "mmu_machine.py").is_symlink():
                recorded["previous_links"] = linked_hare(extras, extras, hh)
                backup.mkdir(mode=0o700)
                created_backup = True
                for name in MANAGED[:3]:
                    (extras / name).rename(backup / name)
                    saved.append(name)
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
            with os.fdopen(os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
                installed.append(manifest)
                json.dump(recorded, output, indent=2)
            check_install(extras)
        except BaseException:
            for path in reversed(installed):
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            for name in saved:
                (backup / name).rename(extras / name)
            if created_backup:
                backup.rmdir()
            raise


def uninstall(extras):
    previous = check_install(extras)
    # A stopped Klippy can also have bytecode for the copied top-level modules.
    for name in MANAGED:
        path = extras / name
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
            if not (extras / "__pycache__").is_symlink():
                for cache in (extras / "__pycache__").glob(f"{path.stem}.cpython-*.pyc"):
                    cache.unlink()
    if previous:
        backup = extras / LINK_BACKUP
        for name in MANAGED[:3]:
            (backup / name).rename(extras / name)
        backup.rmdir()
    (extras / MANIFEST).unlink()


def bundle(target):
    files = {".gitattributes", "installer.sh", "LICENSE", "README.md", *(f"config/{name}" for name in TEMPLATES),
             *(f"patches/{name}" for name in PATCHES)}
    for path in ("klippy/extras/cfs_happy_hare", "tests", "tools"):
        files.update(f"{path}/{name}" for name in python_files(ROOT / path))
    for path, pattern in (("tests/fixtures", "*.json"), ("docs", "*.md")):
        files.update(file.relative_to(ROOT).as_posix() for file in (ROOT / path).rglob(pattern))
    with ZipFile(target, "x") as archive:
        for name in sorted(files):
            # Make the creator and file mode independent of the build OS.
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = (0o100755 if name == "installer.sh" else 0o100600) << 16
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
            check_kalico(args.kalico.resolve() / "klippy", read_only=True)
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
