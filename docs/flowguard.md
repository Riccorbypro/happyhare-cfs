# CFS FlowGuard and bang-bang refills

**Tested offline.** The [native manual driver](native-commands.md) monitors
the CFS during the purge portion of a load or change. Continuous protection
during a print is still experimental and has no live entry point. Print jobs
remain locked. Keep both physical stops available for supervised operation.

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
| `MMU_FLOWGUARD ENABLE=1` | Enable reporting for future native purges until restart. |
| `MMU_FLOWGUARD ENABLE=0` | Disable reporting until restart. Refills retain the same stop conditions. |
| `MMU_SYNC_FEEDBACK` | Report cached dual-switch feedback. Gear control, release and autotuning remain blocked. |

An optional `UNIT=0`, `UNIT=cfs` or `UNIT=ALL` addresses the single configured
unit. Settings can change only while the controller is idle and healthy.
Status requests never poll the bus. The monitor reuses the samples already
required for purge.

Fluidd's MMU card uses the **Clog / Tangle Detection** meter when its display
setting is enabled. KlipperScreen Happy Hare Edition uses the same
`mmu.flowguard` dictionary. Negative values indicate sustained tension,
positive values indicate draw against compression and zero means neither
limit is accumulating. These are fractions of the time or draw limit.
They do not measure force or volumetric flow. The CFS-specific
`mmu.cfs_flowguard` carries the phase, zero-based gate, sample time,
buffer code, draw since the last refill, cumulative forward wheel travel
and refill count. Inactive values describe the last observation.

## Interpreting a stop

The stock buffer codes are 0 for neutral, 1 for compression and 2 for
tension. Forward wheel position decreases. A refill can cross both switches
between samples, so a signed advance of at least 1 mm also begins an
observation. The next extrusion step waits for measured replenishment,
compression and at least 0.5 seconds without continued forward movement.
The fresh native purge stops drawing at 32 mm without a refill. The
150 mm total and six-refill limits remain in force.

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

`tests/test_flowguard.py` also exercises a separate, offline `PrintStream`
observer with bounded history. It pairs samples with Kalico's historical
extruder step position, accounts for retraction and re-prime, and checks
the queue, route, switch edges and a 0.35 s maximum sample gap. That
position estimates demand and cannot establish grip. The simulation
starts with a fresh neutral baseline. A live job needs a verified handoff
from purge, exclusive reactor-driven sampling, measured timing at printing
speeds and tested handling of queued moves, pause, cancellation and lost
communication. The simulator cannot establish those hardware limits.

Run the [offline suites](../README.md#run-the-tests). The pinned Kalico
tests exercise the real command handlers and compare the entire simulated
serial request sequence with reporting enabled and disabled. The optional
touchscreen test invokes the upstream gauge handler using fake widgets.
