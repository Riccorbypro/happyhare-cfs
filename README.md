# Happy Hare for the original Creality CFS

**Experimental.** This project connects Happy Hare 4.2.0 to the original four-slot Creality CFS running stock firmware. Happy Hare manages tool selection and filament state. A Klippy driver translates requests to the CFS over RS-485. The integration targets the pinned Kalico and Happy Hare revisions below.

**Motion is locked by default.** Klippy starts with the adapter closed and the filament path unknown. Use the [offline tests](#run-the-tests) first. Read the [bus ownership and handshake guide](docs/read-handshake.md) before connecting hardware. Only one driver may own the adapter.

## Install on a supported Linux host

```sh
git clone https://github.com/Riccorbypro/happyhare-cfs.git
cd happyhare-cfs
./installer.sh
```

Choose **Check compatibility** first. The installer supports the pinned **Kalico 10fcfc3** and **Happy Hare 4.2.0 c096ee2** sources. Stock Klipper and other versions are not yet supported. With Klippy stopped, choose **Install** and review the paths. The [installer guide](docs/installer.md) covers existing Happy Hare links, verification and rollback.

The installer creates a Happy Hare V4 configuration under `mmu/cfs/` in the printer config directory. Back up your settings, then remove conflicting includes and macros before adding the single line below to `printer.cfg`. The installer leaves that file and the running service alone.

```ini
[include mmu/cfs/mmu.cfg]
```

| File | What to configure |
| --- | --- |
| [mmu.cfg](config/mmu.cfg) | The logical MMU, three relative includes, Fluidd cancel and [Happy Hare macro shortcuts](docs/fluidd.md#happy-hare-macro-shortcuts). |
| [mmu_hardware_cfs.cfg](config/mmu_hardware_cfs.cfg) | Serial path, identity, hardware backend, arrival, cutter and optional bypass pins. |
| [mmu_macro_vars.cfg](config/mmu_macro_vars.cfg) | Cut approach, stroke, purge position, Y clearance, minimum Z and optional XYZ service bounds. |
| [mmu_parameters_cfs.cfg](config/mmu_parameters_cfs.cfg) | Tool map, enabled gates, material temperatures and print-time FlowGuard. |

The pinned Klippy parser combines the three `[mmu_unit cfs]` sections into one unit. Keep each option in its designated file. If upgrading from a single CFS config, transfer the values locally and retire its include before activating this set.

Start with identity discovery. After pinning the box and qualifying your setup, [native gates](docs/native-commands.md) enable ordinary Load, Unload and tool selection without a permit per move. A restart or uncertain path requires verification again. [Supervised single-tool SD printing](docs/flowguard.md#supervised-virtual-sd-printing) is a separate opt-in.

## What works

Run `MMU_HELP PARAMS=1` in the console to see the CFS bindings. Start with
`MMU_STATUS DETAIL=1`. After pinning the hardware backend, use
`MMU_CHECK_GATE ALL=1` to refresh all four slots without moving filament.

Hardware testing used a K1 Max running a custom mainboard and standard Kalico firmware. The configuration examples reflect that test setup. Check your pin assignments, service coordinates and travel limits before enabling motion.

| Capability | Validation |
| --- | --- |
| [Normal manual Happy Hare commands](docs/native-commands.md) | Opt-in K1 mode for explicitly enabled gates with material profiles. Supervised slot 3 unload succeeded. A later load reached the toolhead and stopped during warmup. The [no-feed warmup continuation](docs/native-commands.md#supervised-recovery-of-a-stopped-warmup) and cross-gate changes are tested offline. |
| [FlowGuard and stock bang-bang refills](docs/flowguard.md) | Purge replay and continuous monitoring through the real Kalico virtual SD worker passed offline. Bounded single-tool prints still need a supervised hardware trial. |
| Identity and status reads | Verified on the K1 Max. `CFS_READ` closes the port after one diagnostic. |
| [Fluidd MMU panel](docs/fluidd.md) | Live tests verified Check Gate, gate 2 selection and a saved PETG profile. These controls leave the heaters and drives off. |
| [CFS RFID colour](docs/fluidd.md#read-a-cached-rfid-colour) | Read one stock slot's cached colour and material code on demand with `MMU_NFC GATE=0` for slot 1. No spool rotation or profile changes. |
| [CFS internal air temperature and humidity](docs/fluidd.md#internal-air-temperature-and-humidity) | Optional Fluidd climate display from the stock box's own sensors. Refresh with Check Gate. The values are for display only. |
| [Native Happy Hare controls in Fluidd and KlipperScreen Happy Hare Edition](docs/fluidd.md#native-happy-hare-controls) | The MMU panel shows a selected tool independently of verified filament position. The shared hub diagram, encoder progress, gate profiles, recovery dialog and print map checks have offline coverage. Existing configs need the [touchscreen diagram setting](docs/fluidd.md#touchscreen-differences). |
| [Supervised Load and Unload](docs/fluidd.md#supervised-slot-3-buttons) | Tested offline through Kalico. Each native button requires a verified starting path, a one-shot local permit, confirmation for physical slot 3 and a final operator observation. |
| [Supervised slot 3 rewind](docs/supervised-slot3-cycle.md#attended-slot-3-rewind) | One cold rewind completed on the K1 Max with an operator at the cutoff. The strand had reached the arrival switch above the gears. Separate read-only verification confirmed an empty hub and an unloaded path. |
| [Slot 3 arrival and gear uptake](docs/supervised-slot3-load.md#happy-hare-attended-load-on-12-december-2026) | A fresh PC14 edge triggered stage 6. After the operator confirmed the stop, two 1 mm extruder steps at a 260 °C target released compression to neutral. The CFS wheel stayed within 0.001 mm during uptake. |
| [Stock buffer control and extrusion](docs/supervised-slot3-load.md#completed-attended-prime-on-the-k1-max) | The operator confirmed nozzle output after 150 mm of cumulative commanded E and five stock refills. During the last run, top-ups occurred at 27, 55 and 82 mm after the initial refill. Independent checks confirmed IDLE and a stationary wheel. |
| [Cut, rewind, reload and purge](docs/supervised-slot3-cycle.md#completed-geared-rewind-reload-and-purge) | The K1 Max completed one slot 3 cycle in two supervised runs. A diagnostic stop after START required an inspected continuation. The operator confirmed orange PETG output, clean purge discharge and hopper return. |
| [Paired Happy Hare commands](docs/supervised-slot3-cycle.md#first-live-command-pair) | The K1 Max completed the cut and rewind through `MMU_UNLOAD`. `MMU_LOAD` reached PC14 and received the stage 6 reply before a settling timeout. [Supervised grip recovery](docs/supervised-slot3-cycle.md#live-neutral-draw-result) stopped at 19 mm of cumulative commanded extrusion. Grip and purge remain unverified for this cycle. |
| Automatic tool changes and unattended printing | Locked on hardware. The offline suite exercises tool changes with simulated evidence. |

**Upgrading an existing installation?** [Remove the old CFS shortcuts](docs/fluidd.md#upgrading-from-the-old-shortcuts) before restarting. Both interfaces now use their existing Happy Hare MMU controls.

The archived profile uses a CH340 USB-to-RS-485 adapter at 230400 baud, 8N1, box address 1, and a version prefix of `113`, consistent with application 1.1.3. The verified CFS identity stays in the printer's local configuration. Tests use synthetic identity and calibration data. The [handshake runbook](docs/read-handshake.md) covers cutover, expected replies and stop conditions.

## Check compatibility first

From the project directory on a Linux host with Python 3.11 or newer and Git, run this read-only check.

```bash
python3 tools/install_offline.py check
```

It looks for Kalico in `~/klipper` and Happy Hare in `~/Happy-Hare`. To select different source directories, use `python3 tools/install_offline.py check --kalico "$KALICO" --happy-hare "$HH"`. The check reads local files only. It leaves services, configuration and the serial adapter alone.

* **Supported sources** means the two pinned source trees match and the install paths are free. Continue with a disposable copy below.
* **Already installed** means the installed files match their local manifest and the Kalico sources match. This check does not require a separate Happy Hare checkout or check for an update.
* **Check failed** means the check could not verify the sources or found a conflict. Preserve existing files. Use a separate copy of the supported revisions for testing.

Stock Klipper and other revisions are currently unsupported. A successful check does not establish printer compatibility or enable motion.

## Install and roll back in a disposable tree

Obtain source trees for [Happy Hare c096ee2159b87896bc3c072efdc40ca90774e300](https://github.com/moggieuk/Happy-Hare/tree/c096ee2159b87896bc3c072efdc40ca90774e300) and [Kalico 10fcfc39ad218a28e73371ff7a43de58a7334a22](https://github.com/pellcorp/kalico-rpi/commit/10fcfc39ad218a28e73371ff7a43de58a7334a22). Keep the original sources and use a disposable copy or checkout for the Kalico target. Close any process using that target. The installer checks the pinned Python source digests, applies both patches in staging, and copies the required extras into the target. It refuses occupied paths. A Kalico Git checkout can carry unrelated untracked add-ons. For an extracted archive, use a clean pinned tree. The installer stores a manifest for verification and precise removal. The commands only change files in the explicitly supplied tree. Configuration and service changes are separate steps.

```bash
python tools/install_offline.py install --happy-hare "$HH" --kalico "$KALICO_FIXTURE"
python tools/install_offline.py verify --kalico "$KALICO_FIXTURE"
```

After the fixture checks, remove the overlay and compare against the original clean source tree.

```bash
python tools/install_offline.py uninstall --kalico "$KALICO_FIXTURE"
```

Use the same installer and [read-first configuration](config/mmu.cfg) for the later approved cutover. The template requires a confirmed Linux adapter path. Gate labels, tool assignments and groups default to Happy Hare configuration until saved in the panel. Every process starts with an unknown physical path. The default controller leaves stock hardware initialization, saved selection restoration, print workflows and motion callbacks disabled. Native pause suspends the virtual SD job or host without saving or restoring position. The pinned panel can check a path during recovery. Path overrides and resume remain locked. The optional FlowGuard print mode adds a checked virtual SD start.

## Configure the printer

Set the pins in [mmu_hardware_cfs.cfg](config/mmu_hardware_cfs.cfg). `toolhead_runout_pin` uses Klipper pin syntax and is required when configuring toolhead positions. `cutter_pin` and `bypass_runout_pin` are optional. When a pin appears here it belongs to the CFS unit, so the same physical pin cannot also be assigned in a standalone sensor section. Read-only installations that already own those sensors can leave the options commented. Configured inputs expose their levels and retain edge history for the translator.

In [mmu_macro_vars.cfg](config/mmu_macro_vars.cfg) set `cut_position` and `purge_position` to absolute Klipper machine coordinates in millimetres, using `X,Y` or `X,Y,Z`. On a cutter actuated by toolhead travel, set `cut_start_position` to the released approach point. The translator moves from there to `cut_position` for the stroke and returns to the approach point for release. With `cut_position` alone, it moves there and invokes the backend's cutter action. The purge action runs at `purge_position`. A cutter-free profile can omit the cut pin and points. Translating a cut-based unload still requires fresh cutter confirmation. Configuring a bypass sensor supplies its level and edges. Bypass motion remains outside the supported translation path.

Set `safe_z` to the lowest numeric Z at which the printer can cross the cut and purge areas. With `k1_purge_bucket: True`, the default and minimum `safe_z` are 40 mm. The guarded travel helper verifies XYZ homing and the printer's axis limits before moving, reaches safe Z before moving in XY, and preserves an already higher Z during the crossing. An explicit position Z must meet the configured minimum. The coordinates and 40 mm policy are independent of the user's G-code offsets. Verify final coordinates and clearances for the individual printer before attaching a motion backend. [Klipper position and travel limits](https://www.klipper3d.org/Status_Reference.html#toolhead)

Optionally set both `service_min` and `service_max` to inclusive X,Y,Z bounds (mm) for cutter and purge moves. The box must fit inside the printer's axis limits and cover the starting XY, clearance line and service points. The higher of the minimum service Z and safe Z sets the crossing height. A lower starting Z permits an initial vertical lift. An already higher Z is preserved, and a start above the service maximum is rejected. These bounds only constrain service travel. Verify the actual route is clear of the build, wiper and other obstructions.

Set `safe_y` in front of rear service hardware. K1 purge-bucket travel requires this value and `purge_position`. After reaching Z clearance, the head moves forward if necessary, crosses in X on the clear side of `safe_y`, and enters the bucket along Y. It parks before feed even with purge skipped. The configured cutter stroke and withdrawal still follow their direct approach-to-cut path. Before restoring position, the head leaves the bucket along Y, completes the move and waits one second for the hopper to return. Restoration below `safe_z` requires a destination outside the rear service strip.

`hardware_backend: klippy` selects the locked hardware backend. It requires pinned identity and `safe_z`. The pinned reader and rewind preflight each open and close an exclusive connection on demand. Selecting this backend alone binds Klippy's toolhead and sensor interfaces while keeping motion locked. If PC14 or the cutter pin is already owned by a native Klippy section, specify `toolhead_sensor` or `cutter_button` by its existing object name alongside the matching pin in the CFS config. The controller verifies each matching pin and reuses the existing object. The legacy cutter button supplies its reported level for locked diagnostics. The raw cutter pin configuration supplies edge history when it owns the pin.

For manual operation, the [native command guide](docs/native-commands.md) explains the opt-in gate list, initial empty-path verification, guard checks, UI behavior and rollback. Keep this mode disabled until the machine and each gate have been qualified. The operator must remain present. Physical output and drive stop still need observation.

The installed command dispatcher can also be exercised with an injected offline backend. It translates `MMU_CHANGE_TOOL`, `Tn`, `MMU_LOAD`, `MMU_UNLOAD`, and explicit empty-path verification through `MMU_RECOVER LOADED=0`. A bare `MMU_LOAD` uses the retained tool after a verified unload. Use `TOOL=` after confirming an empty path without a retained selection. The production configuration starts in read-first mode. There is no configuration setting or G-code to activate the offline backend on the printer.

## Klippy motion bridge

The real backend lets a qualified in-process supervisor bind the configured serial port and native toolhead to the same Happy Hare dispatcher. The bridge owns one exclusive reactor-compatible connection. It verifies the pinned UID and version/serial, then requires explicit empty-path recovery before any ordinary filament command can move. Pause, disconnect, restart and operation faults close the connection and leave the path locked. Startup and the read-only diagnostic retain their original behavior.

The supervisor supplies the motion profile, calibrated Klippy movement speeds, purge extrusion, and independent live reports for drive idle, shared-path clearance, handoffs and grip. The guarded full-motion path needs edge-aware arrival and cutter inputs. The slot 3 one-shot can use the same hardware binding while ordinary motion stays locked. Each command uses the configured tool map and native Klippy machine coordinates, including the 40 mm K1 purge-bucket clearance where configured. There is no startup activation, background polling or automatic motion retry.

The [AFC CFS driver](https://github.com/AFCProject/AFC-Klipper-Add-On/blob/c95258bd1942d36a0dd80a0103cb9adf0dbf91aa/extras/AFC_CFS.py) uses a Klippy-owned reactor transport and calls the driver from lane load and unload handlers. This bridge follows that ownership model with Happy Hare's tool map and path state as the source of truth. Supervised K1 Max tests cover cold rewind, arrival, gear capture, nozzle priming and a loaded-to-loaded slot 3 cycle. AFC was disabled throughout these tests. The paired-command trial reserves only the two exact dispatches. It requires continuous physical supervision and a final output observation. In the legacy trial configuration, standalone commands and printing remain locked.

Check `mmu.cfs_read_only` for the configured command mode and `mmu.motion_locked` for current manual command availability. Native mode can temporarily lock manual motion during a monitored print. Slicer-driven changes, automatic spool substitution and automatic recovery remain unavailable. Stock Happy Hare operations that rely on an MMU gear stepper, stepper calibration or synchronization have no equivalent on this stock serial CFS.

To build a reproducible source bundle, run `python tools/install_offline.py bundle cfs-happy-hare-read-first.zip`. The bundle includes the integration, patches, configuration templates, runbook, and test fixtures. Upstream source trees are obtained separately.

## Run the tests

Use Python 3.11 or later from this repository. The main suite uses the standard library.

```powershell
python -m unittest discover -s tests -v
```

For the pinned command tests, set these to local source directories and run the same command. The harness checks the command and G-code module fingerprints and applies the patch to a temporary copy. Git must be available on PATH. The test runner uses local files only.

```powershell
$env:CFS_HH_SOURCE = 'C:\path\to\Happy-Hare-c096ee2'
$env:CFS_KALICO_SOURCE = 'C:\path\to\kalico-10fcfc3'
$env:CFS_KLIPPERSCREEN_SOURCE = 'C:\path\to\KlipperScreen-Happy-Hare-Edition-77e076c'
python -m unittest discover -s tests -v
```

`CFS_HH_SOURCE` should contain `extras/mmu` from Happy Hare 4.2.0. `CFS_KALICO_SOURCE` should contain `klippy/gcode.py`, `klippy/mathutil.py`, and `klippy/queuelogger.py` from the December host revision. If either source variable is unset, the runner skips the four pinned proof-of-concept command tests.

The optional touchscreen suite uses an unmodified [KlipperScreen Happy Hare Edition checkout](https://github.com/moggieuk/KlipperScreen-Happy-Hare-Edition/tree/77e076c8a2bd669199a678887a2f6ec5368b8abf). It verifies the source fingerprints before running selected handlers with fake widgets and a recording websocket. Leave `CFS_KLIPPERSCREEN_SOURCE` unset to skip those tests. See the [UI verification notes](docs/fluidd.md#offline-verification) for details.

To exercise the installed integration on Linux, run from the installed disposable Kalico tree with the repo path in `BUNDLE`. Use a disposable Python environment with dependencies from Kalico’s `scripts/klippy-requirements.txt`. The tests load the patched machine and controller, use actual Kalico G-code dispatch and pause/resume code with an in-process host fixture, and exercise the real reactor and pySerial adapter against a local pseudo-terminal. For the additional complete Klippy process startup check, build only the simulator dictionary in the disposable tree. Its G-code and MCU I/O use files.

```bash
cp test/configs/linuxprocess.config .config
make olddefconfig
make -j2 PYTHON="$(command -v python)"
PYTHONPATH=. CFS_KALICO_DICTIONARY="$PWD/out/klipper.dict" python "$BUNDLE/tests/pinned_lifecycle.py" -v
```

## What the offline check exercises

- [Protocol and request session](klippy/extras/cfs_happy_hare/protocol.py) encodes and parses CRC-8 frames, checks four-slot masks, handles fragmented and noisy input, and matches one outstanding request by address and function. It discards queued stale frames before dispatch, quarantines timed-out and ambiguous streams, and verifies the full expected UID and version/serial on a replacement stream.
- [Driver](klippy/extras/cfs_happy_hare/driver.py) implements the candidate original-CFS command subset. [External unit](klippy/extras/cfs_happy_hare/unit.py) sequences those commands and dispatches Happy Hare’s simulated toolhead actions at explicit handoffs. The profile supplies timeouts, stage arguments, settle intervals, capture and release moves, and evidence thresholds.
- [Pinned command patch](patches/happy-hare-c096ee2-external-cfs.patch) routes an attached external unit through the registered `MMU_CHANGE_TOOL` before stock calibration, gear sync, and fallback. The preserved simulator runs that command, its upstream registration wrapper, and Kalico’s G-code argument class. The runner exercises `TOOL`, `GATE`, direct `Tn` command objects, `SKIP_PURGE`, and `RESTORE`.
- [Read-first adapter](klippy/extras/cfs_happy_hare/read_first.py) permits just three complete address-1 wire frames. A single intentional request cycle verifies framing, CRC, response status, payload shape and, when configured, full pinned identity. Strict receive windows, single use per function, and a one-shot lifecycle quarantine observed bad or stale input. Config loading and restart leave the port closed. No evidence of real CFS motion is inferred from reads.

| Operation | Confirmation required |
| --- | --- |
| Load | Verify the selected inlet and sample the wheel before motion. Run stock feed stages 0, 4, 5, and 6. During stage 4’s active feed, poll stage 5 for signed forward wheel progress and watch the configured `!ToolHead:PC14` for a fresh arrival edge. After the stage-6 reply, check the buffer and selected hub channel, then require a verified handoff and continued arrival presence before bounded extruder capture. Require fresh grip evidence and confirm print mode and the expected slot before purge, restore, and state commit. |
| Unload | Quiesce CFS motion before parking and cutting. The separate full-depth cutter switch must start released, trigger freshly during advance, and stay released for the configured interval after withdrawal. Then send retract START, dispatch the short extruder release at the verified handoff, and send FINISH. Require the clear arrival switch, a successful FINISH reply, and shared-path clearance before feeding the next gate. |
| Fault | Latch the path unknown and pause via a state-only host callback. Failures dispatch zero follow-up motion. An explicit abort attempts a connection-motor STOP only on a reconciled link. The reply acknowledges the command. Independent evidence is required to establish motor idle. |
| Recovery | Reconnect performs identity checks and preserves the lock. Explicit empty-path confirmation requires the filament switch, shared-path evidence, connection mask, and motor idle. That confirmation updates the path state. Resuming a print is a separate host action. |

## Hardware evidence still needed

The PTY and fake endpoints exercise framing, ordering, and host I/O. They cannot establish CH340/RS-485 buffering, direction control, device identity, firmware reply shapes, turnaround timing, or isolation from a previous bus owner. There is no wire transaction ID, so an identical replay in the matching window is inherently ambiguous. The K1 Max passed the pinned handshake. Further live operation needs stage characterization, motor-idle and grip evidence, plus cutter edge recording on the configured switch.

The [supervised buffer grip trial](docs/buffer-grip-test.md) describes the planned tension and compression checks, the prerequisites for putting load on the filament path, and an offline evidence evaluator with a synthetic replay.

The [supervised slot 3 cycle](docs/supervised-slot3-cycle.md) records the K1 Max unload and the pinned Happy Hare rehearsal. The [attended load record](docs/supervised-slot3-load.md) covers the K1 Max bucket route, separate arrival and grip permits, and the nozzle trials. Both the supervised nozzle tests and the opt-in manual path restrict stock buffer control to a verified purge interval. These tests use the K1 Max test setup's sensor layout, PETG target and travel estimates.

The fork’s buffer-aware pre-cut option pairs each bounded pre-cut extruder retract with a CFS buffer retrude trigger. It needs separate validation of buffer travel, motor handoff, and retained extruder grip at cut time before inclusion in the sequence. [Fork toolchange macro](https://github.com/Riccorbypro/cfs-klipper/blob/3d789d0384e97baa4225536a7fb2e10f4b6966b7/macros/direct_toolchange.cfg)

## Provenance

- The [prime replay fixture](tests/fixtures/k1_max_prime_observations.json) contains relative measurements from the attended K1 Max run on 12 December 2026. It omits the device identity and local permit data.

- The wire framing and candidate original-CFS commands follow the pinned K1C reference. The [frame fixtures](tests/fixtures/k1c_wire_examples.json) identify which vectors were republished from `ityshchenko/klipper-cfs` captures and which came from the K1C project’s tests. [Protocol reference](https://github.com/tomaspakosta/k1c-cfs-klipper/blob/127ed025d8e53ba3fbeeab8c7f4a1e0b3c60466e/docs/PROTOCOL.md) · [Upstream test vectors](https://github.com/tomaspakosta/k1c-cfs-klipper/blob/127ed025d8e53ba3fbeeab8c7f4a1e0b3c60466e/tests/test_protocol.py)
- The load and unload choreography was cross-checked against AFC’s `AFC_CFS.py`, including the local checkout at `d453a77cbac3e29dd95d7b09ead53957e43c24de`. Copyright © 2026 AFCProject. The source credits Mikeinredding and Jean-Claude Van Code for the original CFS support. [Pinned AFC driver](https://github.com/AFCProject/AFC-Klipper-Add-On/blob/bf301ada6406612072815013f7524fbe863fd3ec/extras/AFC_CFS.py) · [Local checkout revision](https://github.com/mikeinredding/afc-creality-cfs/tree/d453a77cbac3e29dd95d7b09ead53957e43c24de)
- The Riccorbypro fork informed fresh filament confirmation and the separate buffer-aware pre-cut option. [Experiment revision](https://github.com/Riccorbypro/cfs-klipper/tree/bf47d119972beb475f23b0923b38bd762ed187b6) · [First-load branch revision](https://github.com/Riccorbypro/cfs-klipper/tree/3d789d0384e97baa4225536a7fb2e10f4b6966b7)
- The Creality Hi data documents a separate printer and CFS configuration. It was reviewed as a choreography reference. Command compatibility across the Hi, K1/K2 variants, and CFS-C is unverified. [Hi capture provenance](https://github.com/gitstonelabs/creality-cfs-klipper/tree/16309d8547215e8137b00e5037ea8ec61d6b2a6b/captures)
- The patches modify Happy Hare GPLv3 code, copyright © 2022–2026 moggieuk. Klippy’s native pause implementation is from the pinned Kalico tree and credits Eric Callahan. Identities and calibrations in the fixtures are synthetic. The rewind regression tests use the observed slot 3 endpoint readings and timings documented in the [trial record](docs/supervised-slot3-cycle.md). This repository is licensed under [GPL version 3](LICENSE).
