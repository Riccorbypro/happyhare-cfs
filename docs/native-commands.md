# Manual Happy Hare commands on the original CFS

**Offline tested.** This opt-in mode lets Fluidd and KlipperScreen Happy Hare
Edition send normal Happy Hare commands. After initial empty-path verification,
Load, Unload and Change Tool run without an operator helper, receipt file or
per-move permit. A command can heat the nozzle and move the printer immediately.
Keep both physical stops within reach and watch each operation. Leave this
mode off on a machine used for prints or receiving automated G-code.

## One-time configuration after qualification

1. Check the [pinned installation](../README.md#check-compatibility-first) and
   [exclusive ownership and identity](read-handshake.md). Keep AFC absent.
   Use the pinned address-1 stock CFS with a confirmed device path and both
   complete identity payloads. Store those locally.
2. Complete the existing `[mmu_unit cfs]` in the [single config](../config/cfs-read-only.cfg).
   Select `hardware_backend: klippy` and `k1_purge_bucket: True`. Configure
   the arrival switch above the gears, cutter, optional bypass switch, safe Y,
   safe Z of at least 40 mm, purge point and the two XY cutter points. The
   cutter approach and full-depth points must have the same X, with increasing
   Y behind the clearance line. Check the entire path and travel limits on
   the specific machine before enabling a gate.
3. Use passive inputs. A reused `toolhead_sensor` must stay enabled with no
   `insert_gcode` option or forced check on print start. A reused cutter
   button must have empty press and release scripts. Direct pins can record
   edges themselves. Keep the printer's normal `[pause_resume]`, `[respond]`,
   `[virtual_sdcard]`, print statistics, bed heater and single extruder.
4. Save the real gate profiles and tool mapping in the Happy Hare UI. This
   implementation uses the tested K1 travel envelope and a **260 °C PETG**
   profile. Editing a label never authorizes a gate. Every enabled gate needs
   separate physical qualification for this material, path and rewind length.
5. Only after qualification, set the following option in that same unit
   section and restart Klippy. Omission keeps the original read-first behavior.
   This example restricts motion to physical slot 3, which is gate 2.

   ```ini
   native_gates: 2
   ```

   The parser accepts a comma-separated list of unique zero-based gate
   numbers. Do not enable other slots based on a simulated result. In native
   mode the old trial permits and local operator endpoints are unavailable.

## At startup and after restart

The driver starts **Unknown**, with the serial port closed. It does not
restore a loaded tool from a file. Inspect the shared path before homing.
If filament is present, leave motion locked and resolve the occupied path
separately. A tip at the arrival switch gives no evidence of gear grip.

With a physically empty shared tube, stationary drive, safe homed XYZ,
head in front of the service area, unobstructed cutter and bucket, and
heater targets off, use **MMU → Recover**. When the readings are clear,
choose **Verify empty**. The console equivalent is `MMU_RECOVER LOADED=0`.
That command represents the operator's empty-path check and independently
verifies the pinned box, IDLE mode, empty hub, stable clear arrival switch,
released cutter, bypass, buffer and stationary wheel. It sends no motion
or heat. A screen declaration of a tool, gate or loaded state cannot
override the physical checks. A failed operation needs inspection and a
restart before a new empty-path verification.

## Everyday controls

Use the native MMU controls. The examples assume the identity tool map.
Check **MMU Status** and the physical result after each action.

| Action | Console equivalent | Behavior |
| --- | --- | --- |
| Check all gates | `MMU_CHECK_GATES` | Refresh the pinned inlet, hub, buffer and wheel snapshot. |
| Select while empty | `MMU_SELECT GATE=2` or `MMU_SELECT TOOL=2` | Choose a mapped target without motion. An explicit tool preserves its identity if several tools share a gate. |
| Load | `MMU_LOAD` or `MMU_LOAD TOOL=2` | Park, feed to a fresh arrival, verify gear capture, purge and exit. |
| Unload | `MMU_UNLOAD` | Cut, release and rewind the confirmed source, verify clearance, exit straight forward and retain the tool for reloading. |
| Change tool | `T2`, `MMU_CHANGE_TOOL TOOL=2` or `MMU_CHANGE_TOOL GATE=2` | Load when empty. For a different gate, validate both routes before cutting and verify clearance before feeding. A same-gate request rechecks the path without a cut or feed. |

The command owner freezes the tool map, verifies the selected inlets and
checks the encoder against the last accepted position. It checks IDLE and
the hub again before feeding. The wire allowlist for each stage uses only
the appropriate source or destination mask. The legacy slot 3 permits
remain restricted to gate 2.

A cut requires released → full depth → stable release. Retract START must
produce signed reverse travel, tension and a quiet wheel before the 12 mm
extruder release. FINISH needs its own reply, a clear toolhead edge, empty
hub and verified rewind window. Loading uses stages 0 → 4 → 5 → 6 with
fresh arrival, settling and continued presence. Compression must release
during bounded gear uptake. The purge budget includes uptake and totals
150 mm with at most six stock refills. The driver checks IDLE and the
wheel again, exits via safe Y, keeps Z at clearance and preserves logical
E. It never automatically returns XY to the previous position.

## Limits and interruption

* Loaded means the sensor checks, grip, commanded purge and final path
  checks passed. Verify nozzle output and hopper return visually. A quiet
  encoder measures filament travel. It cannot establish shaft stop or
  exclude motor slip. The driver leaves `hub_idle_confirmed` false.
* Stop physically for binding, grinding, unexpected travel, an incorrect
  spool, persistent drive or compression, a loose tube or lost extrusion.
  A software pause can be delayed by Klippy's command queue. The pinned
  pause and cancel API requests flag an active move before waiting for the
  queue. An already active feed can still perform bounded stage 5 polls
  and the stage 6 handoff. No automatic retry, park, restore or resume
  follows an interruption.
* The UI publishes the current action, direction, next tool, selected gate,
  recent sensor snapshot, `cfs_native_gates`, `cfs_faulted` and
  `motion_locked`. During a transaction the previous path is hidden.
  Restart, a contradictory reading or an uncertain result leaves the path
  unknown. A missing destination alone preserves a rechecked source.
* Print jobs, slicer-driven changes, continuous print-time buffer control,
  automatic runout substitution, bypass motion, skip options, gear sync
  and automatic position restore remain outside this mode. A G-code sender
  can issue the same commands as a human. Restrict access accordingly.
* To disable native operation, wait for confirmed idle, remove
  `native_gates` and restart Klippy. Confirm Unknown, motion locked and
  a closed port. The [installer rollback](../README.md#install-and-roll-back-in-a-disposable-tree)
  removes the overlay separately.

## Verification scope

`tests/pinned_lifecycle.py` uses the actual patched Happy Hare dispatcher
and pinned Kalico parser. Simulated hardware exercises a remapped gate,
a tool alias, cross-gate cut and reload, invalid routes, disconnection,
interrupted feed, lost replies and logical E preservation. A separate
full Klippy process uses a dummy MCU and no CFS port. The frame tests
check all four masks. These tests supply synthetic switches, temperatures
and travel. They do not qualify a printer or a second physical spool.
