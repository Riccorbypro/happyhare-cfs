# SPDX-License-Identifier: GPL-3.0-only
"""Happy Hare controller and unit configuration for the stock CFS."""

from dataclasses import replace
import json
import logging
from math import isfinite
import re

from ..mmu.commands import COMMAND_REGISTRY
from ..mmu.mmu_constants import (FILAMENT_POS_HOMED_TS, FILAMENT_POS_IN_BOWDEN, FILAMENT_POS_IN_EXTRUDER,
                                 FILAMENT_POS_LOADED, FILAMENT_POS_START_BOWDEN, FILAMENT_POS_UNKNOWN,
                                 FILAMENT_POS_UNLOADED, TOOL_GATE_UNKNOWN)
from ..mmu.mmu_gate_maps import MmuGateMaps
from ..mmu.mmu_print_state_machine import MmuPrintStateMachine
from .gate_ui import COMMANDS as GATE_COMMANDS, GatePanel
from .environment import CfsAir
from .filament_progress import Progress, native_progress
from .fluidd_cycle import CONFIRM, FluiddOperation
from .flowguard import FlowGuard
from .happy_hare import ExternalFilamentCommands, ExternalToolChange, FILAMENT_COMMANDS
from .klippy_backend import KlippyHardwareBackend
from .load_operator import AttendedLoad
from .native import NativeCommands, read_native_feed_limits, read_native_profiles
from .print_monitor import PrintMonitor
from .protocol import CfsError
from .read_first import MOTION_LOCKED, ReactorClock, ReadFirstCfs, valid_uid, valid_version
from .rewind_check import check_rewind_start
from .rewind_operator import AttendedSupervisor, RewindOperator
from .slot3_trial import FLUIDD_STEPS, MMU_STEPS, OPERATIONS, Slot3Trial
from .toolhead_config import ToolheadConfig
from .unit import ExternalCfsUnit, Path, Selection
from . import ui_reports


OVERRIDES = ("PAUSE", "RESUME", "CLEAR_PAUSE", "CANCEL_PRINT", "M24", "SDCARD_PRINT_FILE")
CANCEL_ALIAS = "_CFS_CANCEL_PRINT"
CANCEL_HELP = "Cancel through Happy Hare without parking or restoring position"
READ_COMMANDS = ("CFS_READ", "MMU_STATUS", "MMU_HELP", "MMU_CHANGE_TOOL", "T0", "T1", "T2", "T3")
SLOT3_COMMAND = "CFS_SUPERVISED_TRIAL"
REWIND_CHECK = "CFS_REWIND_CHECK"
LOCKED_COMMANDS = (
    {cls.CMD for cls in COMMAND_REGISTRY.values() if getattr(cls, "CMD", None)}
    | {"__MMU_BOOTUP", "MMU_FORM_TIP", "MMU_CALIBRATE_GATES"}
) - set(READ_COMMANDS) - set(OVERRIDES) - set(FILAMENT_COMMANDS) - set(GATE_COMMANDS)


def _read_hex(config, option, validate, required):
    value = config.get(option, None)
    if not required and value is None:
        return None
    if not value or not re.fullmatch(r"(?:[a-fA-F0-9]{2})+", value) or not validate(bytes.fromhex(value)):
        raise config.error(f"Invalid {option} for this CFS identity mode")
    return bytes.fromhex(value)


class CfsReadOnlyUnit:
    def __init__(self, config):
        self.name = config.get_name().split()[-1]
        # KlipperScreen reads the Happy Hare v4 config for its diagram.
        # Older CFS setups omit the section. Do not construct a homing driver.
        parameters = f"mmu_unit_parameters {self.name}"
        if config.has_section(parameters):
            config.getsection(parameters).getchoice("gate_homing_endstop", ["mmu_shared_exit"])
        self.vendor = config.get("vendor")
        self.show_bypass = False
        self.num_gates = config.getint("num_gates", minval=4, maxval=4)
        self.path = config.get("serial").strip()
        if not self.path.startswith("/dev/") or len(self.path) <= 5:
            raise config.error("CFS serial must be the confirmed absolute Linux device path under /dev/")
        config.getint("address", 1, minval=1, maxval=1)
        pinned = config.getchoice("identity_mode", {"discover": False, "pinned": True})
        uid = _read_hex(config, "expected_uid_hex", valid_uid, pinned)
        version = _read_hex(config, "expected_version_serial_hex", valid_version, pinned)
        if not pinned and (uid is not None or version is not None):
            raise config.error("Set identity_mode: pinned when supplying CFS identity bytes")
        self.expected_identity = (uid, version) if pinned else None
        self.hardware_backend = config.getchoice("hardware_backend", ["read_only", "klippy"], "read_only")
        self.toolhead = ToolheadConfig.read(config)
        if self.hardware_backend == "klippy" and (not pinned or self.toolhead.safe_z is None):
            raise config.error("The locked Klippy CFS backend requires pinned identity and safe_z")
        sections = {section.get_name().casefold(): section for section in config.get_prefix_sections("")}
        self.environment_sensor = ""
        air_name = config.getchoice("environment_sensor", ["", "CFS", "cfs_air"], "")
        if air_name:
            if self.hardware_backend != "klippy":
                raise config.error("CFS internal air readings require the pinned Klippy backend")
            # Fluidd uses this exact suffix for both the MMU footer lookup
            # and the temperature list. Preserve existing cfs_air integrations.
            self.environment_sensor = f"temperature_sensor {air_name}"
            if (self.environment_sensor.casefold() in sections
                    or config.get_printer().lookup_object(self.environment_sensor, None) is not None):
                raise config.error(f"Remove the conflicting [{self.environment_sensor}] before enabling CFS air readings")
        gates = config.get("native_gates", None)
        self.native_gates = ()
        if gates is not None:
            layout = self.toolhead
            if (self.hardware_backend != "klippy" or not layout.k1_purge_bucket
                    or not layout.toolhead_runout_pin or not layout.cutter_pin or layout.safe_y is None
                    or not layout.purge_position or not layout.cut_start_position
                    or len(layout.cut_start_position) != 2 or len(layout.cut_position) != 2
                    or layout.cut_start_position[0] != layout.cut_position[0]
                    or not layout.safe_y <= layout.cut_start_position[1] < layout.cut_position[1]
                    or layout.safe_y >= layout.purge_position[1]):
                raise config.error("native_gates requires the pinned K1 backend, sensors and complete safe XY route")
            if not re.fullmatch(r"[0-3](?:\s*,\s*[0-3]){0,3}", gates.strip()):
                raise config.error("native_gates requires unique gate numbers from 0 to 3")
            self.native_gates = tuple(map(int, gates.split(",")))
            if len(set(self.native_gates)) != len(self.native_gates):
                raise config.error("Duplicate gate in native_gates")
        self.native_profiles = read_native_profiles(config, self.native_gates)
        self.native_feed_limits = read_native_feed_limits(config)
        self.flowguard_enabled = config.getboolean("flowguard_enabled", bool(self.native_gates))
        if self.flowguard_enabled and not self.native_gates:
            raise config.error("CFS FlowGuard requires native_gates")
        self.print_digest = config.get("flowguard_print_sha256", None)
        self.print_enabled = config.getboolean("flowguard_print", False)
        if self.print_digest is not None and (not self.print_enabled or not re.fullmatch("[a-f0-9]{64}", self.print_digest)):
            raise config.error("flowguard_print_sha256 needs flowguard_print and one lowercase SHA-256")
        if self.print_enabled:
            if not self.flowguard_enabled:
                raise config.error("flowguard_print requires enabled native FlowGuard")
            if not config.has_section("virtual_sdcard"):
                raise config.error("CFS print monitoring requires [virtual_sdcard]")
            error_script = config.getsection("virtual_sdcard").get("on_error_gcode", "").strip()
            if error_script not in ("", "TURN_OFF_HEATERS"):
                raise config.error("Use the default virtual_sdcard error handler or TURN_OFF_HEATERS")
        self.legacy_inputs = {}
        # Keep established Klippy pin owners, including existing status monitors.
        for option, role, prefix, pin_key in (
            ("toolhead_sensor", "toolhead_runout_pin", "filament_switch_sensor", "switch_pin"),
            ("cutter_button", "cutter_pin", "gcode_button", "pin"),
        ):
            name = config.get(option, None)
            if name is None:
                continue
            if self.hardware_backend != "klippy":
                raise config.error(f"{option} requires hardware_backend: klippy")
            section = sections.get(f"{prefix} {name.strip()}".casefold())
            expected = getattr(self.toolhead, role)
            if section is None or expected is None or section.get(pin_key, None) != expected:
                raise config.error(f"{option} must reference an existing [{prefix} ...] with the same {role}")
            if self.native_gates and role == "toolhead_runout_pin":
                if self.print_enabled and any(section.get(key, "").strip() for key in (
                        "runout_gcode", "immediate_runout_gcode")):
                    raise config.error("CFS print monitoring requires a passive runout switch without scripts")
                if (name.strip() != "toolhead_sensor" or section.get("insert_gcode", None) is not None
                        or section.getboolean("check_on_print_start", False)):
                    raise config.error("Native CFS needs toolhead_sensor without insert_gcode or forced print checks")
            if self.native_gates and role == "cutter_pin" and any(
                    section.get(key, "").strip() for key in ("press_gcode", "release_gcode")):
                raise config.error("Native CFS needs a passive cutter button without press or release scripts")
            self.legacy_inputs[role] = section.get_name()
        self.inputs = self.toolhead.register_inputs(config, reused=self.legacy_inputs)

    def get_status(self, eventtime):
        return {"name": self.name, "display_name": self.vendor, "vendor": self.vendor, "num_gates": self.num_gates,
                "has_bypass": False, "selector_type": "VirtualSelector", "can_crossload": False,
                "first_gate": 0, "show_bypass": False, "read_only": not self.native_gates, "hardware_backend": self.hardware_backend,
                "environment_sensor": self.environment_sensor, "filament_heater": "",
                "safe_z": self.toolhead.safe_z, "safe_y": self.toolhead.safe_y,
                "service_min": self.toolhead.service_min, "service_max": self.toolhead.service_max,
                "cut_position": self.toolhead.cut_position,
                "purge_position": self.toolhead.purge_position}


class CfsReadOnlyController:
    def __init__(self, config, machine, unit):
        self.config = config
        if not config.has_section("pause_resume"):
            raise config.error("Read-only CFS requires [pause_resume]")
        protected = LOCKED_COMMANDS.union(OVERRIDES, READ_COMMANDS, FILAMENT_COMMANDS, GATE_COMMANDS,
                                          (SLOT3_COMMAND, REWIND_CHECK, CONFIRM, CANCEL_ALIAS))
        if unit.print_enabled:
            protected = protected.union(PrintMonitor.SD_CODES, PrintMonitor.PASS_THROUGH, ("M25",))
        cancel_macro = False
        for section in config.get_prefix_sections(""):
            name = section.get_name().upper()
            if name == "AFC" or name.startswith(("AFC_", "AFC ", "CREALITY_CFS", "CFS_KLIPPER")):
                raise config.error(f"Disable [{section.get_name()}] before enabling Happy Hare CFS")
            if section.get_name() == "gcode_macro CANCEL_PRINT":
                # Fluidd looks for this exact section even when Klippy already
                # has the command. Only accept the literal pass-through.
                if (section.get("rename_existing", None) != CANCEL_ALIAS
                        or section.get("gcode", "").strip() != CANCEL_ALIAS):
                    raise config.error(f"CANCEL_PRINT requires rename_existing and gcode set to {CANCEL_ALIAS}")
                cancel_macro = True
                continue
            parts = name.split()
            if len(parts) >= 2 and parts[0] == "GCODE_MACRO" and parts[1] in protected:
                raise config.error(f"Disable [{section.get_name()}] for read-only CFS")
            if name.startswith("DELAYED_GCODE _MMU"):
                raise config.error(f"Disable [{section.get_name()}] for read-only CFS")

        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.pause_resume = None
        self.mmu_machine = machine
        self.toolhead_config = unit.toolhead
        self.cfs_inputs = unit.inputs
        self.p = machine.params
        self.num_gates = machine.num_gates
        self.is_enabled = True
        self.psm = MmuPrintStateMachine(self)
        self.gate_maps = MmuGateMaps(self)
        self._selection = Selection(Path.UNKNOWN)
        self._motion = None
        self.native = None
        self.print_job = None
        self.print_digest = unit.print_digest
        self.print_enabled = unit.print_enabled
        self.print_result = {"phase": "inactive" if self.print_enabled else "disabled"}
        self.flowguard = FlowGuard(unit.flowguard_enabled)
        self._filament_commands = None
        self._pending_filament = None
        if any(not 0 <= gate < self.num_gates for gate in self.ttg_map):
            raise config.error("Happy Hare default_ttg_map must contain only CFS gates 0 through 3")
        clock = ReactorClock(self.reactor)
        self.hardware = KlippyHardwareBackend(self, clock, unit) if unit.hardware_backend == "klippy" else None
        self.cfs = self.hardware if self.hardware is not None else ReadFirstCfs(self, clock, unit.path, unit.expected_identity)
        self._slot3_trial = Slot3Trial(self, unit.expected_identity) if self.hardware is not None else None
        self._rewind_operator = RewindOperator(clock) if self.hardware is not None else None
        self._attended = AttendedSupervisor(self) if self.hardware is not None else None
        self._attended_load = AttendedLoad(self) if self.hardware is not None else None
        self._fluidd = None
        try:
            self.panel = GatePanel(self, unit.native_profiles) if self.hardware is not None else None
        except CfsError as error:
            raise config.error(f"Cannot load CFS gate profiles or mapping: {error}") from error
        if unit.native_gates:
            self.native = NativeCommands(self, unit.native_gates, unit.native_profiles,
                                         feed_limits=unit.native_feed_limits)
            self._filament_commands = ExternalFilamentCommands(self.native)
        if self.print_enabled:
            PrintMonitor.register(self)
        self.air = CfsAir(self) if unit.environment_sensor else None
        if self.air:
            self.printer.add_object(unit.environment_sensor, self.air)
        self.external_cfs_toolchange = ExternalToolChange(self.native or self.cfs)
        COMMAND_REGISTRY["MmuChangeToolCommand"](self)
        for tool in range(self.num_gates):
            self.gcode.register_command(f"T{tool}", self.change_tool)
        for name in FILAMENT_COMMANDS:
            self.gcode.register_command(name, self.translate_filament, desc=ui_reports.COMMAND_HELP[name])
        for name in sorted(LOCKED_COMMANDS):
            self.gcode.register_command(name, self.reject_motion, desc=MOTION_LOCKED)
        for name, desc in GATE_COMMANDS.items():
            self.gcode.register_command(name, self.panel.command if self.panel else self.reject_motion,
                                        desc=desc if self.panel else MOTION_LOCKED)
        self.gcode.register_command("MMU_STATUS", self.report_status, desc="Report Happy Hare CFS state")
        self.gcode.register_command("MMU_HELP", self.command_help, desc=ui_reports.COMMAND_HELP["MMU_HELP"])
        self.gcode.register_command("CFS_READ", self.read, desc="One-shot address-1 CFS identity and status read")
        if self.native:
            self.gcode.register_output_handler(self._fluidd_output)
        elif self._slot3_trial is not None:
            self.gcode.register_command(SLOT3_COMMAND, self.run_slot3_trial, desc="Consume a supervised slot 3 permit")
            self.gcode.register_command(REWIND_CHECK, self.check_rewind, desc="Read the slot 3 rewind starting conditions")
            self.gcode.register_command(CONFIRM, self.fluidd_button, desc="Answer the active slot 3 prompt")
            self.gcode.register_output_handler(self._fluidd_output)
            self.printer.lookup_object("webhooks").register_endpoint(
                "cfs_fluidd/attend", lambda request: FluiddOperation(self).attend(request))
            self._rewind_operator.register(self.printer.lookup_object("webhooks"))
            self.printer.lookup_object("webhooks").register_endpoint("cfs_rewind/attend", self._attended.prepare)
            self.printer.lookup_object("webhooks").register_endpoint("cfs_rewind/verify", self._attended.verify)
            self.printer.lookup_object("webhooks").register_endpoint("cfs_load/attend", self._attended_load.prepare)
            self.printer.lookup_object("webhooks").register_endpoint("cfs_load/run_cycle", self._attended_load.run_cycle)
            self.printer.lookup_object("webhooks").register_endpoint("cfs_load/witness", self._attended_load.witness)
        self.printer.register_event_handler("klippy:connect", self.handle_connect)
        if cancel_macro:
            self.printer.register_event_handler("klippy:ready", self._bind_fluidd_cancel)
        self.printer.register_event_handler("klippy:disconnect", self.stop)
        self.printer.register_event_handler("klippy:shutdown", self.stop)
        self.printer.register_event_handler("gcode:request_restart", self.stop)

    @property
    def ttg_map(self):
        return self.gate_maps.ttg_map

    @property
    def selection(self):
        if self.native:
            return self.native.selection(self._selection)
        if (self._fluidd is not None and self._slot3_trial.state == "complete"
                and not self._fluidd.path_unchanged()):
            return Selection(Path.UNKNOWN)
        return self._selection

    def _attach_motion(self, driver, mechanism, calibration, *, xy_speed=None, z_speed=None):
        """Bind an independently supplied motion backend. No config or G-code enables it."""
        if self.hardware is not None:
            raise CfsError(MOTION_LOCKED)
        if self._motion is not None or self.cfs.state != "unread" or self.cfs.transport is not None:
            raise CfsError("CFS motion backend requires a fresh controller with exclusive bus ownership")
        execute = None
        layout = self.toolhead_config
        if layout.cut_position is not None or layout.purge_position is not None:
            execute = layout.bind_actions(self.printer.lookup_object("toolhead"), driver.session.clock.now,
                                          mechanism.execute, xy_speed=xy_speed, z_speed=z_speed)
        unit = ExternalCfsUnit(driver, mechanism, self, calibration, execute_action=execute)
        self._bind_motion(unit)
        return unit

    def _bind_motion(self, unit):
        if self.panel:
            self.panel.clear()
        self._motion = unit
        self._filament_commands = ExternalFilamentCommands(self._motion)
        self.external_cfs_toolchange = ExternalToolChange(self._motion)

    def _connect_hardware_motion(self, profile, calibration, evidence, *, xy_speed, z_speed, purge):
        """Host-only operating handoff. It never runs during config loading or restart."""
        self._require_slot3_host_idle()
        if self.native or self._slot3_trial.state != "unavailable":
            raise CfsError("Normal CFS motion needs a fresh controller without a supervised permit")
        unit = self.hardware.motion_unit(profile, calibration, evidence, xy_speed=xy_speed,
                                         z_speed=z_speed, purge=purge)
        self._bind_motion(unit)
        try:
            self.hardware.reconcile_motion(unit, evidence)
        except BaseException as error:
            self.pause_unknown(str(error))
            raise
        return unit

    def commit(self, selection, *, keep_snapshot=False):
        if self.panel and not keep_snapshot:
            self.panel.clear()
        self._selection = selection

    def change_tool(self, gcmd):
        self.external_cfs_toolchange.run(gcmd)

    def translate_filament(self, gcmd):
        if self._pending_filament is not None:
            # Consume the one exact dispatch before touching the reactor. Nested
            # commands, including the same line during a wait, stay locked.
            line, commands = self._pending_filament
            self._pending_filament = None
            if gcmd.get_commandline() != line:
                self.reject_motion(gcmd)
            try:
                return commands.run(gcmd)
            except (OSError, ImportError) as error:
                raise gcmd.error(str(error)) from error
        if self.command_help(gcmd):
            return
        if (self._fluidd is not None and gcmd.get_command() in ("MMU_LOAD", "MMU_UNLOAD")
                and self._slot3_trial.state == "running"):
            return self.fluidd_button(gcmd)
        if self.native and gcmd.get_command() == "MMU_RECOVER" and set(gcmd.get_command_parameters()) != {"LOADED"}:
            return self.panel.command(gcmd)
        if self._filament_commands is None:
            if self.panel and gcmd.get_command() == "MMU_RECOVER":
                return self.panel.command(gcmd)
            if (self.panel and gcmd.get_command() in ("MMU_LOAD", "MMU_UNLOAD")
                    and not gcmd.get_command_parameters()):
                raise gcmd.error("CFS motion locked. Select gate 2 and wait for a verified slot 3 session.")
            self.reject_motion(gcmd)
        self._filament_commands.run(gcmd)

    def _fluidd_output(self, message):
        # Both clients share one printer-wide dialog. Another macro can
        # replace a prompt without sending an explicit end.
        line = message.strip()
        if (line == "// action:prompt_end" or
                (line.startswith("// action:prompt_begin") and not self.panel.opening)):
            self.panel.other_dialog = line != "// action:prompt_end"
            if self.native:
                self.native.empty_prompt = False
                if self.native.cold:
                    self.native.cold.ticket = None
            if self._fluidd is not None:
                self._fluidd.dismiss()

    def fluidd_button(self, gcmd):
        if self._fluidd is None or self._slot3_trial.state != "running":
            self.reject_motion(gcmd)
        try:
            self._fluidd.button(gcmd)
        except CfsError as error:
            raise gcmd.error(str(error)) from error

    def _dispatch_cycle_command(self, line, unit):
        trial = self._slot3_trial
        if (trial is None or trial.state != "running" or trial._operation not in MMU_STEPS + FLUIDD_STEPS
                or (trial._operation in FLUIDD_STEPS and line != self._fluidd.line)
                or (trial._operation == "AFTER_ARRIVAL" and line != "MMU_LOAD TOOL=2 RESTORE=0")
                or self._motion is not None or self._pending_filament is not None):
            raise CfsError(MOTION_LOCKED)
        trial._check_deadline()
        self._pending_filament = line, ExternalFilamentCommands(unit)
        try:
            self.gcode.run_script_from_command(line)
            if self._pending_filament is not None:
                raise CfsError("Happy Hare did not dispatch the supervised command")
        finally:
            self._pending_filament = None

    def stop(self, *args):
        if self.print_job:
            self.print_job.shutdown()
        self._cancel_slot3_trial()
        self.cfs.stop(*args)
        if self._motion is not None:
            self._motion.disconnect()

    def log_to_file(self, message):
        logging.info("Happy Hare CFS: %s", message)

    def log_always(self, message, color=False):
        self.gcode.respond_info(message)

    def handle_connect(self):
        self.pause_resume = self.printer.lookup_object("pause_resume")
        if self.hardware is not None:
            self.hardware.connect_toolhead(self.printer)
        if self.native:
            self.native.watch_pause_requests()
        # Replace the pinned native boundaries before Ready. No saved handler
        # for RESUME or a user macro is reachable from this controller.
        for name, handler in zip(OVERRIDES, (
            self.pause, self.reject_motion, self.reject_motion,
            self.cancel, self.reject_motion, self.reject_motion,
        )):
            self.gcode.register_command(name, None)
            self.gcode.register_command(name, handler, desc=CANCEL_HELP if name == "CANCEL_PRINT" else (
                "Happy Hare CFS controlled print boundary" if self.native else MOTION_LOCKED))

    def _bind_fluidd_cancel(self):
        # Kalico applies rename_existing on connect, in include order. Once
        # every rename has run, neither spelling may reach raw pause_resume
        # or execute a template changed by RELOAD_GCODE_MACROS.
        for name in ("CANCEL_PRINT", CANCEL_ALIAS):
            self.gcode.register_command(name, None)
            self.gcode.register_command(name, self.cancel, desc=CANCEL_HELP)

    def pause_unknown(self, reason):
        if self.print_job:
            self.print_job.interrupt(reason)
        if self.native:
            self.native.invalidate()
        else:
            self.commit(Selection(Path.UNKNOWN))
        self.psm.set_read_only_print_state("pause_locked", reason)
        if self.hardware is not None and self._motion is not None:
            self._motion.driver.session.disconnect()
            try:
                self.hardware.close_motion()
            except OSError:
                logging.exception("CFS motion adapter failed to close")
        if self.pause_resume is not None:
            self.pause_resume.send_pause_command()
            self.pause_resume.is_paused = True

    def pause(self, gcmd):
        if self.print_job:
            self.print_job.interrupt("Print interrupted by PAUSE")
        self._cancel_slot3_trial()
        if self._motion is None:
            self.pause_unknown("CFS paused. Check the filament path." if self.native else MOTION_LOCKED)
        else:
            self._motion.disconnect()
        gcmd.respond_info("CFS paused. Automatic resume locked." if self.native else MOTION_LOCKED)

    def cancel(self, gcmd):
        if self.print_job:
            self.print_job.interrupt("Print cancelled", cancelled=True)
        self._cancel_slot3_trial()
        if self._motion is not None:
            self._motion.disconnect()
        self.pause_resume.cmd_CANCEL_PRINT(gcmd)
        self.psm.set_read_only_print_state("cancelled")

    def reject_motion(self, gcmd):
        if self.panel and gcmd.get_command() == "MMU_RESET":
            raise gcmd.error("Global reset unavailable. Use RESET=1 on MMU_GATE_MAP, MMU_TTG_MAP, "
                             "MMU_ENDLESS_SPOOL or MMU_STATS separately. Path and locks unchanged.")
        if self.native:
            if gcmd.get_command() in ("MMU_LED", "MMU_TEST_CONFIG"):
                raise gcmd.error("CFS does not support LED effects or runtime test settings. "
                                 "Use MMU_GATE_MAP to edit filament colours.")
            if gcmd.get_command() in ("MMU_MOTORS_OFF", "MMU_SYNC_GEAR_MOTOR", "MMU_CALIBRATE_GATES",
                                      "MMU_FORM_TIP", "MMU_SELECT_BYPASS"):
                raise gcmd.error("Unavailable on the stock CFS virtual selector. Use MMU_HELP for supported commands.")
            if gcmd.get_command() in ("MMU_PRELOAD", "MMU_EJECT"):
                raise gcmd.error("CFS slot preload and ejection are unavailable. Use MMU_CHECK_GATES to read the inlets.")
            if gcmd.get_command() in ("MMU_UNLOCK", "RESUME"):
                raise gcmd.error("CFS motion locked. Check MMU_STATUS DETAIL=1 and inspect the path before restart.")
            raise gcmd.error("Unsupported CFS operation or motion locked. Check MMU_STATUS.")
        raise gcmd.error(MOTION_LOCKED)

    def _cancel_slot3_trial(self):
        if self.native:
            if self.native.empty_prompt:
                self.native.empty_prompt = False
                self.gcode.respond_info("action:prompt_end")
            self.native.invalidate()
        elif self.panel:
            self.panel.clear()
        if self._slot3_trial is not None:
            self._rewind_operator.cancel()
            self._slot3_trial.cancel()

    def _offer_slot3_trial(self, operation, backend, *, deadline):
        """Host-only entry for a supervisor with independent hardware evidence."""
        if self.native:
            raise CfsError("Standalone trial permits are disabled in native mode")
        self._require_slot3_host_idle()
        self.panel.clear()
        return self._slot3_trial.offer(operation, backend, deadline)

    def _offer_hardware_slot3_trial(self, operation, profile, calibration, evidence, *, deadline,
                                    rewind=None, xy_speed=None, z_speed=None, operator_timeout=None):
        """Bind the qualified supervisor to this printer's configured hardware."""
        self._require_slot3_host_idle()
        if operator_timeout is not None:
            if operation != "REWIND" or rewind is None or not isfinite(operator_timeout) or operator_timeout <= 0:
                raise CfsError("Operator stop prompts require a qualified rewind and a finite wait")
            trial, clock = self._slot3_trial, self.hardware.clock

            def confirm_stop(stage):
                return self._rewind_operator.wait(
                    stage, min(deadline, clock.now() + operator_timeout),
                    lambda: trial.state == "running" and evidence.safe_to_continue() is True,
                )

            rewind = replace(rewind, confirm_drive_stopped=confirm_stop)
        backend = self.hardware.slot3_provider(self._slot3_trial, profile, calibration, evidence,
                                              rewind=rewind, xy_speed=xy_speed, z_speed=z_speed)
        return self._offer_slot3_trial(operation, backend, deadline=deadline)

    def _require_slot3_host_idle(self):
        if self.print_job:
            raise CfsError("FlowGuard owns the CFS print connection")
        if self.native and self.native.current:
            raise CfsError("A native CFS command owns the adapter")
        if self._slot3_trial is None or self.pause_resume is None or self.cfs.state == "stopped":
            raise CfsError("The slot 3 trial requires the connected Klippy CFS backend")
        if (self._motion is not None or self.cfs.transport is not None or self.cfs.state == "reading"
                or self._slot3_trial.busy or self._slot3_trial.transport_open):
            raise CfsError("A CFS operation already owns the serial adapter")
        virtual_sd = self.printer.lookup_object("virtual_sdcard", None)
        if virtual_sd is not None and (virtual_sd.current_file is not None or virtual_sd.is_active()):
            raise CfsError("The slot 3 trial requires an inactive virtual SD job")

    def run_slot3_trial(self, gcmd):
        if set(gcmd.get_command_parameters()) != {"OP", "PERMIT"}:
            raise gcmd.error(f"Use {SLOT3_COMMAND} OP={'|'.join(OPERATIONS)} PERMIT=<issued permit>")
        try:
            self._require_slot3_host_idle()
            op = gcmd.get("OP").upper()
            if op not in OPERATIONS:
                raise CfsError("Unsupported supervised trial command")
            self._slot3_trial.run(op, gcmd.get("PERMIT"))
        except (CfsError, OSError) as error:
            raise gcmd.error(str(error)) from error
        gcmd.respond_info("Supervised slot 3 trial complete. Normal MMU motion remains locked.")

    def check_rewind(self, gcmd):
        if gcmd.get_command_parameters():
            raise gcmd.error(f"{REWIND_CHECK} takes no parameters")
        try:
            self._require_slot3_host_idle()
            if self._fluidd is not None:
                raise CfsError("Use MMU_CHECK_GATES to recheck a supervised button result")
            self.panel.clear()
            arrival = self.cfs_inputs.get("toolhead_runout_pin")
            if arrival is None:
                raise CfsError("The rewind check needs the configured toolhead arrival switch")
            result = check_rewind_start(self.hardware, arrival)
        except (CfsError, OSError, ImportError) as error:
            raise gcmd.error(str(error)) from error
        result["permit"] = self._slot3_trial.state
        gcmd.respond_info("CFS rewind check " + json.dumps(result, sort_keys=True))

    def read(self, gcmd):
        if self.print_job:
            raise gcmd.error("FlowGuard owns the CFS print connection")
        trial = self._slot3_trial
        if self.native and (self.native.current or self.native.anchor or self.native.failed):
            raise gcmd.error("Use MMU_CHECK_GATES for native CFS diagnostics")
        if (self._motion is not None or self.cfs.transport is not None
                or (trial is not None and (trial.busy or trial.transport_open))):
            raise gcmd.error("A CFS motion backend owns the bus")
        if set(gcmd.get_command_parameters()) != {"MODE"}:
            raise gcmd.error("Use CFS_READ MODE=DISCOVER or CFS_READ MODE=PINNED")
        mode = gcmd.get("MODE").upper()
        virtual_sd = self.printer.lookup_object("virtual_sdcard", None)
        if virtual_sd is not None and (virtual_sd.current_file is not None or virtual_sd.is_active()):
            raise gcmd.error("Cancel the virtual SD job before attempting a CFS read")
        if self._fluidd is not None:
            raise gcmd.error("Use MMU_CHECK_GATES to recheck a supervised button result")
        if self.panel:
            self.panel.clear()
        initial_state = self.cfs.state
        try:
            result = self.cfs.run(mode)
        except CfsError as error:
            if initial_state == "unread" and self.cfs.state == "failed":
                self.pause_unknown(str(error))
            raise gcmd.error(str(error)) from error
        gcmd.respond_info(
            f"CFS address=1 identity={self.cfs.state} uid_hex={result.uid.hex()} "
            f"version_serial_hex={result.version_serial.hex()} "
            f"connection_mask=0x{result.connection_mask:02x}; serial closed; motion locked"
        )

    def locked(self):
        if self.native:
            return self.print_job is not None or self.selection.path == Path.UNKNOWN or not self.native.xyz_homed()
        return self._motion is None or self._motion.motion_locked

    def command_help(self, gcmd):
        name = gcmd.get_command()
        keys = set(gcmd.get_command_parameters())
        if name != "MMU_HELP" and "HELP" not in keys:
            return False
        if re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys):
            raise gcmd.error("Specify each help option only once")
        commands = dict(ui_reports.COMMAND_HELP)
        if self.panel:
            commands.update(GATE_COMMANDS)
        if name == "MMU_HELP":
            if keys - {"CMD", "ALL", "PARAMS"}:
                raise gcmd.error("Use MMU_HELP [CMD=MMU_name] [ALL=1] [PARAMS=1]")
            detail = gcmd.get_int("PARAMS", 0, minval=0, maxval=1)
            show_all = gcmd.get_int("ALL", 0, minval=0, maxval=1)
            name = gcmd.get("CMD", "").upper()
            if "CMD" in keys and not name:
                raise gcmd.error("Provide an MMU command name")
        else:
            if keys != {"HELP"} or gcmd.get("HELP") != "1":
                raise gcmd.error("Use HELP=1 on its own")
            detail = True
        if name and name not in commands:
            raise gcmd.error("Unsupported CFS command. Use MMU_HELP for available commands.")
        names = [name] if name else sorted(commands)
        lines = [("CFS motion locked" if self.locked() else "Native CFS commands ready")
                 + ". Tool numbers and gates start at 0."]
        for key in names:
            args = ui_reports.PARAMETERS.get(key, "") if name or detail or show_all else ""
            lines.append(f"{key} {args}  {commands[key]}")
        gcmd.respond_info("\n".join(lines))
        return True

    def report_status(self, gcmd):
        if self.command_help(gcmd):
            return
        keys = set(gcmd.get_command_parameters())
        if (keys - {"DETAIL", "SHOWCONFIG"}
                or re.split(r"[;#]", gcmd.get_commandline(), maxsplit=1)[0].count("=") != len(keys)):
            raise gcmd.error("Use MMU_STATUS [DETAIL=1] [SHOWCONFIG=1]")
        detail = gcmd.get_int("DETAIL", 0, minval=0, maxval=1)
        show_config = gcmd.get_int("SHOWCONFIG", 0, minval=0, maxval=1)
        locked = "CFS manual commands locked" if self.native else MOTION_LOCKED
        label = locked if self.locked() else "CFS manual commands ready"
        gcmd.respond_info(f"{label}; link={self.cfs.state}; "
                          f"print_state={self.psm.print_state}; tool_to_gate_map={self.ttg_map}")
        if show_config:
            gcmd.respond_info(ui_reports.configuration(self))
        if self.panel and self._motion is None:
            if detail:
                status = self.get_status(self.reactor.monotonic())
                gcmd.respond_info(f"Selector tool={status['tool']} gate={status['gate']}, "
                                  f"confirmed tool={status['cfs_confirmed_tool']} gate={status['cfs_confirmed_gate']}, "
                                  f"filament={status['filament']}. -1 means unknown.")
                gcmd.respond_info(ui_reports.mapping(self, True))
                gcmd.respond_info(ui_reports.gates(self, status, True))
            gcmd.respond_info(self.flowguard.describe())
            if self.print_enabled:
                if self.panel.print_map_blocked:
                    gcmd.respond_info("Print blocked by an incomplete or changed tool map. "
                                      "Resubmit the unchanged map or unload and save the new mapping.")
                result = self.print_job.status() if self.print_job else self.print_result
                gcmd.respond_info(f"CFS SD {result['phase']}, samples={result.get('samples', 0)}, "
                                  f"idle_verified={result.get('idle_verified', False)}")
            gcmd.respond_info(self.panel.route())
            if self.native and self.native.cold:
                cold = self.native.cold
                gcmd.respond_info(f"Slot {cold.gate+1} cold rewind step {cold.stage}. "
                                  "Leave the path untouched. Open MMU_UNLOAD for the supervised prompt.")
            gcmd.respond_info(self.panel.describe(self.reactor.monotonic()))

    def get_status(self, eventtime):
        selection = self.selection
        panel = self.panel.status(eventtime) if self.panel else {}
        # A subscription can arrive before klippy:connect attaches a reused switch.
        sensor = self.cfs_inputs.get("toolhead_runout_pin")
        progress = native_progress(self.native, sensor) if self.native and sensor is not None else Progress()
        paused = self.psm.is_mmu_paused()
        # Fluidd highlights mmu.gate. Keep the UI target out of selection,
        # which supplies the confirmed path for all physical operations.
        confirmed = TOOL_GATE_UNKNOWN if selection.gate is None else selection.gate
        confirmed_tool = TOOL_GATE_UNKNOWN if selection.tool is None else selection.tool
        gate = confirmed if selection.gate is not None else panel.get("cfs_selected_gate", TOOL_GATE_UNKNOWN)
        tool = confirmed_tool
        if self.native and (self.native.current or progress.position):
            gate = panel["cfs_sensor_gate"]
        elif self.native and not self.native.failed and selection.path == Path.UNKNOWN:
            # Fluidd and Happy Hare KlipperScreen show the logical selector
            # separately from filament_pos. Never infer a tool from a switch.
            choice = self.panel.target_tool
            if choice is not None and self.ttg_map[choice] == gate:
                tool = choice
        locked = self.locked()
        normal_serial_open = self.hardware is not None and self.hardware.motion_transport is not None
        label, position = {
            Path.UNKNOWN: ("Unknown", FILAMENT_POS_UNKNOWN),
            Path.EMPTY: ("Unloaded", FILAMENT_POS_UNLOADED),
            Path.LOADED: ("Loaded", FILAMENT_POS_LOADED),
        }[selection.path]
        # Intermediate markers can describe an Unknown path, never promote it.
        if selection.path == Path.UNKNOWN and progress.position:
            position = {"start": FILAMENT_POS_START_BOWDEN, "bowden": FILAMENT_POS_IN_BOWDEN,
                        "toolhead": FILAMENT_POS_HOMED_TS, "extruder": FILAMENT_POS_IN_EXTRUDER}[progress.position]
        return {
            **self.gate_maps.get_status(eventtime),
            **panel,
            **self.flowguard.status(),
            # Kalico fixes the keys of an all-fields subscription on first read.
            **(self._fluidd.ui_status() if self._fluidd else {
                "action": "Idle" if self.panel and self._slot3_trial.state == "unavailable" else "Unknown",
                "cfs_fluidd": {"operation": None, "phase": "unavailable",
                               "message": "CFS motion locked" if locked else "Idle"},
            }),
            "enabled": self.is_enabled, "num_gates": self.num_gates,
            "print_state": self.psm.print_state, "reason_for_pause": self.psm.reason_for_pause,
            "tool": tool, "cfs_confirmed_tool": confirmed_tool,
            "gate": gate, "cfs_confirmed_gate": confirmed,
            "unit": 0, "last_tool": TOOL_GATE_UNKNOWN, "next_tool": TOOL_GATE_UNKNOWN,
            "last_toolchange": "No completed tool change since startup", "num_toolchanges": 0,
            "filament_position": progress.distance, "bowden_progress": progress.percent, "filament_direction": 0,
            "filament": label, "filament_pos": position,
            # This is the virtual MMU selector only. Printer homing remains
            # a separate hardware precondition for every native move.
            "is_homed": bool(self.native and not locked),
            "sync_drive": False, "is_locked": locked, "motion_locked": locked,
            "is_paused": paused,
            "cfs_hardware_backend": "klippy" if self.hardware is not None else "read_only",
            "cfs_environment": self.air.current(eventtime) if self.air else {},
            "cfs_sensor_levels": {name: switch.level for name, switch in self.cfs_inputs.items()},
            "cfs_read_state": self.cfs.state,
            "cfs_read_only": self.native is None,
            "cfs_print_enabled": self.print_enabled,
            "cfs_rewind": {k: v.copy() for k, v in self._attended.observations.items()} if self._attended else {},
            "cfs_load": (self.native.last if self.native and self.native.last else
                         self._fluidd or self._attended_load).status() if self._attended_load else {},
            **(self.native.status() if self.native else {}),
            "cfs_print": self.print_job.status() if self.print_job else self.print_result.copy(),
            **({"operation": "print", "action": "Printing"} if self.print_job else {}),
            **({"action": "Paused", "filament_direction": 0}
               if self.native and paused and self.native.current is None else {}),
            "cfs_slot3_trial": self._slot3_trial.state if self._slot3_trial is not None else "unavailable",
            "cfs_serial_open": bool(self.print_job and self.print_job.opened) or self.cfs.transport is not None or normal_serial_open or (
                self._slot3_trial is not None and self._slot3_trial.transport_open),
        }
