# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the public installer using only isolated, miniature source trees."""

import os
from pathlib import Path
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools import install_offline as installer


class BundleTests(unittest.TestCase):
    def test_bundle_contains_executable_lf_installer_and_guide(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "bundle.zip"
            installer.bundle(target)
            with ZipFile(target) as archive:
                self.assertEqual(archive.getinfo("installer.sh").external_attr >> 16, 0o100755)
                self.assertTrue(archive.read("installer.sh").startswith(b"#!/bin/sh\n"))
                self.assertNotIn(b"\r", archive.read("installer.sh"))
                for name in (".gitattributes", "tools/installer.py", "tools/install_offline.py", "docs/installer.md",
                             *(f"config/{name}" for name in installer.TEMPLATES)):
                    self.assertIn(name, archive.namelist())


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "Linux shell and Git required")
class InstallerShellTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.home = Path(temp) / "fixture with spaces"
        self.kalico = self.home / "kalico"
        self.extras = self.kalico / "klippy/extras"
        self.extras.mkdir(parents=True)
        (self.extras / "host.py").write_text("pinned host\n")
        self.config = self.home / "printer_data/config"
        self.config.mkdir(parents=True)
        self.printer = self.config / "printer.cfg"
        self.printer.write_text("# Original printer config\n")
        self.output = self.config / "mmu/cfs"
        self.base = self.config / "mmu/base/mmu.cfg"
        self.base.parent.mkdir(parents=True)
        self.base.write_text("kept original")
        self.hh = self.home / "Happy-Hare"
        self.source = self.hh / "extras"
        (self.source / "mmu").mkdir(parents=True)
        for name in ("mmu_machine.py", "mmu_stepper.py", "mmu/core.py"):
            (self.source / name).write_text("# upstream\n")

        # Run the shipped entry point with only the two fixture digests
        # substituted in its isolated copy. Exercise real git apply.
        self.repo = self.home / "bundle"
        self.script = self.repo / "installer.sh"
        for name in ("installer.sh", "tools/installer.py", *(f"config/{name}" for name in installer.TEMPLATES),
                     "klippy/extras/cfs_happy_hare/__init__.py"):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(installer.ROOT / name, self.repo / name)
        self.script.chmod(0o755)
        self.hh_pin = installer.fingerprint(self.source, installer.happy_hare_sources(self.source))
        self.kalico_pin = installer.fingerprint(self.kalico / "klippy", ["extras/host.py"])
        script = (installer.ROOT / "tools/install_offline.py").read_text()
        (self.repo / "tools/install_offline.py").write_text(
            script.replace(installer.HH_PIN, self.hh_pin).replace(installer.KALICO_PIN, self.kalico_pin))
        (self.repo / "patches").mkdir()
        for patch_name, module in zip(installer.PATCHES, installer.MANAGED):
            (self.repo / "patches" / patch_name).write_text(
                f"--- a/extras/{module}\n+++ b/extras/{module}\n@@ -1 +1 @@\n-# upstream\n+# patched\n")

    def cli(self, *args, answer="", success=True):
        result = subprocess.run([self.script, *args], cwd=self.home, input=answer, timeout=15, text=True,
                                env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(result.returncode == 0, success, result.stdout)
        self.assertEqual(self.printer.read_text(), "# Original printer config\n")
        self.assertEqual(self.base.read_text(), "kept original")
        return result.stdout

    def links(self, package=False):
        names = installer.MANAGED[:3] if package else installer.happy_hare_sources(self.source)
        for name in names:
            link = self.extras / name
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(os.path.relpath(self.source / name, link.parent))
        return {name: os.readlink(self.extras / name) for name in names}

    def test_check_guided_install_and_uninstall(self):
        before = set(self.home.rglob("*"))
        self.cli("check")
        self.cli(answer="2\n\n\n\nno\n")
        self.assertEqual(set(self.home.rglob("*")), before)
        self.cli(answer="2\n\n\n\ny\n")
        self.assertEqual({p.name for p in self.output.iterdir()}, set(installer.TEMPLATES))
        for name in installer.TEMPLATES:
            self.assertEqual((self.output / name).read_bytes(), (self.repo / "config" / name).read_bytes())
            self.assertEqual(stat.S_IMODE((self.output / name).stat().st_mode), 0o600)
        for name in installer.TEMPLATES[1:]:
            self.assertIn(f"[include {name}]", (self.output / "mmu.cfg").read_text())
        self.assertEqual((self.extras / "mmu_machine.py").read_text(), "# patched\n")
        self.cli("verify")
        self.cli("install", success=False)
        self.cli(answer="4\n\nno\n")
        self.cli("uninstall")
        self.assertTrue(self.output.exists())
        self.assertEqual(list(self.extras.iterdir()), [self.extras / "host.py"])

    def test_explicit_paths_existing_settings_and_edit_preservation(self):
        other = self.home / "other config"
        chosen = other / "mmu/cfs"
        chosen.mkdir(parents=True)
        for name in installer.TEMPLATES:
            (chosen / name).write_text("user settings")
        args = ("--happy-hare", self.hh, "--kalico", self.kalico, "--config-dir", other)
        self.cli("install", *args)
        self.assertFalse(self.output.exists())
        for name in installer.TEMPLATES:
            self.assertEqual((chosen / name).read_text(), "user settings")
        self.cli("verify", "--kalico", self.kalico)
        (self.extras / "mmu_machine.py").write_text("modified")
        self.cli("verify", success=False)
        self.cli("uninstall", success=False)
        self.assertEqual((self.extras / "mmu_machine.py").read_text(), "modified")

    def test_link_migration_and_exact_restoration(self):
        for package in (True, False):
            with self.subTest(package=package):
                links = self.links(package)
                self.cli("install", success=False)
                self.cli("check", "--migrate-links")
                self.cli("install", "--migrate-links")
                self.cli("verify")
                self.assertFalse((self.extras / "mmu/core.py").is_symlink())
                self.cli("uninstall")
                for name, target in links.items():
                    self.assertEqual(os.readlink(self.extras / name), target)
                    (self.extras / name).unlink()
                if not package:
                    (self.extras / "mmu").rmdir()

    def test_rejects_mismatched_links_and_changed_backup(self):
        self.links()
        core = self.extras / "mmu/core.py"
        core.unlink()
        core.symlink_to(self.source / "mmu_machine.py")
        self.cli("install", "--migrate-links", success=False)
        self.assertFalse(self.output.exists())
        core.unlink()
        core.symlink_to(self.source / "mmu/core.py")
        self.cli("install", "--migrate-links")
        (self.extras / installer.LINK_BACKUP / "mmu/core.py").unlink()
        self.cli("uninstall", success=False)
        self.assertTrue(core.is_file())

    def test_failed_copy_restores_previous_links(self):
        links = self.links()
        copy = installer.copy_sources

        def fail(source, target, names):
            if target == self.extras / "mmu":
                raise OSError("simulated copy error")
            copy(source, target, names)

        with (patch.object(installer, "ROOT", self.repo), patch.object(installer, "HH_PIN", self.hh_pin),
              patch.object(installer, "KALICO_PIN", self.kalico_pin), patch.object(installer, "copy_sources", fail),
              self.assertRaisesRegex(OSError, "simulated copy error")):
            installer.install(self.hh, self.kalico, migrate_links=True)
        for name, target in links.items():
            self.assertEqual(os.readlink(self.extras / name), target)
        self.assertFalse((self.extras / installer.LINK_BACKUP).exists())

    def test_wrong_pins_config_conflicts_and_missing_folder_fail_before_install(self):
        self.output.symlink_to(self.printer)
        self.cli("install", success=False)
        self.output.unlink()
        self.cli("install", "--config-dir", self.home / "missing", success=False)
        (self.source / "mmu/core.py").write_text("unsupported")
        self.cli("install", success=False)
        self.assertEqual(list(self.extras.iterdir()), [self.extras / "host.py"])
        self.assertFalse(self.output.exists())

    def test_partial_or_linked_config_is_preserved_and_refused(self):
        self.output.mkdir()
        entry = self.output / "mmu.cfg"
        entry.write_text("partial")
        self.cli("check", success=False)
        self.cli("install", success=False)
        self.assertEqual(entry.read_text(), "partial")
        entry.unlink()
        entry.symlink_to(self.printer)
        self.cli("install", success=False)
        self.assertEqual(list(self.output.iterdir()), [entry])
        self.assertTrue(entry.is_symlink())
        self.assertFalse((self.extras / installer.MANIFEST).exists())

    def test_missing_template_rolls_back_overlay_and_new_directories(self):
        (self.repo / "config/mmu_parameters_cfs.cfg").unlink()
        self.cli("install", success=False)
        self.assertEqual(list(self.extras.iterdir()), [self.extras / "host.py"])
        self.assertFalse(self.output.exists())
