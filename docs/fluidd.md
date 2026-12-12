# Fluidd MMU panel for the original CFS

Use the native [Happy Hare panel](https://github.com/moggieuk/Happy-Hare/wiki/Mainsail-Fluidd-Integration)
with the pinned Klippy backend. Complete the [identity and ownership checks](read-handshake.md)
first. The panel commands require `hardware_backend: klippy` and a pinned box.
The discovery configuration keeps these commands locked.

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
| Console status | `MMU_STATUS` | Report the cached reading and age without opening the port |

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

## Profiles and limits

Saved profiles live in `cfs-gate-profiles.json` beside the main printer
configuration. It is a private data file created on first save. Leave it out
of Klipper's config includes. Back it up with the config and retain owner-only
permissions (0600). The editor accepts simple names, 6- or 8-digit hex colors
and whole-number temperatures. On restart only the saved labels return.
Sensor status and UI selection are never persisted. An invalid or linked
profile file must be corrected before Klippy can use it.

The panel requires an idle printer and exclusive bus ownership. It cannot
override a supervised trial. The ordinary load, unload, tool change,
preload, recovery, bypass, tool mapping and gear commands remain locked.
Some Fluidd versions display those buttons even for a locked external unit.
Never enable AFC alongside this controller.
