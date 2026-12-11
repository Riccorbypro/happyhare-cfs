# Happy Hare for the original Creality CFS

This offline proof of concept targets Johnny’s four-slot CFS with its stock firmware. The archived profile uses a CH340 USB-to-RS-485 adapter at 230400 baud, 8N1, box address 1, and a version prefix of `113`, consistent with application 1.1.3. The full identity and board and bootloader revisions are unknown. The test box uses a synthetic UID, serial, and calibration.

## Run the tests

Use Python 3.11 or later from this repository. The main suite uses the standard library.

```powershell
python -m unittest discover -s tests -v
```

For the pinned command tests, set these to local source directories and run the same command. The harness checks the command and G-code module fingerprints and applies the patch to a temporary copy. Git must be available on PATH. The test runner uses local files only.

```powershell
$env:CFS_HH_SOURCE = 'C:\path\to\Happy-Hare-c096ee2'
$env:CFS_KALICO_SOURCE = 'C:\path\to\kalico-10fcfc3'
python -m unittest discover -s tests -v
```

`CFS_HH_SOURCE` should contain `extras/mmu` from Happy Hare 4.2.0. `CFS_KALICO_SOURCE` should contain `klippy/gcode.py`, `klippy/mathutil.py`, and `klippy/queuelogger.py` from the December host revision. If either source variable is unset, the runner skips the pinned command tests. [Happy Hare c096ee2](https://github.com/moggieuk/Happy-Hare/tree/c096ee2159b87896bc3c072efdc40ca90774e300) · [December Kalico 10fcfc3](https://github.com/pellcorp/kalico-rpi/commit/10fcfc39ad218a28e73371ff7a43de58a7334a22)

## What the proof of concept exercises

- [Protocol and request session](klippy/extras/cfs_happy_hare/protocol.py) encodes and parses CRC-8 frames, checks four-slot masks, handles fragmented and noisy input, and matches one outstanding request by address and function. It discards queued stale frames before dispatch, quarantines timed-out and ambiguous streams, and verifies the full expected UID and version/serial on a replacement stream.
- [Driver](klippy/extras/cfs_happy_hare/driver.py) implements the candidate original-CFS command subset. [External unit](klippy/extras/cfs_happy_hare/unit.py) sequences those commands and dispatches Happy Hare’s simulated toolhead actions at explicit handoffs. The profile supplies timeouts, stage arguments, settle intervals, capture and release moves, and evidence thresholds.
- [Pinned command patch](patches/happy-hare-c096ee2-external-cfs.patch) routes an attached external unit through the registered `MMU_CHANGE_TOOL` before stock calibration, gear sync, and fallback. The integration tests run that command, its upstream discovery and registration wrapper, and Kalico’s G-code argument class. The host state, transport, and mechanism are simulated. The runner exercises `TOOL`, `GATE`, direct `Tn` command objects, `SKIP_PURGE`, and `RESTORE`. Slicer-specific arguments and `SKIP_TIP=1` are rejected in the prototype.

| Operation | Confirmation required |
| --- | --- |
| Load | Verify the requested physical slot, then feed through stages 0, 4, and 5. Johnny’s `!ToolHead:PC14` is above the extruder gears. Stage 5 needs a fresh clear-to-triggered edge and continuous presence through the handoff. Bounded captures around stages 6 and 7 require separate fresh grip evidence. Confirm print mode and the expected slot before purge, restore, and state commit. |
| Unload | Quiesce CFS motion before parking and cutting. The separate full-depth cutter switch must start released, trigger freshly during advance, and stay released for the configured interval after withdrawal. Then send retract START, dispatch the short extruder release at the verified handoff, and send FINISH. Require the clear arrival switch, a successful FINISH reply, and shared-path clearance before feeding the next gate. |
| Fault | Latch the path unknown and pause via a state-only host callback. Failures dispatch zero follow-up motion. An explicit abort attempts a connection-motor STOP only on a reconciled link. The reply acknowledges the command. Independent evidence is required to establish motor idle. |
| Recovery | Reconnect performs identity checks and preserves the lock. Explicit empty-path confirmation requires the filament switch, shared-path evidence, connection mask, and motor idle. That confirmation updates the path state. Resuming a print is a separate host action. |

## Boundaries for a later hardware milestone

The wire format has no transaction ID. A timed-out stream stays quarantined. A replacement transport uses a new connection epoch and must establish a genuinely isolated stream so delayed bytes cannot cross into a new session. A duplicate arriving during a later same-function request on an otherwise healthy stream is indistinguishable from a valid reply. A plausible incomplete frame can hold the parser until a deadline. Both conditions require validation against the actual adapter and box.

The complete Happy Hare controller and unit lifecycle, persistence, state-only pause, real reactor serial transport, and live motion interlocks still need implementation and validation. The stock pause helper can park or restore the toolhead, so it cannot directly fulfill the state-only pause contract. The actual box’s identity reply shape, keepalive, accepted stage statuses and arguments, print and connection status, motor-idle and grip evidence, and shared-path clearance signal remain unverified. The cutter switch pin and polarity still need identification. Hardware handshake and supervised motion require separate explicit approvals.

The fork’s buffer-aware pre-cut option pairs each bounded pre-cut extruder retract with a CFS buffer retrude trigger. It needs separate validation of buffer travel, motor handoff, and retained extruder grip at cut time before inclusion in the sequence. [Fork toolchange macro](https://github.com/Riccorbypro/cfs-klipper/blob/3d789d0384e97baa4225536a7fb2e10f4b6966b7/macros/direct_toolchange.cfg)

## Provenance

- The wire framing and candidate original-CFS commands follow the pinned K1C reference. The [frame fixtures](tests/fixtures/k1c_wire_examples.json) identify which vectors were republished from `ityshchenko/klipper-cfs` captures and which came from the K1C project’s tests. [Protocol reference](https://github.com/tomaspakosta/k1c-cfs-klipper/blob/127ed025d8e53ba3fbeeab8c7f4a1e0b3c60466e/docs/PROTOCOL.md) · [Upstream test vectors](https://github.com/tomaspakosta/k1c-cfs-klipper/blob/127ed025d8e53ba3fbeeab8c7f4a1e0b3c60466e/tests/test_protocol.py)
- The load and unload choreography was cross-checked against AFC’s `AFC_CFS.py`, including the local Johnny checkout at `d453a77cbac3e29dd95d7b09ead53957e43c24de`. Copyright © 2026 AFCProject. The source credits Mikeinredding and Jean-Claude Van Code for the original CFS support. [Pinned AFC driver](https://github.com/AFCProject/AFC-Klipper-Add-On/blob/bf301ada6406612072815013f7524fbe863fd3ec/extras/AFC_CFS.py) · [Local checkout revision](https://github.com/mikeinredding/afc-creality-cfs/tree/d453a77cbac3e29dd95d7b09ead53957e43c24de)
- The Riccorbypro fork informed fresh filament confirmation and the separate buffer-aware pre-cut option. [Experiment revision](https://github.com/Riccorbypro/cfs-klipper/tree/bf47d119972beb475f23b0923b38bd762ed187b6) · [First-load branch revision](https://github.com/Riccorbypro/cfs-klipper/tree/3d789d0384e97baa4225536a7fb2e10f4b6966b7)
- The Creality Hi data documents a separate printer and CFS configuration. It was reviewed as a choreography reference. Command compatibility across the Hi, K1/K2 variants, and CFS-C is unverified. [Hi capture provenance](https://github.com/gitstonelabs/creality-cfs-klipper/tree/16309d8547215e8137b00e5037ea8ec61d6b2a6b/captures)
- The patch modifies Happy Hare’s GPLv3 command file, copyright © 2022–2026 moggieuk. The test harness loads source from the user’s local reference directories. The local November Kalico reference was `112a658b`. This repository is licensed under [GPL version 3](LICENSE).
