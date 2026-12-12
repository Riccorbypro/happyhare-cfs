# Supervised slot 3 arrival trial on a K1 Max

The test printer was a K1 Max running a custom mainboard and standard Kalico firmware.

## Happy Hare attended load on 12 December 2026

The arrival and grip steps have separate local permits. Ordinary load, unload,
tool change and resume stay locked. Neither of these two permits starts a print,
selects CFS PRINT mode, runs the cutter or authorizes another feed. A restart loses both the
arrival evidence and the permit. Happy Hare reports the filament path as Unknown
throughout this partial load.

The operator confirmed a clear build plate, nozzle, freely resting buffer, seated
PTFE and the orange slot 3 PETG. With the operator at the printer stop and CFS
cutoff, native homing ended at X153 Y153 Z3. The first permit lowered the bed to
Z40 and waited, moved across to X188 while still at Y153, then advanced along Y
to 303.5. The operator confirmed clean entry. These positions are specific to the
test printer. Other printers need their own checked route. The approach follows
the local AFC_CFS_PARK macro with a higher minimum Z. After the capture check
the head followed AFC_CFS_LEAVE_PURGE straight to Y285 with X and Z held.
It waited for travel completion and one second for hopper return. The operator
confirmed the hopper returned clear.

The pinned empty-path checks showed inlets 0x0f, hub 0, clear PC14 and a
stationary wheel at 1042.512817 mm. Buffer 0x02 persisted after the previous
rewind with an empty hub. This supervised cold start accepts that rest code or
neutral only on an independently confirmed clear path. During the occupied
phase 0x02 means tension and stops the grip trial.

The arrival used stock slot 3 stages 0, 4, 5 and 6 with no setup or mode writes.
Stage 6 was sent 10.4 ms after the fresh PC14 edge and replied 68.5 ms later.
The wheel decreased by 1042.171 mm overall. The last sample before PC14 was
34.5 ms before the edge, so its 17.464 mm excursion includes unsampled travel
before the edge. The first wheel read after the reply was 0.105678 mm and the
wheel rebounded to 0.341482 mm. A 1.071 s window starting 308 ms after PC14
spanned 0.00158 mm. A second pinned read matched the final value with zero span.
The hub reported only 0x04 and the buffer showed compression. The operator
confirmed the drive stopped naturally. The wheel does not measure shaft RPM.

The observation rejects travel outside the previous 1042.5 mm rewind and
24.09 mm first pull, rounded up to 1043 and 24.1 mm respectively. These are
diagnostic thresholds for this setup. No software limit here stops a drive
during a blocked exchange. The operator must be ready to remove power for
binding, buckling, grinding, unexpected movement or continued driving against
compression. The agreed overall cutoff cue was 15 s from first CFS motion.
No automatic retry or recovery follows a fault.

### Heated gear capture

After a new operator confirmation at the cutoff, the second permit reconciled
the pinned identity again and admitted only status and identity reads on the
CFS bus. PC14 stayed present throughout. A 260 °C nozzle target had to be
within 2 °C for three seconds before the first 1 mm step at 1 mm/s. Each step
required compression and an in-band measured temperature. The first neutral
reading ended the sequence, subject to five further neutral checks over at
least half a second. The hard extrusion budget was five steps.

On the K1 Max, the second step released compression. The last pre-step temperature
was 261.69 °C and the CFS wheel span was 0.00079 mm. The heater target returned
to zero before departure. A separate pinned check confirmed PC14 present,
only slot 3 in the hub, neutral buffer, unchanged inlet mask and a wheel at
0.342270 mm with zero span. This is evidence of initial gear uptake. No
nozzle prime or independent tensile grip test was performed. Leave the strand
in place. The PC14-only cold rewind is **ineligible** after extruder engagement.

### Local operator interface

Only use on the qualified setup with a new attended test authorization. Start
with AFC disabled, printers and drives idle, a verified empty path, XYZ homed
and both heater targets zero. The two commands are separate operator decisions.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" arrival --clear-at-cutoff --output arrival.json
```

Check the trace, natural drive stop, bucket clearance, stationary encoder,
slot 3 hub mask and stable compression. A second proof within ten minutes
can authorize one heater-controlled capture, provided the toolhead has stayed
parked and PC14 has remained present. Loss of compression, unexpected motion,
heating or sensor problems end the trial. Check the heater target and actual
toolhead position after any failure. Never assume an automatic exit occurred.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" grip --quiet-at-cutoff --output grip.json
```

### Separate supervised nozzle test

The nozzle permit requires a fresh controller, a private local record of the
successful grip no more than 30 minutes old, a new observation of the occupied
path, and a new confirmation at the cutoff. Keep the filament untouched.
After restarting, verify PC14, hub, inlets, wheel, buffer and released cutter
before and after homing. Klippy verifies the pinned box again before travel,
then checks the route and wheel at the bucket and during heating. A restart
alone cannot enable a test. A grip record is local operator evidence, not a
signed device attestation.

Only the nozzle trial may enable the stock slot 3 buffer loop under this
supervisor. [The stock capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-08-cube-orca-t-sequence/cap_cube_orca.txt#L3567-L3622)
shows slot 3 PRINT, box state and the later IDLE. This mode lets the CFS run
its motors without a separate feed command. It does not start a print job.
Keep both stops within reach. Stop for sustained driving, abnormal noise,
snags, another spool moving or interference. If the link fails while PRINT
may be active, cut CFS power. The host cannot guarantee IDLE on a lost link.

The test printer's inactive AFC hardware profile gives a 72 mm sensor-to-nozzle estimate.
The trial subtracts the already commanded grip distance and adds a 10 mm
observation purge. Steps are at most 2 mm at 2 mm/s with PC14, route, mode,
temperature, wheel and buffer checks. The 25 mm difference threshold between
wheel and extruder is an experimental diagnostic based on the previous buffer
pull. A persistent tension indication blocks the next step. The transport
permits a single return to IDLE, including on a fault if the session is still
reconciled. Verify box mode, a quiet wheel and the operator's observation.
Neither commanded E nor the encoder alone verifies nozzle output.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" nozzle --at-cutoff --from-grip grip.json --output nozzle.json
```

### First nozzle trial on the K1 Max

The saved grip evidence and fresh pinned reads agreed after restarting Klippy
and rehoming. PC14 remained present, the hub mask was 0x04, the buffer was
neutral and the stationary wheel differed by less than 0.001 mm. After the
guarded bucket entry and warmup the CFS acknowledged slot 3 PRINT and reported
mode 2. The host performed thirteen 2 mm extrusion steps. Each sampled buffer
reading was neutral. The encoder reported only 0.0276 mm of net forward travel.
The first sample outside the 25 mm difference check ended the trial at 26 mm
of commanded E. This distance is the motor command, not measured strand travel.

The host received the single IDLE acknowledgement, shut off heating and locked
the path without another extrusion or automatic position recovery. The normal
success-path idle verification did not execute. The first independent check
still reported neutral, hub 0x04 and wheel 0.310725 mm. Two subsequent
address-specific status reads confirmed idle mode 0, hub 0x04, tension and
wheel 0.302838 mm. PC14 remained present. A later one-second wheel window
also showed zero span. No automatic refill was demonstrated. The earlier
24.09 mm reverse pull cannot establish how far this sensor-to-gear load
should travel before a refill. Do not extend the 25 mm check merely to
complete the programmed distance or reuse the consumed grip record.

### Continuing from the observed tension state

After the operator confirmed the filament was untouched and the drive quiet,
the toolhead was explicitly moved straight forward to Y285 at X188 Z40 and
given one second for the hopper to return. No other axes moved. The new
stationary tension reading was saved with the printer status and timestamp.
This is a separate supervised test. Generic recovery and automatic retries
remain disabled.

The local helper requires the failed trial's private `nozzle.json` and a
private `exit.json` in the same directory. The exit record contains the
post-egress Unix timestamp under `recorded`, the pinned diagnostic under
`reading` and the observed host status under `printer`. Both files must
belong to the operator and have mode 0600. The supervisor checks the
26 mm command history, the reason for stopping, the IDLE acknowledgement,
the subsequent stationary tension reading, the selected lane and the fresh
wheel position. The records expire in 30 minutes. The helper writes a
consumption marker before dispatch, even if the response is subsequently lost.

The continuation requires a fresh locked controller and a newly verified
homed position. At the bucket, require idle mode and sustained tension
throughout warmup. Before the extruder moves, the stock slot 3 buffer loop
must replenish from tension to compression with forward wheel motion, then
hold a quiet wheel for at least 0.5 seconds. An unsuccessful refill ends the
operation. The 26 mm previously commanded remains in the movement comparison
and is subtracted from the remaining allowance. The continuation permits
at most 54 mm. A tension reading or a deficit beyond the 25 mm comparison
pauses further extrusion while sampling for a refill for at most one second.
The operator must stay at the cutoff for the entire test.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" continue --at-cutoff --from-stopped-test nozzle.json --output continuation.json
```

### First stock refill on the K1 Max

The encoder changed by 0.00394 mm between the earlier exit and the end of
homing. The operator's earlier exit record was retained. A fresh post-egress
observation at home showed the same tension, occupied PC14, inlet mask 0x0f
and hub 0x04. Five pinned observations agreed at 0.297318 mm with zero span.
The supervisor used this new reference and retained its 0.003 mm check through
parking and warmup.

At 260 °C the stock buffer control replenished the filament without an
extrusion command. The buffer went from tension through neutral to compression.
The encoder peaked at 26.036 mm of forward travel, then eased back by
0.065 mm during the 1.83 second observation. The required stationary dwell
did not complete. Klippy issued IDLE once, received its acknowledgement,
turned off the heater and paused with zero additional E. Two independent
reads showed mode 0 and hub 0x04. The operator confirmed a quiet drive and
only slot 3 moving. After a quiet encoder window and a separate clearance
confirmation the head exited straight to Y285 with X188 and Z40 held.

### Supervised nozzle prime after a measured refill

The PRIME permit starts from this recorded refill, with the initial 2 mm
capture, 26 mm advance and one refill already counted. Its private
`continuation.json` and sibling `settled.json` expire in 30 minutes. The latter
holds the time under `recorded`, operator stop confirmation under `quiet`,
the pinned path observation under `reading` and two independent IDLE readings
under `modes`. Reconcile the record with fresh observations after restarting
and homing. A cold home on the K1 Max changed compression to neutral with no
measurable wheel change. PC14 remained present. At the clear bucket approach
the buffer still read neutral. The original compression-only preflight
stopped before heating or issuing PRINT.

A neutral start requires the earlier compressed reading and its timestamp
under `compressed`, with a change including both spans of at most 0.003 mm.
The operator must check the available PC14 records for edges and confirm
`no_edges`. A restart interrupts monitoring, so the sensor history cannot
rule out a change while Klippy was offline. Confirm the path stayed untouched.
Require the same measured buffer state, no PC14 edge and a stationary
wheel before and during heat. Any initial feed on entering PRINT blocks
extrusion. The original permit stays consumed.

The operator authorized up to 150 mm of total commanded E and six total
refills to observe nozzle output. These are limits for this test, not a
calibrated nozzle distance. The stock controller supplies refills on demand.
The supervisor steps at 2 mm/s, up to 2 mm per step. After compression
releases it checks for refill travel within the observed 28 mm of draw.
Starting at neutral limits the first draw to 26 mm.
Tension or refill movement holds the next step until measured replenishment
and stable compression. A half-second check rejects continued forward travel
while allowing up to 0.25 mm of spring-back. Confirm IDLE and a full second
within the stationary band before leaving the bucket. The operator must be
ready to cut CFS power immediately if driving continues against compression,
lasts over two seconds, binds, buckles or moves another spool. Stop the
printer for interference or extrusion trouble. A command or chat message
cannot guarantee a stop during a blocked exchange.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" prime --at-cutoff --from-refill continuation.json --output prime.json
```

The local operator can report visible output via `cfs_load/witness` using
the active PRIME proof. This ends the test after the current step and refill
checks. It cannot authorize motion. The printer stays locked with path
Unknown pending independent checks.

### Neutral-start result

After the updated preflight, the K1 Max read the same wheel position before and
after homing and on two IDLE reads (−25.618225 mm). The earlier compressed
reference was −25.620590 mm. The hub remained 0x04 and PC14 remained present
in the available observations. At X188 Y303.5 Z40 the test advanced 26 mm
in thirteen 2 mm steps with a 260 °C target. All 36 sampled buffer values
were neutral, including the 1.8 second hold at the draw limit. Net encoder
advance was 0.01419 mm. The stock buffer controller had no observed demand
for a second refill during that interval.

The supervisor stopped at 54 mm of cumulative commanded E (2 + 26 + 26).
The three stages recorded one stock refill in total. Neither 150 mm nor
six refills was reached. The CFS acknowledged IDLE, both heater targets
returned to zero and the supervisor latched a pause. The independent
post-test reads confirmed mode 0 twice at −25.632421 mm. A pinned window
had zero span. This measures travel at the CFS wheel. It does not quantify
how much filament moved through the gears or left the nozzle.

The operator saw no orange output. A later read during cooldown found
tension at essentially the same wheel position. The head went forward
from Y303.5 to Y285 at X188 Z40. The encoder read −25.633209 mm both
immediately before and after this exit. A subsequent operator preheat
was turned off in preparation for a cold restart.

### Larger draw after delayed tension

This branch of PRIME accepts the neutral-start failure above only after
an independent tension observation. The original `prime.json` must show
exactly thirteen 2 mm steps, a neutral hold at 26 mm, no recorded burst,
one earlier refill and an IDLE acknowledgement. Require a fresh private
`settled.json` containing the new tension reading, two matching IDLE
observations, operator quiet confirmation, PC14 observations without
edges and the preceding neutral reading and time under `prior`.
The helper consumes this source independently of the initial refill record.

After warmup the stock controller must first supply 24–28 mm and reach
compression with no further forward movement during observation. This
counts as refill two. Only then may E advance. From a measured refill the
operator authorized a larger draw. At 24 mm the step size drops from 2 mm
to 1 mm. Each further step requires a fresh neutral reading. At 32 mm the
extruder must wait for a refill. The limits apply to each draw in this
test only. A tension reading latches the hold until a measured burst and
compression, even if the buffer passes through neutral. Each subsequent
burst needs signed travel within 5 mm of that draw. The total allowances
remain 150 mm of E and six refills including those already spent. At most
96 mm of new E is available. No force-feed stage or automatic retry runs.

```bash
python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" prime --at-cutoff --from-refill prime.json --output larger-draw.json
```

### Completed attended prime on the K1 Max

The larger draw finished at 150 mm cumulative E. At the start, two reads
confirmed mode 0, slot 3, tension and wheel −25.635576 mm. The position was
unchanged across homing. After the guarded approach to X188 Y303.5 Z40 and
warmup at a 260 °C target, the controller entered slot 3 PRINT once.

| Total refill number | New E at observation (mm) | Forward wheel change for burst (mm) |
| --- | ---: | ---: |
| 2 | 0 | 25.252 |
| 3 | 27 | 26.520 |
| 4 | 55 | 27.152 |
| 5 | 82 | 26.700 |

The initial burst replenished the preceding draw. The next three were
observed at intervals of 27, 28 and 27 mm of E. The earlier 26 mm stop
therefore fell just short of the first observed automatic top-up during
extrusion. The later bursts were already in compression when sampled.
These E values mark detection, not the exact motor start or sensor edge.

The 96 mm of additional E brought the total to 2 + 26 + 26 + 96 mm. The
controller stopped at the distance limit before the sixth refill. The wheel
advanced 105.617 mm net during this last run, including the initial burst.
The stock controller acknowledged IDLE and reported mode 0. A 1.065 s wheel
window had zero span. The supervisor turned off heat, exited straight to
X188 Y285 Z40 and waited for hopper return. Two separate mode reads and
the final path check agreed at −131.252792 mm with neutral buffer, occupied
slot 3 and PC14 present. No new PC14 edges were recorded. Both heater targets
were zero, the adapter was closed, and the normal motion lock stayed active.
The slot 3 test reported complete. Happy Hare deliberately retained Unknown
with no active tool or gate. This test does not enable a print, cold rewind,
automatic cut or subsequent tool change.

The operator confirmed successful nozzle extrusion after the run. The test
therefore ended at the commanded limit. The exact E distance at which
filament first emerged remains unknown. The 150 mm allowance includes purge
travel and must not be treated as a sensor-to-nozzle calibration.

The [86 recorded samples](../tests/fixtures/k1_max_prime_observations.json)
contain elapsed time, commanded E, buffer state and signed relative encoder
travel from the final PRINT interval. The offline replay checks each step
against the preceding observation and the four refill detections. It does
not simulate nozzle flow, the operator's view or independent shaft speed.

## Earlier isolated executor

## Scope

One powered transfer of physical slot 3 to the fresh `!ToolHead:PC14` arrival edge, using stock feed stages `0 → 4 → 5 → 6`. Stop after the stage-6 reply and post-feed observations. Do not capture with the toolhead extruder, select print mode, heat, home, cut, purge, rewind, or change lanes. Preserve the Happy Hare path as unknown. This is an arrival and filament-travel observation. The buffer grip test and independent hub-stop verification remain separate.

The test printer’s installed Happy Hare controller must remain read-only, with AFC disabled and no other CFS bus owner. The preparation record grants no motion. The operator must confirm readiness and explicitly approve the powered trial. The arrival-only path is tested offline. A supervised executor with local PC14 edge recording is pending. The installed controller exposes a sampled PC14 level and read-only CFS commands. A level snapshot cannot detect an intervening dropout or independently confirm the freshness of a later edge.

## Before starting

1. Confirm that slot 3’s parked filament is on a freely turning spool and that the other lanes remain untouched. Check that the PTFE is seated all the way from the CFS through the buffer to the clear toolhead inlet, with no kink or obstruction. Keep the cover and guards in their normal positions.
2. Confirm the cooled printer is idle and that the operator can see slot 3 and the buffer from a position clear of moving parts. Confirm the CFS-only power cutoff can be reached from there. Leave its power connected until the trial starts.
3. Recheck the pinned UID and version/serial, the resolved adapter and exclusive ownership, AFC inactive, normal motion locked, heaters off, printer steppers disabled, PC14 enabled and clear with no insert macro, and PC13 cutter released. Require slot 3 inlet bit `0x04`, an empty hub bank, neutral buffer, and a steady wheel baseline. Leave the other inlet bits at the observed baseline.
4. Verify the one-shot execution path against a disposable serial endpoint. It must permit movement only for slot 3, capture fresh PC14 events locally, record the operator’s cutoff plan and predeclared feed window, and close the port on every outcome. Stage 4 can block the ordinary STOP command. In the event of overrun or loss of control, use the local cutoff. Never race a delayed stage 6 against a possibly expired feed loop.

## What to record

| Phase | Expected evidence |
| --- | --- |
| Before stage 0 | Pinned identity, free shared path, slot 3 present at entry, neutral buffer, clear PC14 and stationary wheel. Confirm the scope of any stock pre-feed setup and maintain exclusive ownership. |
| Stages 0, 4 and 5 | Stage 0 and stage 4 replies. Use only stage-5 polls during the active feed window. Record the signed cumulative wheel readings and the fresh PC14 edge. Decreasing wheel position is the reference forward direction. |
| Stage 6 | Send once after a fresh arrival and forward progress while the feed loop is current. Record the reply and check PC14 stays present. When ordinary reads resume, expect only hub bit `0x04`, a valid buffer state, and a wheel trace that settles. Record the actual buffer state. |
| End | Confirm the adapter is released, AFC stayed disabled and the normal motion lock is in place. A settled wheel establishes the end of observable filament motion only. Leave the filament where it ends and the Happy Hare path unknown. |

End the attempt on an unexpected lane or toolhead movement, stall or reverse wheel movement, invalid or missing sensor data, a dropped arrival edge, serial loss or a missed deadline. Use the agreed local cutoff if there is any unexpected continued motion. Preserve observations and end the attempt without retry or automatic recovery.

## Preparation on 11 December 2026

At 21:36 SAST the pinned identity matched. The inlet mask was `0x0f`, the hub mask was `0x00`, and the buffer was neutral (`0x00`). Two wheel reads were unchanged at −36.09138. PC14 was enabled and clear, the insertion callback was absent, PC13 was released, Klippy was idle, and both heater targets and Klippy stepper enables were off. AFC was inactive, the normal motion lock was active, and the serial adapter was released. Only identity and status reads were sent. These are preparation snapshots. Recheck them immediately before a later approved run.

The [stock capture audit](stock-cfs-113-motion-audit.md#stock-captures-and-the-filament-encoder) describes the observed wire sequence and the difference between the measuring wheel and the hub tachometer.

Offline tests exercised the arrival-only path with the physical lane fixed to slot 3 and the Happy Hare tool map pointed at a different lane. They confirmed the last feed command was stage 6 and that the method dispatched no toolhead actions, print-mode selection or rewind. The successful observation and the loaded-path rejection both finished locked with path unknown. All 62 offline tests passed, including the pinned command tests.

At 21:43 SAST the operator confirmed the spool, PTFE and guards and was at the CFS cutoff. The read-only preflight still matched the 21:36 snapshot. The passive PC14 edge journal passed offline checks, including a replay through the pinned Kalico switch callback that preserved a brief dropout and rejected suppressed events. All 65 offline tests passed. The journal is not installed on the test printer. The live executor and its motor-idle evidence are still pending. No stage-0 or other motion command was sent.

## Live qualification

The isolated executor passed the Linux PTY and pySerial test with fragmented replies and a simulated PC14 edge. Its transport admits only the fixed address-1 reads, stock setup and slot 3 stages `0`, `4`, `5`, `6`. It rejects out-of-phase status traffic, other lanes, stage 7, repeated movement stages and a stage 6 at least 250 ms after the most recent stage-5 request. It also refuses to start if the wheel moves between its two preflight samples. A missing reply closes the session without a retry. All 70 offline tests passed.

The K1 Max's passive `cfs_pc14_watch` was enabled with a Klippy restart. It consumes the existing sensor events and registers no motion command. The one-shot launcher was staged separately. Its default is a readiness check that does not open the serial port. A real run needs separate operator approval and a verified independent CFS hub-idle signal. The launcher expects that signal as `gcode_button cfs_hub_idle_witness` whose asserted state means idle. No signal pin or polarity has been guessed or configured. The live launcher reported `ready=false` because the signal was unavailable. AFC stayed disabled, the normal motion lock remained set, and there were no motion commands.

The manual toolhead-only check recorded `present → clear → present → clear` from the live PC14 callback, with the two present periods lasting 6.182 s and 8.248 s. The final PC14 level was clear and agreed with the stock sensor object. The cutter was released, the identity stayed matched, and the serial port was free. The passive recorder is qualified on the test printer. The powered run remains blocked on independent hub-idle evidence.

## Original encoder-only arrival profile

The original profile required one second of identical measuring-wheel samples before feeding, with PC14 clear, the hub bank empty, slot 3 present at the inlet, and the buffer neutral. During feed, stage 5 measured signed progress and a fresh PC14 edge triggered stage 6 once. Afterward, it required continued PC14 and slot 3 hub presence, and rejected the first changed encoder value or a gap in samples. The executor closed the port and left the filament and Happy Hare selection untouched after stage 6. No capture, print-mode change, retract or retry followed. The default hub-idle profile still requires its independent witness.

Offline tests covered normal arrival, continued movement after stage 6, a PC14 dropout, read-only preflight and the independent-idle requirement for the default profile. All 74 tests passed. Linux PTY replay passed for both the stable and continued-movement cases. The standard Klippy status RPC was too slow for the stage-6 window, so the passive watcher now offers a direct status endpoint. Twenty live requests took at most 8.388 ms each after restarting Klippy. The timing sample was taken with the printer idle.

At the end of qualification the staged executor reported `ready=true` in the encoder-only read-only check. PC14 was clear and the wheel stayed at −36.09138. The pinned identity matched, AFC remained disabled, normal motion remained locked, and the adapter was released. Hub rotor idle remains unverified. No powered test was run. The actual attempt still requires the operator at the CFS cutoff and separate permission to start.

## Powered attempt on 11 December 2026

The operator approved one encoder-only run and confirmed they were at the cutoff. Slot 3 advanced to a fresh PC14 edge. The executor sent stage 6 once, validated its reply and entered the post-feed encoder observation with PC14 present and slot 3 selected at the hub. It exited with `Filament continued moving after stage 6`. The elapsed time, distance and direction of that further movement were unavailable in the failure output. The one-second stationary check failed and hub rotor idle remains unverified.

The executor released the adapter without a retry or further motion. A host-only check at 22:15 SAST found PC14 still present, AFC objects absent, the adapter released and normal CFS motion locked. The check used the Klippy socket and host process state and sent no CFS frames. The operator subsequently confirmed that CFS power was off and the filament was visibly stationary. The filament was left in place.

## Offline settling check for a later approved test

The [capture review](stock-cfs-113-motion-audit.md#does-filament-travel-after-stage-6) found no time series immediately after a stage-6 reply. The earlier K1 Max trial failed on the first unequal sample and discarded the trace. The local executor now keeps that evidence and checks for bounded settling. It has been exercised offline. The test printer's physical limits still need to be established before a later approved run.

1. The JSON trace records the stage-5 replies, fresh PC14 edge, stage-6 write and reply on a common monotonic timeline. The first transaction after a valid stage-6 reply is a read-only wheel GET (`0x0e 01`). Subsequent samples are spaced about 100 ms apart, with slot 3 hub and buffer reads and PC14 edge-journal checks between them. The stage-6 exchange and first wheel GET must both fit within 350 ms of the last stage-5 reply. A wheel payload in place of the empty stage-6 reply fails closed. The trace preserves timestamps, raw wheel payloads and signed decoded positions on success and failure. Use the logged timestamps to separate the unsampled handoff from movement measured after the reply. A fixed external video can help fill the gap where filament is visible.
2. Set `--stationary-band-mm` from a separately authorized stationary baseline on the test printer. The same band bounds preflight variation. The executor accepts settling when the peak-to-peak range across a full second of fresh samples stays inside the band, with no sample gap over 350 ms, no PC14 dropout and only slot 3 present at the hub. The full window catches slow creep that can pass a per-sample tolerance. The report gives the start of that window relative to PC14, the settled span, the maximum observed forward excursion from the last wheel sample received at or before the edge, and the largest measured reversal from a prior forward extreme. Neither a quiet wheel nor the report establishes hub shaft idle.
3. Set `--max-arrival-seconds` and `--max-travel-mm` from the test printer's physical path. The time cap starts at the PC14 event. The travel cap applies to the observed peak-to-peak span beginning with the last stage-5 reply received at or before that edge. Account for measurement error, displacement between samples, and cutoff detection, reaction and coast before choosing that cap. The public traces, buffer state and firmware buffer timeout supply no safe overrun limits. There are no default limits for a powered encoder-only run. Loss of timely valid telemetry or sensor evidence, or reaching either cap, ends the attempt and requests the local cutoff. The host cannot interrupt the firmware with the encoder reads. A run interrupted by cutoff is inconclusive about natural settling. Leave the filament in place and keep motion locked.

The executor still requires `--encoder-only --execute-with-operator` and a separate approval to run the powered trial. Its read-only preflight can be used without limits to check for an exactly steady wheel, but reports `ready=false` for the encoder-only profile until all three limits are supplied. No retry, extra feed stage or toolhead action is part of the measurement.

The deterministic serial suite covers bounded motion and jitter followed by a quiet window, gradual creep, reversal, renewed feed, delayed or missing stage-6 replies, malformed data, a brief PC14 dropout and a conflicting hub bit. All 78 offline tests passed with the pinned command fixtures. The five pinned Kalico lifecycle tests also passed, including a full Klippy process using a dummy MCU. A disposable Linux PTY and mock Klippy socket exercised the actual launcher on read-only preflight, bounded settling, creep and a missing stage-6 reply. Both failed launcher cases requested the cutoff, kept their traces and released the adapter. All limits and sensor inputs in these tests were synthetic. No hardware validation, deployment or live run was performed for this change.

## K1 Max static qualification on 11 December 2026

Klippy reported the printer in standby with heater targets and stepper enables off, the cutter released, and the PC14 watcher and stock filament sensor agreeing that filament was present. The installed Happy Hare controller reported `motion_locked=true` and `cfs_serial_open=false`, the adapter had zero holders, and no AFC objects or running AFC driver were present. The local AFC proxy access rule was loaded as an exited oneshot without a process. Its state does not indicate bus ownership. These host checks used Klippy and systemd only.

With the CFS off, the operator observed the buffer in compression and filament visible through the PTFE at the toolhead. The operator recalled no movement when power briefly returned earlier. The statically compressed buffer and occupied PC14 prevent starting from the required clear, neutral path. Filament visibility gives a candidate camera view for an external movement trace. Confirm that the view resolves a feature on the filament itself against a fixed reference before treating it as a displacement measurement.

No new live settling limits were assigned. The compressed snapshot gives no remaining filament clearance or encoder noise band. The earlier ±11 mm measurement describes slider travel from neutral. Keep the CFS off with the current path intact. Before continuing, agree how to recover slot 3 and verify PC14 clear and the buffer neutral. A later read-only stationary baseline can measure the wheel band with the path confirmed and the operator at the cutoff. The arrival time and travel caps still need clearance, observation latency and cutoff run-on evidence. Powered feed requires a separate approval.

## Manual slot 3 recovery on 11 December 2026

With CFS power off, the operator released the filament tip at the toolhead by hand. Klippy recorded a fresh PC14 present-to-clear edge, and the watcher and stock sensor both still reported clear after the operator released the filament. The operator confirmed the buffer was resting at neutral and the tip protruded from the free PTFE tube. The disconnected tube keeps the tip outside the toolhead inlet. The CFS adapter remained closed and free of holders, AFC was absent from Klippy, and normal motion remained locked. No CFS frames were sent, so hub occupancy remains unverified. This recovers the PC14 and buffer starting signals. A powered feed requires a separately approved setup with the path checked and the PTFE seated.

## Read-only encoder baseline attempt on 11 December 2026

After applying CFS power, the operator confirmed that the filament stayed stationary, the buffer was neutral and the cutoff was within reach. The sampler opened the pinned adapter through the existing Klippy Python environment and observed a quiet bus. The first identity request, address 1 function `0xa2`, timed out. The sampler closed the adapter before sending any wheel or path-status requests. No encoder samples were collected and no stationary band was set.

The passive host check afterward found PC14 still clear, AFC absent from Klippy, normal motion locked, and zero serial holders. Loss of the assigned address after CFS power cycling is consistent with the failure, but the timeout does not prove its cause. Address assignment and feed require separate approval. [Recorded address loss and restoration](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/README.md#findings)

## Recovered address and stationary band on 11 December 2026

During the separately approved recovery, the address-1 identity read timed out again. One discovery reply matched the pinned CFS, so the tool sent the stock UID-specific address-1 assignment once and observed three identical matching acknowledgements. A subsequent address-1 read matched both the pinned UID and full version/serial. The tool closed the adapter before the separate encoder measurement. The recovery sent only address and identity requests. [Captured stock-compatible recovery exchange](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L21-L35)

At 23:31 SAST, the read-only sampler reconciled pinned identity and collected 61 fresh wheel GET replies over 7.579 seconds. The longest inter-sample gap was 184.7 ms. Every sample had raw payload `00000000`, decoded as `0.0 mm`, for a peak-to-peak span of `0.0 mm`. **Use `--stationary-band-mm 0.0` for the test printer's slot 3 trial.** This initial band requires identical readings across the full stationary window. It reflects the measured stationary baseline and carries no tolerance for an encoder count change. Shaft idle remains unverified.

PC14 stayed clear, the inlet mask was `0x0f`, the hub mask stayed `0x04`, and the buffer stayed neutral (`0x00`). The `0x04` hub bit means slot 3 remains in the shared path. Clear the hub and restore the PTFE connection before attempting the executor's empty-path preflight. The arrival time and travel caps remain unset. AFC stayed disabled, the normal motion lock held, and both operations released the adapter. Feed requires separate approval.

## Hand checks for an empty hub and PC14 travel clearance

With CFS power off and slot 3's tip already clear of the toolhead, withdraw only slot 3 toward the spool from the accessible inlet side. Stop on binding or if the strand cannot be reached through the normal lid. Leaving the tip visibly out of the inlet makes the manual result unambiguous. Once the CFS is safely powered and the pinned identity is reconciled, an empty slot 3 clears inlet bit `0x04` and an empty shared path reads hub `0x00`. Verify both with the buffer neutral and PC14 clear. Re-parking a spool in a powered CFS can trigger stock insertion, so leave that for the separate feed approval. [Creality CFS loading and unloading instructions](https://wiki.creality.com/products/fully-enclosed/k2/%E5%A4%9A%E8%AF%AD%E7%A7%8D%E8%AF%B4%E6%98%8E%E4%B9%A6/k2-sm-001_%E8%AF%B4%E6%98%8E%E4%B9%A6%28%E8%8B%B1%E6%96%87%29.pdf#page=20)

With the toolhead cool, drive disabled, PTFE detached and the extruder lever in its normal feed position, a separate straight scrap can establish a static clearance estimate. Mark the scrap at one fixed inlet edge when PC14 first reports present. Mark it again at the first definite resistance under light pressure, then withdraw the scrap. Record the difference, the measurement uncertainty and the clear PC14 level afterward. If the resistance coincides with or precedes the edge, record no demonstrated spare travel. This measures the local inlet-to-resistance geometry. It does not measure allowable buffer compression or what a powered feeder can do before the cutoff acts.

The fastest interval averages between decoded stage-5 replies were 158.9 wheel units/s in the stock K1 Max cube trace and 153.6 wheel units/s for the community slot 3 run. The community slot 3 stage-6 reply took 98 ms, and the factory slot 3 reply took 124 ms. These are timing and travel observations from other machines. They provide neither the test printer's maximum feed speed nor travel after a cutoff. To set the arrival time and travel limits, reserve measurement uncertainty, displacement before the software can detect overrun, and displacement from the cutoff cue through final rest. Compare all travel in the same physical units against the measured available clearance. A positive remainder is needed before assigning either limit. The one-second encoder observation window is a measurement requirement and gives no physical protection during a stalled exchange. [Factory capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-08-cube-orca-t-sequence/cap_cube_orca.txt) · [Community capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L620-L640)

The operator found that slot 3 would not withdraw by hand through the hub drive and reported no perceptible spare travel into the toolhead. PC14 was clear afterward and its journal showed no new edge, so this did not yield a measured PC14-to-resistance distance. The last CFS hub reading remains `0x04` from before the manual check. Neither arrival limit was assigned. Leave the strand and detached PTFE supported and the CFS off. A powered rewind would be a separate slot 3 recovery operation. It requires its own approval and checks before motion. AFC stayed disabled, normal motion was locked and the adapter was released. This hand check sent no CFS commands.

## Supervised slot 3 rewind preparation with a no-forward-feed requirement

**Status: blocked.** A host allowlist can prevent forward-feed requests. The stock `113` rewind also needs firmware-side direction evidence before it can meet this recovery's no-forward-feed requirement. The test printer's CFS reports the `113` version prefix. The findings below are from the corresponding public reference image and the archived K1 Max capture, with no motion sent to the test printer. [Reference image](https://github.com/DaRacci/K1_Series_Klipper/blob/aa37c0b2ed4312794589ffd5fdd6bdd4a4cc492a/fw/cfs/cfs0_050_G32-cfs0_000_113.bin)

| Candidate | Evidence and decision |
| --- | --- |
| Slot 3 retract START | The `0x11` stage-0 handler selects the lane's reverse drive and reverse hub drive, waits on a debounced buffer condition with a nominal five-second loop limit, and commands the hub brake. The stop condition does not test for hub clearance. A reply gives no shaft-stop evidence. |
| Slot 3 retract FINISH | The handler checks the selected hub detector, drives the hub and feeder in reverse until the hub sensor clears or a fault occurs, then runs the lane rewind. Normal successful rewind calls the stop/release helper at `0x0800461c`. That helper (`0x0800bc1a`) zeroes the feeder output, then can drive it momentarily in the direction opposite the last direction, including the feed direction after reverse. Some faults in the hub pullback (`0x080046a2`, `0x080047b4`) also call the all-feeder version of that helper. The reference shows the drive direction. It does not establish that the strand will stay still during release on the test printer. |
| Direct shared-hub reverse | The idle-mode handler commands reverse on the shared hub. It has no lane-specific travel endpoint and no independent deadline in the handler. The matching brake request can be rejected outside idle and the reply gives no shaft-stop evidence. It does not coordinate the slot 3 take-up spool. It is not qualified as a safe substitute. |

The community slot 3 capture reached hub mask `0x00` after the complete stock rewind. START and FINISH replied after 0.946 s and 24.900 s, respectively. The capture includes box-mode changes and has no wheel samples during either retract stage. It establishes a successful hub clearance in that capture. It leaves the direction during release and the stopping distance unmeasured. [Slot 3 wire capture](https://github.com/ityshchenko/klipper-cfs/blob/ac7bc4cdb2e95a95e72c53f1d76e4768997c446c/dumps/capture-2026-12-10-feed-spools-2-4/cap_feed_spools234.txt#L650-L688)

### Operator checks for a later approved recovery

1. With CFS power off, confirm the slot 3 spool can take up filament without snagging or crossing a wrap. Leave the other spools untouched. Leave the toolhead PTFE disconnected, supported and aimed into clear space. Restore the lid and guards before powering anything. Keep hands clear of the spool, inlet, cutter and tube end.
2. From the CFS-only cutoff, confirm you can see the slot 3 spool and the detached tip or a fixed reference near it. Confirm you can cut power without reaching into the mechanism. Any forward filament movement, other-slot movement, snag, grinding, buckling, or movement past an agreed deadline calls for immediate power cut.
3. Before any movement, verify pinned identity, exclusive adapter ownership, AFC disabled, normal motion locked, cutter released, PC14 clear and hub bank exactly `0x04`. A future run must use a verified reverse-only movement and stopping path. To establish clearance, require fresh hub bank `0x00` and continued PC14 clear, record the final buffer state, and confirm the filament has stopped with a direct observation. Keep the Happy Hare filament path unknown and the serial adapter released.

The host-only preparation check confirmed PC14 clear, cutter released, AFC absent from Klippy, normal motion locked and the adapter free. The CFS was left in the operator's last reported powered-off state. No retract command or alternate motor command was sent, and no motion launcher was staged.

### Direct reverse-only hub move assessment

The `113` reference accepts direct shared-hub reverse (`0x07`, argument `02`) and hub brake (`0x07`, argument `00`) in idle. The handler rejects both when the box reports a non-idle mode. Reverse sets direction and drive demand, and brake applies the brake and zeros demand. Neither request waits for rotation feedback. There is no distance, duration or lane field, and the direct reverse handler never commands slot 3's take-up drive. Do not use a print-mode transition to prepare this candidate. The manufacturer's stock rewind uses both the hub and the feeder to collect the filament. [Firmware image](https://github.com/DaRacci/K1_Series_Klipper/blob/aa37c0b2ed4312794589ffd5fdd6bdd4a4cc492a/fw/cfs/cfs0_050_G32-cfs0_000_113.bin) · [Creality CFS workflow](https://store.creality.com/blogs/all/creality-cfs-main-functions-and-workflow)

1. **Determine whether a short move could clear the hub.** With the CFS off and the strand untouched, measure the external path along the PTFE from the CFS outlet to the exposed tip near the toolhead. That is a lower bound on how far the tip must travel in reverse before it passes the hub detector. Account for the path inside the CFS and fittings when establishing the required travel. Separately establish how much strand the slot 3 path can actually take up during a hub-only move before it bunches or binds. The free span at the toolhead and the buffer slider's 22 mm mechanical range supply no take-up allowance at the slot. The required retract and its stopping distance must fit inside the verified take-up allowance, or the hub-only move cannot clear the path in that setup.
2. **Bound one pulse independently of serial.** Use measured maximum reverse filament speed and measured run-on after a power cut. Arm a CFS-only, latching cutoff before the reverse command. It must remove drive power within the chosen deadline when the host, serial link or operator cue fails. Verify loss of CFS drive power through all supply paths for the installed wiring. Require `maximum speed × maximum powered interval + power-cut coast + measurement uncertainty ≤ allowable reverse travel`. The powered interval includes cutoff latency and timer tolerance. Keep the hand cutoff as backup. Validate the cutoff and margin first in a setup with verified take-up and safe travel. A serial timeout or a guessed host sleep is no substitute for that deadline.
3. **Brake early and observe both endpoints.** In a later approved one-shot trial, use the first fresh hub mask `0x00` or the software travel or time cap, whichever arrives first, to request brake. Leave margin for the next sensor sample, host and serial latency, and measured brake run-on. Loss of telemetry, a forward wheel change, a new lane bit or a jam ends the attempt at the independent cutoff. A fresh `0x00` with PC14 still clear verifies hub clearance. Signed wheel motion followed by a quiet window establishes filament stillness to its resolution. To verify that the actual hub stops, record its shaft or drive roller directly, or use its tachometer count. The witness must show movement during reverse and remain quiet for a dwell long enough for its resolution after braking. A cutoff event establishes the independently observed power interruption. It does not demonstrate normal braking.

The test printer has no verified take-up allowance for a hub-only run, no measured reverse run-on or timed independent cutoff, and no available observation of the shared hub shaft. The reference PCB has a separate tachometer output, but the stock RS-485 path does not expose it. A short guided pulse is therefore still unqualified as both a hub-clearance operation and a verified hub-stop test. This assessment ran offline. [Hub tachometer and separate odometer](https://github.com/fake-name/cfs-reverse-engineering/blob/main/PCBs.md#bldc-motor-driver)

### Encoder-only pulse checkout

This narrower observation would ask whether one bounded reverse pulse moves slot 3's filament backward and whether that filament then stays still. A short pulse need not clear the hub. A hub reading of `0x04` afterward means the hub is still occupied. Keep PC14 clear and the disconnected PTFE supported throughout. No forward command, re-arm, or second pulse follows. The sustained quiet encoder result applies only to the filament. A cutoff during the pulse makes the normal brake outcome inconclusive.

With CFS power off, look through the normal spool lid if accessible. Identify any free span at the spool-side inlet and where returned filament could go before contacting a guide or roller. Keep the strand untouched. Visible free space outside the inlet can help reject a candidate with nowhere for returned material to go. It gives no verified travel allowance inside the drive. With hands clear and guards restored, check that the cutoff and the detached tip can be observed together, using a fixed phone if needed. A ruler beside the tube indicates the tip's visible retreat before it disappears. This qualifies the available view. It does not measure the safe travel limit. Leave the cutoff off throughout the checks.

The encoder and a hand at the cutoff can detect and respond to faults. They cannot guarantee a maximum powered interval or coast distance if a brake request fails. The unknown slot 3 take-up, cutoff latency and run-on still prevent setting a pulse length for the test printer. A favorable visual check does not authorize motion. Seek separate approval only once the pulse has a verified travel budget and cutoff bound independent of the serial session.

The operator confirmed that the exposed filament is visible at the detached PTFE end and expects the spool to roll back during retract. Stock retract drives the lane take-up separately. The direct hub-only candidate leaves that motor uncommanded, so passive take-up has not been demonstrated. The visual check establishes a place to observe initial filament motion. It supplies no measured reverse travel allowance or pulse duration.

The [offline one-shot observer](../tools/cfs_slot3_reverse.py) exercises the reverse and brake sequence with an injected transport and cutoff. It brakes on the first observed hub clearance, travel threshold or software time budget. Missing telemetry or a reply, forward movement, a wrong hub bit or a hard travel breach requests the cutoff and ends the attempt without retry. A successful fixture run reports verified wheel stillness and the end hub bit separately from spool take-up and inlet occupancy. The operator or a fixed reference must observe take-up directly. `hub=0x00` plus a detected slot 3 inlet establishes that the tip cleared the shared hub while the lane remains occupied. It leaves the tip's exact location upstream of the hub unknown. The observer has no live command or serial-device entry point and no limits have been assigned for the test printer.
