# Supervised Happy Hare slot 3 cycle on a K1 Max

The test printer was a K1 Max running a custom mainboard and standard Kalico firmware.

**First paired-command result on 12 December 2026.** The cut, geared
rewind and arrival ran under one permit. The first live command pair
stopped after stage 6, before grip and purge. See the [measurements and
recovery conditions](#first-live-command-pair).

**Earlier result on 12 December 2026.** Slot 3 completed a cut, rewind, reload
and purge in two supervised runs. The [earlier nozzle prime](supervised-slot3-load.md#completed-attended-prime-on-the-k1-max)
established the loaded starting state. The [completed cycle](#completed-geared-rewind-reload-and-purge)
left filament in the gears and nozzle. Treat it as loaded even though
Happy Hare reports Unknown. The cold rewind below applies only before
gear engagement.

## Paired Happy Hare commands

The supervised trial uses one local permit
for the two lines below. Kalico dispatches them under one G-code lock
through the registered Happy Hare external filament handlers. The helper
supplies the lines. Pasting them into a console cannot start a cycle.

```gcode
MMU_UNLOAD RESTORE=0
MMU_LOAD TOOL=2 RESTORE=0
```

This profile is specific to the test printer's orange PETG, slot 3 (T2, gate 2),
PC14, PC13 and the previously checked K1 Max route. It starts from the
filament left in the nozzle by the completed cycle. It cannot start
empty, switch slots or run a print. The heater target is 260 °C during
the heated steps. The head crosses in X in front of the rear hardware
at Z40 or higher, stays over the bucket between commands, then leaves
straight along Y to Y285 and waits one second for the hopper.

### Before the first supervised run

1. After approval, install and verify the tested overlay with Klippy
   stopped. Keep the existing single-owner configuration and AFC disabled.
   Restart cold and check for ready, standby, no active job, heaters off,
   PC14 present, cutter released, normal motion locked and adapter closed.
2. Confirm slot 3 is still loaded from the last successful purge, no paths
   have been disturbed, the spool can turn both ways, PTFE is seated and
   the buffer rests neutral. Use the original private successful
   `after_pull` or `mmu_cycle` output. A failed run or a changed path
   requires inspection. Never recreate history or remove a used marker.
3. Confirm the nozzle, plate, cutter, bucket and route are clear. Keep
   the operator at both stops. Home cold and verify XYZ homing in front
   of the rear service strip. The helper does not home. Confirm that
   the operator can observe the spool, drive sounds and nozzle output.

**Continuous supervision is essential.** Stop the printer for contact,
cutter trouble or extrusion faults. Cut CFS power immediately for a snag,
loose loops, grinding, buckling, another spool moving, sustained pushing
into compression, or a drive that fails to stop. The existing outer cutoff
cues are 7 seconds for START, 30 seconds for FINISH, 15 seconds for arrival
and 2 seconds for a refill. Do not wait for a software response or these
limits if anything is wrong. A serial timeout cannot stop a motor, and
ordinary queued G-code can wait behind the cycle.

### One continuous sequence

Run the helper locally on the approved printer only after the checks
above. The first terminal stays connected until the final observation.

```bash
sock="$HOME/printer_data/comms/klippy.sock"
python3 tools/cfs_load_operator.py --klippy-socket "$sock" mmu_cycle \
    --loaded-at-cutoff --watching-both-stops \
    --from-cycle "$previous" --output "$next"
```

The previous file supplies an expected wheel endpoint and slot history.
Live reconciliation needs a fresh pinned identity, IDLE, hub `0x04`,
inlets `0x0f`, neutral buffer, unchanged PC14 and a stationary wheel
within 0.05 mm of that endpoint. A second pinned connection checks the
position again before heat or motion. The client consumes the record
before dispatch, even if the response is lost.

| Boundary | Required observations |
| --- | --- |
| Cut and pull | One released → full-depth → stably released cutter stroke, then one START. Every sampled pull must stay between 1 and 32 mm reverse with tension and PC14 present. |
| Release and FINISH | After settling, release the gears by 12 mm at 5 mm/s. Require a successful FINISH, 950–1,120 mm reverse, a single PC14 clear edge and empty hub before committing Unloaded. |
| Reload | Recheck the clear edge history, hub, inlet mask and wheel across the handoff. Feed 0 → 4 → 5 → 6. A fresh PC14 edge triggers stage 6. Require continued presence, settled travel and compression before grip. |
| Grip and prime | Compression must release to neutral in 1–5 mm while the wheel stays still. Advance 150 mm total including grip, with no more than six measured refills. Early termination cannot commit Loaded. |
| Exit and verification | Require IDLE and a settled wheel before exit. After exit and heater shutdown, the operator verifies nozzle output, clean discharge, hopper return and a quiet CFS. A final pinned read must match before Happy Hare marks T2 and gate 2 Loaded. |

START now records sample gaps separately from travel. The first second
allows a **provisional** spring-back of at most 1 mm from the peak.
Renewed reverse travel above 0.25 mm and subsequent drift beyond
0.25 mm are rejected. The earlier stop did not establish the actual
amount of recoil. The 1 mm bound has only been tested in simulation.

The paired trial adds a separate one-second check of IDLE, the route,
buffer and encoder after START, FINISH and arrival. The stationary
band is 0.003 mm peak-to-peak with at most 0.35 seconds between samples.
These windows measure filament motion. They cannot prove shaft idle or
detect a slipping roller. The report retains `hub_idle_confirmed=false`.
No intermediate human STOPPED replies are generated or accepted.

### Final observation

Only after the physical sequence finishes, use a second local terminal
to read the pending OUTPUT challenge. Set `sock` there as above. Submit
`PURGED` within 150 seconds only if the operator observed all four exit
conditions. Use `ABORT` for uncertainty. Never automate that answer.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$sock" status
python3 tools/cfs_load_operator.py --klippy-socket "$sock" confirm --mmu-cycle \
    --stage OUTPUT --challenge "$challenge" --answer PURGED
```

A refused or missing observation, lost supervision or sensor mismatch
leaves the path unknown and locked. Loss of the client during active
feed still permits bounded stage 5 polling and the guarded stage 6
handoff. PRINT can exit to IDLE once on a healthy link. There is no
automatic retry, recovery move or return to the original XYZ position.
A restart always discards the selection. Do not start a print from
this supervised trial.

### First live command pair

On 12 December 2026 the original installed [paired-command version](https://github.com/Riccorbypro/happyhare-cfs/commit/da64637c9f154633406f816ccca6facd2fd9ac71)
matched the prior slot 3 record, homed cold and ran both registered
commands. AFC was absent. The normal command lock remained in force.

* The cutter triggered at full depth and released. START replied in
  0.615 s with 14.744 mm of net reverse travel and 0.116 mm of measured
  relaxation. The one-second window passed. The gears released 12 mm.
* FINISH replied in 9.560 s after 1,028.746 mm of additional reverse
  movement. PC14 cleared, the hub emptied and Happy Hare committed
  Unloaded before dispatching the load.
* The controller saw 102 stage 5 replies. It sent stage 6 just 27.7 ms
  after the fresh PC14 edge and received a valid reply 98.8 ms after
  the edge. The peak displacement from the last pre-edge sample was
  17.891 mm. All 23 post-reply checks reported hub 4 and compression.
* The final wheel sample was at 2.483148 s. The final buffer reply came
  at 2.500266 s, beyond the 2.5 s deadline. The last quiet window was
  still short of a full second. The controller paused with the path
  unknown, closed the port and kept heater targets off. There was no
  grip, PRINT mode or purge in this attempt.

The operator confirmed only slot 3 moved and stopped quietly with power
on. Separate pinned checks returned −267.309967 mm with zero span, for a
net reload of 1,042.265 mm. The wheel had backed off 0.030 mm from its
lowest reading. With the operator's clearance the head exited straight
to X188 Y285 Z40. PC14 remained present, the cutter released, and the
buffer compressed. The tip must be treated as at the inlet. Do not
repeat a load from an empty path.

### Passive rebound and separate completion

The updated K1 trial can spend up to 1.5 extra seconds reading the
encoder and sensors after a valid stage 6. This option requires continuous
presence and compression, hub 4, at least 0.5 s already within 0.003 mm,
and no more than 0.05 mm of recoil. The controller must qualify the
extension before the original deadline. Further advance or recoil above
0.003 mm stops the check. The 24.1 mm limit, 350 ms sampling limit and
full one-second stationary window remain in force. No new motor frames
are permitted. The [replay](../tests/test_arrival_rebound.py) separates
the recorded samples from the synthetic tail. The hardware stopped
recording before the full dwell could be observed.

The `after_arrival` helper accepts only this interrupted stage and three
subsequent pinned records. The protected files must be less than 30
minutes old. Its single command is `MMU_LOAD TOOL=2 RESTORE=0`. It
requires a new operator authorization, cold homing and current evidence
of the same stationary compressed arrival both before parking and over
the bucket. It cannot cut, retract, send a feed stage or clear the lock.
Only the guarded extruder grip and purge remain, with stock PRINT refills
and one exit to IDLE. A final OUTPUT confirmation and a new pinned
check are required to report Loaded. Completion across two permits is a
recovery, and leaves an uninterrupted cycle to be demonstrated.

### Neutral buffer after cold homing

During preparation for recovery on the K1 Max, compression released to neutral
while homing. PC14 remained occupied and the wheel stayed within 0.001 mm
of the previous check. The operator reported no handling. That change
alone cannot demonstrate gear grip.

The default continuation still requires compression. For this specific
interrupted arrival, the operator can instead specify `--neutral-at-cutoff`
with `after_arrival`. Both paths consume the same record. Require an untouched
route and constant PC14, the same stationary wheel and slot 3 hub, and
neutral readings before parking and over the bucket at Z40. Maintain
supervision at both stops. Stop for unexpected movement, clicking,
grinding, buckling, the wrong spool, continued drive into compression
or a refill lasting over two seconds.

With the box in IDLE and the nozzle at 260 °C, draw 1 mm at a time at
1 mm/s until the buffer reaches tension. Stop at 26 mm even if tension
never appears. Reject a transient, lost PC14, compression, wheel movement
or missing tension. Only sustained tension after the draw permits PRINT.
Hold the extruder still for the first 24–28 mm refill into compression.
The first refill counts against the six-refill limit. Grip counts toward
the 150 mm total. Require IDLE, a stationary wheel, neutral buffer,
straight exit and the operator's OUTPUT observation before committing
Loaded. The test cannot measure shaft speed or infer nozzle delivery.

The first neutral-start attempt stopped after three 1 mm extruder steps.
The temperature left the 258–262 °C capture band. Heat went off before
PRINT, and the head exited straight to Y285 at Z40 after the operator
checked clearance. Pinned checks on both sides of the exit showed neutral,
PC14 still present and no measurable wheel movement within either check.

The neutral grip now requires 15 continuous seconds inside the same
temperature band before its first step. A single separately supervised
`after_arrival --neutral-at-cutoff --from-partial-grip` continuation accepts
only the private thermal failure record and its `thermal-hold.json` and
`thermal-exit.json` checks, each under 30 minutes old. It rejects records
with a previous partial-grip continuation, PRINT, a changed route or a
different failure. The earlier arrival permit stays consumed. The 3 mm
already commanded leave at most 23 mm of grip and 147 mm of combined
grip and purge. A restarted Klippy reports only newly commanded E.

### Distinguishing a draw from a stopped wheel

The longer temperature check passed on the K1 Max. During the next four
1 mm steps, the encoder changed by 0.003143 mm in the feed direction.
The cumulative stationary check stopped the draw at 7 mm total. No
PRINT or refill was requested. Three independent quiet windows over
the bucket and another after the straight exit showed identical readings
with slot 3 at the hub, PC14 present, buffer neutral and both targets off.

The [prior successful prime](../tests/fixtures/k1_max_prime_observations.json)
shows neutral wheel spans of 0.015770, 0.014198 and 0.014984 mm between
refills. The measured refill intervals were 27, 28 and 27 mm of commanded
extrusion. These PRINT observations motivate an attended experiment.
They do not establish shaft speed, mechanical grip or a general calibration.

Only the `--from-draw` variant of `after_arrival --neutral-at-cutoff` uses
these bounds. It requires the private 7 mm failure and four matching
checks under 30 minutes old. The controller checks the earlier 3 mm
stop and permits only a forward change greater than 0.003 and at most
0.004 mm over the following four steps, within 0.006 mm of the first
anchor. It compares the live preheat and parking readings with the
observed stationary endpoint. A second draw recovery is ineligible.

In IDLE, limit each new 1 mm step and its full second of observation
to a 0.003 mm span. Stop for a gap over 0.35 s during observation, a
reverse excursion over 0.003 mm or a span over 0.016 mm across the new
draw. Require sustained tension before PRINT. Allow at most 21 further
grip steps, 28 mm cumulative grip, and 143 mm combined new E. The
150 mm total and six-refill caps are unchanged. A quiet window alone
cannot qualify grip or nozzle delivery.

### Live neutral draw result

On the test printer, the neutral draw issued 12 additional 1 mm extruder steps
over the bucket at X188 Y303.5 Z40. At **19 mm cumulative commanded E**,
the single-step wheel check stopped the test. The last recorded
pre-step temperature was 259.72 °C at a 260 °C target. The operator
reported a neutral buffer and no visible output. No PRINT, refill or
purge followed. Both heater targets returned to zero.

Three subsequent pinned windows agreed at a forward change of 0.011841 mm
from the new grip anchor. Two more windows just before and after the
operator-cleared straight exit to Y285 agreed at 0.012604 mm. All five
windows had zero internal span. PC14 stayed present, the cutter stayed
released, the hub remained on slot 3 and the buffer was neutral. These
are endpoint measurements. They do not identify the peak excursion
during the step or its dwell. The path remains Unknown and paused. The
draw permit is spent and this failure is ineligible for another draw.

The diagnostic update records `cfs_load.grip_samples` during
neutral grip. Each sample includes the cumulative E command, timestamp,
wheel and current extrema. A sample that trips the wheel limit retains
those measurements without querying the buffer again. The record adds
buffer and temperature only when observed. This instrumentation was
added after the live test and cannot reconstruct the missing sample.

### Recorder installation and cold checks

The K1 Max now runs the recorder. After the restart, Klippy exposed an
empty `mmu.cfs_load.grip_samples` list. An isolated simulation using
the installed module reproduced a stop at 19 mm and retained the
synthetic failing sample. No powered grip or purge was run to test
the recorder.

The following readings are relative to the start of the 12 mm draw.
Each individual read-only window had zero measured wheel span.

| Observation | Net encoder change in the feed direction (mm) |
| --- | ---: |
| First three windows after the stop | 0.011841 |
| Immediately before and after exiting the hopper | 0.012604 |
| During cooldown, before staging the update | 0.014191 |
| Before restarting Klippy | 0.016571 |
| Two checks after restarting Klippy | 0.017334 |

The difference between stationary windows continued to grow with heat
and motion off. The final value exceeds the 0.016 mm draw allowance.
It does not show when the limit was crossed or what caused the change.
Do not reset the reference to resume the interrupted draw. Grip remains
unconfirmed. A separate recovery to a known filament position is needed
before another powered load test.

## Attended geared unload, reload and purge

This is a separate slot 3 test on the K1 Max, using the operator-confirmed
nozzle prime as the starting evidence. The generic CYCLE operation starts
empty, loads and then unloads. ROUNDTRIP starts loaded. Its local helper
requires the private successful prime record, a fresh controller, a homed
printer, the existing cutter and arrival switches, the original K1 route,
no active print or AFC objects and an operator at both stops. It consumes
the record before dispatch. The normal motion lock stays on. Never use
the PC14-only recovery to remove filament from the gears.

1. Check the heater targets, clear nozzle and plate, free hopper, slot 3
   spool, PTFE and cutter. Start with a quiet occupied route, inlet mask
   0x0f, hub 0x04 and neutral buffer. During this command Kalico keeps
   the toolhead sensor enabled and uses print job state for automatic
   runout handling. Its original SMART setting is restored on exit.
2. Heat to a 260 °C target for the orange PETG. Move at Z40 or higher to
   X39 Y290. Require the cutter released. Make a single slow stroke to
   Y302, observe the full-depth switch, withdraw to Y290, then observe
   a stable release. Travel forward to Y285 before crossing to X188 and
   going straight back to the bucket at Y303.5. No pre-cut E, repeated
   cutter stroke, direct motor command or auto-preload change is used.
3. Send IDLE once and then slot 3 retract START with the gears holding.
   Require a successful reply, signed reverse travel, tension, continued
   PC14 presence and a stationary wheel. The START prompt waits for a
   human observation that the drive stopped on its own. Remove CFS power
   if the pull lasts over seven seconds or the mechanism misbehaves.
4. After the operator confirms, recheck the route and heat for the short
   release. The [AFC K1 default](https://github.com/mikeinredding/AFC-Klipper-Add-On/blob/06349fffbd4e56151900b5939fa9196bb7b5f656/extras/AFC_CFS.py#L1260-L1274)
   also found in the test printer's inactive driver specifies a 12 mm release at
   300 mm/min (5 mm/s) [between START and FINISH](https://github.com/mikeinredding/AFC-Klipper-Add-On/blob/06349fffbd4e56151900b5939fa9196bb7b5f656/extras/AFC_CFS.py#L2433-L2494).
   The host turns the heater off before issuing FINISH. Require
   a successful FINISH, one fresh PC14 clear edge, cleared hub, unchanged
   inlets and a quiet wheel. The FINISH prompt requires a clean powered
   stop and orderly take-up. Cut power for sustained operation over 30 s.
5. Confirm the empty path again before the new slot 3 feed. The arrival
   uses 0, 4, 5 and 6. Confirm a clean stop at ARRIVAL before heated gear
   capture and purge. The previous load's E and refill counts are excluded
   from this fresh load. The supervised purge limit is 150 mm of new E
   including gear uptake, with up to six automatic refills. Confirm IDLE
   and wheel settling before leaving the bucket straight to Y285 at Z40.

The operator must watch both stops throughout. Stop the printer for
unexpected travel, interference, a stuck cutter or extrusion trouble.
Cut CFS power for a jam, grinding, another spool moving, slack accumulating,
an arrival lasting over 15 seconds, or a refill lasting over two seconds or
driving against compression. Host deadlines cannot stop a motor during
a blocked exchange. Never automate a STOPPED response.

The helper runs in a local shell on the printer. Each command below uses
the socket option before the subcommand. A second shell may inspect the
current challenge and submit exactly one response per observation.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" roundtrip --loaded-at-cutoff --from-prime prime.json --output roundtrip.json
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" status
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" confirm --stage START --challenge "$challenge" --answer STOPPED
```

Use the actual pending stage and challenge. Respond ABORT if uncertain.
Any interrupted phase needs inspection. There is no automatic retry.

### First powered cut and START

On 12 December 2026 the cutter was released at the approach, pressed at
full depth and stably released on withdrawal. START replied successfully
in 0.542 s. The post-reply check stopped on its wheel travel or sample gap
guard. That check did not record enough data to distinguish the two causes.
No E release or FINISH had occurred. Independent reads found mode 0,
hub 0x04, tension and a wheel near −120.408 mm compared with −131.250 mm
before START. The operator confirmed the powered stop. PC14 remained present.
The head exited to Y285 at Z40 with heater targets at zero.

The separate AFTER_PULL operation requires the failed private roundtrip
record and a sibling `pulled.json` with a timestamp, two independent IDLE
reads, stationary tension, unchanged sensors and an operator-confirmed quiet
drive. It only accepts the post-START failure above with the prior cutter
observations and no E release or FINISH. The unload transport can issue
only FINISH. It cannot repeat the cut, IDLE setup or START. Check the old
path again at the bucket before responding to START. The continuation
uses the same three challenges with `confirm --after-pull`.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" after_pull --quiet-at-cutoff --from-pull roundtrip.json --output after-pull.json
```

### Completed geared rewind, reload and purge

After cooldown, a Klippy restart and homing, the operator and controller
rechecked the quiet drive, tension, wheel position and occupied route.
The separate AFTER_PULL run continued from the recorded pull. The cutter
and START ran only once across the two runs.

| Phase | Observed on the K1 Max |
| --- | --- |
| Release and rewind | With a 260 °C target, the extruder released 12 mm at 5 mm/s. FINISH replied in 9.50 s. The encoder measured 1,028.95 mm in reverse, PC14 cleared and the hub mask became `0x00`. The operator observed clean take-up and a natural stop. |
| Reload | After the empty-path check, slot 3 advanced 1,041.21 mm on the encoder. A fresh PC14 edge triggered stage 6 in the 0 → 4 → 5 → 6 sequence. The buffer reached compression. The wheel spanned 0.00237 mm over 1.072 s. The operator confirmed the stop. |
| Grip and purge | Compression released to neutral after the first 1 mm extruder step. Another 149 mm was commanded at 2 mm/s over the bucket. The total 150 mm includes loading the nozzle. Five stock refills occurred at 28, 56, 83, 111 and 139 mm of the 149 mm command. The wheel advanced a net 135.88 mm during PRINT mode. |
| Exit | The operator saw orange PETG extrude, the purge drop clear and the hopper return, and confirmed a quiet CFS. The head left straight along Y to X188 Y285 Z40 with a one-second hopper dwell. Both heater targets returned to zero. |

Two further reads confirmed IDLE. The final wheel window had zero span
over 1.064 s. The hub mask was `0x04`, the inlet mask `0x0f`, the buffer
neutral, PC14 present and the cutter released. The adapter closed and
the sensor's original SMART setting was restored. AFC stayed disabled
and normal motion stayed locked. Happy Hare retained Unknown with no
active tool or gate. This run verifies the attended physical sequence
on one lane. Uninterrupted operation, automatic changes between lanes
and printing still need separate validation.

## Attended slot 3 rewind

**Verified on the K1 Max, 12 December 2026.** Happy Hare issued one retract START and one FINISH through the stock CFS. An interrupted observation separated the stages. After the wheel comparison was corrected, a separate read-only reconciliation recorded `Unloaded`, tool 2 and gate 2. The supervised command has no active permit. The ordinary motion lock is still in force. No heat, printer motion, cutting or forward feed was part of this test.

This recovery is specific to a cold, ungripped strand that reached PC14 on physical slot 3. Keep AFC disabled, the PTFE seated, the spool clear to rewind and the operator within reach of independent CFS power. Keep hands clear of the mechanism and leave the buffer alone. Observe spool take-up and listen to the drive. Cut power immediately for binding, grinding, loose loops, another lane moving, or continued drive beyond the briefed stage time. The firmware controls motion between replies. The 7 s START and 30 s FINISH limits are host response deadlines and operator cutoff cues. The software cannot remove power or enforce a travel ceiling during a blocked serial exchange. A manual power cut ends the test.

The starting point is the [AFC standalone reel routine](https://github.com/mikeinredding/AFC-Klipper-Add-On/blob/06349fffbd4e56151900b5939fa9196bb7b5f656/extras/AFC_CFS.py#L2931-L2956) and the [stock slot 3 wire sequence](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L668-L687). The wire allowlist includes idle, slot 3 retract and specific reads. It excludes feed, direct motor control, all-slot retract and preload changes. No extruder, heater, cutter or XYZ commands are issued. The machine-controlled cutoff and distance-qualified provider remains separate.

1. Run `CFS_REWIND_CHECK` and inspect the pinned result. A fresh START requires a quiet wheel, neutral buffer, PC14 present, slot 3 inlet occupied and hub mask `0x04`. Never use it for a strand captured by the gears.
2. The host operator runs `python3 tools/cfs_rewind_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" attend --pc14-only-at-cutoff` in an active supervised session. This helper checks AFC absence and adapter release, creates a private temporary credential and submits the one-use permit through the installed Happy Hare G-code. No movement follows until a fresh baseline report. The helper waits while the operator responds in a second shell.
3. Use the status and confirmation commands below. Respond to each unique challenge within 120 seconds. The total permit lasts 420 seconds. At BASELINE, STOPPED means the drive is quiet and the operator is ready for START. At START it means the drive stopped on its own and the operator is ready for FINISH. At FINISH it means the drive audibly stopped with orderly take-up, power still on. Send ABORT for uncertainty. Never use chat, a queued pause or a webhook as the emergency cutoff.
4. A free tip can produce START status `0x13`. Only a clean, empty-payload reply, measured reverse travel, fresh PC14 clearance, steady wheel and correct hub can present FREE_END. An explicit RECOVER response allows one idle reset, route recheck and FINISH. Missing replies and all other errors stop the operation. No movement retries occur.
5. The special `--finish-after-start <record.json>` recovery accepts a recent host record of an interrupted, successful START with positive reverse travel, tension, hub 4 and no FINISH request. It excludes START even at the wire boundary. An observed buffer disturbance requires a separate settled reading with matching sensors, net reverse travel and an exact live wheel match. A fresh FINISH_ONLY prompt requires CONTINUE at the cutoff. Restart alone never continues a trial.
6. Confirm the recorded FINISH reply, PC14 clearing, unchanged inlets, hub 0, additional reverse wheel travel and one full second of wheel readings with at most 0.003 mm total span including the first post-reply reading. Confirm `mmu.filament` is `Unloaded`, the trial completed, the port closed and normal motion stayed locked. These observations do not measure shaft speed, grip, braking distance or the exact tip location inside the CFS.

### First live START

On 12 December 2026 the K1 Max preflight read hub `0x04`, inlet `0x0f`, buffer `0x00` and PC14 present. The operator described compression changing to tension. START replied with status zero in 0.747 seconds, the wheel moved from 0.014984 to 24.101667 mm, and the buffer reported tension (`0x02`). The operator heard the drive stop on its own. During the pause PC14 cleared for 0.943 seconds and returned present. The operator reported accidentally moving the buffer lever. The controller withheld FINISH, released the port and paused with path unknown. Two independent stationary checks later returned 23.912394 mm with zero span, tension, PC14 present and unchanged masks.

### Live FINISH and encoder settling

On 12 December 2026 a third preflight matched 23.912394 mm. The next operator check found a change of 0.000790 mm before FINISH, so the original exact-equality check rejected that attempt before any retract. Twelve separate stationary readings agreed at 23.913183 mm. After Klippy restarted, another pinned check matched. The operator returned to the cutoff and the FINISH-only session dispatched one stock FINISH. PC14 cleared after 0.482 seconds. FINISH replied after 9.295 seconds, with subsequent reads showing inlet `0x0f`, hub `0x00`, buffer `0x02` and wheel 1042.515991 mm. The change during this phase was +1018.602808 mm. The operator confirmed clean take-up and a natural audible stop while powered. Only one START and one FINISH were issued across the sessions. Klippy sent no printer motion or heating commands.

The old check rejected the exact comparison to the first post-reply float, leaving the path unknown. An independent check read 1042.514404 mm, then eight further windows agreed at 1042.513672 mm, each with zero within-window span. PC14 stayed clear. The attended rewind now permits at most 0.003 mm peak-to-peak, rounding the observed 0.00232 mm up to the next thousandth. This is a provisional stopped-wheel comparison for this recovery. It does not calibrate stage 6, shaft idle or travel during a blocked operation. Tests cover settling within this band and rejection outside it.

To reconcile a completed rewind after this specific wheel fault, save the failed trial's `mmu` object under `status.mmu` with a Unix timestamp `recorded` in a private JSON file before restart. Preserve the original in-process observations. Once restarted, the local helper can run `verify --finish-record <file> --observed-clean-stop` with the same socket option. This requires an observed clean stop with power still on. It accepts evidence up to 30 minutes old and performs two separate pinned, read-only sweeps. The tool map must agree and PC14 must stay clear. Both hub masks must be empty, inlets unchanged and the wheel within the recorded span limit. Success records `reconciled` and `Unloaded` with normal motion locked. The check cannot initiate a retract. A subsequent restart always returns to unknown.

The final read-only verification ran on the test printer after installing the correction. Both pinned windows reported wheel 1042.513672 mm with zero span, hub `0x00`, inlets `0x0f`, PC14 clear and buffer `0x02`. The total span including the FINISH reading was 0.002319336 mm. A tension reading after hub clearance also appears in the [K1 Max capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L668-L687). Do not infer strand tension or gear grip from that value with the hub empty. The next load still has a neutral-buffer precondition. A second powered rewind was unnecessary.

Klippy was ready, unpaused and idle with zero heater targets and serial released. AFC was absent and the local credential was removed. The installed overlay matched all 147 manifest entries, and the configuration checksum was unchanged. The test logs and restore plan are stored privately on the test printer. The bundle excludes the printer's private identity and operator credentials.

At this earlier cold-rewind milestone the Windows suite passed 86 tests. The disposable pinned Linux tree passed 21 lifecycle tests, including the parked-state reconciliation, then uninstalled cleanly. The final 0.003 mm comparison was exercised through simulation and the live read-only reconciliation. The full uninterrupted cold-rewind command with that comparison remains untested.

## Earlier setup status

The 12 December 2026 host check found Klippy ready, AFC absent, the CFS adapter released, and Happy Hare motion locked. The live tool map `[0, 1, 2, 3]` selects physical slot 3 as `TOOL=2`, gate `2`, CFS mask `0x04`. Both PC14 readers reported present. The cutter reported released, XYZ was unhomed and both heater targets were zero. The current hub state was not sampled. The last recorded sensor read found slot 3 occupying the hub. No CFS frames or G-code were sent during this check.

Slot 3 contains orange Fillamentum PETG. Use the operator's specified **260 °C** loading target when the powered cycle is separately approved. Keep heater targets at zero during setup. The test printer's Klippy config permits that target, but `min_extrude_temp` is 10 °C and `can_extrude` already reported true at 31.24 °C. The live test must gate extruder capture and release on the measured temperature reaching and stabilizing at the test target. [Klipper heater status](https://www.klipper3d.org/Status_Reference.html#heater)

## Single-use permit

The overlay provides `CFS_SUPERVISED_TRIAL` on the pinned Klippy backend. A qualified supervisor issues one expiring permit for its chosen operation through the controller's Python interface. G-code can consume a permit. There is no configuration option or G-code that issues one. The operation owns the adapter exclusively and uses the same external Happy Hare unit as the simulated MMU commands. Normal load, unload, tool change, and resume stay locked while the trial runs. Pause, cancel, and restart revoke the permit. A failed or interrupted operation invalidates the filament state and closes its adapter without motion retries.

- `CFS_SUPERVISED_TRIAL OP=UNLOAD PERMIT=<issued permit>` is the unload-first recovery. It reconciles identity and requires slot 3 at the inlet, exactly `0x04` at the hub, continuing PC14 presence, and independent evidence that the slot 3 strand reaches the extruder and the cut-based recovery is appropriate. It sends no feed-stage requests. The stock FINISH endpoint parks the strand on the slot side of a clear hub. A stop with the tip inside the hub has no qualified endpoint.
- `CFS_SUPERVISED_TRIAL OP=CYCLE PERMIT=<issued permit>` is a separate trial from a verified empty shared path. It requests one slot 3 load with purge skipped, then one unload. Neither operation renews the permit. No reload follows recovery unload.

The K1 Max overlay was updated on 12 December 2026. After restarting, Klippy reported ready with `CFS_SUPERVISED_TRIAL` registered, `cfs_slot3_trial: unavailable`, and `motion_locked: true`. AFC was absent, the serial adapter was released, PC14 reported present, the cutter reported released, and both heater targets were zero. The configuration checksum matched the pre-install checksum. The update sent no CFS or motion commands.

The permit requires a live provider for exclusive transport, operating supervision and calibrated evidence before an offer can be made. The offline provider simulates those inputs. A physical cutoff is independent of the permit's software deadline, which prevents follow-up writes after expiry.

### Operator checks for the recovery unload

1. Report whether the orange slot 3 filament was pulled into the extruder gears or only reached the arrival switch. If the strand's history is uncertain, report that. PC14 alone does not show gear engagement or prove that a cut-based unload fits the current path.
2. From outside, check whether the PTFE is seated at the toolhead and buffer, and whether there is a kink, buckling or a crossed wrap on the slot 3 spool. Leave the filament and fittings where they are.
3. Confirm that the CFS-only cutoff is within reach from where you can watch slot 3 take up the strand. Keep the power and heaters in their current state during these checks.

Software qualification still needs a fresh pinned read proving hub mask `0x04`, an independent hub-idle and retract-handoff witness, and fresh cutter trigger and release recording. PC14 presence and the cutter's released level are already available from the host check.

### PC14-only recovery check on 12 December 2026

The operator confirmed that the orange slot 3 strand reached PC14 without being drawn into the extruder gears, the PTFE was seated, the spool was clear to rewind, and the CFS cutoff was reachable. The pinned address-1 identity request timed out before the version or hub bank was requested. A single captured read-only discovery request then matched the pinned UID at the unaddressed reply address. No address assignment followed, so there is no fresh hub mask. PC14 remained present, the adapter was released, AFC was absent, and the installed motion lock and unarmed permit held. [Captured address-loss and recovery exchange](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L19-L35)

For this starting position, qualify a CFS-only rewind without a cut, heat, or toolhead extrusion. The installed `OP=UNLOAD` assumes a strand in the extruder and runs the guarded cut and extruder-release sequence. Keep that permit unavailable for this recovery. The reference sensor-feed rewind cleared the hub, so its endpoint is beyond the shared detector on the slot side. The capture establishes wire ordering and the cleared detector. It does not establish direction throughout firmware release or shaft stop. Restore the addressed link under separate approval, confirm only slot 3 occupies the hub, then qualify the CFS-only stopping and travel behavior before any powered attempt. [Slot 3 rewind capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L668-L687) · [Stock release and motor-stop audit](supervised-slot3-load.md#supervised-slot-3-rewind-preparation-with-a-no-forward-feed-requirement)

With separate operator approval, a recovery session matched the discovery UID, issued the UID-specific address-1 assignment once and received three matching acknowledgements. The subsequent read-only session matched the full pinned UID and version/serial and returned hub mask `0x04`, so the fresh hub reading shows only slot 3 occupied. PC14 remained present. The recovery session released the adapter and left AFC disabled, the permit unarmed, and normal motion locked. No printer configuration, Klippy service state, or filament motion was changed. The installed one-shot reader retains the earlier failed attempt because the verified hub read used the separate recovery session. This confirms the starting sensors. The CFS-only rewind and motor stopping remain unqualified. [Address-assignment capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L19-L35)

### Offline qualification of the CFS-only rewind

The offline overlay adds `CFS_SUPERVISED_TRIAL OP=REWIND PERMIT=<issued permit>`. The single-use operation requires evidence that the slot 3 strand reached PC14 and is clear of the extruder gears. After matching the pinned identity, it checks slot 3 at the inlet, hub `0x04`, PC14 present and a quiet wheel. It arms a qualified independent cutoff before the captured idle → slot 3 START → slot 3 FINISH sequence. The wire fence permits those exact state-changing requests. The rewind issues no toolhead action, feed, auto-preload change or direct hub-motor command.

START must end with independent drive-idle evidence and the slot 3 route still selected before FINISH can run. Success requires a fresh PC14 clearing, hub `0x00`, unchanged inlet mask, confirmed shared-path clearance, measured reverse wheel travel and a stationary wheel window under continued independent drive-idle confirmation. The permit is consumed once. A failed or interrupted attempt trips the armed cutoff, closes the adapter and leaves the Happy Hare path unknown.

The fixture replays the recorded slot 3 START and FINISH reply delays of 0.946 and 24.899 seconds. Those are two observations from another K1 Max. The fixture's encoder positions, cutoff and drive-idle reports are synthetic. FINISH has no live wheel samples in the capture, and the firmware's release can command a brief change of drive direction. The test printer still needs independent hub and feeder stop evidence and a verified cutoff and travel envelope that covers firmware run-on during that blind interval. The stock endpoint parks the filament beyond the hub detector on slot 3's side. [Slot 3 rewind capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L668-L687) · [Stock release and motor-stop audit](supervised-slot3-load.md#supervised-slot-3-rewind-preparation-with-a-no-forward-feed-requirement)

### Live unload preflight

The operator authorized motion and reported the CFS connected and powered. The live read matched the full pinned identity, hub `0x04`, inlet `0x0f`, and neutral buffer `0x00`. PC14 was present both before and after the read. Eight wheel samples over one second had zero span. The test printer still had the earlier permit overlay installed and exposed no independent drive-idle or cutoff witness. The attempt stopped before issuing START. AFC stayed disabled, normal motion stayed locked, and the serial adapter was released.

The rewind overlay was subsequently installed with the permit unarmed. Klippy returned ready, the printer configuration checksum matched, and the live command advertised `REWIND`. The command rejected an unissued permit, and `MMU_UNLOAD` independently rejected normal motion. PC14 stayed present, AFC was absent, and the adapter remained released. The operator confirmed access to the CFS-only hand cutoff and no view or signal for the shared hub drive. No START or FINISH request was sent.

### Operator stop confirmation

The operator reports that the CFS drive has a clear running sound and they can hear it stop. The offline rewind accepts an optional operator stop confirmation at the initial baseline and after each retract reply. FINISH waits for a positive START-stop confirmation and a fresh one-second encoder stationary window. Final success also requires a positive FINISH-stop confirmation, a quiet encoder window, and clear PC14 and hub readings. A stop heard only after cutting CFS power is an interrupted attempt. A missing confirmation or encoder creep leaves the path unknown and ends the attempt without sending the next movement request.

The operator confirmation is an observation of sound while the CFS remains powered. It is separate from the cutoff and travel bound required during the firmware's interval without encoder samples. The live provider for these controls remains unavailable. This revision was exercised with injected operator reports and was left offline.

### Rehearse the inputs and operator handoff

`CFS_REWIND_CHECK` reads the pinned identity, slot inlet and hub masks, buffer, PC14 and a one-second encoder window. It uses an exclusive connection and closes it before returning. Its dedicated allowlist contains only those reads. The output shows whether PC14 and the slot 3 path agree, the observed wheel span, and the current permit state. It does not issue or consume a permit, change the selected tool, or use an observation as a physical travel limit.

The qualified host interface accepts an `operator_timeout` to require fresh human observations for `BASELINE`, `START` and `FINISH`. The Klippy local API allows an operator to respond while the motion command is waiting. Each prompt carries its own challenge and deadline. An expired, repeated or wrong-stage reply leaves the current prompt pending. `ABORT` ends the attempt. A positive stop report still requires the encoder and path checks before the next stage. Example host commands follow.

```bash
python tools/cfs_rewind_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" status
python tools/cfs_rewind_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" \
    confirm --stage START --challenge "$PROMPT_CHALLENGE" --answer STOPPED
```

The local API can acknowledge an existing prompt. Permit creation still needs a calibrated supervisor that supplies a physical cutoff and qualified time and travel bounds. The [AFC cfs-support reference](https://github.com/mikeinredding/AFC-Klipper-Add-On/blob/06349fffbd4e56151900b5939fa9196bb7b5f656/extras/AFC_CFS.py#L2430-L2495) uses an extruder release between START and FINISH for filament held in the toolhead gears. The test printer's occupied path ends at PC14, so the first test keeps the extruder and cutter inactive.

The K1 Max now has the preflight and operator endpoints installed. The registered `CFS_REWIND_CHECK` matched the pinned device and reported PC14 present, inlet `0x0f`, hub `0x04`, buffer neutral and zero encoder span. Klippy returned with the serial adapter released, AFC absent, no pending operator prompt and normal motion locked. The permit remained unavailable.

## Offline cycle and success criteria

| Boundary | Required evidence |
| --- | --- |
| Start | Reconcile the CFS identity and confirm exclusive ownership. Use the recovery or cycle starting path above. For the cycle, also require the buffer neutral. Confirm the PTFE path is seated. The operator is at the cutoff. Confirm the configured route and XYZ homing before any XY move. The test printer's clearance is Z ≥ 40 mm for rear service travel, routing lateral crossings in front of the cutter and purge hardware at Y 285. |
| Load | Run the Happy Hare slot 3 load with purge skipped. Confirm a fresh PC14 arrival, bounded stage-6 settling and the hub-to-extruder handoff before capture. Confirm actual 260 °C loading readiness and fresh grip evidence. Successful load commits tool 2 and gate 2. |
| Unload | Begin after the occupied recovery path is verified or after the trial's confirmed load. Verify a released cutter, a fresh full-depth trigger and stable release after withdrawal before retract START. Verify the extruder release handoff, then send FINISH once. Require PC14 clear, hub mask `0x00`, confirmed motor idle and cutter released before committing `Unloaded`. |
| Finish | Revoke the single-use permit, release the adapter and clear the test heater target. Check that AFC remains disabled and normal CFS motion is locked. Missing evidence or an interrupted stage ends the attempt with no automatic retry, restore move or replacement command. |

The two registered commands for the **offline fixture** are `MMU_LOAD TOOL=2 SKIP_PURGE=1 RESTORE=1` and `MMU_UNLOAD RESTORE=1`. Restore is included so the first operation releases its saved position before the second operation parks again. The fixture supplies synthetic grip, motor idle and handoff evidence. On the test printer, the PC13 alias reports a level alone. A live cut requires fresh edge history. The encoder measures filament displacement, while independent evidence is required for the hub drive to be idle. The earlier arrival trial had movement after stage 6 and did not establish a safe overrun allowance. [Arrival trial and observations](supervised-slot3-load.md)

PC14 presence rules out a new load and gives only the toolhead end of the occupied path. Unload-first still needs confirmed slot provenance, a qualified cutter edge recorder, and independent hub idle and retract handoff evidence. The later cycle also needs the stage-6 travel and settling bounds. This setup leaves the installed lock in place.
