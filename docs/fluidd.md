# Fluidd and KlipperScreen for the original CFS

Use the native [Happy Hare panel](https://github.com/moggieuk/Happy-Hare/wiki/Mainsail-Fluidd-Integration)
with the pinned Klippy backend. Complete the [identity and ownership checks](read-handshake.md)
first. The panel commands require `hardware_backend: klippy` and a pinned box.
The discovery configuration keeps these commands locked.

## Choose the command mode

With the default configuration, use the read-only controls and optional
one-shot tests below. With an explicitly configured gate list, follow
[normal Happy Hare commands](native-commands.md) instead. That mode uses
the same native controls, adds empty-path setup and allows manual tool
changes without the per-move operator client. A supervised single-gate
test verified the hot cut and rewind. The subsequent load paused after
arrival, before grip and purge. Cross-gate changes have offline coverage only.

With [supervised SD mode](flowguard.md#supervised-virtual-sd-printing)
enabled, the normal **Print** button can launch an eligible file after a
verified native load. Wait for the Happy Hare result and the final IDLE
check even if the SD file shows 100%. Pause or Cancel ends the monitored
session and locks the path. Automatic resume is disabled.

## Cancel in Fluidd

[Fluidd's configuration check](https://github.com/fluidd-core/fluidd/blob/v1.38.2/src/store/printer/getters.ts#L1055-L1080)
looks for a section named `[gcode_macro CANCEL_PRINT]` even if the printer
already exposes a working command. The [example config](../config/mmu.cfg)
includes this section. For an existing installation, update the controller
first, then add the section once, outside any other section.

```ini
[gcode_macro CANCEL_PRINT]
description: Cancel through Happy Hare without parking or restoring position
rename_existing: _CFS_CANCEL_PRINT
gcode:
    _CFS_CANCEL_PRINT
```

Keep `[pause_resume]`. Remove other cancel macros and leave the alias and
body exactly as shown. After Klippy connects, both names invoke the same
guarded cancel handler. It cancels the virtual SD job, invalidates the
native CFS path and leaves motion locked. It never parks, restores a
position, retracts or starts a feed. A queued software cancel can be
delayed. Keep both physical stops available for any supervised move.

When the printer is idle and clear of the bucket, restart Klippy and
reconnect Fluidd. Check the warning list and configuration without sending
a cancel command to a printer in recovery. To roll back, remove this section
before restoring an older controller. Older installations without this
section still accept `CANCEL_PRINT`, but Fluidd can display the warning.

## Native Happy Hare controls

Use the existing **MMU** controls in either interface. Both clients read
the same Happy Hare state. Opening a menu leaves the serial port closed.
Request a gate check when you need a fresh snapshot.

| Client | Read all four slots | Select physical slot 3 |
| --- | --- | --- |
| Fluidd | Open **MMU** on the dashboard and choose **Check All Gates** | Select **gate 2** in the gate menu |
| [KlipperScreen Happy Hare Edition](https://moggieuk.github.io/Happy-Hare-Doc/KlipperScreen/) | Open **MMU → More → Check All** and confirm the check | Use **MMU → More → Select Gate → Select Gate #2** |

Keep one `[respond]` section in the printer config so the screen can dismiss
confirmation prompts. For local profiles, use `spoolman_support: off` in
`[mmu_parameters]` as shown in [mmu_parameters_cfs.cfg](../config/mmu_parameters_cfs.cfg).
Installing KlipperScreen Happy Hare Edition itself is separate.

Operate one interface at a time. Other connected consoles can see the same
G-code and prompts. In the default configuration each [supervised Load or Unload](#supervised-slot-3-buttons)
requires its own local permit and final operator observation.

## Upgrading from the old shortcuts

1. Back up the printer and screen configurations. Remove
   `[include cfs-fluidd.cfg]` from `printer.cfg` and
   `[include cfs-klipperscreen.conf]` from `KlipperScreen.conf` wherever used.
2. Remove the two obsolete files if present. If you copied their contents
   inline, remove only the `CFS_CONTROLS` macro and the dedicated **CFS**
   menu entry. Remove any shortcuts that call `CFS_PANEL`. Keep the native
   Happy Hare MMU menu, printer configuration, pinned identity, saved
   profiles and tool map.
3. When idle, restart Klippy and KlipperScreen. Verify that the native
   **MMU** controls remain available and the old shortcuts are gone.
   The adapter starts closed, the path starts unknown and normal motion
   stays locked. Run a native gate check.

**K1 Max deployment check.** The test printer was a K1 Max running a
custom mainboard and standard Kalico firmware. The first gate read with
`8b1601a` succeeded and KlipperScreen showed the Happy Hare MMU menu. This check
took place after AFC service removal and before the dedicated CFS button
was removed. All four inlets were occupied. Only slot 3 was present at
the hub. The buffer was neutral and PC14 detected filament. The path
remained **Unknown** with normal motion locked. That reading cannot
qualify a load or unload.

## Happy Hare macro shortcuts

The installer includes seven shortcuts in [mmu.cfg](../config/mmu.cfg).
Each calls the same Klippy command as the native MMU panel. On an older
installation, back up the config, update the driver, and copy only the
missing `[gcode_macro MMU__...]` sections into `mmu/cfs/mmu.cfg`. Keep
local sections and includes. Check for duplicate names before restarting
Klippy with the printer idle. The full upstream `mmu_misc.cfg` also defines
commands owned by this driver and would cause conflicts.

| Shortcut | Action |
| --- | --- |
| `MMU__STATUS` | Show cached Happy Hare state without opening the port. |
| `MMU__CHECK_GATE` | Read once. Optionally supply one selector such as `TOOL=2`, `GATE=0`, `TOOLS=0,2` or `GATES=1,3`. |
| `MMU__SELECT_TOOL TOOL=0` | Preview the mapped spool, or select an enabled tool on a verified empty path. |
| `MMU__HOME` | Check the virtual selector, optionally with `TOOL=0`. XYZ stays still. An empty path requires separate confirmation. |
| `MMU__RECOVER` | Read the shared path and offer verification when the switches permit it. |
| `MMU__LOAD` | **Moves and heats.** Load and purge the selected tool through `MMU_LOAD`. |
| `MMU__UNLOAD` | **Moves and heats.** Run the guarded cut and rewind through `MMU_UNLOAD`. |

Use `MMU_HELP` to list the bindings or `MMU_HELP CMD=MMU_CHECK_GATE`
for one command. `MMU_ENCODER` reports the cached wheel position and
sample age. Refresh with Check Gate if it expires. A single position
cannot tell you whether a motor has stopped.

## What to try

1. Open the **MMU** panel on the Fluidd dashboard. Use **Check All Gates** to
   refresh the four slots. Both check buttons request the same sensor banks.
   The console also reports the physical inlet numbers, occupied hub slot,
   buffer state and encoder reading. A read opens the adapter exclusively,
   validates the pinned identity, checks the inlet and hub masks twice and
   closes the port. There is no background polling.
2. Select a gate to highlight it. Gate numbers start at zero. Orange PETG in
   physical slot 3 corresponds to **gate 2**. In native mode, selecting
   that gate shows **T2** with the default map. A custom map uses the first
   assigned tool. Use `MMU_SELECT TOOL=3` to choose a particular alias.
   A selection moves nothing. **Unknown** still means the path is unverified.
   In native mode you can preview any mapped gate while the path is unknown.
   Only an enabled gate can become a load target after verification.
   Read-only mode highlights the gate without selecting a tool.
3. Open the gate map editor, edit the material, name, color or temperature
   and save. The profile temperature is a label. Editing it cannot set a
   heater target. Spool ID and speed override are stored as metadata only.
   Fluidd's availability field cannot overwrite the physical sensors.

| Native control | Klippy command | Result |
| --- | --- | --- |
| Check gate or check all gates | `MMU_CHECK_GATE`, `MMU_CHECK_GATES` or the touchscreen's `MMU_CHECK_GATE ALL=1 QUIET=1` | One pinned, read-only snapshot of all four slots |
| Select physical slot 3 | `MMU_SELECT GATE=2` | Highlight gate 2 for this session |
| Save gate map | `MMU_GATE_MAP MAP="…" QUIET=1` | Validate and save the editor's profile rows together |
| Reset gate map | `MMU_GATE_MAP RESET=1` | Replace saved profiles with the configured Happy Hare defaults |
| Edit tool map | [Fluidd's three-line save](https://github.com/fluidd-core/fluidd/blob/v1.38.2/src/components/widgets/mmu/MmuEditTtgMapDialog.vue#L584-L601) | Save four tool assignments and group labels together. Clears the old highlight. |
| Reset tool map | `MMU_TTG_MAP RESET=1` | Restore the configured tool map. Group labels stay unchanged. |
| Set one assignment | `MMU_TTG_MAP TOOL=0 GATE=1` or `MMU_REMAP_TTG TOOL=0 GATE=1` | Save one assignment while idle without changing inlet status, gate groups or motion permissions. Unload first if a tool is loaded. |
| Show manual mapping | `MMU_SLICER_TOOL_MAP DETAIL=1` | List the manual assignments. Automatic slicer mapping stays off. |
| Print statistics | `MMU_STATS SHOWCOUNTS=1` | Session counters only. KlipperScreen's `MMU_STATS RESET=1` clears them when idle. |
| Recover | `MMU_RECOVER` | Refresh sensors and report the path. No motor, state override, unlock or resume. |
| Touchscreen pause | `MMU_PAUSE FORCE_IN_PRINT=1` | Lock the path through native pause without parking, restoring position or syncing a gear. A queued software command cannot replace a physical stop. |
| Console status | `MMU_STATUS` | Report the cached reading and age without opening the port |
| Detailed status | `MMU_STATUS DETAIL=1 SHOWCONFIG=1` | Compare the displayed and confirmed selections, gate profiles, enabled gates, service limits and cut and purge coordinates |
| Sensor list | `MMU_SENSORS` or `MMU_SENSORS SENSOR=mmu_entry_2` | Show all switches or one named switch. Local inputs are live. CFS inputs use the last valid snapshot. |
| Gate profiles | `MMU_GATE_MAP DETAILS=1` | List labels, presence and native eligibility by physical slot |
| Tool assignments | `MMU_TTG_MAP DETAIL=1` or `MMU_ENDLESS_SPOOL` | Inspect assignments or group labels without changing them |
| [FlowGuard](flowguard.md) | `MMU_FLOWGUARD` or `MMU_SYNC_FEEDBACK` | Report the last stock refill observation and any latched fault. The native gauge is active during a supervised native purge or monitored SD print. |

### Touchscreen differences

KlipperScreen can send `MMU_CHECK_GATE GATE=-1 QUIET=1` when nothing
is selected. This refreshes every inlet without selecting a tool.
**Home** checks the virtual selector. It cannot home the printer or clear
a fault. **Reset** gives instructions for resetting one map or statistics
at a time and leaves the current state intact.

New installs include the shared hub reference. When upgrading an older
installation, update the driver and add the following section once to
`mmu/cfs/mmu_parameters_cfs.cfg` above `[mmu_unit cfs]`. The installer
preserves existing configuration files.

```ini
[mmu_unit_parameters cfs]
gate_homing_endstop: mmu_shared_exit
```

Restart Klippy when the printer is idle. This tells KlipperScreen where
to draw the shared hub. It does not home anything. In native mode the
virtual selector reports ready through `mmu.is_homed` once the path has
been independently verified, XYZ is homed and the controller is available.
You can use **Recover → Verify empty** before homing. The panel then
shows **Unloaded** and keeps motion locked until XYZ is homed.
After a native fault, wait for a quiet drive, idle printer and zero
heater targets. **Check Gate** can show current readings without clearing
the pause or certifying the path. See [recovery and its limits](native-commands.md#at-startup-and-after-restart).

Use **MMU → More** to select and check a gate while the path is unknown. The
[spool tray](https://github.com/moggieuk/KlipperScreen-Happy-Hare-Edition/blob/77e076c8a2bd669199a678887a2f6ec5368b8abf/panels/mmu_main.py#L2728-L2785)
offers **Load** for a selected unloaded gate and **Unload** for a selected
loaded gate. The main tool-change button requests `MMU_CHANGE_TOOL`.
With native gates enabled these controls can move the printer once the path
and motion checks pass. In the default mode only the separately supervised
slot 3 buttons can move filament. **Manage** can disable controls while
locked, and its Unload button can turn into Eject. Eject stays unavailable.

The native **Filaments** editor saves one gate's material, color and spool
ID while preserving name, temperature and speed. Use Fluidd for those
other fields. The touchscreen's [tool map editor](https://github.com/moggieuk/KlipperScreen-Happy-Hare-Edition/blob/77e076c8a2bd669199a678887a2f6ec5368b8abf/panels/mmu_toolmap.py#L309-L321)
submits the map and groups independently. Keep **EndlessSpool** off.
If the second save fails, check the first assignment before continuing.
The touchscreen reset sends two requests and restores both defaults.
Multiple tools may share a gate. No mapping enables a drive. The supervised
buttons require the complete identity map `0,1,2,3`.

Use Recover for diagnostics. A manual recovery must agree with the tool
map. On an unknown native path, an empty hub and clear toolhead can offer
an independent empty-path check. The prompt names the proposed tool and
gate, including aliases. Cancel discards that choice. The earlier selection
stays in effect until verification succeeds. A screen declaration alone
cannot establish that filament is loaded or unloaded.

## Interpreting readings

**Pre-gate** shows the inlet of one physical slot. **Gate** shows the shared
hub. On Happy Hare KlipperScreen, the entry, per-slot exit and shared exit
refer to the same two sensor banks. For example, a parked spool in slot 3
with an empty hub should show Pre-gate on and Gate off when viewing gate 2.

During a native load or unload the diagram follows the physical gate in use.
A tool change shows the source during rewind and the destination during feed.
While the box serves only encoder replies or is busy rewinding, the last
fresh inlet reading remains visible. The hub and buffer are unknown until
the controller reads them again. A blank or grey sensor means unavailable.
The diagram uses existing checks and adds no serial requests.

With no gate selected, a single-gate check such as `MMU_CHECK_GATE GATE=2`
identifies the inlet to display. A check of all gates uses the occupied hub
channel, or the sole enabled native gate if the hub is empty. If multiple
gates are possible, select one to see its inlet. `mmu.cfs_sensor_gate`
identifies the channel used by the diagram. These display choices leave
Happy Hare's tool selection and motion permissions unchanged.

Each occupied slot has an inlet or hub presence bit. A remaining strand may
still be in the hub when its inlet is empty. Presence does not establish grip,
clearance, motor idle or delivery at the nozzle. The CFS buffer reports
neutral, compression or tension independently. The panel returns to unknown
after 120 seconds, on restart, or when a check fails. When idle and clear
of faults, run another gate check for fresh readings. Investigate a failed identity or transport check before
restarting. A failed link stays locked.

Moonraker exposes the sampled values under `mmu.cfs_gates`. The fields
`inlet_mask`, `hub_mask`, `hub_gate`, `buffer_name`, `wheel`, `captured_at`
and `expires_at` describe the last successful read. Times use the printer's
monotonic clock. The UI uses `mmu.gate` for the highlight. Use
`mmu.cfs_selected_gate` for operator intent. A native `mmu.tool` can be a
logical selection even with an unknown path. Use `mmu.cfs_confirmed_tool`
and `mmu.cfs_confirmed_gate` for Happy Hare's verified selection. A value
of -1 means unknown. Only `mmu.filament=Loaded` represents a completed load.

The published `mmu.sensors` includes the highlighted inlet, shared hub,
selected hub channel, tension, compression and configured toolhead input.
Expired CFS values return to null. For individual slots, use `MMU_SENSORS
SENSOR=mmu_entry_2` for the inlet and `MMU_SENSORS SENSOR=mmu_exit_2` for
the corresponding hub channel. Change the suffix to 0, 1, 2 or 3.
The switch list also includes `mmu_shared_exit`, `filament_tension`,
`filament_compression` and configured local inputs. Disabling switches
through `MMU_SENSORS` is blocked.

### Following a native load

After the CFS acknowledges stage 4, the [Fluidd filament diagram](https://github.com/fluidd-core/fluidd/blob/875468ac7fa5e7f9518cb9581bab41918cd26cad/src/components/widgets/mmu/MmuFilamentStatus.vue#L611-L633)
shows the start of the Bowden tube. Each stage 5 reply updates
`mmu.filament_position` with signed wheel travel from the feed baseline.
The diagram uses `mmu.filament_pos` 2 then 3 and `mmu.bowden_progress`
from 0 to 99. The percentage uses the 1,043 mm feed limit as a display
scale. It cannot predict the exact tip position or confirm arrival.

Only a fresh toolhead switch edge moves the marker to the switch (8).
It stays there through settling and heating while the switch remains
present. The marker advances into the extruder (9) after grip, and to the
nozzle (10) only after Happy Hare accepts the complete load. The arrival
distance holds during grip and purge. It does not measure nozzle output.
Rewind reports the completed START and FINISH distances. The display can
stand still while the CFS is busy because it supplies no intermediate
rewind measurements. Outside Bowden feed, `mmu.bowden_progress` is -1.

A paused load leaves the path **Unknown** and motion locked. If the
controller retained a verified arrival before grip, the diagram can
still show the switch and the recorded travel. A subsequent switch edge
clears that marker, even if the filament returns. Other faults clear
the progress display. `mmu.last_toolchange` reports the last successful
transition since startup. Check `motion_locked` separately from `action`.

## Read a cached RFID colour

With the pinned Klippy backend and the printer idle, use the Fluidd
console. For **physical slot 1** run

```gcode
MMU_NFC GATE=0
```

Happy Hare gates 0, 1, 2 and 3 correspond to physical slots 1, 2, 3 and
4 regardless of the tool map. This reads just the specified slot's cache.
The CFS does not report the age of the tag. Compare the colour with the
spool before changing a gate profile. The read never selects a tool,
saves a spool ID, changes temperatures or authorizes a load.

* A cached result shows `#RRGGBB` and the material code. Use `MMU_NFC`
  or `MMU_STATUS` to see it again without opening the port.
* A clear inlet skips the tag request. `none`, `unknown` and `busy` carry
  no usable colour. There is no retry or fallback to a saved profile.
  A fresh [stock RFID scan](https://store.creality.com/blogs/all/creality-cfs-main-functions-and-workflow)
  can rotate a spool. This command leaves scanning and preloading disabled.
* Moonraker exposes `mmu.cfs_gates.rfid` until the next snapshot,
  invalidation or 120 seconds after the query. Only a `cached` result has
  `color` (six hex digits) and `material_code`. Spool serials stay out of
  the report. A wrong slot, bad frame or unrecognised format fails the
  check. Inspect the connection and restart Klippy while idle before
  another attempt.

The CFS front digit identifies the box. No independent digit command
has been verified on the stock unit. Keep its RS-485 address unchanged.
For a software display use `mmu.cfs_loaded_slot` or the loaded slot in
`MMU_STATUS`. The field is 1–4 after a confirmed load and null when the
path is empty, uncertain or changing. Selecting a tool or seeing filament
at a switch cannot establish a load.

### RFID protocol evidence

The [113 reference image](stock-cfs-113-motion-audit.md) builds the
requested letter records at `0x0800cec8`. The helper at `0x0800c44c`
returns a status or copies 40 bytes from the slot cache. Each request
here uses one bit in `0x02`, after pinned identity and stable inlet and
hub reads. Both masks must still match after the reply. There is no
`0x0d` command. See the [K1 stock refresh sequence](https://github.com/CrealityOfficial/K1_Series_Klipper/blob/aa37c0b2ed4312794589ffd5fdd6bdd4a4cc492a/config/K1_MAX_CR4CU220812S12/box.cfg#L97-L104)
and the [community record layout](https://github.com/AFCProject/AFC-Klipper-Add-On/blob/c95258bd1942d36a0dd80a0103cb9adf0dbf91aa/extras/AFC_CFS.py#L441-L474).
The supported record has a six-character material field beginning with
`1` and a seven-character colour field beginning with `0`. The tag,
reply frames and slot combinations in the offline tests are synthetic.

## Internal air temperature and humidity

To show the air **inside the CFS**, add the following option to the existing
`[mmu_unit cfs]` section of `mmu/cfs/mmu_parameters_cfs.cfg` after pinning
the box and enabling the Klippy backend.

```ini
environment_sensor: CFS
```

Restart Klippy when idle. Use **MMU → Check Gate** or **Check All Gates**.
Look below the spools in Fluidd with unit details and climate visible.
The console and `MMU_STATUS` report whole °C, relative humidity in percent
and sample age. On KlipperScreen use the MMU status report for both
values. Some touchscreen temperature lists can show a missing reading as
zero. Check the report before interpreting a zero in that list.

The driver publishes `temperature_sensor CFS` to Moonraker. Fluidd lists it
as **CFS**. Existing installations can keep `environment_sensor: cfs_air`
to retain their original object name. Changing the option renames the object,
so update any external references to it. Leave the chosen name free
and omit a separate sensor section. Both readings come
from one box. They say nothing about moisture content in a specific
spool. The driver provides no dryer, target, history service or heater
control. `mmu.cfs_environment` exposes the sample and its monotonic
capture and expiry times. A sample expires after 120 seconds. Missing
data gives null values on the sensor object and an empty MMU reading.
Run another gate check when idle to refresh.

An explicit gate check adds one address-1 BOX_STATE read after the
identity and gate checks. A normal idle reply must have a valid CRC,
status zero and four data bytes. With an empty hub, the first reply may
carry one [inlet event](https://github.com/gitstonelabs/creality-cfs-klipper/blob/16309d8547215e8137b00e5037ea8ec61d6b2a6b/docs/protocol.md#L362-L370)
(`0x30`). Exactly one slot byte may be nonzero. Phase 3 requires an
occupied inlet. Phase 2 means pullout on the
[stock 113 firmware](https://github.com/DaRacci/K1_Series_Klipper/blob/aa37c0b2ed4312794589ffd5fdd6bdd4a4cc492a/fw/cfs/cfs0_050_G32-cfs0_000_113.bin)
and requires a clear inlet. The check then requires a fresh normal idle
reply and unchanged inlet and hub masks. An event never supplies a
temperature or idle reading. Other events, repeats, faults and
unexpected modes fail the check. Existing mode replies also update
the display during grip, purge and monitored SD printing without sending
extra requests. Discovery, recovery and rewind preflight are unchanged.
There is no background polling. Remove the option and restart to disable.

The [stock K1 Max capture](https://github.com/ityshchenko/klipper-cfs/blob/e0610d5271415958468b35c038bd37e9ab160245/dumps/capture-2026-12-08-cube-orca-t-sequence/cap_cube_orca.txt#L1557-L1558)
supplies the test exchange `f70103ff0a5c` → `f70107000a1a1c00006d`.
The first two payload bytes gave 26 °C and 28% RH in the
[display comparison](https://github.com/ityshchenko/klipper-cfs/blob/e0610d5271415958468b35c038bd37e9ab160245/docs/reverse-engineering.md#L106).
The capture reports version prefix 110. The fixture tests the payload
format separately from the pinned 113 identity handshake. As a display
precaution, the driver suppresses a pair of zeroes or either byte above
100. Signed temperatures and firmware sentinel values are unconfirmed.
Climate values never authorize or control motion.

## Profiles and limits

Saved profiles live in `cfs-gate-profiles.json` beside the main printer
configuration. It is a private data file created on first save. Leave it out
of Klipper's config includes. Back it up with the config and retain owner-only
permissions (0600). The editor accepts simple names, 6- or 8-digit hex colors
and whole-number temperatures. On restart only the saved labels return.
Sensor status and UI selection are never persisted. An invalid or linked
profile file must be corrected before Klippy can use it.
On a fresh map, `native_profiles` fills blank material and default
temperature fields. Saved rows take priority. A mismatch can still
block a move.

The private `cfs-tool-map.json` file beside the profiles holds assignments
and gate groups. Apply the same backup and permission rules. A missing
file selects configuration defaults. Neither JSON file holds motion evidence.

Edits and checks require an idle printer and exclusive bus ownership. During
a trial the gate editor, selection and sensor checks are locked. After a
successful supervised button action use **Check All Gates** in Fluidd or
**Check All** on the touchscreen to recheck the result.
Fluidd submits the tool map and print start separately. With supervised
SD enabled and filament loaded, only a complete unchanged Fluidd map and
groups pass. A changed, incomplete or invalid submission blocks print
start. Check `mmu.cfs_print_map_blocked` or `MMU_STATUS`. Resubmit the
unchanged map, or unload and save a new mapping before loading.
Preload, eject, bypass, automatic substitution, forced unlock, gear
commands, LED control and Spoolman synchronization remain unavailable.
Keep exclusive access to the adapter.

## Supervised slot 3 buttons

**Offline-tested on the pinned K1 Max configuration.** This procedure needs
one person watching both physical stops and a local supervisor on the host.
The supervisor can be an assistant at a second terminal. The printer starts
locked. Loading the configuration, selecting gate 2 and checking sensors
cannot open a motion session.

Fluidd v1.38.2 sends [bare MMU commands](https://github.com/fluidd-core/fluidd/blob/v1.38.2/src/components/widgets/mmu/MmuControls.vue#L145-L184).
It can offer **Unload** while the path is unknown. **Load** requires an
unloaded path. The backend checks both actions independently. Treat all
connected consoles as trusted during a supervised session. A macro can
send the same commands as a button. The prompt ID prevents accidental
replay and is visible in console history. The local proof stays on the host.

### First installation check

With no supervisor running, check that the printer is idle,
both heater targets are zero, and `mmu.motion_locked` is true. Select gate 2
and use **Check Gate**. Verify the inlet and hub masks, buffer, profile and
toolhead sensor. With no permit the native button should return a motion
lock error. Neither button may heat, move or open a serial session by itself.
Keep the current filament in place for this check.

The [interrupted 19 mm draw](supervised-slot3-cycle.md#live-neutral-draw-result)
does not establish grip or an empty path. Neither powered action can start
from that record. Recover the physical path separately under supervision.
Never change a timestamp, bypass a sensor, or force a loaded state.

### Requirements for a powered session

* Use the tested K1 Max route, a pinned original CFS, T2 mapped to gate 2,
  slot 3 PETG at 260 °C, seated PTFE, a free spool and a clear cutter,
  bucket, plate and hopper. Keep the other slots untouched. This procedure
  expects all four inlets occupied.
* Home separately with the nozzle cold. Start at or forward of Y285. Wait
  for Ready or Idle with the hotend at or below 50 °C, both targets zero,
  no job, no pause and a released cutter. The route raises clearance to at
  least Z40 before XY travel and exits straight to Y285 at clearance.
* Use the original private 0600 JSON from this printer, at most 30 minutes
  old. Unload requires a completed supervised reload and purge or a completed
  Load from either interface. Load requires a completed Unload from either
  interface with a witnessed stop.
  An interrupted run, a switch level and a panel highlight cannot qualify.
  The helper spends the input before sending its request and records the
  operation digest in a private `.cfs-hh-used-*` file under the host user's
  home. Cancellation, expiry or a lost reply cannot be retried with a copy.
* Keep both stops within reach. Stop the printer for contact, clicking or
  extrusion trouble. Cut CFS power immediately for grinding, binding, slack
  piling up, buckling, the wrong spool moving or driving against compression.
  Keep the [attended timing limits](supervised-slot3-cycle.md) in force.
  Never wait for a console response to stop a fault. A queued software
  command can wait behind the running operation.

### Run one action

Both interfaces use the same `fluidd_load` and `fluidd_unload` supervision
commands. In the matching project checkout, define this helper in two host terminals.

```bash
slot3_operator() {
    python3 tools/cfs_load_operator.py --klippy-socket "$HOME/printer_data/comms/klippy.sock" "$@"
}
```

After separate approval for the chosen direction, run **one** command in
the first terminal. Replace filenames with the qualified input and a new
output path. Leave that client connected.

| Action | Local supervision command |
| --- | --- |
| Unload | `slot3_operator fluidd_unload --from-cycle loaded.json --loaded-at-cutoff --watching-both-stops --output unloaded.json` |
| Load | `slot3_operator fluidd_load --from-unload unloaded.json --clear-at-cutoff --watching-both-stops --output reloaded.json` |

1. Wait for **Slot 3 ready** in the console and check the requested direction.
   The controller checks the pinned identity, IDLE mode, wheel, buffer, hub,
   PC14 and geometry before presenting the action. It closes the port during
   the wait.
2. Within 90 seconds, choose the matching **Load** or **Unload** button in
   Fluidd's MMU panel or the selected gate 2 spool tray on KlipperScreen.
   This sends `MMU_LOAD` or `MMU_UNLOAD`. Confirm **Load slot 3** or
   **Unload slot 3** in the [confirmation dialog](https://github.com/fluidd-core/fluidd/blob/v1.38.2/src/components/common/ActionCommandPromptDialog.vue#L68-L80)
   within 30 seconds and before the original window ends. There is no
   default confirmation. **Cancel** spends the attempt. If the dialog is
   missing, closes or is replaced, stop and let the session expire.
3. Unload runs one guarded cutter stroke, START, the 12 mm gear release
   and FINISH. Check for clean take-up, a quiet powered drive and a clear
   straight exit. Load independently checks the empty path, parks, feeds
   through stock stages 0, 4, 5 and 6, verifies grip, then purges and exits.
   Watch for orange output, purge discharge, hopper return and drive stop.
   The total draw is limited to 150 mm including grip and six refills.
4. In the second terminal run `slot3_operator status`. Only answer a live
   challenge for the observed action within 150 seconds. Replace `ID`
   below with the returned challenge. Use `ABORT` for any uncertainty.

| Observation | Local confirmation |
| --- | --- |
| Unload FINISH | `slot3_operator confirm --fluidd-unload --stage FINISH --challenge ID --answer STOPPED` |
| Load OUTPUT | `slot3_operator confirm --fluidd-load --stage OUTPUT --challenge ID --answer PURGED` |

Wait for the first terminal to finish. Verify `cfs_slot3_trial=complete`,
the correct Loaded or Unloaded state, both targets zero, adapter closed
and normal motion locked. A subsequent opposite operation needs a new
authorization, a cold printer, the fresh result and unchanged PC14 history.
There is no automatic reload. After an error, inspect the printer before
any recovery. The head can remain over the bucket.

## Offline verification

Run the [test instructions](../README.md#run-the-tests) with the pinned
KlipperScreen checkout at `77e076c8a2bd669199a678887a2f6ec5368b8abf`.
The touchscreen tests execute selected upstream handlers using simulated
GTK widgets and websocket calls. They cover the filament diagram with
the shipped config, selection, edits, recovery, button sensitivity,
confirmation and dismissal. The Kalico suite dispatches
the clients' G-code, tests the one-shot prompts during simulated unload
and load, and starts Klippy with a dummy MCU to verify the saved mapping.

The Fluidd reference is [v1.38.2](https://github.com/fluidd-core/fluidd/tree/875468ac7fa5e7f9518cb9581bab41918cd26cad).
An additional offline replay used its console prompt parser, state updates,
button handler and map and recovery editors. Rendering, Moonraker delivery,
physical touchscreen interaction and printer motion still need live checks.
