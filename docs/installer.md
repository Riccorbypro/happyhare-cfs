# Install Happy Hare CFS on Linux

Use Python 3.11 or later and Git. The installer uses the two local source trees
listed below. It does not download software, change services, edit `printer.cfg`,
open the CFS adapter or move the printer.

| Local source | Supported revision | Suggested folder |
| --- | --- | --- |
| [Kalico](https://github.com/pellcorp/kalico-rpi/commit/10fcfc39ad218a28e73371ff7a43de58a7334a22) | `10fcfc39ad218a28e73371ff7a43de58a7334a22` | `~/klipper` or `~/kalico` |
| [Happy Hare 4.2.0](https://github.com/moggieuk/Happy-Hare/tree/c096ee2159b87896bc3c072efdc40ca90774e300) | `c096ee2159b87896bc3c072efdc40ca90774e300` | `~/Happy-Hare` |

## Guided setup

```sh
git clone https://github.com/Riccorbypro/happyhare-cfs.git
cd happyhare-cfs
./installer.sh
```

Choose **Check compatibility** first. The suggested Kalico folder is the first
one containing `klippy/extras`, with `~/klipper` checked first. The printer
configuration folder defaults to `~/printer_data/config` and must already exist.
Review the displayed directories. For a first trial use a disposable Kalico
copy and a separate, empty config directory.

Before installing or uninstalling, make sure no process uses the target tree.
Check for wildcard includes such as `[include mmu/*/*.cfg]` that would pick up
the new files on the next restart. Run `./installer.sh` again, choose **Install**
and review the plan. Pressing Enter at the confirmation prompt cancels it.

## Explicit paths

Supplying an action skips all prompts. These examples use the same directories
for check, installation, verification and rollback.

```sh
K="$HOME/kalico"
HH="$HOME/Happy-Hare"
CFG="$HOME/printer_data/config"
./installer.sh check --kalico "$K" --happy-hare "$HH" --config-dir "$CFG"
./installer.sh install --kalico "$K" --happy-hare "$HH" --config-dir "$CFG"
./installer.sh verify --kalico "$K"
```

The installer checks the pinned Python sources, applies the two Happy Hare
patches in a temporary directory, installs the modules under `klippy/extras`
and verifies their hashes against `.cfs-hh-install.json`. The source checkout
of Happy Hare stays unchanged. Verification covers the installed Python files
and any saved links. It does not validate your printer's wiring or settings.

### Existing Happy Hare links

For an existing installation the guided menu can recognize a complete set of
links to the selected pinned Happy Hare checkout. For explicit commands, add
`--migrate-links` to both `check` and `install`. This supports `mmu_machine.py`,
`mmu_stepper.py` and either a linked `mmu` directory or the matching tree of
individual Python links. Mixed copies, incomplete links and unrelated files
are conflicts. Use a clean copy if there is a conflict.

The originals are moved intact into `klippy/extras/.cfs-hh-previous-links`.
Keep this directory, the manifest and the original pinned source tree in place
until uninstall. Other Happy Hare modules and Moonraker files are left alone.
Avoid running the upstream link installer or updating the sources over this
installation.

## Configure the printer separately

The installer creates four owner-only files under `$CFG/mmu/cfs/` and leaves
`mmu/base/` alone. A complete existing set is preserved, including local
edits. A partial set, a linked file or a linked target directory stops setup.
Edit the printer copies and keep device identity and printer-specific values
local. These templates start with motion locked and the port closed.

| File | Purpose |
| --- | --- |
| [mmu.cfg](../config/mmu.cfg) | Entry point with the unit, Fluidd cancel wrapper, [Happy Hare shortcuts](fluidd.md#happy-hare-macro-shortcuts) and three relative includes |
| [mmu_hardware_cfs.cfg](../config/mmu_hardware_cfs.cfg) | Confirmed serial path, identity and switch pins |
| [mmu_macro_vars.cfg](../config/mmu_macro_vars.cfg) | Cutter and purge coordinates, safe Y and Z, optional XYZ service limits |
| [mmu_parameters_cfs.cfg](../config/mmu_parameters_cfs.cfg) | Tool mapping, gate profiles and optional native motion and FlowGuard settings |

Follow the [exclusive bus and first-read guide](read-handshake.md) before
enabling the file. Review existing MMU configuration, command
wrappers and pin ownership. Keep `[pause_resume]`. After completing that
cutover add this single line to `printer.cfg`.

```ini
[include mmu/cfs/mmu.cfg]
```

The three sibling files are already included by `mmu.cfg`. Remove conflicting
legacy includes before restarting. Give Happy Hare exclusive access to the CFS adapter.

## Rollback

With the target stopped, remove the CFS include from your active configuration
and exclude the four files from any wildcard includes. Then run the following.

```sh
./installer.sh uninstall --kalico "$K"
```

Uninstall verifies the manifest, removes the managed overlay and restores
any saved Happy Hare links. It leaves `mmu/cfs/` in place. If a file
or backup has changed, preserve your changes and resolve the reported conflict
before retrying. Restore the previous configuration and exclusive bus owner
before a manual restart.
