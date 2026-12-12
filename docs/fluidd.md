# Fluidd and KlipperScreen for the original CFS

Use the native [Happy Hare panel](https://github.com/moggieuk/Happy-Hare/wiki/Mainsail-Fluidd-Integration)
with the pinned Klippy backend. Complete the [identity and ownership checks](read-handshake.md)
first. The panel commands require `hardware_backend: klippy` and a pinned box.
The discovery configuration keeps these commands locked.

## Shared CFS controls

Both interfaces can open the same **Happy Hare CFS** dialog. The optional
shortcuts below need the pinned Klippy integration. The installer bundles
the files and leaves the printer and screen configurations untouched.

| Client | Optional shortcut after approved installation |
| --- | --- |
| Fluidd | Copy [cfs-fluidd.cfg](../config/cfs-fluidd.cfg) beside `printer.cfg`. Add `[include cfs-fluidd.cfg]` to `printer.cfg` once. After a Klippy restart, use **Macros → CFS CONTROLS**. The command is `CFS_CONTROLS`. |
| [KlipperScreen Happy Hare Edition](https://moggieuk.github.io/Happy-Hare-Doc/KlipperScreen/) | On an existing working Happy Hare Edition setup, copy [cfs-klipperscreen.conf](../config/cfs-klipperscreen.conf) beside `KlipperScreen.conf`. Add `[include cfs-klipperscreen.conf]` there once, then restart the screen. Tap **CFS** on the main menu. This file belongs to the screen only. |

Keep the existing `[respond]` section or add one once to the printer config
for the dialog's X button. Set `spoolman_support: off` in the existing
`[mmu_parameters]` section when using local profiles. The example includes
that setting. Installing or replacing KlipperScreen itself is separate.
Keep the current display launcher, credentials, service overrides and a
backup of both configs. To remove a shortcut, remove its include, restart
that component when idle and remove only the corresponding optional file.
Remove the shortcuts before rolling back the CFS driver.

Opening the panel reads cached status only. **Read gates** takes one new
snapshot. The four buttons use physical slot numbers. **In** means an inlet
or hub bit is present, **empty** means neither bit is present and **?** means
no fresh reading. Tap a slot to highlight it. The dialog also reports the
arrival, cutter and bypass switches when configured. **Tool map** shows
tool numbers against physical slots. **Stats** shows checks, read errors,
map saves and completed or incomplete supervised button operations since
startup or counter reset. Views close after 30 seconds or earlier when the
sample expires. They never poll. Opening the controls during a verified
button window offers only the permitted direction. Closing this first view
leaves the window running. **Cancel** on the subsequent confirmation spends
the attempt. A prompt replaced by another printer dialog is invalidated.

The same G-code and prompts are visible to other connected consoles.
Operate one interface at a time. Keep both physical stops available.
Neither UI grants a motion permit or replaces the final private observation
described [below](#supervised-slot-3-buttons).

## What to try

1. Open the **MMU** panel on the Fluidd dashboard. Use **Check All Gates** to
   refresh the four slots. Both check buttons request the same sensor banks.
   The console also reports the physical inlet numbers, occupied hub slot,
   buffer state and encoder reading. A read opens the adapter exclusively,
   validates the pinned identity, checks the inlet and hub masks twice and
   closes the port. There is no background polling.
2. Select a gate to highlight it. Gate numbers start at zero. Orange PETG in
   physical slot 3 corresponds to **gate 2**. This choice does not move
   filament, select a tool, change tool mapping or establish a loaded path.
3. Open the gate map editor, edit the material, name, color or temperature
   and save. The profile temperature is a label. Editing it cannot set a
   heater target. Spool ID and speed override are stored as metadata only.
   Fluidd's availability field cannot overwrite the physical sensors.

| Fluidd control | Klippy command | Result |
| --- | --- | --- |
| Check gate or check all gates | `MMU_CHECK_GATE` or `MMU_CHECK_GATES` | One pinned, read-only snapshot of all four slots |
| Select physical slot 3 | `MMU_SELECT GATE=2` | Highlight gate 2 for this session |
| Save gate map | `MMU_GATE_MAP MAP="…" QUIET=1` | Validate and save the editor's profile rows together |
| Reset gate map | `MMU_GATE_MAP RESET=1` | Replace saved profiles with the configured Happy Hare defaults |
| Edit tool map | [Fluidd's three-line save](https://github.com/fluidd-core/fluidd/blob/v1.38.2/src/components/widgets/mmu/MmuEditTtgMapDialog.vue#L584-L601) | Save four tool assignments and group labels together. Clears the old highlight. |
| Reset tool map | `MMU_TTG_MAP RESET=1` | Restore the configured tool map. Group labels stay unchanged. |
| Print statistics | `MMU_STATS SHOWCOUNTS=1` | Session counters only. KlipperScreen's `MMU_STATS RESET=1` clears them when idle. |
| Recover | `MMU_RECOVER` | Refresh sensors and report the path. No motor, state override, unlock or resume. |
| Touchscreen pause | `MMU_PAUSE FORCE_IN_PRINT=1` | Lock the path through native pause without parking, restoring position or syncing a gear. A queued software command cannot replace a physical stop. |
| Console status | `MMU_STATUS` | Report the cached reading and age without opening the port |

### Touchscreen differences

Use **CFS** to select and refresh when the path is unknown. The
[spool tray](https://github.com/moggieuk/KlipperScreen-Happy-Hare-Edition/blob/77e076c8a2bd669199a678887a2f6ec5368b8abf/panels/mmu_main.py#L2728-L2785)
offers **Load** for a selected unloaded gate and **Unload** for a selected
loaded gate. These use the same separate slot 3 authorizations as Fluidd.
Use the CFS shortcut or the tray. The main tool-change button requests
`MMU_CHANGE_TOOL`, which stays locked. **Manage** can disable controls
because the external selector has no homing procedure. Its Unload button
can also turn into Eject. A visible button does not establish eligibility.

The native **Filaments** editor saves one gate's material, color and spool
ID while preserving name, temperature and speed. Use Fluidd for those
other fields. The touchscreen's [tool map editor](https://github.com/moggieuk/KlipperScreen-Happy-Hare-Edition/blob/77e076c8a2bd669199a678887a2f6ec5368b8abf/panels/mmu_toolmap.py#L309-L321)
submits the map and groups independently. Keep **EndlessSpool** off.
If the second save fails, check the first assignment before continuing.
The touchscreen reset sends two requests and restores both defaults.
Multiple tools may share a gate. No mapping enables a drive. The supervised
buttons require the complete identity map `0,1,2,3`.

Use Recover for diagnostics. A manual recovery must agree with the tool
map. A loaded or unloaded assertion requires an existing verified button
result and a matching fresh read. The touchscreen can submit unknown as
unloaded. Such an assertion cannot resolve an unknown path.

## Interpreting readings

Each occupied slot has an inlet or hub presence bit. A remaining strand may
still be in the hub when its inlet is empty. Presence does not establish grip,
clearance, motor idle or delivery at the nozzle. The CFS buffer reports
neutral, compression or tension independently. The panel returns to unknown
after 120 seconds, on restart, or when a check fails. Run another gate check
for fresh readings. Investigate a failed identity or transport check before
restarting. A failed link stays locked.

Moonraker exposes the sampled values under `mmu.cfs_gates`. The fields
`inlet_mask`, `hub_mask`, `hub_gate`, `buffer_name`, `wheel`, `captured_at`
and `expires_at` describe the last successful read. Times use the printer's
monotonic clock. The UI uses `mmu.gate` for the highlight. Use
`mmu.cfs_selected_gate` for operator intent and `mmu.cfs_confirmed_gate` for
Happy Hare's confirmed selection. A value of -1 means unknown. Tool and
filament position remain independent of the highlight.

The published `mmu.sensors` includes the highlighted inlet, shared hub,
selected hub channel, tension, compression and configured toolhead input.
Expired CFS values return to null. The native KlipperScreen diagram may
say **Unknown** because this unit has no legacy homing configuration. Use
the CFS snapshot for the actual switches and measured wheel. The ordinary
Happy Hare gear position stays at its relative zero. It cannot measure
CFS travel. `action=Idle` indicates that the UI can accept input. The
separate `motion_locked` flag remains true. Read `cfs_fluidd.message` for
the current supervised step and `cfs_counts` for session counters.

## Profiles and limits

Saved profiles live in `cfs-gate-profiles.json` beside the main printer
configuration. It is a private data file created on first save. Leave it out
of Klipper's config includes. Back it up with the config and retain owner-only
permissions (0600). The editor accepts simple names, 6- or 8-digit hex colors
and whole-number temperatures. On restart only the saved labels return.
Sensor status and UI selection are never persisted. An invalid or linked
profile file must be corrected before Klippy can use it.

The private `cfs-tool-map.json` file beside the profiles holds assignments
and gate groups. Apply the same backup and permission rules. A missing
file selects configuration defaults. Neither JSON file holds motion evidence.

Edits and checks require an idle printer and exclusive bus ownership. During
a trial the gate editor, selection and sensor checks are locked. After a
successful supervised button action use **Read gates** to recheck the result.
Use the dashboard map editor outside a print workflow. Automatic printing,
tool changes, preload, eject, bypass, automatic substitution, unlock, gear
commands, LED control and Spoolman synchronization remain unavailable.
Keep AFC disabled.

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

With AFC absent and no supervisor running, check that the printer is idle,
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
  Fluidd load. Load requires a completed Fluidd unload with a witnessed stop.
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

In the matching project checkout, define this helper in two host terminals.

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

1. Wait for the matching **Click Unload** or **Click Load** message in
   Fluidd. The controller checks the pinned identity, IDLE mode, wheel,
   buffer, hub, PC14 and geometry before presenting the action. It closes
   the port during the wait.
2. Click the matching native button or open **CFS** or **CFS CONTROLS**
   and choose that direction within 90 seconds. Confirm slot 3 in
   the [Fluidd dialog](https://github.com/fluidd-core/fluidd/blob/v1.38.2/src/components/common/ActionCommandPromptDialog.vue#L68-L80)
   within 30 seconds and before the original window ends. Use **Cancel**
   to decline. If the dialog is missing or closes, stop and let the
   session expire. There is no default confirmation.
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
GTK widgets and websocket calls. They cover selection, edits, recovery,
button sensitivity, grouped prompts, confirmation and dismissal. The
Kalico suite dispatches the clients' G-code, tests the dialogs during
simulated unload and load, and starts Klippy with a dummy MCU to verify
the optional macro and saved mapping.

The Fluidd reference is [v1.38.2](https://github.com/fluidd-core/fluidd/tree/875468ac7fa5e7f9518cb9581bab41918cd26cad).
An additional offline replay used its console prompt parser, state updates,
button handler and map and recovery editors. Rendering, Moonraker delivery,
physical touchscreen interaction and printer motion still need live checks.
