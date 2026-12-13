# SPDX-License-Identifier: GPL-3.0-only
"""Native Happy Hare manual commands for explicitly qualified K1 CFS gates."""

from contextlib import contextmanager
from math import isfinite
import re

from .gate_snapshot import read_gates
from .cold_rewind import ColdRewind
from .klippy_backend import KlippyToolhead
from .load_operator import AttendedLoad, PETG_TARGET, WARMUP_SPAN_MM
from .mmu_cycle import SupervisedCycle
from .protocol import CfsError, slot_mask
from .roundtrip import _grip_and_purge, _print_job_runout, _purge_held, _reload
from .slot3_rewind import ENCODER_DISTANCE_SLOP_MM, QUIET_SECONDS, STOPPED_SPAN_MM
from .unit import Path, Selection
from .warmup_recovery import consume


UNKNOWN = Selection(Path.UNKNOWN)
MATERIAL_TARGETS = {"ASA-CF": 270, "ABS": 270, "PETG": int(PETG_TARGET), "PLA": 240}


def read_native_profiles(config, gates):
    """Keep temperature authority separate from editable Happy Hare labels."""
    value = config.get("native_profiles", None)
    if value is None:
        return None
    profiles = {}
    for item in value.split(","):
        match = re.fullmatch(r"([0-3])\s*=\s*([A-Z-]+)\s*@\s*([0-9]{3})", item.strip().upper())
        if not match or int(match[1]) in profiles:
            raise config.error("Use one native_profiles entry per gate, for example 2=PETG@260")
        gate, material, target = int(match[1]), match[2], int(match[3])
        if MATERIAL_TARGETS.get(material) != target:
            raise config.error("Expected ASA-CF@270, ABS@270, PETG@260 or PLA@240 in native_profiles")
        profiles[gate] = material, target
    if not set(gates).issubset(profiles):
        raise config.error("Every enabled native gate needs a native_profiles entry")
    return profiles


def read_native_feed_limits(config):
    default = config.getfloat("native_feed_max_mm", None, above=0.)
    if default is not None and not isfinite(default):
        raise config.error("native_feed_max_mm must be finite")
    overrides = config.get("native_gate_feed_max_mm", None)
    limits = {}
    if overrides is not None:
        for item in overrides.split(","):
            gate, _, value = item.partition("=")
            gate = gate.strip()
            if gate not in ("0", "1", "2", "3") or int(gate) in limits:
                raise config.error("native_gate_feed_max_mm requires unique gate=distance entries for gates 0 to 3")
            try:
                distance = float(value)
            except ValueError as error:
                raise config.error("native_gate_feed_max_mm requires a finite positive distance for each gate") from error
            if not isfinite(distance) or distance <= 0.:
                raise config.error("native_gate_feed_max_mm requires a finite positive distance for each gate")
            limits[int(gate)] = distance
    return limits if default is None else {gate: limits.get(gate, default) for gate in range(4)}


class _EmptyInlet(CfsError):
    """A missing destination does not invalidate a verified source."""


class NativeCommands:
    """One owner for selection, tool changes and the two standalone commands.

    No state is restored at startup. The first anchor requires explicit
    reconciliation or a fully verified supervised continuation.
    """

    default_restore = 0

    def __init__(self, host, gates, profiles=None, *, feed_limits=None):
        self.host, self.gates = host, gates
        self.profiles = profiles
        self.feed_limits = {} if feed_limits is None else feed_limits
        # A cut clears the tube but can leave the previous polymer in the nozzle.
        # Only a successful grip and full purge replace this record.
        self.residual = None
        self.print_source = None
        self.current = self.last = self.anchor = None
        self.failed = False
        self.last_tool = -1
        self.last_toolchange = "No completed tool change since startup"
        self.changes = 0
        self.last_motion = None
        self.recovery_edge = None
        self.empty_prompt = False
        self.cold = None

    @property
    def stranded(self):
        return self.cold.arrival if self.cold and self.cold.stage == "START" else None

    def import_arrival(self, *, pulled=False):
        from .arrival_handoff import consume
        host = self.host
        host.panel._require_idle()
        sensor = host.cfs_inputs["toolhead_runout_pin"]
        head = host.printer.lookup_object("toolhead")
        now = host.reactor.monotonic()
        if (self.failed or self.anchor or self.current or self.last or self.cold or self.empty_prompt
                or host.panel.other_dialog or host.pause_resume.pause_command_sent
                or host.ttg_map != [0, 1, 2, 3] or 2 not in self.gates
                or sensor.level is not (not pulled) or sensor.checkpoint() != 0
                or head.check_busy(now)[0] != 0 or head.get_status(now)["homed_axes"]
                or any(host.printer.lookup_object("stepper_enable").get_status(now)["steppers"].values())):
            raise CfsError("Arrival handoff requires a fresh, unmoved controller with continuous presence")
        evidence = consume(host.hardware.expected_identity, pulled=True) if pulled else consume(host.hardware.expected_identity)
        evidence["checkpoint"] = sensor.checkpoint()
        recovery = ColdRewind(self, evidence, pulled=pulled)
        host.pause_unknown("Interrupted slot 3 rewind. Inspect the path before FINISH." if pulled
                           else "Interrupted slot 3 arrival. Inspect the path before cold rewind.")
        self.cold = recovery
        host.gcode.respond_info("Imported arrival history. Use MMU_UNLOAD to inspect cold rewind options.")

    def watch_pause_requests(self):
        # At the pinned Kalico revision the public pause/cancel endpoints
        # wait for the script mutex. Observe the request before it queues,
        # retaining the printer's own handler for the actual pause/cancel.
        endpoints = self.host.printer.lookup_object("webhooks")._endpoints
        for name in ("pause_resume/pause", "pause_resume/cancel"):
            def interrupt(request, original=endpoints[name], cancel=name.endswith("/cancel")):
                if self.host.print_job:
                    self.host.print_job.interrupt("Print pause or cancel requested", cancelled=cancel)
                if self.current:
                    self.current.interrupted = True
                return original(request)
            endpoints[name] = interrupt

    def invalidate(self):
        self.cold = None
        self.print_source = None
        self.anchor = self.last_motion = None
        self.failed = True
        self.host.commit(UNKNOWN)

    def selection(self, saved):
        if self.current or self.anchor is None:
            return UNKNOWN
        sensor = self.host.cfs_inputs["toolhead_runout_pin"]
        loaded = saved.path == Path.LOADED
        edge, _, e = self.anchor
        unmonitored = not self.host.print_job
        if (self.host.cfs.state in ("failed", "stopped") or sensor.level is not loaded
                or sensor.checkpoint() != edge or (loaded and (
                    self.host.ttg_map[saved.tool] != saved.gate
                    or (unmonitored and self.host.hardware.toolhead_adapter.toolhead.get_position()[3] != e)))):
            self.invalidate()
            return UNKNOWN
        return saved

    def check_snapshot(self, reading):
        if self.anchor is None:
            sensor = self.host.cfs_inputs["toolhead_runout_pin"]
            self.recovery_edge = sensor.checkpoint() if sensor.level is True else None
            return
        saved = self.host.selection
        loaded = saved.path == Path.LOADED
        if (saved.path == Path.UNKNOWN or reading["hub_mask"] != (slot_mask(saved.gate) if loaded else 0)
                or reading["buffer"] not in ((0,) if loaded else (0, 2))
                or (loaded and not reading["inlet_mask"] & slot_mask(saved.gate))
                or abs(reading["wheel"] - self.anchor[1]) > STOPPED_SPAN_MM + ENCODER_DISTANCE_SLOP_MM):
            self.invalidate()
            raise CfsError("The CFS path changed outside Happy Hare. Inspect the path before restarting")

    def select(self, gate, tool):
        saved = self.host.selection
        if self.failed or self.current:
            raise CfsError("CFS operation active or locked after interruption")
        if saved.path == Path.LOADED:
            raise CfsError("Use MMU_CHANGE_TOOL to change a loaded tool")
        if tool is None:
            tool = next((i for i, mapped in enumerate(self.host.ttg_map) if mapped == gate), None)
        if tool is None:
            raise CfsError("No Happy Hare tool maps to this gate")
        if saved.path == Path.EMPTY:
            if gate not in self.gates:
                raise CfsError("This gate is not enabled for native CFS operation")
            self.host.commit(Selection(Path.EMPTY, tool, gate), keep_snapshot=True)
        self.host.panel.target_tool = tool

    def _recovery_target(self):
        # A preview of a disabled gate must never become a load target.
        tool = self.host.panel.target_tool
        return tool if tool is not None and self.host.ttg_map[tool] in self.gates else None

    def offer_empty(self, reading, tool=None):
        host = self.host
        if (self.failed or self.anchor or host.panel.other_dialog or reading["hub_mask"]
                or reading["buffer"] not in (0, 2) or host.cfs_inputs["toolhead_runout_pin"].level is not False):
            return
        # Fluidd's Recover dialog can name a different tool (even an alias
        # of the same gate). Keep that choice local to this prompt until
        # the independent empty-path verification actually succeeds.
        self.empty_tool = self._recovery_target() if tool is None else tool
        if self.empty_tool is not None and host.ttg_map[self.empty_tool] not in self.gates:
            raise CfsError("Select a tool mapped to an enabled native CFS gate")
        title = "Verify the empty Happy Hare path"
        if self.empty_tool is not None:
            title += f" for T{self.empty_tool} (gate {host.ttg_map[self.empty_tool]})"
        host.panel.begin(title)
        self.empty_prompt = True
        for part in ("text Confirm an empty shared tube, quiet drive and nozzle clear of incompatible residue. "
                     "Stay at both stops for moves.",
                     "footer_button Cancel|RESPOND TYPE=command MSG=action:prompt_end|secondary",
                     "footer_button Verify empty|MMU_RECOVER LOADED=0|primary", "show"):
            host.gcode.respond_info("action:prompt_" + part)

    def confirm_empty(self):
        tool = self._recovery_target()
        if self.empty_prompt:
            tool = self.empty_tool
            self.empty_prompt = False
            self.host.gcode.respond_info("action:prompt_end")
        self._run("recover", tool)
        next_step = ("Native manual commands are available." if self.xyz_homed()
                     else "Motion locked. Home XYZ before loading.")
        self.host.gcode.respond_info("CFS path verified empty. " + next_step)

    def confirm_visible_purge(self):
        from .warmup_recovery import consume_visible_purge

        host = self.host
        printer = host.printer
        head = printer.lookup_object("toolhead")
        sensor = host.cfs_inputs["toolhead_runout_pin"]
        layout = host.hardware.layout

        def check_startup():
            host.panel._require_idle()
            now = host.reactor.monotonic()
            printed, estimated, empty = head.check_busy(now)
            bypass = host.cfs_inputs.get("bypass_runout_pin")
            if (self.failed or self.anchor or self.current or self.last or self.cold or self.empty_prompt
                    or host.selection != UNKNOWN or host.panel.other_dialog or host.pause_resume.pause_command_sent
                    or host.ttg_map != [0, 1, 2, 3] or 2 not in self.gates or not layout.k1_purge_bucket
                    or layout.toolhead_runout_pin != "!ToolHead:PC14" or layout.cutter_pin != "ToolHead:PC13"
                    or str(host.gate_maps.gate_material[2]).strip().upper() != "PETG"
                    or host.gate_maps.gate_temperature[2] != PETG_TARGET
                    or (self.profiles is not None and self.profiles.get(2) != ("PETG", PETG_TARGET))
                    or sensor.level is not True or sensor.checkpoint() != 0
                    or host.cfs_inputs["cutter_pin"].level is not False
                    or (bypass is not None and bypass.level is not False)
                    or not empty or printed != 0 or printed >= estimated
                    or head.get_status(now)["homed_axes"] or head.get_position() != [0.] * 4
                    or any(printer.lookup_object("stepper_enable").get_status(now)["steppers"].values())
                    or any(printer.lookup_object(name).get_status(now)["target"] != 0.
                           for name in ("extruder", "heater_bed"))):
                raise CfsError("Observed slot 3 purge recovery needs an unmoved, idle startup")

        check_startup()
        first = read_gates(host.hardware, internal_air=True)
        host.hardware.clock.sleep(QUIET_SECONDS)
        check_startup()
        second = read_gates(host.hardware, internal_air=True)
        check_startup()
        wheel = consume_visible_purge(host, [first, second])
        air = second.pop("box_state")
        if host.air:
            host.air.observe(air, host.reactor.monotonic())
        self.anchor = sensor.checkpoint(), wheel, 0.
        self.residual = "PETG", PETG_TARGET
        self.last_toolchange = "Observed purge -> T2 (gate 2)"
        host.commit(Selection(Path.LOADED, 2, 2))
        host.panel.publish(second)
        host.gcode.respond_info("Observed purge verified. Slot 3 loaded. Home XYZ before moving.")

    def xyz_homed(self):
        head = self.host.printer.lookup_object("toolhead")
        return set("xyz").issubset(head.get_status(self.host.reactor.monotonic())["homed_axes"])

    def load(self, tool, *, purge, restore):
        if self.host.selection.path != Path.EMPTY:
            raise CfsError("Load requires a verified empty CFS path")
        self._run("load", self.host.selection.tool if tool is None else tool, purge, restore)

    def unload(self, *, restore):
        if self.cold and not restore:
            return self.cold.prompt()
        if self.host.selection.path != Path.LOADED:
            raise CfsError("Unload requires a verified loaded CFS path")
        self._run("unload", None, True, restore)

    def finish_purge(self, gate):
        return self.finish_arrival(gate, neutral=True, purge_only=True)

    def finish_arrival(self, gate, *, neutral, purge_only=False):
        """Private, single-use continuation of a recorded arrival."""
        host = self.host
        host.panel._require_idle()
        reading = host.panel.snapshot
        sensor = host.cfs_inputs["toolhead_runout_pin"]
        layout = host.hardware.layout
        allowed_buffers = (0, 1) if purge_only else (0,) if neutral else (1,)
        eligible = gate == 2 or (gate == 1 and neutral and not purge_only)
        if (not eligible or gate not in self.gates or host.ttg_map != [0, 1, 2, 3]
                or layout.toolhead_runout_pin != "!ToolHead:PC14" or layout.cutter_pin != "ToolHead:PC13"
                or layout.purge_position != (188., 303.5) or layout.safe_y != 285. or layout.safe_z != 40.
                or self.current or self.last or self.anchor or self.failed or self.empty_prompt
                or host.panel.target not in (-1, gate) or not host.flowguard.enabled
                or not reading or not reading["inlet_mask"] & slot_mask(gate) or reading["hub_mask"] != slot_mask(gate)
                or reading["buffer"] not in allowed_buffers or sensor.level is not True
                or self.recovery_edge != 0 or sensor.edges_after(0)):
            raise CfsError("Need continuous startup presence and matching CFS buffer and route")
        self._run("finish_purge" if purge_only else "finish_neutral" if neutral else "finish_arrival", gate)

    def rewind_gripped(self, gate):
        """An operator identified the strand in the gears after a restart.

        Never infer nozzle delivery, re-use a partial grip record or enable
        a forward move. Require a separate empty check after the rewind.
        """
        host = self.host
        sensor = host.cfs_inputs["toolhead_runout_pin"]
        reading = host.panel.snapshot
        if (self.last or self.anchor or self.failed or self.current or self.empty_prompt
                or gate not in self.gates or host.ttg_map.count(gate) != 1
                or not reading or not 0 <= host.reactor.monotonic() - reading["captured_at"] <= 60.
                or reading["hub_mask"] != slot_mask(gate) or not reading["inlet_mask"] & slot_mask(gate)
                or reading["buffer"] != 0 or sensor.level is not True
                or self.recovery_edge is None or sensor.edges_after(self.recovery_edge)):
            raise CfsError("Occupied recovery needs a fresh neutral gate check and unchanged arrival switch")
        self._run("rewind_gripped", None, source=gate)
        host.gcode.respond_info("Rewind completed. Inspect take-up, drive stop and tube before Verify empty.")

    def change_tool(self, tool, *, purge, restore):
        self._run("change", tool, purge, restore)

    def _run(self, operation, tool, purge=True, restore=False, *, source=None):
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
        elif operation in ("finish_arrival", "finish_neutral", "finish_purge"):
            if old.path != Path.UNKNOWN or self.last or (tool != 2 and (tool, operation) != (1, "finish_neutral")):
                raise CfsError("Warmup continuation cannot replace a tool or repeat a move")
        elif operation == "rewind_gripped":
            if old.path != Path.UNKNOWN or source is None or self.failed:
                raise CfsError("Recovery cannot replace a known source or clear a fault")
            old = Selection(Path.UNKNOWN, host.ttg_map.index(source), source)
        elif old.path == Path.UNKNOWN:
            raise CfsError("Inspect the empty shared path and use MMU_RECOVER LOADED=0 before motion")
        if tool is None and operation in ("load", "change"):
            raise CfsError("Select a mapped gate or specify TOOL before loading")
        target = host.ttg_map[tool] if tool is not None else None
        if target is not None and target not in self.gates:
            raise CfsError("The mapped CFS gate is not enabled")
        move = _NativeMove(self, operation, old, tool, target)
        move.precheck()
        if move.finishing:
            move.result, move.cycle["original_anchor"], move.held_reference = consume(
                host, move.prior_reading, neutral=move.neutral, purge_only=move.purge_only,
                gate=move.gate, travel_limit=move.feed_limit_mm)
            move.cycle.update(neutral_at_cutoff=move.neutral, held_reference=move.held_reference)
            prior = move.result.get("prior_neutral_mm")
            if prior in (11, 16):
                move.cycle.update(prior_draw_mm=prior, prior_neutral_band=move.result["prior_neutral_band"])
            if move.result.get("bounded_neutral_draw") is True:
                move.cycle["bounded_neutral_draw"] = True
        # Claim the operation before opening the adapter or yielding to the
        # reactor. Nested actions cannot consume the same path evidence.
        self.current = move
        self.last = move
        host.panel.clear()
        try:
            result, wheel = move.execute()
            if move.loading or move.rewind:
                self.last_motion = move.stationary()
            move._active()
            edge = move.checkpoint if result.path == Path.LOADED else move.clear_checkpoint
            if edge is None or move.filament.edges_after(edge) or move.filament.level is not (result.path == Path.LOADED):
                raise CfsError("Toolhead presence changed before Happy Hare commit")
            if operation == "rewind_gripped":
                self.residual = move.profiles[source]
                host.commit(UNKNOWN)
            else:
                host.commit(result)
                self.anchor = edge, wheel, move.head.get_position()[3]
            host.panel.publish(move.snapshot)
            move.cycle.update(stage="complete", final_wheel=wheel)
            if move.rewind:
                self.print_source = None
                host.panel.counts["unloads"] += 1
            if move.loading:
                self.residual = move.profiles[result.gate]
                previous = move.nozzle["previous_mm"] if move.nozzle.get("partial_purge_carried") else 0
                self.print_source = (move.expected_inlets,
                                     previous + move.nozzle["commanded_mm"] - move.nozzle["refills"][-1]["e"])
                host.panel.counts["loads"] += 1
            if old.path == Path.LOADED and result.tool != old.tool:
                self.last_tool = old.tool
                self.changes += 1
            if move.loading or move.rewind or (old.path == Path.LOADED and result.tool != old.tool):
                origin = f"T{old.tool}" if old.tool is not None and move.loaded else "Empty"
                if move.finishing:
                    origin = "Arrival"
                end = f"T{result.tool} (gate {result.gate})" if result.path == Path.LOADED else "Unloaded"
                self.last_toolchange = f"{origin} -> {end}"
        except _EmptyInlet:
            host.panel.publish(move.snapshot)
            raise
        except BaseException as error:
            host.panel.counts["incomplete"] += 1
            host.pause_unknown(str(error))
            if isinstance(error, CfsError):
                self.cold = ColdRewind.from_failure(self, move, error)
                if self.cold:
                    host.gcode.respond_info("Arrival recorded before gear capture. Leave filament in place. "
                                            "Use MMU_UNLOAD for supervised cold rewind.")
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
        if stage in ("grip", "purge") and move.capture.get("phase") == "warmup":
            action[stage] = "Heating"
        direction = 1 if stage in ("feed", "grip", "purge") else -1 if stage in ("pull", "gear_release", "reel") else 0
        return dict(action=action.get(stage, "Checking" if move else "Idle"),
                    cfs_cold_rewind=(dict(stage=self.cold.stage, gate=self.cold.gate,
                                          observations={k: v.copy() for k, v in self.cold.observations.items()})
                                     if self.cold else {}),
                    operation=move.operation if move else None, filament_direction=direction,
                    next_tool=move.destination if move and move.destination is not None else -1,
                    last_tool=self.last_tool, last_toolchange=self.last_toolchange, num_toolchanges=self.changes,
                    cfs_native_gates=list(self.gates), cfs_faulted=self.failed,
                    cfs_nozzle_residual=(dict(material=self.residual[0], temperature=self.residual[1])
                                         if self.residual else None))


class _NativeMove(AttendedLoad):
    """Fresh command context. Only supervised continuations accept a receipt."""

    encoder_slop_mm = ENCODER_DISTANCE_SLOP_MM
    allow_bounded_post_edge_travel = True

    def __init__(self, native, operation, old, tool, target):
        super().__init__(native.host)
        self.native, self.operation = native, operation
        self.display = self.display_stage = None
        self.flowguard = self.host.flowguard
        self.destination, self.target = tool, target
        self.expected_map = tuple(self.host.ttg_map)
        self.head = self.host.hardware.toolhead_adapter.toolhead
        self.filament = self.host.cfs_inputs["toolhead_runout_pin"]
        self.interrupted = False
        self.recovery = operation == "rewind_gripped"
        self.purge_only = operation == "finish_purge"
        self.neutral = operation in ("finish_neutral", "finish_purge")
        self.finishing = operation == "finish_arrival" or self.neutral
        self.loaded = old.path == Path.LOADED or self.recovery
        self.occupied = self.loaded or self.finishing
        self.prior_reading = self.host.panel.snapshot if self.recovery or self.finishing else None
        self.rewind = self.loaded and old.gate != target
        self.feed = operation in ("load", "change") and (not self.loaded or old.gate != target)
        self.loading = self.feed or self.finishing
        self.tool = old.tool if self.loaded else tool
        self.gate = old.gate if self.loaded else target
        required = {g for g in (self.gate, target) if g is not None}
        self.profiles = {g: self._profile(g) for g in required}
        self.labels = {g: self._label(g) for g in required}
        self.deadline = self.clock.now() + 720.
        self.cycle.update(operation=operation, stage="checking", source_gate=old.gate, target_gate=target)

    def _label(self, gate):
        maps = self.host.gate_maps
        return str(maps.gate_material[gate]).strip().upper(), maps.gate_temperature[gate]

    def _profile(self, gate):
        if gate not in self.native.gates:
            raise CfsError(f"Gate {gate} is not enabled for native CFS operation")
        material, target = self._label(gate)
        if self.native.profiles is None:
            if (material, target) != ("PETG", PETG_TARGET):
                raise CfsError(f"Gate {gate} needs an enabled 260 C PETG profile")
            return material, PETG_TARGET
        profile = self.native.profiles.get(gate)
        # HH fills blank gates with the global default extruder temperature.
        # A saved row's positive temperature is always an explicit label.
        if not material and gate not in self.host.panel.rows and target == int(self.host.p.default_extruder_temp):
            target = 0
        if (not profile or (material and material != profile[0])
                or target not in (-1, 0, profile[1])):
            raise CfsError(f"Gate {gate} conflicts with its configured native profile")
        return profile

    @property
    def material(self):
        return self.profiles[self.gate][0]

    @property
    def feed_limit_mm(self):
        return self.native.feed_limits.get(self.gate, super().feed_limit_mm)

    @property
    def heat_target(self):
        return self.profiles[self.gate][1]

    @property
    def heat_ceiling(self):
        return self.heat_target + 5.

    @property
    def compressed_warmup(self):
        # Only this native lane and profile have a measured warmup offset.
        # _observe also checks the IDLE mode and unchanged route every time.
        return self.gate == 2 and self.profiles[self.gate] == ("PETG", PETG_TARGET)

    @property
    def allow_neutral_arrival(self):
        return self.compressed_warmup

    @property
    def allow_neutral_warmup(self):
        return self.feed and self.profiles[self.gate] == ("PETG", PETG_TARGET)

    def _status(self, name):
        obj = self.host.printer.lookup_object(name, None)
        if obj is None:
            raise CfsError(f"Native CFS requires {name}")
        return obj.get_status(self.clock.now())

    def _print_idle(self):
        return super()._print_idle() or (
            self.host.print_result["phase"] == "complete"
            and self._status("print_stats")["state"] == "complete"
        )

    def _guard(self):
        super()._guard(require_xyz=not self.empty_check)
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
        for gate, profile in self.profiles.items():
            if self._profile(gate) != profile or self._label(gate) != self.labels[gate]:
                raise CfsError(f"Gate {gate} changed during native CFS operation")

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
        if self.finishing and (self.feed or self.rewind
                               or self.profiles[self.gate] != ("PETG", PETG_TARGET)
                               or self._label(self.gate) != ("PETG", PETG_TARGET)
                               or self._status("extruder")["temperature"] > 50.
                               or self.head.get_position()[3] != 0.
                               or self._status("stepper_enable")["steppers"]["extruder"] is not False):
            raise CfsError("Continuation needs cold PETG, untouched E and a disabled extruder")
        if self.recovery and (self.feed or not self.rewind or self._status("extruder")["temperature"] > 50.):
            raise CfsError("Startup recovery requires a cool nozzle and a rewind-only operation")
        if self.loaded and not self.recovery and self.native.residual != self.profiles[self.gate]:
            raise CfsError("The loaded profile changed since the last purge")
        if self.loading and self.native.residual and self.profiles[self.target][1] < self.native.residual[1]:
            material, temp = self.native.residual
            raise CfsError(f"Clear the {material} nozzle residue before loading below {temp:g} C")
        if self.loading or self.rewind:
            heater = self.head.get_extruder().get_heater()
            for gate, (_, target) in self.profiles.items():
                if not (heater.min_extrude_temp <= target - 5. and target + 5. < heater.max_temp):
                    raise CfsError(f"Gate {gate} temperature band exceeds the configured heater limits")
        self.station = self.stationary()
        state = self._status("idle_timeout")["state"]
        # Kalico cannot change back to Ready between two lines of a
        # mutex-held script. Only our own finished movement can explain it.
        chained = state == "Printing" and self.station == self.native.last_motion
        if ((state not in ("Ready", "Idle") and not chained)
                or not 0 < self._status("extruder")["temperature"] <= (
                    self.heat_ceiling if self.loading or self.rewind else 270.)
                or self.filament.level is not self.occupied):
            raise CfsError("Check the printer, nozzle temperature and toolhead filament state")
        edge = self.filament.checkpoint()
        if self.occupied:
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

    def _arrival(self, driver):
        self.feed_station = self.stationary()
        return super()._arrival(driver)

    def panel_travel(self):
        """Signed CFS travel for the current leg, separate from the printer E axis."""
        stage = self.cycle["stage"]
        if stage in ("pull", "gear_release", "reel"):
            return -(self.cycle.get("start_mm", 0.) + self.cycle.get("finish_mm", 0.))
        if stage in ("grip", "purge"):
            return self.result.get("forward_mm", 0.)
        if stage == "feed":
            events = self.trace.events
            if events and events[0]["event"] == "baseline":
                for sample in reversed(events):
                    if "position_mm" in sample:
                        return events[0]["wheel"] - sample["position_mm"]
        return 0.

    def show_gates(self, hub, buffer, wheel):
        # Only called after the owner has checked both physical masks.
        # This view cannot supply the recovery snapshot or path anchor.
        if self.finishing and self.cycle["stage"] == "checking":
            self._held_wheel(wheel)
        self.display = self.host.panel.sample(dict(inlet_mask=self.expected_inlets, hub_mask=hub,
                                                   buffer=buffer, wheel=wheel))
        self.display_stage = self._sensor_stage()

    def _sensor_stage(self):
        if self.cycle["stage"] == "purge" and self.nozzle.get("idle_ack"):
            return "idle_check"
        return self.cycle["stage"]

    def route_in_transition(self):
        stage = self._sensor_stage()
        return stage in ("feed", "pull", "reel", "idle_check") and stage != self.display_stage

    def _observe(self, driver, **kwargs):
        # Recheck IDLE throughout heating and immediately before grip steps.
        # prime() monitors PRINT separately after the one allowed mode change.
        driver.mode(0)
        state = super()._observe(driver, **kwargs)
        bounded_draw = self.capture.get("phase") == "grip" and (
            self.cycle.get("prior_draw_mm") in (11, 16) or self.cycle.get("bounded_neutral_draw") is True)
        if self.neutral and self.cycle["stage"] == "grip" and not bounded_draw:
            self._held_wheel(self.observed_wheel)
        self.show_gates(slot_mask(self.gate), state, self.observed_wheel)
        return state

    def _clear(self):
        if (self.clear_checkpoint is None or self.filament.level is not False
                or self.filament.edges_after(self.clear_checkpoint)):
            raise CfsError("Shared path lost its clear toolhead indication")

    def _held_wheel(self, wheel):
        if (abs(wheel-self.starting_wheel) > STOPPED_SPAN_MM + self.encoder_slop_mm
                or (self.neutral and abs(wheel-self.held_reference) > STOPPED_SPAN_MM + self.encoder_slop_mm)
                or (not self.neutral and wheel-self.cycle["original_anchor"] > WARMUP_SPAN_MM + self.encoder_slop_mm)):
            raise CfsError("Wheel changed after the occupied slot 3 check")

    @property
    def empty_check(self):
        # A startup rewind is a different recovery and always requires XYZ.
        return (self.operation == "recover" and not self.occupied and not self.rewind
                and not self.loading and not self.cutting and not self.heating and self.parked is None)

    def execute(self):
        adapter = None
        if not self.empty_check:
            adapter = KlippyToolhead(self.head, self.clock, self.host.hardware.layout, self.host.hardware.inputs,
                                     permit_motion=self._active, xy_speed=60., z_speed=10.)
        cycle = SupervisedCycle(self, adapter, self.deadline, on_sample=self.show_gates)
        self.snapshot = cycle.snapshot
        if adapter is not None:
            cycle.check_geometry()
        reading = read_gates(self.host.hardware)
        self._active()
        self.expected_inlets = reading["inlet_mask"]
        buffers = (0, 2)
        if self.occupied:
            if self.purge_only:
                buffers = (self.result["purge_start_buffer"],)
            else:
                buffers = (1,) if self.finishing and not self.neutral else (0,)
        if (reading["hub_mask"] != (slot_mask(self.gate) if self.occupied else 0)
                or reading["buffer"] not in buffers):
            raise CfsError("Hub or buffer disagrees with the expected CFS path")
        if self.occupied and not self.expected_inlets & slot_mask(self.gate):
            raise CfsError("Missing source filament before CFS movement")
        anchor = self.native.anchor
        self.starting_wheel = reading["wheel"] if anchor is None else anchor[1]
        if self.recovery or self.finishing:
            if self.expected_inlets != self.prior_reading["inlet_mask"]:
                raise CfsError("Inlets changed after the occupied-path check")
            self.starting_wheel = self.prior_reading["wheel"]
        if abs(reading["wheel"] - self.starting_wheel) > STOPPED_SPAN_MM + self.encoder_slop_mm:
            raise CfsError("Encoder changed before CFS preflight")
        if self.finishing:
            self._held_wheel(reading["wheel"])
        self.display = self.host.panel.sample(reading)
        if self.occupied:
            cycle.baseline = cycle._read_loaded("initial", self.starting_wheel, buffer=buffers[0])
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
        if not (self.rewind or self.loading):
            path = Path.LOADED if self.loaded else Path.EMPTY
            return Selection(path, self.destination, self.target), cycle.baseline
        with self._preserve_e(), _print_job_runout(self):
            if self.finishing:
                # Reconcile the already occupied route both before and after
                # travel. Never construct a feed or retract transport here.
                self.inlets = self.expected_inlets
                cycle.neutral_start = self.neutral
                cycle.held_buffer = buffers[0]
                adapter.park_for_load(self.deadline)
                self.parked = tuple(self.head.get_position()[:3])
                cycle._read_loaded("held", self.starting_wheel, buffer=cycle.held_buffer)
                if self.purge_only:
                    _purge_held(self, adapter, self.deadline, cycle._boundary)
                else:
                    _grip_and_purge(self, adapter, self.deadline, check_boundary=cycle._boundary,
                                    neutral_grip=self.neutral)
            elif self.rewind:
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
            if not self.finishing:
                self._clear()
                self.tool, self.gate = self.destination, self.target
                _reload(self, adapter, self.deadline, check_boundary=cycle._boundary,
                        select_arrival_buffer=cycle.select_arrival_buffer)
            cycle.verify_prime()
            final = cycle._read_loaded("final", self.nozzle["idle_wheel"])
            return Selection(Path.LOADED, self.tool, self.gate), final
