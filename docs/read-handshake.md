# Johnny’s read-only CFS handshake

This procedure starts after explicit approval for installation and a read-only connection. It targets the original four-slot Creality CFS on Johnny at existing address 1. Keep the printer idle, heaters off, and the CFS stationary. Keep the box powered through cutover if possible so it can retain its assigned address. Reserve a separate approval for supervised motion.

## Prepare and transfer bus ownership

1. Confirm the printer is idle with no loaded virtual SD job, queued movement, or autonomous CFS activity. Record the active Kalico tree, Klippy service and environment, printer config includes, AFC config, and whether the AFC proxy or other helpers are running. Back up the config, symlinks, and any service files that the cutover will touch. Record how to restore the prior config before starting.
2. Verify the running commit and Python environment. Use Kalico `10fcfc39ad218a28e73371ff7a43de58a7334a22`, Happy Hare `c096ee2159b87896bc3c072efdc40ca90774e300`, Python 3.10 or later, and the pinned Kalico pySerial 3.4. Stage the bundle and pinned Happy Hare source before downtime. Use the pinned Kalico Git checkout with its printer-specific add-ons and vacant Happy Hare paths. If any managed path is occupied or any tracked Python source has changed, stop and review the live baseline before applying the overlay.
3. Locate the CH340 RS-485 adapter from the active AFC CFS config and corroborate its physical USB path and CH340 identity with Linux device metadata. Resolve its stable link to the same character device. Keep the configured link in the read-only config. Stop if the original CFS and adapter cannot be identified unambiguously.
4. Stop Klippy and any independent CFS owner. Disable the AFC includes and AFC-specific macros, startup hooks, and any monitor or other client that can open this adapter. A stopped Klippy releases its AFC descriptor. Check that the resolved device has zero open holders using a privileged descriptor check such as `fuser -v -- "$DEVICE"`. Review any process capable of reopening it. Keep the AFC authentication proxy configuration and safeguards available for rollback. A listening proxy alone does not establish serial ownership.
5. Install and verify the overlay with the commands in the [README](../README.md). Include a copy of [the read-only config](../config/cfs-read-only.cfg) with the confirmed Linux path. For the first pass use `identity_mode: discover` and leave both identity fields absent. Keep the native `[pause_resume]` section. Disable wrappers for `PAUSE`, `RESUME`, `CLEAR_PAUSE`, `CANCEL_PRINT`, T commands, and other Happy Hare commands. The only supported wrapper is the example's [Fluidd cancel macro](fluidd.md#cancel-in-fluidd). Review delayed G-code, print-start and idle macros, and UI automation for actions that could run during this diagnostic.
6. Start Klippy and wait for Ready. Run `MMU_STATUS`. It should show `link=unread`, `print_state=ready`, an unknown filament path, and motion locked. The `mmu` object should show `cfs_serial_open=false`, `cfs_read_state=unread`, `tool=-1`, `gate=-1`, and `motion_locked=true`. Recheck that the adapter has zero open holders before issuing the read. Stop if startup opens the adapter or changes any motion state.

## Read discovery, then reconcile a pinned identity

1. With exclusive ownership established, enter `CFS_READ MODE=DISCOVER` once from the Klipper console. Expect one second of initial quiet, followed by up to three address-1 requests in the order below. Each reply has a 350 ms deadline and a 50 ms quiet window. The adapter closes after the attempt.

   | Order | Request on the wire | Expected reply |
   | --- | --- | --- |
   | 1 | `f7010300a2da` | Address 1, function `a2`, status `00`. Full identity payload of 12 or 14 bytes, with a non-placeholder 12-byte UID. |
   | 2 | `f70103ff1406` | Address 1, function `14`, status `00`. Printable ASCII version/serial beginning with `113`, consistent with the archived 1.1.3 application. |
   | 3 | `f70104ff0801dc` | Address 1, function `08`, status `00`. One byte `00` through `0f` for the connection sensor bank. |

2. Expect `identity=discovered`, `uid_hex=…`, `version_serial_hex=…`, `connection_mask=0x…`, `serial closed`, and `motion locked`. Record the complete hex payloads privately, including any leading metadata in the identity reply. The connection mask is a sensor snapshot. It gives no confirmation of motor idle, an empty path, or extruder grip. Check `MMU_STATUS` and descriptor release again.
3. Review the observed identity and hardware with the operator. For a subsequent pinned read, set `identity_mode: pinned`, set `expected_uid_hex` and `expected_version_serial_hex` to the exact recorded payloads, and restart Klippy with AFC still disabled. Confirm the same closed, locked startup state. Enter `CFS_READ MODE=PINNED` once. Expect the same bytes, `identity=matched`, descriptor release, and the same unknown path and motion lock. The read command never writes an identity into the config.

Stop on an unexpected movement, active print, reopened or busy descriptor, missing address, unexpected input, timeout, duplicate or malformed frame, nonzero reply status, unexpected identity, or out-of-range mask. Preserve the console and log evidence locally. A failed attempt closes the descriptor and locks the Happy Hare pause state. Leave it locked and investigate before considering a restart. Address discovery broadcasts, assigning address 1, waking a bootloader, motor STOP, box mode changes, auto-preloading, and firmware commands are outside this procedure.

The protocol has no transaction ID. This diagnostic uses each function once per open, rejects observed stale bytes, echoes, duplicate and extra frames, and requires a quiet interval at startup and after replies. A byte-identical delayed response arriving inside the matching window on a later open can be indistinguishable from a fresh response. Keep previous clients quiescent, validate adapter isolation, and treat discovery as an observation. Identity reconciliation checks the captured payloads. The motion lock holds after either result.

## Return bus ownership to AFC

Stop Klippy, verify the local CFS descriptor is closed, and remove the read-only config include. Roll back the overlay or switch back to the saved active Kalico tree. Restore the previous AFC config, macros, service settings and includes before starting Klippy again. Verify only AFC owns the serial connection once the previous stack is restored. Keep Happy Hare CFS disabled whenever AFC owns the adapter.

## Separate motion milestone

The offline simulator retains the later guarded sequence. Arrival on `!ToolHead:PC14` above the extruder gears needs a fresh edge and continued presence plus independent grip evidence. Cutter advance needs a released baseline and fresh full-depth trigger. Withdrawal needs stable release before CFS retract START. At the verified START handoff the extruder performs the bounded release, then the CFS gets FINISH. The clear arrival switch, FINISH reply, and shared-path clearance all precede selection of another gate. Motor idle requires independent evidence. Cutter pin and polarity, grip and handoff evidence, shared-path clearance, real stage behavior, and adapter isolation remain hardware checks. The buffer-aware pre-cut option remains outside this sequence.
