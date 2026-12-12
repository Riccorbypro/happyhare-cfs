# SPDX-License-Identifier: GPL-3.0-only
"""Native Happy Hare manual commands for explicitly qualified K1 CFS gates."""

from contextlib import contextmanager
from math import isfinite

from .gate_snapshot import read_gates
from .klippy_backend import KlippyToolhead
from .load_operator import AttendedLoad, PETG_TARGET
from .mmu_cycle import SupervisedCycle
from .protocol import CfsError, slot_mask
from .roundtrip import _print_job_runout, _reload
from .slot3_rewind import STOPPED_SPAN_MM
from .unit import Path, Selection


UNKNOWN = Selection(Path.UNKNOWN)


class _EmptyInlet(CfsError):
    """A missing destination does not invalidate a verified source."""


class NativeCommands:
    """One owner for selection, tool changes and the two standalone commands.

    Nothing is restored from disk. Only explicit empty-path reconciliation
    can establish the first anchor. Each subsequent commit replaces it.
    """

    default_restore = 0

    def __init__(self, host, gates):
        self.host, self.gates = host, gates
        self.current = self.last = self.anchor = None
        self.failed = False
        self.last_tool = -1
        self.changes = 0
        self.last_motion = None
        self.empty_prompt = False

    def watch_pause_requests(self):
        # At the pinned Kalico revision the public pause/cancel endpoints
        # wait for the script mutex. Observe the request before it queues,
        # retaining the printer's own handler for the actual pause/cancel.
        endpoints = self.host.printer.lookup_object("webhooks")._endpoints
        for name in ("pause_resume/pause", "pause_resume/cancel"):
            def interrupt(request, original=endpoints[name]):
                if self.current:
                    self.current.interrupted = True
                return original(request)
            endpoints[name] = interrupt

    def invalidate(self):
        self.anchor = self.last_motion = None
        self.failed = True
        self.host.commit(UNKNOWN)

    def selection(self, saved):
        if self.current or self.anchor is None:
            return UNKNOWN
        sensor = self.host.cfs_inputs["toolhead_runout_pin"]
        loaded = saved.path == Path.LOADED
        edge, _, e = self.anchor
        if (self.host.cfs.state in ("failed", "stopped") or sensor.level is not loaded
                or sensor.checkpoint() != edge or (loaded and (
                    self.host.ttg_map[saved.tool] != saved.gate
                    or self.host.hardware.toolhead_adapter.toolhead.get_position()[3] != e))):
            self.invalidate()
            return UNKNOWN
        return saved

    def check_snapshot(self, reading):
        if self.anchor is None:
            return
        saved = self.host.selection
        loaded = saved.path == Path.LOADED
        if (saved.path == Path.UNKNOWN or reading["hub_mask"] != (slot_mask(saved.gate) if loaded else 0)
                or reading["buffer"] not in ((0,) if loaded else (0, 2))
                or (loaded and not reading["inlet_mask"] & slot_mask(saved.gate))
                or abs(reading["wheel"] - self.anchor[1]) > STOPPED_SPAN_MM):
            self.invalidate()
            raise CfsError("The CFS path changed outside Happy Hare. Inspect the path before restarting")

    def select(self, gate, tool):
        if gate not in self.gates:
            raise CfsError("This gate is not enabled for native CFS operation")
        saved = self.host.selection
        if saved.path == Path.LOADED:
            raise CfsError("Use MMU_CHANGE_TOOL to change a loaded tool")
        if tool is None:
            tool = next((i for i, mapped in enumerate(self.host.ttg_map) if mapped == gate), None)
        if tool is None:
            raise CfsError("No Happy Hare tool maps to this gate")
        if saved.path == Path.EMPTY:
            self.host.commit(Selection(Path.EMPTY, tool, gate), keep_snapshot=True)
        self.host.panel.target_tool = tool

    def offer_empty(self, reading):
        host = self.host
        if (self.failed or self.anchor or host.panel.other_dialog or reading["hub_mask"]
                or reading["buffer"] not in (0, 2) or host.cfs_inputs["toolhead_runout_pin"].level is not False):
            return
        host.panel.begin("Verify the empty Happy Hare path")
        self.empty_prompt = True
        for part in ("text Confirm the shared tube is empty and the drive is quiet. Stay at both stops for moves.",
                     "footer_button Cancel|RESPOND TYPE=command MSG=action:prompt_end|secondary",
                     "footer_button Verify empty|MMU_RECOVER LOADED=0|primary", "show"):
            host.gcode.respond_info("action:prompt_" + part)

    def confirm_empty(self):
        if self.empty_prompt:
            self.empty_prompt = False
            self.host.gcode.respond_info("action:prompt_end")
        self._run("recover", self.host.panel.target_tool)
        self.host.gcode.respond_info("CFS path verified empty. Native manual commands are available.")

    def load(self, tool, *, purge, restore):
        if self.host.selection.path != Path.EMPTY:
            raise CfsError("Load requires a verified empty CFS path")
        self._run("load", self.host.selection.tool if tool is None else tool, purge, restore)

    def unload(self, *, restore):
        if self.host.selection.path != Path.LOADED:
            raise CfsError("Unload requires a verified loaded CFS path")
        self._run("unload", None, True, restore)

    def change_tool(self, tool, *, purge, restore):
        self._run("change", tool, purge, restore)

    def _run(self, operation, tool, purge=True, restore=False):
        host = self.host
        if self.current or self.failed or not host.is_enabled:
            raise CfsError("CFS operation active or locked after interruption")
        host.panel._require_idle()
        old = host.selection
        if not purge or restore:
            raise CfsError("Native CFS requires full purge and exits at clearance without RESTORE")
        if operation == "recover":
            if old.path != Path.UNKNOWN or self.failed:
                raise CfsError("Recovery cannot overwrite a known path or reset a fault")
        elif old.path == Path.UNKNOWN:
            raise CfsError("Inspect the empty shared path and use MMU_RECOVER LOADED=0 before motion")
        if tool is None and operation in ("load", "change"):
            raise CfsError("Select a mapped gate or specify TOOL before loading")
        target = host.ttg_map[tool] if tool is not None else None
        if target is not None and target not in self.gates:
            raise CfsError("The mapped CFS gate is not enabled")
        move = _NativeMove(self, operation, old, tool, target)
        move.precheck()
        # Claim the operation before opening the adapter or yielding to the
        # reactor. Nested actions cannot consume the same path evidence.
        self.current = move
        self.last = move
        host.panel.clear()
        try:
            result, wheel = move.execute()
            if move.feed or move.rewind:
                self.last_motion = move.stationary()
            move._active()
            edge = move.checkpoint if result.path == Path.LOADED else move.clear_checkpoint
            if edge is None or move.filament.edges_after(edge) or move.filament.level is not (result.path == Path.LOADED):
                raise CfsError("Toolhead presence changed before Happy Hare commit")
            host.commit(result)
            self.anchor = edge, wheel, move.head.get_position()[3]
            host.panel.publish(move.snapshot)
            move.cycle.update(stage="complete", final_wheel=wheel)
            if move.rewind:
                host.panel.counts["unloads"] += 1
            if move.feed:
                host.panel.counts["loads"] += 1
            if old.path == Path.LOADED and result.tool != old.tool:
                self.last_tool = old.tool
                self.changes += 1
        except _EmptyInlet:
            host.panel.publish(move.snapshot)
            raise
        except BaseException as error:
            host.panel.counts["incomplete"] += 1
            host.pause_unknown(str(error))
            if isinstance(error, (OSError, ImportError)):
                raise CfsError("CFS connection failed. Check the path and drive before restart") from error
            raise
        finally:
            self.current = None

    def status(self):
        move = self.current
        stage = move.cycle["stage"] if move else None
        action = {"cut": "Cutting Tip", "pull": "Unloading", "gear_release": "Unloading",
                  "reel": "Unloading", "feed": "Loading", "grip": "Loading", "purge": "Purging"}
        direction = 1 if stage in ("feed", "grip", "purge") else -1 if stage in ("pull", "gear_release", "reel") else 0
        return dict(action=action.get(stage, "Checking" if move else "Idle"),
                    operation=move.operation if move else None, filament_direction=direction,
                    next_tool=move.destination if move and move.destination is not None else -1,
                    last_tool=self.last_tool, num_toolchanges=self.changes,
                    cfs_native_gates=list(self.gates), cfs_faulted=self.failed)


class _NativeMove(AttendedLoad):
    """Fresh command context. No permit, operator client or historical receipt."""

    def __init__(self, native, operation, old, tool, target):
        super().__init__(native.host)
        self.native, self.operation = native, operation
        self.destination, self.target = tool, target
        self.expected_map = tuple(self.host.ttg_map)
        self.head = self.host.hardware.toolhead_adapter.toolhead
        self.filament = self.host.cfs_inputs["toolhead_runout_pin"]
        self.interrupted = False
        self.loaded = old.path == Path.LOADED
        self.rewind = self.loaded and old.gate != target
        self.feed = operation in ("load", "change") and (not self.loaded or old.gate != target)
        self.tool = old.tool if self.loaded else tool
        self.gate = old.gate if self.loaded else target
        self.required = {g for g in (self.gate, target) if g is not None}
        self.deadline = self.clock.now() + 720.
        self.cycle.update(operation=operation, stage="checking", source_gate=old.gate, target_gate=target)

    def _status(self, name):
        obj = self.host.printer.lookup_object(name, None)
        if obj is None:
            raise CfsError(f"Native CFS requires {name}")
        return obj.get_status(self.clock.now())

    def _guard(self):
        super()._guard()
        host = self.host
        sd = host.printer.lookup_object("virtual_sdcard", None)
        if self.clear_checkpoint is not None and self.checkpoint is None and self.cycle["stage"] != "feed":
            self._clear()
        sensor = host.hardware.legacy_inputs.get("toolhead_runout_pin")
        if sensor and self._status(sensor)["check_on_print_start"]:
            raise CfsError("Forced print-start events invalidate the arrival switch history")
        if (not host.is_enabled or self.native.failed or host.panel.other_dialog
                or host.printer.is_shutdown() or host.pause_resume.pause_command_sent
                or (sd is not None and (sd.current_file is not None or sd.is_active()))
                or host.hardware.motion_transport is not None or host._slot3_trial.state != "unavailable"):
            raise CfsError("CFS requires exclusive control and no print, pause or competing operation")
        maps = host.gate_maps
        for gate in self.required:
            if (gate not in self.native.gates or str(maps.gate_material[gate]).upper() != "PETG"
                    or maps.gate_temperature[gate] != PETG_TARGET):
                raise CfsError(f"Gate {gate} needs an enabled 260 C PETG profile")

    def _active(self, *, finishing_feed=False):
        # A soft UI request cannot stop an already active stage 4. Allow
        # only the existing bounded stage 5 polls and the stage 6 handoff.
        if self.interrupted and not finishing_feed:
            raise CfsError("CFS command interrupted by printer pause or cancel")
        if self.native.current is not self or self.clock.now() >= self.deadline:
            raise CfsError("Native CFS operation interrupted or expired")
        self._guard()
        return True

    def stationary(self):
        printed, now, empty = self.head.check_busy(self.clock.now())
        position = tuple(self.head.get_position())
        if not empty or not printed < now or len(position) != 4 or not all(map(isfinite, position)):
            raise CfsError("Wait for the toolhead queue to drain")
        return printed, position

    def precheck(self):
        self._guard()
        self.station = self.stationary()
        state = self._status("idle_timeout")["state"]
        # Kalico cannot change back to Ready between two lines of a
        # mutex-held script. Only our own finished movement can explain it.
        chained = state == "Printing" and self.station == self.native.last_motion
        if ((state not in ("Ready", "Idle") and not chained)
                or not 0 < self._status("extruder")["temperature"] <= 270.
                or self.filament.level is not self.loaded):
            raise CfsError("Check the printer, nozzle temperature and toolhead filament state")
        edge = self.filament.checkpoint()
        if self.loaded:
            self.checkpoint = edge
        else:
            self.clear_checkpoint = edge

    @contextmanager
    def _preserve_e(self):
        # Klippy manual_move advances gcode_move.last_position as well as
        # the physical E axis. Restore only the logical E origin, never XYZ.
        move = self.host.printer.lookup_object("gcode_move")
        e = move.get_status(self.clock.now())["gcode_position"][3]
        if not isfinite(e):
            raise CfsError("Missing logical extruder position")
        try:
            yield
        finally:
            if not self.host.printer.is_shutdown():
                move.cmd_G92(self.host.gcode.create_gcode_command("G92", "G92", {"E": str(e)}))

    def _observe(self, driver, **kwargs):
        # Recheck IDLE throughout heating and immediately before grip steps.
        # prime() monitors PRINT separately after the one allowed mode change.
        driver.mode(0)
        return super()._observe(driver, **kwargs)

    def _clear(self):
        if (self.clear_checkpoint is None or self.filament.level is not False
                or self.filament.edges_after(self.clear_checkpoint)):
            raise CfsError("Shared path lost its clear toolhead indication")

    def execute(self):
        adapter = KlippyToolhead(self.head, self.clock, self.host.hardware.layout, self.host.hardware.inputs,
                                 permit_motion=self._active, xy_speed=60., z_speed=10.)
        cycle = SupervisedCycle(self, adapter, self.deadline)
        self.snapshot = cycle.snapshot
        cycle.check_geometry()
        reading = read_gates(self.host.hardware)
        self._active()
        self.expected_inlets = reading["inlet_mask"]
        if (reading["hub_mask"] != (slot_mask(self.gate) if self.loaded else 0)
                or reading["buffer"] not in ((0,) if self.loaded else (0, 2))):
            raise CfsError("Hub or buffer disagrees with the expected CFS path")
        if self.loaded and not self.expected_inlets & slot_mask(self.gate):
            raise CfsError("Missing source filament before CFS movement")
        anchor = self.native.anchor
        self.starting_wheel = reading["wheel"] if anchor is None else anchor[1]
        if abs(reading["wheel"] - self.starting_wheel) > STOPPED_SPAN_MM:
            raise CfsError("Encoder changed before CFS preflight")
        if self.loaded:
            cycle.baseline = cycle._read_loaded("initial", self.starting_wheel)
        else:
            self._clear()
            cycle.baseline = cycle._read_path("initial", self.starting_wheel, hub=0, buffers=(0, 2))
            self._clear()
            self.cycle.update(cleared=True, finish_wheel=cycle.baseline)
        self._active()
        if self.stationary() != self.station:
            raise CfsError("Toolhead moved during native CFS preflight")
        if self.feed and not self.expected_inlets & slot_mask(self.target):
            raise _EmptyInlet(f"No filament at gate {self.target}. Path unchanged")
        if not (self.rewind or self.feed):
            path = Path.LOADED if self.loaded else Path.EMPTY
            return Selection(path, self.destination, self.target), cycle.baseline
        with self._preserve_e(), _print_job_runout(self):
            if self.rewind:
                cycle.cut_and_rewind()
                self._clear()
                wheel = cycle._read_path("cleared", self.cycle["finish_wheel"], hub=0, buffers=(0, 2))
                self._clear()
                if not self.feed:
                    self.parked = None
                    adapter.leave_purge(self.deadline)
                    final = cycle._read_path("final", wheel, hub=0, buffers=(0, 2))
                    self._clear()
                    return Selection(Path.EMPTY, self.tool, self.gate), final
            else:
                adapter.park_for_load(self.deadline)
                self.parked = tuple(self.head.get_position()[:3])
                cycle._read_path("parked", cycle.baseline, hub=0, buffers=(0, 2))
            self._clear()
            self.tool, self.gate = self.destination, self.target
            _reload(self, adapter, self.deadline, check_boundary=cycle._boundary)
            cycle.verify_prime()
            final = cycle._read_loaded("final", self.nozzle["idle_wheel"])
            return Selection(Path.LOADED, self.tool, self.gate), final
