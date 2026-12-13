# Manual Happy Hare commands on the original CFS

**Supervised testing in progress.** This opt-in mode lets Fluidd and KlipperScreen Happy Hare
Edition send normal Happy Hare commands. After initial empty-path verification,
Load, Unload and Change Tool run without an operator helper, receipt file or
per-move permit. A command can heat the nozzle and move the printer immediately.
Keep both physical stops within reach and watch each operation. Only the optional [monitored SD mode](flowguard.md#supervised-virtual-sd-printing)
supports a print. Disable automatic job queues and external command scripts.

## One-time configuration after qualification

1. Check the [pinned installation](../README.md#check-compatibility-first) and
   [exclusive ownership and identity](read-handshake.md).
   Use the pinned address-1 stock CFS with a confirmed device path and both
   complete identity payloads. Store those locally.
2. Edit [mmu_hardware_cfs.cfg](../config/mmu_hardware_cfs.cfg) for the backend and sensors.
   Set travel geometry in [mmu_macro_vars.cfg](../config/mmu_macro_vars.cfg).
   Select `hardware_backend: klippy` and `k1_purge_bucket: True`. Configure
   the arrival switch above the gears, cutter, optional bypass switch, safe Y,
   safe Z of at least 40 mm, purge point and the two XY cutter points. The
   cutter approach and full-depth points must have the same X, with increasing
   Y behind the clearance line. Check the entire path and travel limits on
   the specific machine before enabling a gate. Optional paired `service_min` and
   `service_max` XYZ values narrow the service route within homed limits.
3. Use passive inputs. A reused `toolhead_sensor` must stay enabled with no
   `insert_gcode` option or forced check on print start. A reused cutter
   button must have empty press and release scripts. Direct pins can record
   edges themselves. Keep the printer's normal `[pause_resume]`, `[respond]`,
   `[virtual_sdcard]`, print statistics, bed heater and single extruder.
4. Check the real spools, the Happy Hare tool map and the temperature for
   each material. Qualify each gate separately for the material, heater,
   path, cutter and rewind length. UI labels cannot authorize a gate.
5. Set the profiles in [mmu_parameters_cfs.cfg](../config/mmu_parameters_cfs.cfg). Enable only qualified gates
   and restart Klippy. The example defines four profiles and enables only
   physical slot 3, which is gate 2.

   ```ini
   native_gates: 2
   native_profiles: 0=ASA-CF@270, 1=ABS@270, 2=PETG@260, 3=PLA@240
   ```

   `native_gates` accepts unique zero-based gate numbers separated by
   commas. Omitting it keeps motion locked, even with profiles present.
   In native mode the old trial permits and local operator endpoints are
   unavailable. Historical slot 3 trials remain fixed at 260 °C PETG.

## Material temperatures

`native_profiles` associates each physical gate with a material and a
temperature in °C. The four supported pairs are shown above. A profile
can be assigned to any gate. Include each enabled gate exactly once.
Tool aliases use the same physical gate profile. If you omit the setting,
every gate used for native motion requires the existing Happy Hare
**PETG, 260 °C** label.

With explicit profiles, an unlabelled gate can use its configured pair.
A conflicting material or positive temperature in a saved Happy Hare
profile blocks the operation. Check both fields in Fluidd after changing
spools. KlipperScreen preserves the old temperature when editing material.
The heater target always comes from the configured pair. Editing UI
labels never requests heat.

The outgoing profile governs the cut and 12 mm gear release. The incoming
profile governs grip and purge. The controller checks both profiles before
cutting or feeding. Each heated stage requires a stable temperature within
2 °C of target. Grip stays within 2 °C. Cutting, release and purge require
temperatures within 5 °C. The full band must clear the extruder's minimum
extrusion temperature and stay below its configured maximum. A 270 °C
target requires `max_temp` above 275 °C. Keep the printer's hardware limits
unchanged. Each heated stage returns the target to zero on exit.

An unload can leave cut filament inside the nozzle. Happy Hare retains the
last purged material in `mmu.cfs_nozzle_residual` across unload, selection
and tool remapping. Equal or higher target temperatures may proceed after
the usual checks. A lower target blocks a direct change **before the cut**
and a separate load **before the feed**. For example, ABS to PLA remains
blocked after unloading ABS. A compatible lower-temperature transition needs
separate nozzle clearance and inspection. Restarting alone cannot clear
material from the nozzle.

## At startup and after restart

The driver starts **Unknown**, with the serial port closed. It does not
restore a loaded tool from a file. Inspect the shared path before homing.
If filament is present, leave motion locked and resolve the occupied path
separately. A tip at the arrival switch gives no evidence of gear grip.
The previous nozzle material is unknown after restart. Before confirming
an empty path, confirm that the nozzle is clear of incompatible
residue for the intended first load. If uncertain, leave motion locked.
Neither PC14 nor the hub sensors can verify the inside of the nozzle.

With a physically empty shared tube, stationary drive and heater targets
off, use **MMU → Recover**. This read works before homing XYZ.
When the readings are clear,
choose **Verify empty**. The console equivalent is `MMU_RECOVER LOADED=0`.
That command represents the operator's empty-path check and independently
verifies the pinned box, IDLE mode, empty hub, stable clear arrival switch,
released cutter, bypass, buffer and stationary wheel. It sends no motion
or heat. A screen declaration of a tool, gate or loaded state cannot
override the physical checks. A failed operation needs inspection and a
restart before a new empty-path verification.

With XYZ unhomed, a successful verification shows **Unloaded** with
motion locked. The check has no movement adapter. Clear the plate, nozzle,
cutter and bucket, then home the printer before any Load or tool change.
The driver checks XYZ and the service route again before motion. A new
toolhead switch transition invalidates the verified path.

After a native fault, first confirm that the drive has stopped. **Check
Gate** and **Check All Gates** can refresh sensors during a locked pause
when the printer queue is idle, the heater targets are off, the adapter is
free and no print or trial is active. The check preserves the fault and
cannot change the path or enable recovery. A failed serial link still
requires inspection and restart.

### Rewinding a known strand after restart

If the source spool, material and physical grip in the gears have been
independently confirmed, a supervised startup rewind can return to an
empty tube. The arrival switch alone is insufficient. Use this only at
both physical stops, with the tube seated, a clear route to the cutter
and bucket, the spool free to rewind, the drive quiet, XYZ safely homed,
both heater targets off and the nozzle at or below 50 °C.

Run `MMU_CHECK_GATES`. Within 60 seconds the following example can
**heat, cut, release and rewind** physical slot 3. It requires its gate
to be enabled, uniquely mapped, present at the inlet and the only strand
in the hub. The buffer must be neutral and the arrival switch must stay
present. Verify the actual source before using this example.

```gcode
MMU_UNLOAD RECOVERY_GATE=2 CONFIRM=GRIPPED_AT_CUTOFF
```

The driver rechecks the pinned box, encoder, sensors and configured
material. It cannot feed, purge, repeat the rewind or mark the source as
loaded. After success it retains the source material as nozzle residue
and leaves ordinary motion locked. Inspect take-up, the empty shared path
and drive stop before using **Verify empty**. Never restart to repeat an
interrupted cutter stroke, START or FINISH.

### Supervised recovery of a stopped warmup

This narrow recovery applies to a recorded **slot 3 PETG load stopped
before the first extruder step** on the tested K1 layout. A screen showing
three triggered switches is insufficient. Leave filament in place and
keep normal Load locked. Never send a second feed to an occupied inlet.

* The local supervisor checks the original empty preflight, raw stage 5
  encoder replies, one recorded arrival edge, stage 6 reply, no grip or
  heat on arrival, and unchanged E through the straight exit. Check for a
  stationary wheel before and after cold homing. The extruder must be
  disabled before the continuation. Missing evidence rules out this route.
* With the operator at both stops, confirm a clear plate, nozzle, bucket
  and travel path, seated tube, compressed buffer, quiet drive and free
  spool. The separate neutral procedure below requires a free neutral
  buffer instead. Home cold from outside the service area. Recheck the
  pinned box and continuous PC14 presence. Stop if the buffer or route
  changes during homing.
* The supervisor must provision a private, owner-only
  `~/.cfs-happy-hare/warmup.json` for this Klippy process. The receipt
  binds the validated history to the pinned identity and exact post-home
  gate check. It expires with that check after 60 seconds or two hours
  after the original arrival, whichever comes first. For a compressed
  start only, use `MMU_LOAD RECOVERY_GATE=2 CONFIRM=ARRIVED_AT_CUTOFF`.
  The installer and ordinary UI actions do not issue receipts. A
  durable marker spends the arrival before any transport or movement.
  Preserve it across restarts, including after cancellation or a timeout.
* The command rechecks IDLE, wheel, hub, inlets and compression before
  and after bucket entry at Z ≥ 40 mm. It uses only the guarded grip
  and purge path. There are no feed stages, cutter strokes or retracts.
  PRINT still drives **powered buffer refills**. The existing limits of
  150 mm total extrusion including grip and six refills remain in force.
  Verify the nozzle output, hopper return and quiet drive in person.

Native commands allow an additional 3 mm of measuring-wheel error in
settling checks after IDLE, grip checks and the upper rewind limit.
Set the pre-arrival ceiling in `mmu_parameters_cfs.cfg` under
`[mmu_unit cfs]`.

```ini
native_feed_max_mm: 1500
```

The example config shares the 1500 mm ceiling across all four slots.
Older configs that omit the setting use 1046 mm. Enter the full ceiling,
including your allowance for encoder error. Existing configs can use
`native_gate_feed_max_mm` with zero-based physical gate numbers to set
individual overrides. Omit it to use the shared value on every gate.
Restart Klippy to apply edits.

The ceiling bounds feed while PC14 is clear. A fresh PC14 edge triggers
stage 6, then the native driver checks travel from the last pre-edge
sample and verifies the settled wheel, toolhead switch, buffer and hub
route. The qualified slot 3 PETG path also keeps an absolute capture
peak limit 1 mm above its pre-arrival ceiling.

The slot 3 PETG arrival allows the same
tolerance for a prompt spring-back after the stage 6 reply. The settle
window starts over after the spring-back. Renewed forward travel,
excessive further recoil, loss of compression, and a change at PC14 or
the shared hub still abort the arrival. A recorded timeout with this
spring-back signature can use the same one-shot warmup receipt if the
raw reply and sensor history validate and the fresh readings are stable.

The compressed slot 3 PETG warmup checks
every overlapping second, including the bracketing sample, with a
3.003 mm window and a 3.010 mm total span. It still rejects sample gaps
over 0.35 s. PC14 and the buffer must still make their required
transitions, and the commanded extrusion and time limits retain their
existing bounds. An encoder window alone cannot confirm that a motor
stopped.

During a native PETG load at 260 °C, the buffer can relax from
compression to neutral before the first extruder step. The driver accepts
one such transition while the pinned CFS reports IDLE, the route and
PC14 remain stable, and the wheel stays within the warmup limits. It
waits for the neutral-start temperature dwell and uses the guarded
extruder draw to prove sustained tension before enabling refills.

The supervised slot 2 startup recovery also accepts a saved T1 arrival
that completed stage 6, then stopped on a compression-to-neutral change
before any extruder draw. It checks the original feed against the
configured travel limit, requires continuous PC14 presence through the
straight exit, and requires pinned IDLE checks with unchanged filament
before and after cold homing. With this evidence and an owner-only
receipt, `MMU_LOAD RECOVERY_GATE=1 CONFIRM=NEUTRAL_AT_CUTOFF` attempts grip
and purge on the held strand. The normal T1 and Load commands do not
create these receipts.

#### If compression was already lost while cold

A change to neutral invalidates the compressed continuation. Do not use
the new wheel position as if the earlier ramp had stayed still. The
separate supervised neutral test requires the original evidence, visual
confirmation of the orange PETG path, seated tube, free neutral buffer
and quiet drive, plus two independent pinned IDLE observations of at
least three seconds each. Record these with E untouched and disabled,
heaters off, the same slot at the hub and no recorded PC14 transitions.
Both windows together must fit the original 0.003 mm band. The last
window expires after 30 minutes. Reject any net forward displacement
or more than 0.25 mm backward between the earlier cold endpoint and
these new readings. This experimental screen borrows the IDLE spring-back
cap. The endpoints cannot explain motion between checks.

Only the matching neutral receipt allows
`MMU_LOAD RECOVERY_GATE=2 CONFIRM=NEUTRAL_AT_CUTOFF`. Both options spend
the **same** original arrival. There is no automatic fallback. A fresh
gate check and the in-command IDLE windows must agree with the neutral
reference. The 0.003 mm wheel limit applies throughout neutral heating
and grip. Require 15 seconds at 258–262 °C before drawing in 1 mm steps
at 1 mm/s, at most 26 mm. Only sustained tension after the draw permits
PRINT. Hold E still for the initial 24–28 mm refill into compression.
Count it against the same six-refill budget. The recorded load and
neutral windows passed offline replay. Physical completion of this
continuation remains unverified.

## Everyday controls

Use the native MMU controls. The examples assume the identity tool map.
Check **MMU Status** and the physical result after each action.

| Action | Console equivalent | Behavior |
| --- | --- | --- |
| Check all gates | `MMU_CHECK_GATES` | Refresh the pinned inlet, hub, buffer and wheel snapshot. |
| Check [FlowGuard](flowguard.md) | `MMU_FLOWGUARD` | Report native purge and SD print monitoring, last draw, refill count and any latched cause. |
| Select while empty | `MMU_SELECT GATE=2` or `MMU_SELECT TOOL=2` | Choose a mapped target without motion. An explicit tool preserves its identity if several tools share a gate. |
| Load | `MMU_LOAD` or `MMU_LOAD TOOL=2` | Park, feed to a fresh arrival, verify gear capture, purge and exit. |
| Unload | `MMU_UNLOAD` | Cut, release and rewind the confirmed loaded source. An eligible interrupted arrival opens the cold rewind dialog below. |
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

For the qualified slot 3 PETG path, the approach limit is 1,043 mm up to
the fresh toolhead edge. The post-edge check caps total peak travel at
1,044 mm and still limits travel from the last pre-edge reading to
24.1 mm. Every settling sample must match the hub and compression
switches. Only the independently bounded early-recoil case can use
the additional read-only dwell.

The native slot 3 PETG load can also accept one compression-to-neutral
transition during capture. It requires continuous toolhead and hub
presence, a quiet wheel, unchanged inlets and no more than 0.05 mm of
reverse travel. A separate pinned IDLE window verifies neutral before
heating. Grip then uses 1 mm steps with the existing 26 mm limit and
requires sustained tension before the first refill. A bounce back to
compression or a tension reading during capture still stops the load.

## Cold rewind after a settling timeout

A manual load from empty can reach the arrival switch and time out waiting
for the filament to settle. The controller keeps the path **Unknown**.
When it has a valid stage 6 reply, a continuous arrival edge, matching
compressed route, a stationary printer and no gear uptake or heating,
it retains the gate and travel for the diagram. `MMU_STATUS` and
`mmu.cfs_cold_rewind.stage` identify the available recovery step.

1. Leave the tube and strand untouched. Use **Unload** once the drive is
   quiet and the printer is cold. Check the slot number in the dialog.
   If the tip may be gripped, the path has changed or the CFS lost power,
   stop. Keep clear of the mechanism and watch the spool from the cutoff.
2. Confirm the short pull. The driver rechecks the parked printer, pinned
   identity, IDLE, inlet and hub switches, buffer and stationary wheel,
   then sends IDLE and one retract START. Cut CFS power for binding,
   grinding, accumulating slack, a different spool moving or drive beyond
   seven seconds. The host timeout cannot stop the motor.
3. Confirm **Finish rewind** only after the short pull stops cleanly. The
   next session verifies the same route and stopped wheel again. It can
   send one FINISH. Use the same stop conditions and a 30 second limit.
4. Confirm **Verify empty** only after clean take-up and natural stop,
   with the shared path empty and nozzle clear for the next material.
   A successful FINISH, signed reverse travel, a fresh falling edge,
   clear hub and a separate stationary observation are required before the
   controller clears this manual pause. The final check only reads the box.

No homing, XYZ motion, cutting, extrusion, heating, resume or forward feed
is part of this recovery. If the head remains in the bucket, exit straight
forward at safe Z before homing or crossing the rear service area. An
unanswered prompt expires after two minutes. **Unload** reopens the
current step for up to 30 minutes from the incident. Never replay console
history. A failed exchange locks the path without retrying either stroke.

Restart discards the recovery state. A separate one-use migration for a
previously recorded slot 3 incident checks two private snapshots, pinned
identity and the complete pre-update trace. It requires explicit import
before any motion and does not reconstruct a path from switch levels.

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
* For a stop before or during grip, save `mmu.cfs_load` before restarting.
  `capture` reports the phase, wheel anchor, span limit, prior extrusion
  and attempted and completed millimetres of grip in the current call.
  `capture_samples` retains up to 32 recent wheel readings, including the
  reading that crossed the limit. Each includes the running low, high and
  span. Buffer and heater values appear only when actually sampled.
  Starting the nozzle phase replaces this history. The final grip result
  and purge counters remain under `grip` and `nozzle`.
* General slicer files, in-print tool changes,
  automatic runout substitution, bypass motion, skip options, gear sync
  and automatic position restore remain outside this mode. A G-code sender
  can issue the same commands as a human. Restrict access accordingly.
* To disable native operation, wait for confirmed idle, comment out the print and FlowGuard options, native gates and profiles, then restart Klippy. Confirm Unknown, motion locked and
  a closed port. The [installer rollback](../README.md#install-and-roll-back-in-a-disposable-tree)
  removes the overlay separately.

## Verification scope

The test printer was a K1 Max running a custom mainboard and standard
Kalico firmware. A supervised slot 3 test completed a hot cut, gear release
and rewind.
The normal reload reached the toolhead switch and received the stage 6
reply. The encoder was still easing back at the settling deadline, so
the driver paused before grip and purge. A later supervised load from
an empty path passed arrival settling but exceeded the stationary wheel
band during warmup, before any extruder step. Both stops leave the path unknown.
Do not repeat the feed into an occupied switch or declare it loaded.

A subsequent supervised test completed the cut and rewind through
`MMU_UNLOAD`. `MMU_LOAD` reached PC14 but paused after a 0.31 mm
spring-back. The retained trace validated the arrival, and the operator
resumed grip and purge at 260 °C with the existing filament at PC14.
The operator saw PETG exit the nozzle. Happy Hare paused at the sixth
refill after 146 mm of combined grip and purge, four millimetres before
the 150 mm target. The driver verified IDLE, shut off the heater and
exited the bucket at Z40. Two later reads showed a neutral buffer.
This was a witnessed purge with a supervised continuation.

`tests/pinned_lifecycle.py` uses the actual patched Happy Hare dispatcher
and pinned Kalico parser. Simulated hardware exercises all four material
profiles, a remapped gate, a tool alias, cross-gate cut and reload, blocked
cooler loads after unload, profile drift, heater limits, disconnection,
interrupted feed, lost replies and logical E preservation. A separate
full Klippy process uses a dummy MCU and no CFS port. The frame tests
check all four masks. These tests supply synthetic switches, temperatures
and travel. They do not qualify a printer or a second physical spool.
