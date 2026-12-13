# CFS FlowGuard and bang-bang refills

**Tested offline.** The [native driver](native-commands.md) monitors each
purge. The optional virtual SD mode also monitors a single loaded gate
throughout a short print. It has yet to run on hardware. Keep both physical
stops available and supervise the whole job, including shutdown.

The original four-slot CFS owns both buffer switches and the feed motor.
In its stock PRINT mode the box refills on demand when the buffer reaches
tension and stops feeding at compression. During a native purge Happy Hare
requests PRINT once for the selected gate. It watches the buffer, signed
wheel travel, extruder draw, inlet and hub route and continued toolhead
presence. A healthy session ends with one IDLE request, a mode read and a
separate quiet-wheel check before the head leaves the bucket.

The integration uses the [Happy Hare FlowGuard command](https://github.com/moggieuk/Happy-Hare/blob/c096ee2159b87896bc3c072efdc40ca90774e300/extras/mmu/commands/mmu_flowguard.py)
and status format. Its CFS detector uses measured refill evidence. The
upstream [two-level controller](https://github.com/moggieuk/Happy-Hare/blob/c096ee2159b87896bc3c072efdc40ca90774e300/extras/mmu/unit/mmu_sync_controller.py)
uses gear rotation distance and corrective motion. The serial box exposes
neither. This integration never creates an MMU gear stepper, adjusts motor
current, tightens a spool or issues extra feed commands.

## Controls

For qualified native gates, the monitor defaults to enabled. The optional
`flowguard_enabled: 0` in `[mmu_unit cfs]` disables the meter and latched
FlowGuard report. The underlying refill limits always apply. Read-only
installations leave the setting absent. Enabling the monitor cannot select
a gate, unlock motion, open the port, clear a fault or start a print.

| Command | Effect |
| --- | --- |
| `MMU_FLOWGUARD` | Report the monitor state and last observation. |
| `MMU_FLOWGUARD ENABLE=1` | Enable monitoring for future operations until restart. |
| `MMU_FLOWGUARD ENABLE=0` | Disable reporting and block SD launches until re-enabled. Purge limits remain active. |
| `MMU_SYNC_FEEDBACK` | Report cached dual-switch feedback. Gear control, release and autotuning remain blocked. |

An optional `UNIT=0`, `UNIT=cfs` or `UNIT=ALL` addresses the single configured
unit. Settings can change only while the controller is idle and healthy.
Status requests never poll the bus. The monitor reuses purge observations
and owns the serial connection exclusively during a monitored print.

Fluidd's MMU card uses the **Clog / Tangle Detection** meter when its display
setting is enabled. KlipperScreen Happy Hare Edition uses the same
`mmu.flowguard` dictionary. Negative values indicate sustained tension,
positive values indicate draw against compression and zero means neither
limit is accumulating. These are fractions of the time or draw limit.
They do not measure force or volumetric flow. The CFS-specific
`mmu.cfs_flowguard` carries the phase, zero-based gate, sample time,
buffer code, draw since the last refill, cumulative forward wheel travel
and refill count. Inactive values describe the last observation.

## Supervised virtual SD printing

1. Complete the [native configuration](native-commands.md) first. In
   [mmu_parameters_cfs.cfg](../config/mmu_parameters_cfs.cfg) set
   `flowguard_print: True` in `[mmu_unit cfs]`. Leave FlowGuard enabled.
   Optionally set `flowguard_print_sha256` to one reviewed file's lowercase
   SHA-256. Without that option, any file passing the same checks is eligible.
   There is no per-print permit.
2. Use the pinned virtual SD worker with its default error handler or
   `TURN_OFF_HEATERS`. Keep the arrival input passive, without insert or
   runout scripts. Avoid motion command overrides, automatic queues, and
   other macros or plugins that can issue motion during the job. Restart
   Klippy while idle. An occupied or uncertain path needs separate recovery.
3. Verify an empty path and complete a normal native load and purge in
   this session. Check nozzle output, hopper return and drive stop. An
   arrival switch alone cannot qualify a load. Do not jog E afterward.
4. Prepare a small single-tool file and inspect its route, extrusion and
   clearances. Upload it to the SD root. Keep the plate clear. Confirm XYZ
   homed, the toolhead at or in front of `safe_y`, zero XYZ offsets, 100%
   speed and flow, and an empty motion queue. Stabilize the nozzle at the
   loaded profile target within 5 °C. Keep the bed target unchanged.
5. While watching both stops, use Fluidd **Print** or
   `SDCARD_PRINT_FILE FILENAME=trial.gcode`. The controller checks the
   exact file bytes, pins the serial identity again, checks for a quiet
   neutral buffer at the saved wheel position and enters stock PRINT once.
   The motion queue uses an in-memory snapshot of the approved file.
6. Check `mmu.cfs_print.phase` and the gauge. During printing the manual
   MMU controls lock. Expect increasing sample counts, short refills and
   no second gate. At SD EOF wait for the queue to drain, a single IDLE
   request, mode verification and a separate quiet neutral window. Success
   requires `phase=complete`, `idle_verified=true`, a closed adapter, heater
   targets off and the same loaded gate. Confirm the drive is quiet. Remove
   the print and verify clearance before any subsequent operation.

Stop the printer for contact, failed extrusion or unexpected movement.
Cut CFS power immediately for continued feeding into compression, a burst
lasting over two seconds, a snag, buckling, grinding or the wrong spool.
Do not wait for software. Already queued moves can finish after a pause.
Pause, Cancel and a monitor fault interrupt the job and invalidate the
path. Resume and automatic position restoration are blocked. A lost link
or Klippy shutdown can leave the box in PRINT. Confirm physical stop
independently. Never assume file completion means the drive is off.

### Preparing a trial file

Use printable ASCII with a final newline, up to 256 characters per line
and 256 KiB after preparation. The file starts with `G90` then `M83`.
Only uppercase, space-separated `G0` and `G1` moves with XYZEF words,
`M400`, semicolon comments and blank lines are accepted. Set feed rate on
the first move and keep it within F60–6000. Remain in the homed volume
with Z ≥ 0 and Y ≤ safe_y. Exclude homing, heater commands, tool changes,
start/end macros and interrupts. The driver turns off heaters at the end.

The limit is 150 mm total positive E and 900 seconds per job. Each block
ends with `M400` and permits up to 2 mm positive and 2 mm negative E.
Outstanding retraction may never exceed 2 mm. Finish fully re-primed with
positive net E. To insert the required waits into an otherwise compatible
file, set the following shell variables to the reviewed machine limits.

```sh
python3 tools/prepare_print.py source.gcode trial.gcode \
  --x-min "$XMIN" --x-max "$XMAX" --y-min "$YMIN" --safe-y "$SAFE_Y" --z-max "$ZMAX"
```

The helper creates a new file and reports its digest. It never splits a
move, drops a macro or uploads a file. Klippy checks the result again.
Waits may affect surface finish. This initial format is for a monitored
trial and excludes general slicer output.

## Interpreting a stop

The stock buffer codes are 0 for neutral, 1 for compression and 2 for
tension. Forward wheel position decreases. A refill can cross both switches
between samples, so a signed advance of at least 1 mm also begins an
observation. The next extrusion step waits for measured replenishment,
compression and at least 0.5 seconds without continued forward movement.
The fresh native purge stops drawing at 32 mm without a refill. The
150 mm total and six-refill limits remain in force. If the sixth verified
refill leaves 1–8 mm to purge, the CFS returns to IDLE before the extruder
finishes in 1 mm steps. The driver checks the filament path, buffer and
wheel between steps. A full quiet window at neutral is required before
the purge can complete.

| Trigger | Evidence | What to inspect |
| --- | --- | --- |
| `tangle` | At the 1.8 s observation deadline, tension persisted for at least 1.45 s with less than 1 mm of advance. | Possible starvation. Inspect the spool, feed path and buffer. |
| `clog` | Compression stayed asserted through more than 5 mm of draw without release. | Possible obstruction, extruder slip or stuck switch. |
| `fault` | Examples include a lost reply, stale sample, wrong route, no compression after a measured burst, or excess wheel travel. | Read the reason and inspect the path before any recovery. |

A native fault stops further commanded steps, turns off the nozzle target,
pauses without parking and leaves the path unknown. IDLE can be requested
only on the still-reconciled session. A broken session gets no retry. A
quiet wheel or a reply alone cannot establish motor stop. No automatic
recovery or resume follows. Do not refeed an occupied arrival switch.

## Evidence and remaining work

The [recorded PETG prime](../tests/fixtures/k1_max_prime_observations.json)
includes an initial refill at zero new E followed by bursts at 27, 55 and
82 mm. The replay checks that a stationary wheel between bursts and a
missed tension transition cause no alarm. The thresholds reflect this
machine's stepped purge. There is no captured tangle or established stock
PRINT error code identifying one.

`PrintStream` carries the draw since the last purge refill into the job.
It uses historical extruder step positions to estimate demand and accounts
for retraction and re-prime. A reactor timer requests another sample 75 ms
after each poll. The maximum interval from the previous sample's start to
the next sample's end is 350 ms. Each drained block waits for fresh
evidence and checks historical E against commanded E within 0.05 mm.
Stepper history cannot establish grip or actual filament motion.

`tests/pinned_print.py` drives the real pinned Kalico SD worker, G-code
handlers, print statistics and reactor timers with a simulated clock,
step history, heaters, CFS and serial replies. It covers two refills,
successive jobs and unload, stale history, interruptions, competing commands,
lost replies and a starvation trace. Sensor timing under print load, real
encoder balance, the 5 mm cumulative refill tolerance and motor stop
still require supervised hardware testing.

Run the [offline suites](../README.md#run-the-tests). The pinned Kalico
tests exercise the real command handlers and compare the entire simulated
serial request sequence with reporting enabled and disabled. The optional
touchscreen test invokes the upstream gauge handler using fake widgets.
