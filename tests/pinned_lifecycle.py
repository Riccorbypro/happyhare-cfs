# SPDX-License-Identifier: GPL-3.0-only
"""Run in Linux against a disposable Kalico checkout after installing the overlay."""

from configparser import RawConfigParser
from contextlib import nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
import termios
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from klippy import compat, configfile, gcode, reactor

compat.install()

from klippy.extras import gcode_macro, mmu_machine, pause_resume
from klippy.extras.cfs_happy_hare.driver import Command, Retract
from klippy.extras.cfs_happy_hare.fluidd_cycle import prior_path
from klippy.extras.cfs_happy_hare.klippy_backend import KlippyHardwareBackend, KlippyToolhead
from klippy.extras.cfs_happy_hare.mmu_cycle import LOAD, UNLOAD, prior_wheel
from klippy.extras.cfs_happy_hare.read_first import ReactorClock, ReadFirstCfs
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, FrameParser
from klippy.extras.cfs_happy_hare.slot3_rewind import RewindQualification
from klippy.extras.cfs_happy_hare.slot3_trial import QualifiedSlot3Backend
from klippy.extras.cfs_happy_hare.unit import Action, Extrusion
from sim import CALIBRATION, PROFILE, Rig, SimTransport
from test_arrival_recovery import arrival_record
from test_gate_snapshot import AIR_READ, AIR_REPLY, GatePort, REQUESTS as GATE_REQUESTS, RFID_READS, TAG
from test_mmu_cycle import history
from test_partial_grip import draw_record, partial_grip_record
from test_warmup_recovery import (
    arrival_handoff_stop, history as warmup_history, neutral_macro_stop, partial_arrival_draw,
    released_warmup_record, restart_readings,
    stopped_after_48, stopped_arrival_refill, stopped_neutral_draw, stopped_refill, visible_purge_records,
)
from klippy.extras.cfs_happy_hare import warmup_recovery
from pinned_print import PrintCases
from test_read_first import Clock, Endpoint, REPLIES, TX, UID, VERSION


EXAMPLE = Path(__file__).resolve().parents[1] / "config/mmu.cfg"
CANCEL_SECTION = "gcode_macro CANCEL_PRINT"


class Webhooks:
    def __init__(self):
        self.endpoints = self._endpoints = {}
        self.closed = False

    def is_closed(self):
        return self.closed

    def register_endpoint(self, name, callback):
        self.endpoints[name] = callback

    def request(self, name, **params):
        responses = []
        self.endpoints[name](SimpleNamespace(get_str=params.get, send=responses.append,
                                             get_client_connection=lambda: self))
        response, = responses
        return response


class VirtualSd:
    def __init__(self):
        self.current_file = None
        self.calls = []

    def is_active(self):
        return self.current_file == "printing"

    def do_pause(self):
        self.calls.append("pause")
        self.current_file = "paused"

    def do_cancel(self):
        self.calls.append("cancel")
        self.current_file = None


class MotionPort:
    def __init__(self, respond):
        self.respond = respond
        self.parser = FrameParser()
        self.pending = b""
        self.opened = []
        self.closed = 0
        self.frames = []

    def open(self, path):
        self.opened.append(path)
        return self

    def read(self, length):
        data, self.pending = self.pending[:length], self.pending[length:]
        return data

    def write(self, data):
        frame, = self.parser.feed(data)
        self.frames.append(frame)
        reply = self.respond(frame)
        self.pending = reply.encode() if reply is not None else b""
        return len(data)

    def close(self):
        self.closed += 1


class FixturePrinter:
    config_error = configfile.error
    command_error = gcode.CommandError

    def __init__(self, *, pinned=False, extra_config="", unit_options="", ttg_map=(2, 0, 3, 1),
                 cancel_macro="before"):
        self.handlers = {}
        self.clock = Clock()
        self.clock.mutex = nullcontext
        self.vsd = VirtualSd()
        self.webhooks = Webhooks()
        self.exit_requested = None
        self.buttons = {}
        toolhead = SimpleNamespace(
            get_last_move_time=lambda: 0.0, dwell=lambda _delay: None, wait_moves=lambda: None,
        )
        self.objects = {"virtual_sdcard": self.vsd, "webhooks": self.webhooks, "toolhead": toolhead}
        self.gcode = self.objects["gcode"] = gcode.GCodeDispatch(self)
        self.output = []
        self.gcode.register_output_handler(self.output.append)

        parser = RawConfigParser()
        parser.read(EXAMPLE, encoding="utf-8")
        for section in parser.sections():
            if section.startswith("include "):
                parser.read(EXAMPLE.with_name(section[8:]), encoding="utf-8")
                parser.remove_section(section)
        parser.set("mmu_unit cfs", "serial", "/dev/fixture-never-opened")
        parser.set("mmu_parameters", "default_ttg_map", ", ".join(map(str, ttg_map)))
        if pinned:
            parser.set("mmu_unit cfs", "identity_mode", "pinned")
            parser.set("mmu_unit cfs", "expected_uid_hex", UID.hex())
            parser.set("mmu_unit cfs", "expected_version_serial_hex", VERSION.hex())
        parser.read_string("[mmu_unit cfs]\n" + unit_options + "\n[pause_resume]\n")
        if cancel_macro is None:
            parser.remove_section(CANCEL_SECTION)
        if extra_config:
            parser.read_string(extra_config)
        config = configfile.ConfigWrapper(self, parser, {}, "mmu_machine")
        # Native Klippy pause module first. Register handlers that would expose
        # any unexpected position save, restore, sync, print launch or motion.
        self.pause = self.objects["pause_resume"] = pause_resume.load_config(config.getsection("pause_resume"))
        for name in ("SAVE_GCODE_STATE", "RESTORE_GCODE_STATE", "G1", "M24", "SDCARD_PRINT_FILE"):
            self.gcode.register_command(name, self.unexpected_motion)

        def load_cancel():
            self.objects["gcode_macro"] = gcode_macro.load_config(config)
            self.objects[CANCEL_SECTION] = gcode_macro.load_config_prefix(config.getsection(CANCEL_SECTION))

        if cancel_macro == "before":
            load_cancel()
        self.machine = self.objects["mmu_machine"] = mmu_machine.load_config(config)
        if cancel_macro == "after":
            load_cancel()
        if "gcode_macro" not in self.objects:
            self.objects["gcode_macro"] = gcode_macro.load_config(config)
        for section in config.get_prefix_sections("gcode_macro MMU__"):
            self.objects[section.get_name()] = gcode_macro.load_config_prefix(section)
        self.mmu = self.lookup_object("mmu")
        self.endpoint = Endpoint(self.clock)
        self.mmu.cfs.opener = self.endpoint.open
        self.run = self.gcode.run_script_from_command

    def get_start_args(self):
        return {}

    def add_object(self, name, obj):
        self.objects[name] = obj

    def lookup_object(self, name, *default):
        return self.objects[name] if not default else self.objects.get(name, default[0])

    def get_reactor(self):
        return self.clock

    def load_object(self, _config, name):
        if name == "gcode_macro":
            return self.objects[name]
        if name != "buttons":
            raise AssertionError(name)
        return SimpleNamespace(register_buttons=lambda pins, callback: self.buttons.update({tuple(pins): callback}))

    def register_event_handler(self, name, callback):
        self.handlers.setdefault(name, []).append(callback)

    def send_event(self, name, *args):
        for callback in self.handlers.get(name, []):
            callback(*args)

    def ready(self):
        self.send_event("klippy:connect")
        self.send_event("klippy:ready")

    def invoke_shutdown(self, reason):
        raise AssertionError(reason)

    def request_exit(self, reason):
        self.exit_requested = reason

    def unexpected_motion(self, gcmd):
        raise AssertionError(f"Unexpected fallback to {gcmd.get_command()}")


class FluiddGateTests(unittest.TestCase):
    """Dispatch the same extended G-code that Fluidd sends to Kalico."""

    edit = ("""MMU_GATE_MAP MAP="{2: {'status':1,'spool_id':-1,'material':'PETG',"""
            """'color':'ffa500ff','name':'Orange Fillamentum PETG','temp':260,'speed_override':100}}" QUIET=1""")

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.profiles = root / "cfs-gate-profiles.json"
        self.enterContext(patch.object(FixturePrinter, "get_start_args",
                                       return_value={"config_file": str(root / "printer.cfg")}))
        self.start()

    def start(self, options=""):
        self.p = FixturePrinter(pinned=True, unit_options="hardware_backend: klippy\nsafe_z: 40\n"+options)
        self.callbacks = []
        self.p.clock.register_callback = lambda cb, when=None: self.callbacks.append((cb, when))
        self.p.ready()
        self.assertEqual(self.p.endpoint.opened, 0)
        self.assertEqual(self.status()["gate_status"], [-1]*4)
        self.assertEqual(self.status()["cfs_gates"], {})
        self.assertEqual(self.status()["cfs_slot3_trial"], "unavailable")
        self.assertTrue(self.status()["motion_locked"])

    def status(self):
        return self.p.mmu.get_status(self.p.clock.now())

    def port(self, inlet=9, hub=4, final_hub=None):
        def mask(value):
            return Frame(1, 0, 8, bytes([value])).encode()

        replies = [*REPLIES[:2], mask(inlet), mask(hub), Frame(1, 0, 5, bytes([1])).encode(),
                   Frame(1, 0, 14, bytes.fromhex("c1480000")).encode(),
                   mask(inlet), mask(hub if final_hub is None else final_hub)]
        port = GatePort(self.p.clock, replies)
        self.p.mmu.cfs.opener = port.open
        return port

    def test_rfid_cached_colour_is_advisory_and_expires(self):
        self.start("environment_sensor: CFS\n")
        self.p.run(self.edit)
        saved = self.profiles.read_bytes()
        self.p.run("MMU_SELECT GATE=2")
        before = self.status()
        port = self.port(inlet=15, hub=4)
        port.requests = GATE_REQUESTS + (RFID_READS[0], *GATE_REQUESTS[-2:])
        port.replies.extend([Frame(1, 0, 2, b"A:" + TAG + b";").encode(), *port.replies[-2:]])
        self.p.run("MMU_NFC")
        self.assertIn("No recent", self.p.output[-1])
        self.assertEqual(port.opened, 0)
        self.p.run("MMU_NFC GATE=0")
        after = self.status()
        for field in ("tool", "gate", "cfs_selected_gate", "cfs_confirmed_gate", "filament", "motion_locked",
                      "gate_color", "gate_material", "gate_temperature", "gate_spool_id", "cfs_environment"):
            self.assertEqual(before[field], after[field], field)
        self.assertEqual(after["cfs_gates"]["rfid"],
                         dict(gate=0, state="cached", color="E7A18E", material_code="01001"))
        self.assertIsNone(after["cfs_loaded_slot"])
        after["cfs_gates"]["rfid"]["color"] = "FFFFFF"
        for report in ("MMU_NFC", "MMU_NFC DETAILS=1", "MMU_STATUS"):
            self.p.run(report)
            self.assertIn("slot 1 (gate 0) cached colour #E7A18E", self.p.output[-1])
        self.assertNotIn("918273", str(self.p.output) + str(self.status()))
        self.assertEqual(self.profiles.read_bytes(), saved)
        self.p.clock.time += 121.
        self.p.run("MMU_NFC")
        self.assertIn("No recent", self.p.output[-1])
        self.assertEqual(self.status()["cfs_gates"], {})
        self.assertEqual((port.opened, port.closed, port.writes), (1, 1, list(port.requests)))

    def test_rfid_no_scan_no_guess_and_no_default_gate(self):
        port = self.port()
        for line in ("MMU_NFC_SCAN GATE=0", "MMU_NFC GATE=4", "MMU_NFC GATE=-1", "MMU_NFC ALL=1",
                     "MMU_NFC GATE=0 SPIN=1", "MMU_NFC GATE=0 APPLY=1", "MMU_NFC GATE=0 GATE=2"):
            with self.subTest(line=line), self.assertRaises(gcode.CommandError):
                self.p.run(line)
        self.assertEqual(port.opened, 0)
        port.requests = GATE_REQUESTS + (RFID_READS[0], *GATE_REQUESTS[-2:])
        port.replies.extend([Frame(1, 0, 2, b"A:unknown;").encode(), *port.replies[-2:]])
        self.p.run("MMU_NFC GATE=0")
        self.assertIn("No cached colour", self.p.output[-1])
        self.assertEqual(self.status()["cfs_gates"]["rfid"], dict(gate=0, state="unknown"))
        self.assertEqual(port.writes, list(port.requests))
        self.assertTrue(self.status()["motion_locked"])
        self.assertFalse(self.profiles.exists())
        self.p.run("MMU_PAUSE")
        blocked = self.port()
        with self.assertRaises(gcode.CommandError):
            self.p.run("MMU_NFC GATE=0")
        self.assertEqual(blocked.opened, 0)

    def test_fluidd_air_sensor_is_opt_in_and_passive(self):
        obj = "temperature_sensor CFS"
        self.assertNotIn(obj, self.p.objects)
        self.start("environment_sensor: CFS\n")
        self.assertNotIn("temperature_sensor cfs_air", self.p.objects)
        self.assertEqual(self.p.machine.get_status(0)["unit_0"]["environment_sensor"], obj)
        sensor = self.p.objects[obj]
        missing = dict(temperature=None, humidity=None)
        self.assertEqual(sensor.get_status(0), missing)
        self.assertEqual(self.p.endpoint.opened, 0)
        port = self.port()
        port.requests = GATE_REQUESTS + (AIR_READ,)
        port.replies.append(AIR_REPLY)
        self.p.run("MMU_CHECK_GATE GATE=2")
        self.assertIn("26 °C, 28% RH", self.p.output[-1])
        now = self.p.clock.now()
        self.assertEqual(sensor.get_status(now), dict(temperature=26, humidity=28))
        self.assertNotIn("box_state", self.status()["cfs_gates"])
        self.assertEqual(self.status()["cfs_environment"]["captured_at"], now)
        self.p.run("MMU_SELECT GATE=2")
        self.p.run("MMU_STATUS")
        self.assertIn("26 °C, 28% RH", self.p.output[-1])
        self.assertEqual(sensor.get_status(now+120.), missing)
        self.assertEqual(sensor.get_status(now-1.), missing)
        self.assertEqual(port.writes, list(port.requests))
        self.assertTrue(self.status()["motion_locked"])
        self.assertFalse(self.status()["cfs_serial_open"])
        bad = self.port()
        bad.requests = port.requests
        bad.replies.append(Frame(1, 0x30, 10, b"\0\2\0\0").encode())
        with self.assertRaises(gcode.CommandError):
            self.p.run("MMU_CHECK_GATES")
        self.assertEqual(sensor.get_status(self.p.clock.now()), missing)
        self.assertEqual(self.status()["cfs_environment"], {})
        self.start("environment_sensor: CFS\n")
        self.assertEqual(self.p.objects[obj].get_status(0), missing)
        port = self.port()
        self.p.run("MMU_RECOVER")
        self.assertEqual(port.writes, list(GATE_REQUESTS))

    def test_gate_check_after_slot_one_removal_keeps_path_unknown(self):
        self.start("environment_sensor: CFS\n")
        port = self.port(inlet=14, hub=0)
        port.requests = GATE_REQUESTS + (AIR_READ, AIR_READ, *GATE_REQUESTS[-2:])
        port.replies.extend([Frame(1, 0x30, 10, b"\2\0\0\0").encode(), AIR_REPLY, *port.replies[-2:]])
        self.p.run("MMU_CHECK_GATES")
        status = self.status()
        self.assertEqual(status["gate_status"], [0, 1, 1, 1])
        self.assertEqual((status["filament"], status["tool"], status["gate"]), ("Unknown", -1, -1))
        self.assertTrue(status["motion_locked"])
        self.assertEqual(self.p.objects["temperature_sensor CFS"].get_status(self.p.clock.now()),
                         dict(temperature=26, humidity=28))
        self.assertEqual((port.closed, port.writes), (1, list(port.requests)))

    def test_fluidd_air_sensor_config_conflict_and_display_bounds(self):
        opts = "hardware_backend: klippy\nsafe_z: 40\nenvironment_sensor: cfs_air\n"
        for options, extra in (("environment_sensor: cfs_air\n", ""), (opts.replace("cfs_air", "extruder"), ""),
                               (opts, "[temperature_sensor cfs_air]\nsensor_type: temperature_host\n"),
                               (opts.replace("cfs_air", "CFS"), "[temperature_sensor cfs]\nsensor_type: temperature_host\n"),
                               (opts.replace("cfs_air", "CFS"), "[temperature_sensor CFS]\nsensor_type: temperature_host\n")):
            with self.assertRaises(configfile.error):
                FixturePrinter(pinned=True, unit_options=options, extra_config=extra)
        self.start("environment_sensor: cfs_air\n")
        sensor = self.p.mmu.air
        self.assertIs(self.p.objects["temperature_sensor cfs_air"], sensor)
        self.assertNotIn("temperature_sensor CFS", self.p.objects)
        self.assertEqual(self.p.machine.get_status(0)["unit_0"]["environment_sensor"], "temperature_sensor cfs_air")
        for data in ((0, 0, 0, 0), (255, 45, 0, 0), (20, 101, 0, 2), (23, 50, 0, 4), (28, 33)):
            sensor.observe(bytes(data), 1.)
            self.assertEqual(sensor.get_status(1.), dict(temperature=None, humidity=None))
        for temp, rh in ((26, 27), (0, 35), (29, 0), (22, 100)):
            sensor.observe(bytes([temp, rh, 2, 2]), 1.)
            self.assertEqual(sensor.get_status(1.), dict(temperature=temp, humidity=rh))
        self.p.send_event("klippy:disconnect")
        self.assertEqual(sensor.get_status(1.), dict(temperature=None, humidity=None))

    def test_fluidd_refresh_and_expiry_without_automatic_reads(self):
        for command, inlet, hub, expected in (
                ("MMU_CHECK_GATE", 9, 4, [1, 0, 1, 1]),
                ("MMU_CHECK_GATES", 2, 0, [0, 1, 0, 0])):
            with self.subTest(command=command):
                port = self.port(inlet, hub)
                self.p.run(command)
                status = self.status()
                self.assertEqual(status["gate_status"], expected)
                snapshot = status["cfs_gates"]
                self.assertEqual((snapshot["inlet_mask"], snapshot["hub_mask"], snapshot["buffer"],
                                  snapshot["wheel"]), (inlet, hub, 1, -12.5))
                self.assertEqual(snapshot["hub_gate"], 2 if hub else -1)
                self.assertEqual(snapshot["inlet_present"], [bool(inlet & (1 << i)) for i in range(4)])
                self.assertEqual((status["filament"], status["tool"], status["gate"]), ("Unknown", -1, -1))
                self.assertFalse(status["cfs_serial_open"])
                self.p.clock.time += 117.
                self.assertEqual(self.status()["gate_status"], expected)
                self.p.clock.time += 4.
                self.assertEqual(self.status()["cfs_gates"], {})
                self.assertEqual(self.status()["gate_status"], [-1]*4)
                self.assertEqual((port.opened, port.closed, port.writes), (1, 1, list(GATE_REQUESTS)))

    def test_fluidd_cached_mmu_reports_do_not_query_the_adapter(self):
        port = self.port(inlet=9, hub=4)
        self.p.run(self.edit)
        saved = self.profiles.read_bytes()
        self.p.run("MMU_SENSORS SENSOR=mmu_entry_0")
        self.assertIn("mmu_entry_0=unknown", self.p.output[-1])
        self.assertEqual(port.opened, 0)
        self.p.run("MMU_CHECK_GATES")
        before = self.status()
        self.p.output.clear()
        for line in ("MMU_SENSORS UNIT=0", "MMU_SENSORS UNIT=cfs SENSOR=cfs:mmu_shared_exit",
                     "MMU_GATE_MAP", "MMU_GATE_MAP DETAILS=1", "MMU_TTG_MAP", "MMU_TTG_MAP DETAIL=1",
                     "MMU_ENDLESS_SPOOL", "MMU_STATUS DETAIL=1 SHOWCONFIG=1"):
            self.p.run(line)
        output = "\n".join(self.p.output)
        for phrase in ("mmu_entry_0=triggered", "mmu_entry_2=open", "mmu_exit_2=triggered", "mmu_exit_3=open",
                       "mmu_shared_exit=triggered", "filament_compression=triggered", "filament_tension=open",
                       "T0 -> gate 2", "Gate 2 (slot 3) present, PETG", "Orange Fillamentum PETG",
                       "Automatic gate switching disabled", "safe_z=40", "confirmed tool=-1"):
            self.assertIn(phrase, output)
        for secret in (UID.hex(), VERSION.hex(), "/dev/fixture"):
            self.assertNotIn(secret, output)
        for bad in ("MMU_SENSORS SENSOR=mmu_entry_0 ENABLE=0", "MMU_SENSORS UNIT=1",
                    "MMU_SENSORS SENSOR=other:mmu_exit_2", "MMU_SENSORS SENSOR=mmu_exit_4",
                    "MMU_SENSORS SENSOR=toolhead", "MMU_SENSORS UNIT=1 UNIT=0", "MMU_GATE_MAP DETAILS=2",
                    "MMU_STATUS SHOWCONFIG=1 RESET=1", "MMU_TTG_MAP DETAIL=1 DETAIL=0"):
            with self.subTest(bad=bad), self.assertRaises(gcode.CommandError):
                self.p.run(bad)
        self.assertEqual(self.profiles.read_bytes(), saved)
        self.assertEqual(self.status(), before)
        self.p.clock.time += 121.
        self.p.run("MMU_SENSORS SENSOR=mmu_exit_2")
        self.assertIn("mmu_exit_2=unknown", self.p.output[-1])
        self.assertEqual((port.opened, port.closed, port.writes), (1, 1, list(GATE_REQUESTS)))

    def test_fluidd_sensor_channel_without_selection(self):
        # A strand may still occupy the hub after clearing the spool inlet.
        for command, hub, gate, entry, exit_level in (
            ("MMU_CHECK_GATES", 4, 2, False, True),
            ("MMU_CHECK_GATE GATE=0", 4, 0, True, False),
            ("MMU_CHECK_GATE ALL=1", 0, -1, None, None),
        ):
            port = self.port(inlet=9, hub=hub)
            self.p.run(command)
            status = self.status()
            sensors = status["sensors"]
            self.assertEqual(status["cfs_sensor_gate"], gate)
            self.assertEqual((status["gate"], status["cfs_selected_gate"], status["cfs_confirmed_gate"]), (-1,)*3)
            self.assertIs(sensors["mmu_pre_gate"], entry)
            self.assertIs(sensors["mmu_entry"], entry)
            self.assertIs(sensors["mmu_exit"], exit_level)
            self.assertIs(sensors["mmu_gate"], bool(hub))
            self.assertIs(sensors["mmu_shared_exit"], bool(hub))
            self.assertEqual((port.closed, port.writes), (1, list(GATE_REQUESTS)))

    def test_fluidd_bad_refresh_discards_stale_occupancy(self):
        self.port()
        self.p.run("MMU_CHECK_GATE")
        self.assertEqual(self.status()["gate_status"], [1, 0, 1, 1])
        port = self.port(final_hub=8)
        with self.assertRaises(gcode.CommandError):
            self.p.run("MMU_CHECK_GATES")
        self.assertEqual((port.closed, port.writes), (1, list(GATE_REQUESTS)))
        status = self.status()
        self.assertEqual((status["cfs_gates"], status["gate_status"]), ({}, [-1]*4))
        self.assertEqual(status["cfs_read_state"], "failed")
        self.assertTrue(status["motion_locked"])
        self.assertFalse(status["cfs_serial_open"])

    def test_fluidd_status_is_passive_and_pause_drops_preference(self):
        port = self.port()
        self.p.run("MMU_STATUS")
        self.assertEqual(port.opened, 0)
        self.p.run("MMU_SELECT GATE=2")
        self.p.run("MMU_CHECK_GATES")
        self.p.run("MMU_STATUS")
        self.assertIn("Hub: 3", self.p.output[-1])
        self.assertIn("Buffer: compression", self.p.output[-1])
        self.status()["cfs_gates"]["inlet_present"][0] = False
        self.assertTrue(self.status()["cfs_gates"]["inlet_present"][0])
        self.p.run("PAUSE")
        self.assertEqual(self.status()["cfs_selected_gate"], -1)
        self.assertEqual(self.status()["cfs_gates"], {})
        for command in ("MMU_CHECK_GATES", "MMU_SELECT GATE=2", self.edit, "MMU_LOAD", "MMU_UNLOCK"):
            with self.assertRaises(gcode.CommandError):
                self.p.run(command)
        self.assertEqual(port.opened, 1)
        self.assertFalse(self.profiles.exists())

    def test_fluidd_sd_job_and_unpinned_config_are_ineligible(self):
        commands = ("MMU_SELECT GATE=1", "MMU_CHECK_GATE", "MMU_CHECK_GATES", self.edit)
        self.p.vsd.current_file = "queued"
        unpinned = FixturePrinter()
        unpinned.ready()
        for printer in (self.p, unpinned):
            for command in commands:
                with self.assertRaises(gcode.CommandError):
                    printer.run(command)
            self.assertEqual(printer.endpoint.opened, 0)
        self.assertFalse(self.profiles.exists())

    def test_fluidd_selection_and_profile_persistence_are_not_motion(self):
        defaults = self.status()
        fields = ("gate_material", "gate_color", "gate_filament_name", "gate_temperature",
                  "gate_spool_id", "gate_speed_override")
        original = {key: list(defaults[key]) for key in fields}
        selected = self.p.mmu.selection
        self.p.run("MMU_SELECT GATE=2")
        self.p.run(self.edit)
        self.assertTrue(self.profiles.is_file())
        status = self.status()
        self.assertEqual((status["gate"], status["cfs_selected_gate"], status["tool"]), (2, 2, -1))
        self.assertEqual(status["cfs_confirmed_gate"], -1)
        self.assertEqual((status["filament"], status["gate_status"]), ("Unknown", [-1]*4))
        self.assertEqual(status["ttg_map"], [2, 0, 3, 1])
        self.assertEqual(self.p.mmu.selection, selected)
        self.assertEqual(status["gate_material"][2], "PETG")
        self.assertEqual(status["gate_color"][2], "ffa500ff")
        self.assertEqual(status["gate_filament_name"][2], "Orange Fillamentum PETG")
        self.assertEqual(status["gate_temperature"][2], 260)
        self.assertEqual(self.p.endpoint.opened, 0)
        self.p.run("RESTART")
        self.start()
        for key in fields:
            self.assertEqual(self.status()[key], status[key])
        self.assertEqual((self.status()["gate"], self.status()["tool"]), (-1, -1))
        self.assertEqual(self.status()["filament"], "Unknown")
        port = self.port()
        self.p.run("MMU_CHECK_GATES")
        self.p.run("MMU_SELECT GATE=2")
        self.assertEqual(self.status()["cfs_confirmed_gate"], -1)
        profiles = {i: dict(status=0, spool_id=-1, material="PLA", color="00ff00ff",
                            name=f"Green PLA {i}", temp=210+i, speed_override=100) for i in range(4)}
        self.p.run(f'MMU_GATE_MAP MAP="{profiles}" QUIET=1')
        self.assertEqual(self.status()["gate_filament_name"], [f"Green PLA {i}" for i in range(4)])
        self.assertEqual(self.status()["gate_temperature"], [210, 211, 212, 213])
        self.assertEqual(self.status()["gate_status"], [1, 0, 1, 1])
        saved = self.profiles.read_bytes()
        for bad in ("MMU_SELECT GATE=4", "MMU_SELECT TOOL=2", "MMU_CHECK_GATE GATE=4",
                    "MMU_CHECK_GATES LOAD=1", 'MMU_GATE_MAP MAP="invalid"',
                    'MMU_GATE_MAP MAP="{0: {\'name\': \'bad\'}, 4: {\'temp\': 210}}"'):
            with self.subTest(command=bad), self.assertRaises(gcode.CommandError):
                self.p.run(bad)
        self.assertEqual(self.profiles.read_bytes(), saved)
        self.assertEqual(self.status()["gate_filament_name"][0], "Green PLA 0")
        self.p.run("MMU_GATE_MAP RESET=1")
        reset = self.status()
        self.assertEqual({key: reset[key] for key in fields}, original)
        self.assertEqual((reset["gate"], reset["tool"], reset["filament"]), (2, -1, "Unknown"))
        self.assertEqual((reset["gate_status"], reset["ttg_map"]), ([1, 0, 1, 1], [2, 0, 3, 1]))
        self.assertEqual((port.opened, port.closed), (1, 1))
        self.p.run("RESTART")
        self.start()
        self.assertEqual({key: self.status()[key] for key in fields}, original)

    def test_fluidd_tool_editor_save_reject_reset_and_restart(self):
        dispatch = self.p.gcode.run_script
        save = ('MMU_SLICER_TOOL_MAP SKIP_AUTOMAP=0\nMMU_TTG_MAP MAP="0,2,2,1" QUIET=1\n'
                'MMU_ENDLESS_SPOOL GROUPS="1,1,0,0" QUIET=1')
        path = self.profiles.with_name("cfs-tool-map.json")
        dispatch("MMU_SELECT GATE=2")
        old = self.status()
        dispatch(save)
        status = self.status()
        self.assertEqual(old["ttg_map"], [2, 0, 3, 1])
        self.assertEqual(status["ttg_map"], [0, 2, 2, 1])
        self.assertEqual(status["endless_spool_groups"], [1, 1, 0, 0])
        self.assertFalse(status["endless_spool_enabled"] or status["endless_spool"])
        for key in ("endless_spool_enabled", "clog_detection_enabled"):
            self.assertIs(type(status[key]), int)
            self.assertEqual(status[key], 0)
        self.assertEqual((status["gate"], status["tool"], status["filament"]), (-1, -1, "Unknown"))
        saved = path.read_bytes()
        other = save.replace("0,2,2,1", "0,1,2,3").replace("AUTOMAP=0", "AUTOMAP=1")
        for line in (other.replace("1,1,0,0", "1,4,0,0"), other + " ENABLE=1", other.replace("0,1,2,3", "-1,0"),
                     other.splitlines()[2], "MMU_ENDLESS_SPOOL ENABLE=1", "MMU_TTG_MAP TOOL=0 GATE=2 AVAILABLE=1",
                     "MMU_TTG_MAP RESET=1 EXTRA=1", "SDCARD_PRINT_FILE FILENAME=test.gcode"):
            with self.subTest(line=line), self.assertRaises(gcode.CommandError):
                dispatch(line)
            self.assertEqual(path.read_bytes(), saved)
            self.assertEqual(self.status()["ttg_map"], [0, 2, 2, 1])
        dispatch(other.rsplit("\n", 1)[0])
        self.callbacks.pop()[0](self.p.clock.now())
        with self.assertRaises(gcode.CommandError):
            dispatch(other.splitlines()[2])
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.p.endpoint.opened, 0)
        self.start()
        self.assertEqual(self.status()["ttg_map"], [0, 2, 2, 1])
        self.assertEqual(self.status()["endless_spool_groups"], [1, 1, 0, 0])
        self.p.run(other)
        self.assertEqual(self.status()["ttg_map"], [0, 1, 2, 3])
        self.p.run("MMU_TTG_MAP RESET=1")
        self.assertEqual(self.status()["ttg_map"], old["ttg_map"])
        self.assertEqual(self.status()["endless_spool_groups"], [1, 1, 0, 0])
        self.assertEqual(self.p.endpoint.opened, 0)

    def test_fluidd_klipperscreen_split_edits_and_native_status(self):
        send = self.p.gcode.run_script
        unit = self.p.machine.get_status(0)["unit_0"]
        self.assertEqual(unit["selector_type"], "VirtualSelector")
        self.assertFalse(unit["can_crossload"])
        for field in ("last_tool", "next_tool", "filament_position", "filament_direction", "sensors",
                      "sync_feedback_state", "spoolman_support"):
            self.assertIn(field, self.status())
        self.assertEqual((self.status()["unit"], self.status()["action"]), (0, "Idle"))
        self.assertFalse(self.status()["is_homed"])
        send("MMU_TTG_MAP MAP=0,2,2,3 QUIET=1")
        send("MMU_ENDLESS_SPOOL GROUPS=0,0,2,2 QUIET=1 ENABLE=False")
        send("MMU_ENDLESS_SPOOL GROUPS=0,0,2,2 QUIET=1 ENABLE=0")
        self.assertEqual(self.status()["ttg_map"], [0, 2, 2, 3])
        self.assertEqual(self.status()["endless_spool_groups"], [0, 0, 2, 2])
        send("MMU_SELECT TOOL=1 QUIET=1")
        self.assertEqual((self.status()["gate"], self.status()["tool"]), (2, -1))
        send("MMU_SELECT GATE=1 QUIET=1")
        self.assertEqual(self.status()["gate"], 1)
        send(self.edit)
        edit = "MMU_GATE_MAP GATE=2 COLOR=orange MATERIAL=PETG AVAILABLE=1 SPOOLID=28 QUIET=1"
        send(edit)
        self.assertEqual(self.status()["gate_spool_id"][2], 28)
        self.assertEqual(self.status()["gate_color"][2], "ffa500")
        self.assertEqual(self.status()["gate_temperature"][2], 260)
        self.assertEqual(self.status()["gate_filament_name"][2], "Orange Fillamentum PETG")
        self.assertEqual(self.status()["gate_status"], [-1]*4)
        send("MMU_GATE_MAP GATE=1 COLOR= MATERIAL= AVAILABLE=-1 SPOOLID=-1 QUIET=1")
        for line in (edit.replace("orange", "madeup"), edit + " TEMP=330", edit.replace("AVAILABLE=1", "AVAILABLE=4"),
                     "MMU_ENDLESS_SPOOL GROUPS=1,1,1,1 QUIET=1 ENABLE=1", "MMU_SELECT_BYPASS",
                     "MMU_SELECT BYPASS=1 QUIET=1", "MMU_EJECT FORCE=1 GATE=2", "MMU_CHANGE_TOOL TOOL=2 QUIET=1"):
            with self.subTest(line=line), self.assertRaises(gcode.CommandError):
                send(line)
        self.assertEqual(self.p.endpoint.opened, 0)
        self.start()
        self.assertEqual(self.status()["ttg_map"], [0, 2, 2, 3])
        self.assertEqual(self.status()["gate_spool_id"][2], 28)
        self.assertFalse(self.status()["endless_spool_enabled"])
        self.p.run("MMU_TTG_MAP RESET=1 QUIET=1")
        self.p.run("MMU_ENDLESS_SPOOL RESET=1 QUIET=1")
        self.assertEqual(self.status()["ttg_map"], [2, 0, 3, 1])
        self.assertEqual(self.status()["endless_spool_groups"], list(range(4)))

    def test_binding_single_tool_remap_preserves_groups_and_sensor_authority(self):
        self.p.run("MMU_ENDLESS_SPOOL GROUPS=0,0,2,2 QUIET=1 ENABLE=0")
        self.p.run("MMU_TTG_MAP TOOL=0 GATE=1")
        self.p.run("MMU_REMAP_TTG GATE=2 TOOL=1 QUIET=1")
        self.start()
        self.assertEqual(self.status()["ttg_map"], [1, 2, 3, 1])
        self.assertEqual(self.status()["endless_spool_groups"], [0, 0, 2, 2])
        for line in ("MMU_REMAP_TTG TOOL=1 GATE=4", "MMU_TTG_MAP TOOL=2 TOOL=0 GATE=1",
                     "MMU_REMAP_TTG TOOL=0 GATE=1 AVAILABLE=0"):
            with self.assertRaises(gcode.CommandError):
                self.p.run(line)
        self.assertEqual(self.status()["ttg_map"], [1, 2, 3, 1])
        self.assertEqual(self.status()["gate_status"], [-1]*4)
        self.assertEqual(self.p.endpoint.opened, 0)
        self.p.run("MMU_REMAP_TTG RESET=1")
        self.assertEqual(self.status()["ttg_map"], [2, 0, 3, 1])

    def test_binding_fluidd_temperature_and_screen_check_unknown_gate(self):
        self.p.run(self.edit.replace("'temp':260", "'temp':'260'"))
        self.assertEqual(self.status()["gate_temperature"][2], 260)
        saved = self.profiles.read_bytes()
        with self.assertRaises(gcode.CommandError):
            self.p.run(self.edit.replace("'temp':260", "'temp':'261.5'"))
        port = self.port(hub=0)
        self.p.run("MMU_CHECK_GATE GATE=-1 QUIET=1")
        self.assertEqual((self.status()["gate"], self.status()["cfs_sensor_gate"]), (-1, -1))
        self.assertEqual(port.writes, list(GATE_REQUESTS))
        self.p.run("MMU__SELECT_TOOL TOOL=0")
        for bad in ("MMU_CHECK_GATE GATE=-1 QUIET=1", "MMU_RESET", "MMU_RESET CONFIRM=1"):
            with self.assertRaises(gcode.CommandError):
                self.p.run(bad)
        self.assertEqual(self.profiles.read_bytes(), saved)
        self.assertEqual(port.opened, 1)

    def test_fluidd_and_touchscreen_recovery_is_read_only(self):
        for bad in ("MMU_RECOVER TOOL=0 GATE=1", "MMU_RECOVER TOOL=0 GATE=2 LOADED=1",
                    "MMU_RECOVER TOOL=0 GATE=2 LOADED=0", "MMU_RECOVER GATE=2", "MMU_RESET"):
            with self.assertRaises(gcode.CommandError):
                self.p.run(bad)
        self.assertEqual(self.p.endpoint.opened, 0)
        self.p.run("MMU_SELECT GATE=2")
        for command in ("MMU_CHECK_GATE GATE=2 QUIET=1", "MMU_CHECK_GATE ALL=1 QUIET=1",
                        "MMU_CHECK_GATE GATE=2", "MMU_RECOVER", "MMU_RECOVER TOOL=0 GATE=2"):
            port = self.port()
            self.p.run(command)
            status = self.status()
            self.assertEqual((status["filament"], status["cfs_confirmed_gate"]), ("Unknown", -1))
            self.assertEqual(status["sync_feedback_state"], "compressed")
            for name in ("mmu_entry", "mmu_pre_gate", "filament_tension"):
                self.assertIs(status["sensors"][name], False)
            for name in ("mmu_exit", "mmu_shared_exit", "mmu_gate", "filament_compression"):
                self.assertIs(status["sensors"][name], True)
            self.assertEqual((port.closed, port.writes), (1, list(GATE_REQUESTS)))
        self.assertIn("Read-only recovery", self.p.output[-1])
        self.p.clock.time += 121.
        self.assertTrue(all(v is None for v in self.status()["sensors"].values()))
        self.assertIsNone(self.status()["sync_feedback_state"])
        self.p.run("MMU_STATS SHOWCOUNTS=1")
        self.assertIn("checks=5", self.p.output[-1])
        self.p.run("MMU_STATS RESET=1")
        self.assertEqual(self.status()["cfs_counts"]["checks"], 0)
        self.p.run("MMU_PAUSE FORCE_IN_PRINT=1")
        self.assertEqual(self.status()["print_state"], "pause_locked")
        for cmd in ("MMU_UNLOCK", "MMU_RECOVER", "RESUME", "MMU_STATS RESET=1"):
            with self.assertRaises(gcode.CommandError):
                self.p.run(cmd)
        self.p.run("MMU_STATS")
        self.assertTrue(self.status()["motion_locked"])

    def test_fluidd_and_touchscreen_use_native_mmu_only(self):
        handlers = self.p.gcode.gcode_handlers
        self.assertNotIn("CFS_PANEL", handlers)
        self.assertNotIn("CFS_CONTROLS", handlers)
        for cmd in ("MMU_SELECT", "MMU_CHECK_GATE", "MMU_RECOVER", "MMU_STATS", "MMU_LOAD", "MMU_UNLOAD"):
            self.assertIn(cmd, handlers)
        port = self.port()
        self.p.gcode.run_script("MMU_SELECT GATE=2 QUIET=1")
        self.p.gcode.run_script("MMU_CHECK_GATE ALL=1 QUIET=1")
        self.p.gcode.run_script("MMU_STATUS")
        self.p.gcode.run_script("MMU_STATS SHOWCOUNTS=1")
        self.assertEqual(self.status()["gate"], 2)
        self.assertTrue(any("Path unknown" in x for x in self.p.output))
        self.assertTrue(any("Hub: 3" in x for x in self.p.output))
        self.assertFalse(any("action:prompt_" in x for x in self.p.output))
        self.assertEqual((port.opened, port.closed, port.writes), (1, 1, list(GATE_REQUESTS)))
        self.assertTrue(self.status()["motion_locked"])

    def test_fluidd_snapshot_expiry_and_replacement(self):
        self.port()
        self.p.run("MMU_CHECK_GATES")
        self.p.clock.time = self.status()["cfs_gates"]["expires_at"]
        self.assertEqual(self.status()["cfs_gates"], {})
        self.port()
        self.p.run("MMU_CHECK_GATES")
        self.p.mmu.cfs.opener = self.p.endpoint.open
        self.p.run("CFS_READ MODE=PINNED")
        self.assertEqual(self.status()["cfs_gates"], {})

    def test_fluidd_commands_respect_bus_ownership_and_motion_lock(self):
        port = self.port()
        trial = self.p.mmu._slot3_trial
        commands = ("MMU_CHECK_GATE", "MMU_CHECK_GATES", "MMU_SELECT GATE=2", self.edit, "MMU_RECOVER",
                    "MMU_TTG_MAP RESET=1", "MMU_STATS RESET=1", "MMU_TTG_MAP TOOL=2 GATE=1",
                    "MMU_REMAP_TTG TOOL=2 GATE=1", "MMU_HOME", "MMU__CHECK_GATE", "MMU__SELECT_TOOL TOOL=2")
        guarded = (LOAD, UNLOAD, "T2", "MMU_CHANGE_TOOL TOOL=2",
                   "MMU_PRELOAD", "MMU_SYNC_GEAR_MOTOR", "MMU_RECOVER LOADED=1")
        for line in (*guarded, "CFS_SUPERVISED_TRIAL OP=ARRIVAL PERMIT=none"):
            with self.subTest(line=line), self.assertRaises(gcode.CommandError):
                self.p.run(line)
        self.assertEqual(trial.state, "unavailable")
        self.p.mmu._offer_slot3_trial("ARRIVAL", self.p.mmu._attended_load, deadline=self.p.clock.now()+60.)
        for state in ("offered", "running"):
            with patch.object(trial, "state", state), patch.object(trial, "busy", state == "running"):
                for line in (*commands, *guarded):
                    with self.subTest(state=state, line=line), self.assertRaises(gcode.CommandError):
                        self.p.run(line)
                self.assertEqual(trial.state, state)
        self.assertEqual((port.opened, port.writes), (0, []))
        self.assertFalse(self.profiles.exists())
        status = self.status()
        self.assertEqual((status["gate"], status["tool"], status["filament"]), (-1, -1, "Unknown"))
        self.assertEqual(status["ttg_map"], [2, 0, 3, 1])
        self.assertTrue(status["motion_locked"])


class NativeCommandTests(PrintCases, unittest.TestCase):
    """Real registered Kalico commands, synthetic printer and serial replies.

    Exercise a nonidentity mapping with an alias. The second PETG gate
    exists only inside this fixture. Neither the profile nor these travel
    and switch events establish qualification on a physical machine.
    """
    layout = ("hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\nsafe_y: 285\n"
              "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\n"
              "cut_start_position: 39, 290\ncut_position: 39, 302\npurge_position: 188, 303.5\n")
    profiles = "0=ASA-CF@270, 1=ABS@270, 2=PETG@260, 3=PLA@240"

    def setUp(self):
        self.setup_printer()

    def setup_printer(self, *, profiles=None, gates="0, 2", mapping=(2, 0, 3, 2), sd_root=None, air=False,
                      feed_options=""):
        options = self.layout + f"native_gates: {gates}\n" + feed_options
        if air:
            options += "environment_sensor: cfs_air\n"
        if profiles is not None:
            options += f"native_profiles: {profiles}\n"
        extra = ""
        if sd_root:
            extra = f"[virtual_sdcard]\npath: {sd_root}\n"
            options += "flowguard_print: True\n"
        self.p = p = FixturePrinter(pinned=True, ttg_map=mapping, unit_options=options, extra_config=extra)
        p.is_shutdown = lambda: False
        self.status = lambda: p.mmu.get_status(p.clock.now())
        self.run_code = p.run
        self.pos, self.moves, self.heat = [150., 150., 4., 66.5], [], []
        self.idle, self.hot = dict(state="Ready"), dict(target=0., temperature=30.)
        self.busy, self.fault = False, None
        self.box = box = Rig().box
        if air:
            box.air = (24, 47)
        box.uid, box.version = UID, VERSION
        box.inlet_mask, box.connected_mask, box.buffer_state, box.wheel_position = 5, 0, 0, -130.
        self.port = MotionPort(self.respond)
        p.mmu.hardware.opener = self.port.open
        self.geometry = dict(homed_axes="xyz", axis_minimum=(-2., -2., -10.), axis_maximum=(306.5, 306., 300.))
        for name, status in (("idle_timeout", self.idle), ("heater_bed", {"target": 0}),
                             ("print_stats", {"state": "standby"}), ("extruder", self.hot)):
            p.objects[name] = SimpleNamespace(get_status=lambda now, v=status: v)
        heater = SimpleNamespace(can_extrude=True, min_extrude_temp=170., max_temp=300., set_temp=self.temperature,
                                 get_temp=lambda now: (self.hot["temperature"], self.hot["target"]))
        p.objects["extruder"].get_heater = lambda: heater
        p.objects["toolhead"] = SimpleNamespace(
            get_status=lambda now: self.geometry, get_position=lambda: list(self.pos),
            manual_move=self.move, wait_moves=lambda: None, get_extruder=lambda: p.objects["extruder"],
            check_busy=lambda now: (len(self.moves), len(self.moves) + 1, not self.busy))
        from klippy.extras.gcode_move import GCodeMove
        self.coords = coords = GCodeMove.__new__(GCodeMove)
        coords.extrude_factor = .95
        coords.last_position, coords.base_position = self.pos, [0., 0., 0., 11.]
        coords.get_status = lambda now: dict(gcode_position=coords._get_gcode_position())
        p.objects["gcode_move"] = coords
        if sd_root:
            self._sd_objects()
        self.saved_e = coords._get_gcode_position()[3]
        p.ready()
        for role in ("toolhead_runout_pin", "cutter_pin"):
            p.mmu.cfs_inputs[role].observe(p.clock.now(), False)
        self.pc14 = lambda level: p.mmu.cfs_inputs["toolhead_runout_pin"].observe(p.clock.now(), level)
        self.expected_targets = (260,) * 4
        if profiles is None:
            p.mmu.gate_maps.gate_material = ["PETG"] * 4
            p.mmu.gate_maps.gate_temperature = [260] * 4
        else:
            # No saved labels. Exercise the actual HH default material and temperature.
            self.expected_targets = (270, 270, 260, 240)
            box.inlet_mask = 15
        self.actions = set()
        self.writes = []

    def temperature(self, value):
        self.heat.append(value)
        self.hot["target"] = value
        if value:
            self.check_target()
            self.hot["temperature"] = value

    def check_target(self):
        # Independent physical gate from the simulated hub, including the
        # outgoing gate during the cutter stroke and short gear release.
        self.assertIn(self.box.connected_mask, (1, 2, 4, 8))
        self.assertEqual(self.hot["target"], self.expected_targets[self.box.connected_mask.bit_length() - 1])

    def move(self, target, speed):
        state = self.status()
        self.assertTrue(state["motion_locked"])
        self.assertEqual(state["filament"], "Unknown")
        self.actions.add(state["action"])
        before = self.pos[3]
        for i, value in enumerate(target):
            if value is not None:
                self.pos[i] = value
        self.moves.append(tuple(self.pos))
        self.idle["state"] = "Printing"  # same Kalico script still owns the mutex
        x, y, z, e = self.pos
        self.assertGreaterEqual(z, 40.)
        if self.fault == "edge_on_z" and len(self.moves) == 1:
            self.pc14(True)
        if x == 39.:
            if y == 302.:
                self.check_target()
            self.p.mmu.cfs_inputs["cutter_pin"].observe(self.p.clock.now(), y == 302.)
        if e != before:
            self.assertEqual([x, y, z], [188., 303.5, 40.])
            self.check_target()
            if e < before:
                self.assertEqual((self.box.buffer_state, e-before), (2, -12.))
            elif self.box.print_enabled:
                count, remainder = divmod(e - self.start_e, 27.)
                self.box.wheel_position = self.start_wheel - 27. * count
                self.box.buffer_state = int(count > 0 and remainder <= 2.)
            elif self.fault != "no_grip":
                self.box.buffer_state = 0
            self.p.clock.time += abs(e-before) / speed

    def respond(self, frame):
        box = self.box
        reply = box.handle(frame)
        fn, data = frame.function, frame.data
        if fn == Command.BOX_STATE and (
                (self.fault == "mode_on_heat" and self.hot["target"]) or
                (self.fault == "mode_at_park" and self.moves)):
            return replace(reply, data=bytes((0, 0, 0, 2)))
        if fn in (Command.BOX_MODE, Command.RETRACT, Command.FEED):
            self.writes.append((fn, *data))
            self.assertEqual(self.pos[:3], [188., 303.5, 40.])
        if fn == Command.FEED:
            if data[1] == 4 and self.fault == "cancel_after_prepare":
                self.p.webhooks.endpoints["pause_resume/cancel"](None)
            if data[1] == 0:
                return replace(reply, data=b"\0")
            if data[1] == 5 and box.polls == 104:
                self.pc14(True)
            if data[1] == 6:
                box.buffer_state = 1
        if fn == Command.BOX_MODE and box.print_enabled:
            self.start_e, self.start_wheel = self.pos[3], box.wheel_position
        if fn == Command.RETRACT:
            if data[1] == 0:
                box.wheel_position += 12.
                box.buffer_state = 2
                if self.fault == "early_clear_start":
                    self.pc14(False)
            else:
                box.wheel_position += 1029.
                self.pc14(False)
                if self.fault == "lost_finish":
                    return None
                if self.fault == "inlet_change":
                    box.inlet_mask = 4
                if self.fault == "hub_stuck":
                    box.connected_mask = 4
        return reply

    def rejected(self, *lines):
        for line in lines:
            with self.subTest(line=line), self.assertRaises(self.p.gcode.error):
                self.run_code(line)

    def empty(self):
        self.run_code("MMU_RECOVER LOADED=0")
        self.assertEqual(self.status()["filament"], "Unloaded")
        self.assertEqual((self.writes, self.moves, self.heat), ([], [], []))

    def loaded(self):
        self.run_code("MMU_SELECT GATE=2")
        self.empty()
        self.run_code("MMU_LOAD")
        self.assertEqual((self.status()["filament"], self.status()["gate"]), ("Loaded", 2))

    def clean(self):
        self.assertEqual(self.hot["target"], 0.)
        self.assertAlmostEqual(self.coords._get_gcode_position()[3], self.saved_e)
        self.assertEqual(len(self.port.opened), self.port.closed)
        self.assertFalse(self.status()["cfs_serial_open"])
        self.assertFalse(self.box.print_enabled)
        self.assertEqual(self.status()["next_tool"], -1)

    def test_binding_query_commands_and_age_never_open_adapter(self):
        for line in ("MMU_HELP", "MMU_HELP PARAMS=1", "MMU_HELP ALL=1", "MMU_HELP CMD=mmu_load",
                     "MMU_CHECK_GATE HELP=1", "MMU_LOAD HELP=1", "MMU_UNLOAD HELP=1",
                     "MMU_SELECT HELP=1", "MMU_HOME HELP=1", "MMU_RECOVER HELP=1", "MMU_STATUS HELP=1",
                     "MMU_SLICER_TOOL_MAP DETAIL=1", "MMU_REMAP_TTG", "MMU__STATUS", "MMU_ENCODER"):
            self.run_code(line)
        messages = "\n".join(self.p.output)
        for required in ("MMU_LOAD [TOOL=n]", "MMU_CHECK_GATE [GATE=n", "Manual assignments",
                         "T3 -> gate 2", "No fresh encoder reading"):
            self.assertIn(required, messages)
        self.rejected("MMU_HELP CMD=MMU_EJECT", "MMU_LOAD HELP=1 TOOL=0", "MMU_ENCODER POS=0",
                      "MMU_ENCODER UNIT=1", "MMU_ENCODER VALUE=0", "MMU_REMAP_TTG RESET=1",
                      "MMU_SELECT HELP=1 HELP=1", "MMU_HOME UNIT=bad", "MMU_HOME FORCE=1",
                      "MMU_FORM_TIP", "MMU_CALIBRATE_GATES", "MMU_TEST_CONFIG QUIET=1", "MMU_LED ENABLE=1")
        self.assertEqual(self.port.frames, [])
        self.run_code("MMU__CHECK_GATE TOOLS=0,3")
        self.assertEqual(self.status()["cfs_sensor_gate"], 2)
        frames = list(self.port.frames)
        self.run_code("MMU_ENCODER UNIT=ALL QUIET=1")
        self.assertIn("CFS wheel", self.p.output[-1])
        self.p.clock.pause(self.p.clock.now()+121.)
        self.run_code("MMU_ENCODER")
        self.assertIn("No fresh encoder reading", self.p.output[-1])
        self.assertEqual(self.port.frames, frames)

    def test_binding_macro_argument_rejection_precedes_all_actions(self):
        with self.assertRaisesRegex(gcode.CommandError, "MMU__LOAD takes no arguments"):
            self.run_code("MMU__LOAD FORCE=1")
        for line in ("MMU__CHECK_GATE GATE=0 TOOL=2", "MMU__CHECK_GATE TOOL=0 TOOL=1",
                     "MMU__CHECK_GATE GATES=1,1", "MMU__CHECK_GATE TOOLS=0,4", "MMU__CHECK_GATE GATE=-1",
                     "MMU__HOME TOOL=4", "MMU__SELECT_TOOL", "MMU__SELECT_TOOL TOOL=2.2",
                     "MMU__RECOVER LOADED=0", "MMU__STATUS RESET=1", "MMU__LOAD SKIP_PURGE=1",
                     "MMU__UNLOAD SKIP_TIP=1", "MMU_CHECK_GATE GATE=-2 QUIET=1",
                     "MMU_CHECK_GATE GATE=-1", "MMU_CHECK_GATE GATE=0 TOOL=1", "MMU_CHECK_GATE GATES=0,0",
                     "MMU_CHECK_GATE TOOLS=0,,2", "MMU_CHECK_GATE TD1=1", "MMU_CHECK_GATE GATE=1 GATE=2"):
            self.rejected(line)
        self.assertEqual((self.port.frames, self.moves, self.heat), ([], [], []))
        for line, target in (("MMU__CHECK_GATE GATES=0,2", -1), ("MMU__CHECK_GATE TOOL=1", 0),
                             ("MMU__CHECK_GATE GATE=2", 2), ("MMU_CHECK_GATE TOOLS=0,1", -1)):
            before = len(self.port.opened)
            self.run_code(line)
            self.assertEqual(len(self.port.opened), before+1)
            self.assertEqual(self.status()["cfs_sensor_gate"], target)
        self.assertEqual((self.writes, self.moves, self.heat), ([], [], []))

    def test_binding_display_only_gate_and_occupied_virtual_home(self):
        self.setup_printer(gates="2", mapping=(0, 1, 2, 3))
        self.box.connected_mask = 1
        self.run_code("MMU__HOME TOOL=0")
        self.run_code("MMU__RECOVER")
        self.assertFalse(self.p.mmu.native.empty_prompt)
        self.assertEqual((self.status()["tool"], self.status()["gate"]), (0, 0))
        self.assertEqual((self.status()["filament"], self.status()["cfs_confirmed_gate"]), ("Unknown", -1))
        self.assertTrue(self.status()["motion_locked"])
        self.rejected("MMU__LOAD", "MMU__UNLOAD", "T0", "MMU_CHANGE_TOOL GATE=0")
        self.box.connected_mask = 0
        self.run_code("MMU_HOME UNIT=cfs SKIP_HOMED=1")
        self.assertTrue(self.p.mmu.native.empty_prompt)
        self.assertIsNone(self.p.mmu.native.empty_tool)
        self.empty()
        self.assertEqual((self.status()["tool"], self.status()["gate"]), (-1, -1))
        self.rejected("MMU__SELECT_TOOL TOOL=0", "MMU_LOAD TOOL=0", "MMU__LOAD", "T0")
        self.assertEqual((self.writes, self.moves, self.heat), ([], [], []))

    def test_binding_macro_cycle_uses_normal_native_guards(self):
        self.run_code("MMU__SELECT_TOOL TOOL=3")
        self.run_code("MMU__HOME")
        self.assertTrue(self.p.mmu.native.empty_prompt)
        self.rejected("MMU__LOAD")
        self.empty()
        reads = len(self.port.opened)
        self.run_code("MMU_HOME UNIT=ALL SKIP_HOMED=1")
        self.assertEqual(len(self.port.opened), reads)
        self.run_code("MMU__LOAD")
        self.assertEqual((self.status()["filament"], self.status()["tool"]), ("Loaded", 3))
        self.rejected("MMU__HOME TOOL=1", "MMU__LOAD", "MMU_TTG_MAP TOOL=3 GATE=0", "MMU_REMAP_TTG RESET=1")
        self.run_code("MMU__UNLOAD")
        self.assertEqual(self.status()["filament"], "Unloaded")
        self.assertEqual((self.status()["cfs_counts"]["loads"], self.status()["cfs_counts"]["unloads"]), (1, 1))
        self.clean()

    def test_native_complete_cycle_and_cross_gate_dispatch(self):
        self.assertEqual((self.status()["filament"], self.port.frames), ("Unknown", []))
        self.rejected("MMU_LOAD", "MMU_UNLOAD", "T0", "MMU_RECOVER LOADED=1", "MMU_SELECT GATE=1")
        self.loaded()
        self.clean()
        count = len(self.writes)
        self.run_code("T3")  # same gate, a logical alias only
        self.assertEqual((self.status()["tool"], len(self.writes)), (3, count))
        self.run_code("MMU_CHANGE_TOOL GATE=0 QUIET=1")
        self.assertEqual((self.status()["tool"], self.status()["gate"], self.status()["last_tool"]), (1, 0, 3))
        self.assertEqual([w for w in self.writes[count:] if w[0] != Command.FEED or w[2] != 5],
                         [(4, 0, 1), (17, 4, 0), (17, 4, 1), (16, 1, 0, 0), (16, 1, 4, 0),
                          (16, 1, 6, 0), (4, 1, 0), (4, 0, 1)])
        self.run_code("MMU_UNLOAD")
        self.assertEqual(self.status()["filament"], "Unloaded")
        self.assertEqual(self.pos[:3], [188., 285., 40.])
        self.run_code("MMU_SELECT TOOL=3 QUIET=1")
        self.run_code("MMU_LOAD")
        self.assertEqual((self.status()["tool"], self.status()["gate"]), (3, 2))
        self.assertTrue({"Cutting Tip", "Unloading", "Loading", "Purging"} <= self.actions)
        self.assertEqual((self.status()["cfs_counts"]["loads"], self.status()["cfs_counts"]["unloads"]), (3, 2))
        self.assertEqual(self.status()["cfs_gates"]["hub_gate"], 2)
        self.run_code("MMU_CHECK_GATE ALL=1 QUIET=1")
        self.assertEqual(self.status()["cfs_gates"]["hub_gate"], 2)
        self.clean()

    def test_native_recover_without_gate_and_real_T_parser(self):
        self.empty()
        self.rejected("MMU_LOAD", "T2", "T0 E50", "MMU_CHANGE_TOOL TOOL=0 SKIP_PURGE=1",
                      "MMU_LOAD TOOL=1 TOOL=0", "MMU_LOAD TOOL=0 RESTORE=1")
        self.assertFalse(self.moves)
        self.p.gcode.run_script("T0")
        self.assertEqual(self.status()["filament"], "Loaded")
        self.clean()

    def _fluidd_preprint(self):
        self._prepare_sd(length=6)
        callbacks = []
        self.p.clock.register_callback = callbacks.append
        groups = ",".join(map(str, self.status()["endless_spool_groups"]))
        lines = ("MMU_SLICER_TOOL_MAP SKIP_AUTOMAP=0", 'MMU_TTG_MAP MAP="2,0,3,2" QUIET=1',
                 f'MMU_ENDLESS_SPOOL GROUPS="{groups}" QUIET=1')
        return lines, callbacks

    def test_sd_flowguard_fluidd_loaded_map(self):
        lines, callbacks = self._fluidd_preprint()
        host = self.p.mmu
        anchor, source, selection = host.native.anchor, host.native.print_source, host.selection
        for skip in ("0", "1"):
            self.p.gcode.run_script("\n".join(lines).replace("AUTOMAP=0", "AUTOMAP="+skip))
            callbacks.pop()(self.p.clock.now())
            self.assertFalse(self.status()["cfs_print_map_blocked"])
            self.assertEqual(self.status()["cfs_counts"]["map_saves"], 0)
            self.assertEqual((host.native.anchor, host.native.print_source, host.selection),
                             (anchor, source, selection))
            self.assertEqual(len(self.port.opened), self.serial_before)
        # Fluidd starts the SD file in a separate request.
        self.assertEqual(self._run_sd()["phase"], "complete")
        self.assertEqual(self.mode_writes, [(4, 0), (0, 1)])

    def test_sd_flowguard_fluidd_rejected_or_partial_map(self):
        lines, callbacks = self._fluidd_preprint()
        start, mapping, groups = lines
        script = "\n".join(lines)
        host = self.p.mmu
        before = self.status()
        anchor, source = host.native.anchor, host.native.print_source
        other = list(before["endless_spool_groups"])
        other[0] = (other[0] + 1) % 4
        changed = 'MMU_ENDLESS_SPOOL GROUPS="' + ",".join(map(str, other)) + '" QUIET=1'
        for edit in (start, start+"\n"+mapping, mapping, groups, "MMU_TTG_MAP RESET=1",
                     start+'"', start+" SKIP_AUTOMAP=1", script+" ENABLE=1",
                     script.replace("2,0,3,2", "0,2,3,2"), script.replace("2,0,3,2", "2,0,4,2"),
                     script.replace(groups, changed), script.replace('MAP="2,0,3,2"', 'MAP="2,0,3,2')):
            with self.subTest(edit=edit):
                if edit in (start, start+"\n"+mapping):
                    self.run_code(edit)
                else:
                    with self.assertRaises(self.p.gcode.error):
                        self.run_code(edit)
                while callbacks:
                    callbacks.pop()(self.p.clock.now())
                self.run_code("MMU_STATUS")
                self.assertTrue(self.status()["cfs_print_map_blocked"])
                # The caller may ignore the error and submit print/start anyway.
                for _ in range(2):
                    with self.assertRaisesRegex(self.p.gcode.error, "Print blocked"):
                        self.run_code(self.command)
                self.assertEqual(len(self.port.opened), self.serial_before)
                self.assertFalse(self.mode_writes or self.queued or self.p.vsd.current_file)
                self.assertEqual((host.native.anchor, host.native.print_source), (anchor, source))
                for field in ("ttg_map", "endless_spool_groups", "gate", "tool", "filament", "cfs_counts"):
                    self.assertEqual(self.status()[field], before[field])
                self.run_code(script)
                self.assertFalse(self.status()["cfs_print_map_blocked"])

    def test_sd_flowguard_rejects_conflicting_settings_before_ready(self):
        base = self.layout + "native_gates: 2\n"
        enabled = "flowguard_print: True\n"
        sd = "[virtual_sdcard]\npath: /unused\n"
        sensor = "[filament_switch_sensor toolhead_sensor]\nswitch_pin: !ToolHead:PC14\n"
        for options, sections in (
            (enabled, ""),
            (enabled + "flowguard_enabled: 0", sd),
            (enabled + "flowguard_print_sha256: abc", sd),
            ("flowguard_print_sha256: " + "0"*64, sd),
            (enabled, sd + "on_error_gcode: G28"),
            (enabled + "toolhead_sensor: toolhead_sensor", sd + sensor + "runout_gcode: G28"),
            (enabled, sd + "[gcode_macro G1]\nrename_existing: G101\ngcode: G101"),
            (enabled, sd + "[gcode_macro M400]\nrename_existing: M440\ngcode: M440"),
        ):
            with self.subTest(options=options, sections=sections), self.assertRaises(configfile.error):
                FixturePrinter(pinned=True, unit_options=base + options, extra_config=sections)
        p = FixturePrinter()
        p.ready()
        status = p.mmu.get_status(0.)
        self.assertTrue(status["cfs_read_only"])
        self.assertFalse(status["cfs_print_enabled"])
        self.assertEqual(status["cfs_print"]["phase"], "disabled")

    def test_native_rejects_invalid_configuration(self):
        for listing in ("2,2", "1,4", "-1", "ALL", "", "1,,2"):
            with self.subTest(listing=listing), self.assertRaises(configfile.error):
                FixturePrinter(pinned=True, unit_options=self.layout + f"native_gates: {listing}\n")
        with self.assertRaises(configfile.error):
            FixturePrinter(pinned=True, unit_options="native_gates: 2\n")
        for profiles in ("", "2=PETG@260", "0=ABS@270,2=PETG@260,2=PETG@260", self.profiles + ",",
                         self.profiles.replace("3=", "4="), self.profiles.replace("@240", "@270"),
                         self.profiles.replace("@270", "@271"), self.profiles.replace("@260", "@260.5"),
                         self.profiles.replace("PETG", "unknown")):
            with self.subTest(profiles=profiles), self.assertRaises(configfile.error):
                FixturePrinter(pinned=True, unit_options=self.layout + "native_gates: 0, 2\n"
                               + f"native_profiles: {profiles}\n")

    def test_native_feed_config_follows_the_physical_gate(self):
        options = "native_feed_max_mm: 500\nnative_gate_feed_max_mm: 2=1060\n"
        for tool, accepted in ((0, False), (1, True)):
            with self.subTest(tool=tool):
                self.setup_printer(gates="1,2", mapping=(1, 2, 3, 0), feed_options=options)
                self.box.inlet_mask = 6
                self.empty()
                if accepted:
                    self.run_code(f"T{tool}")
                    self.assertEqual((self.status()["filament"], self.status()["gate"]), ("Loaded", 2))
                else:
                    with self.assertRaisesRegex(self.p.gcode.error, "No PC14 edge"):
                        self.run_code(f"T{tool}")
                    self.assertTrue(self.status()["motion_locked"])
                    self.assertNotIn((Command.FEED, 2, 6, 0), self.writes)
                    self.assertEqual(self.heat, [])
                self.clean()

    def test_native_feed_config_rejects_invalid_distances_and_gates(self):
        for option in ("native_feed_max_mm: 0", "native_feed_max_mm: inf", "native_feed_max_mm: nan",
                       "native_gate_feed_max_mm: 2=0", "native_gate_feed_max_mm: 2=nan",
                       "native_gate_feed_max_mm: 4=1000", "native_gate_feed_max_mm: 1=1000, 1=1025",
                       "native_gate_feed_max_mm: 2"):
            with self.subTest(option=option), self.assertRaises(configfile.error):
                FixturePrinter(pinned=True, unit_options=self.layout + "native_gates: 2\n" + option + "\n")

    def test_native_material_targets_follow_physical_gate_across_changes(self):
        self.setup_printer(profiles=self.profiles, gates="0,1,2,3", mapping=(3, 2, 0, 1))
        self.empty()
        self.assertIsNone(self.status()["cfs_nozzle_residual"])
        for tool, gate, material, target in ((0, 3, "PLA", 240), (1, 2, "PETG", 260),
                                             (2, 0, "ASA-CF", 270), (3, 1, "ABS", 270)):
            with self.subTest(tool=tool):
                old = self.status()["cfs_nozzle_residual"]
                self.heat.clear()
                self.run_code(f"T{tool}")
                self.assertEqual(self.status()["gate"], gate)
                self.assertEqual(self.status()["cfs_nozzle_residual"], dict(material=material, temperature=target))
                self.assertEqual(self.heat, ([old["temperature"], 0.] * 2 if old else []) + [target, 0.])
                self.assertEqual(self.status()["cfs_load"]["grip"]["temperature"], target)
                self.assertEqual(self.status()["cfs_load"]["nozzle"]["last_temperature"], target)
                self.clean()
        self.heat.clear()
        self.run_code("MMU_UNLOAD")
        self.assertEqual(self.heat, [270., 0.] * 2)
        self.clean()

    def test_native_blocks_lower_target_before_cut_and_after_separate_unload(self):
        self.setup_printer(profiles=self.profiles, gates="0,1,2,3", mapping=(0, 1, 2, 3))
        self.empty()
        self.run_code("T1")
        for loaded in (True, False):
            with self.subTest(loaded=loaded):
                if not loaded:
                    self.run_code("MMU_UNLOAD")
                    self.run_code("MMU_SELECT GATE=3")
                before = len(self.port.frames), len(self.moves), len(self.heat)
                self.rejected("T2", "MMU_CHANGE_TOOL GATE=3", "MMU_LOAD", "MMU_RECOVER LOADED=0")
                self.assertEqual(before, (len(self.port.frames), len(self.moves), len(self.heat)))
                self.assertEqual(self.status()["filament"], "Loaded" if loaded else "Unloaded")
                self.assertEqual(self.status()["cfs_nozzle_residual"], dict(material="ABS", temperature=270))
                self.clean()
        self.run_code("MMU_SELECT GATE=0")
        self.run_code("MMU_LOAD")
        self.assertEqual(self.status()["cfs_nozzle_residual"]["material"], "ASA-CF")
        self.clean()

    def test_native_subset_labels_and_heater_limits_before_cut(self):
        self.setup_printer(profiles=self.profiles)
        self.loaded()
        before = len(self.port.frames), len(self.moves), len(self.heat)
        self.rejected("T2")  # Gate 3 is configured but not enabled.
        maps = self.p.mmu.gate_maps
        maps.gate_material[0], maps.gate_temperature[0] = "PLA", 270
        self.rejected("T1")
        maps.gate_material[0], maps.gate_temperature[0] = "ASA-CF", 240
        self.rejected("T1")
        maps.gate_material[0], maps.gate_temperature[0] = "ASA-CF", 270
        maps.gate_material[2] = "ABS"
        self.rejected("T1", "MMU_UNLOAD")
        maps.gate_material[2], maps.gate_temperature[2] = "PETG", 260
        heater = self.p.objects["extruder"].get_heater()
        heater.max_temp = 275.
        self.rejected("T1")
        heater.max_temp, heater.min_extrude_temp = 300., 256.
        self.rejected("T1", "MMU_UNLOAD")
        self.assertEqual(before, (len(self.port.frames), len(self.moves), len(self.heat)))
        heater.min_extrude_temp = 170.
        self.run_code("T3")  # Alias for the loaded gate.
        self.assertEqual(before[1:], (len(self.moves), len(self.heat)))
        self.run_code("T1")
        self.assertEqual(self.status()["gate"], 0)
        self.clean()

    def test_native_profile_drift_interrupts_source_heat_before_cut(self):
        self.setup_printer(profiles=self.profiles)
        self.loaded()
        before = len(self.moves), len(self.writes)
        self.heat.clear()

        def drift(target):
            self.temperature(target)
            if target:
                self.p.mmu.gate_maps.gate_temperature[0] = 240

        self.p.objects["extruder"].get_heater().set_temp = drift
        self.rejected("T1")
        self.assertEqual(before, (len(self.moves), len(self.writes)))
        self.assertEqual(self.heat, [260., 0.])
        self.assertTrue(self.status()["cfs_faulted"])
        self.clean()

    def test_native_270_stabilizes_above_setpoint_and_checks_purge_band(self):
        for drift in (5., 5.1):
            with self.subTest(drift=drift):
                self.setup_printer(profiles=self.profiles)
                self.empty()
                heater = self.p.objects["extruder"].get_heater()

                def sample(now):
                    return self.hot["temperature"] + (drift if self.box.print_enabled else 2.), self.hot["target"]

                heater.get_temp = sample
                if drift == 5.:
                    self.run_code("T1")
                    self.assertEqual(self.status()["cfs_load"]["grip"]["temperature"], 272.)
                    self.assertEqual(self.status()["cfs_load"]["nozzle"]["last_temperature"], 275.)
                else:
                    self.rejected("T1")
                    self.assertTrue(self.status()["cfs_faulted"])
                    self.assertEqual(self.status()["cfs_load"]["nozzle"]["commanded_mm"], 0)
                self.assertEqual(self.heat, [270., 0.])
                self.clean()

    def test_native_wrong_profile_and_queue_before_cut(self):
        self.loaded()
        before = (len(self.moves), len(self.writes), len(self.heat))
        self.p.mmu.gate_maps.gate_temperature[0] = 215
        self.rejected("T1", "MMU_CHANGE_TOOL GATE=3", "MMU_UNLOAD SKIP_TIP=1", "MMU_LOAD TOOL=1")
        self.busy = True
        self.rejected("MMU_UNLOAD")
        self.busy = False
        self.p.vsd.current_file = "printing"
        self.rejected("MMU_UNLOAD")
        self.assertEqual(before, (len(self.moves), len(self.writes), len(self.heat)))
        self.clean()

    def test_native_missing_destination_never_cuts(self):
        self.loaded()
        before = (len(self.moves), len(self.writes), len(self.heat))
        self.box.inlet_mask = 4
        self.rejected("MMU_CHANGE_TOOL TOOL=1")
        self.assertEqual(before, (len(self.moves), len(self.writes), len(self.heat)))
        self.assertEqual(self.status()["filament"], "Loaded")
        self.run_code("MMU_UNLOAD")
        self.clean()

    def test_native_stale_and_changed_path(self):
        self.loaded()
        self.pc14(False)
        self.pc14(True)
        self.assertEqual(self.status()["filament"], "Unknown")
        self.rejected("MMU_UNLOAD", "MMU_RECOVER LOADED=0", "MMU_CHANGE_TOOL GATE=2")
        self.clean()

    def test_native_air_uses_existing_purge_and_sd_mode_replies(self):
        self._prepare_sd()
        self._run_sd()
        frames = list(self.port.frames)
        self._prepare_sd(air=True)
        self.assertEqual(self.status()["cfs_environment"]["temperature"], 24)
        self.assertEqual(self.status()["cfs_environment"]["humidity"], 47)
        self.box.air = (25, 47)
        self.assertEqual(self._run_sd()["phase"], "complete")
        self.assertEqual(self.status()["cfs_environment"]["temperature"], 25)
        self.assertEqual(self.status()["cfs_environment"]["humidity"], 47)
        self.assertEqual(self.port.frames, frames)
        self.pc14(False)
        self.assertEqual(self.status()["filament"], "Unknown")
        self.assertEqual(self.status()["cfs_environment"], {})

    def test_native_ui_selection_is_distinct_from_loaded_evidence(self):
        self.setup_printer(gates="2", mapping=(0, 1, 2, 3), profiles=self.profiles)
        self.pc14(True)
        self.box.connected_mask = 4
        self.run_code("MMU_CHECK_GATES")
        before = self.status()
        self.assertEqual((before["tool"], before["gate"], before["cfs_sensor_gate"]), (-1, -1, 2))
        self.assertEqual(before["gate_material"], ["ASA-CF", "ABS", "PETG", "PLA"])
        self.assertEqual(before["gate_temperature"], [270, 270, 260, 240])
        frames = list(self.port.frames)
        self.run_code("MMU_SELECT GATE=2")
        status = self.status()
        self.assertEqual((status["tool"], status["gate"]), (2, 2))
        self.assertEqual((status["cfs_confirmed_tool"], status["cfs_confirmed_gate"]), (-1, -1))
        self.assertTrue(status["motion_locked"])
        self.assertFalse(status["is_homed"])
        self.assertEqual((status["filament"], status["filament_pos"]), ("Unknown", -1))
        self.assertIsNone(self.p.mmu.selection.tool)
        self.run_code("MMU_SENSORS SENSOR=toolhead")
        self.assertIn("toolhead=triggered", self.p.output[-1])
        self.run_code("MMU_SENSORS SENSOR=cutter")
        self.assertIn("cutter=open", self.p.output[-1])
        self.run_code("MMU_STATUS DETAIL=1 SHOWCONFIG=1")
        self.assertIn("Selector tool=2 gate=2, confirmed tool=-1 gate=-1", "\n".join(self.p.output))
        self.rejected("MMU_LOAD", "MMU_UNLOAD", "T2", "MMU_PRELOAD", "MMU_EJECT", "MMU_UNLOCK")
        self.assertEqual(self.port.frames, frames)
        self.assertEqual((self.moves, self.heat, self.writes), ([], [], []))
        self.run_code("PAUSE")
        self.assertEqual(self.status()["tool"], -1)
        self.setup_printer()
        self.assertEqual((self.status()["tool"], self.status()["gate"]), (-1, -1))

    def test_native_ui_recover_prompt_keeps_alias_until_verified(self):
        self.run_code("MMU_SELECT TOOL=1 QUIET=1")
        self.rejected("MMU_RECOVER TOOL=1 TOOL=3 GATE=2", "MMU_RECOVER TOOL=1 GATE=2")
        self.run_code("MMU_RECOVER TOOL=3 GATE=2 LOADED=0")
        self.assertIn("for T3 (gate 2)", "\n".join(self.p.output))
        self.assertEqual((self.status()["tool"], self.status()["gate"]), (1, 0))
        self.assertEqual(self.status()["filament"], "Unknown")
        self.rejected("MMU_SELECT TOOL=0", "MMU_TTG_MAP RESET=1", "MMU_RECOVER TOOL=0 GATE=2")
        self.empty()
        status = self.status()
        self.assertEqual((status["tool"], status["gate"], status["cfs_confirmed_tool"]), (3, 2, 3))
        self.assertTrue(status["is_homed"])
        self.run_code("MMU_LOAD")
        self.assertEqual(self.status()["last_toolchange"], "Empty -> T3 (gate 2)")
        self.run_code("MMU_CHANGE_TOOL GATE=0")
        self.assertEqual(self.status()["last_toolchange"], "T3 -> T1 (gate 0)")
        self.run_code("MMU_UNLOAD")
        self.assertEqual(self.status()["last_toolchange"], "T1 -> Unloaded")
        self.clean()

    def test_native_ui_cancel_discards_recover_alias(self):
        self.run_code("MMU_SELECT TOOL=1")
        self.run_code("MMU_RECOVER TOOL=3 GATE=2")
        self.p.gcode.respond_info("action:prompt_end")
        self.assertFalse(self.p.mmu.native.empty_prompt)
        self.empty()
        self.assertEqual((self.status()["tool"], self.status()["gate"]), (1, 0))

    def test_native_empty_recovery_without_homing_does_not_enable_moves(self):
        for axes in ("", "xy"):
            with self.subTest(axes=axes):
                self.setup_printer()
                self.geometry["homed_axes"] = axes
                self.run_code("MMU_SELECT GATE=2")
                self.run_code("MMU_RECOVER")
                self.empty()
                self.assertIn("Home XYZ", self.p.output[-1])
                self.assertTrue(self.status()["motion_locked"])
                self.assertFalse(self.status()["is_homed"])
                self.assertEqual(self.status()["gate"], 2)
                self.assertTrue(all(f.encode() in (*GATE_REQUESTS, AIR_READ) for f in self.port.frames))
                frames = list(self.port.frames)
                self.rejected("MMU_LOAD", "T0", "MMU_CHANGE_TOOL TOOL=1", "MMU_UNLOAD")
                self.assertEqual(self.port.frames, frames)
                self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))
                self.geometry["homed_axes"] = "xyz"
                self.assertFalse(self.status()["motion_locked"])
                self.run_code("MMU_LOAD")
                self.assertEqual(self.status()["filament"], "Loaded")
                self.clean()

    def test_native_empty_recovery_still_requires_clear_path(self):
        for fault in ("occupied", "edge", "cutter", "hub", "compression", "bed", "busy"):
            with self.subTest(fault=fault):
                self.setup_printer()
                self.geometry["homed_axes"] = ""
                self.box.connected_mask = 4 if fault == "hub" else 0
                self.box.buffer_state = int(fault == "compression")
                if fault == "cutter":
                    self.p.mmu.cfs_inputs["cutter_pin"].observe(self.p.clock.now(), True)
                if fault == "occupied":
                    self.pc14(True)
                if fault == "bed":
                    self.p.objects["heater_bed"].get_status(0.)["target"] = 60
                self.busy = fault == "busy"
                if fault == "edge":
                    self.empty()
                    self.pc14(True)
                    self.pc14(False)
                else:
                    self.rejected("MMU_RECOVER LOADED=0")
                self.assertEqual(self.status()["filament"], "Unknown")
                self.assertTrue(self.status()["motion_locked"])
                self.assertEqual((self.writes, self.heat, self.moves), ([], [], []))
                self.clean()

    def test_native_paused_gate_checks_leave_fault_and_motion_locked(self):
        self.run_code("PAUSE")
        self.box.connected_mask = 4
        self.pc14(True)
        self.run_code("MMU_CHECK_GATE GATE=2")
        self.assertEqual(self.status()["cfs_gates"]["hub_gate"], 2)
        self.assertIsNone(self.p.mmu.native.recovery_edge)
        self.pc14(False)
        self.box.connected_mask = 0
        self.run_code("MMU_CHECK_GATES")
        s = self.status()
        self.assertEqual(s["cfs_gates"]["hub_gate"], -1)
        self.assertTrue(s["motion_locked"] and s["cfs_faulted"] and s["is_paused"])
        self.assertEqual(s["filament"], "Unknown")
        self.assertEqual([f.encode() for f in self.port.frames], list(GATE_REQUESTS)*2)
        self.rejected("MMU_RECOVER", "MMU_UNLOCK", "MMU_SELECT GATE=2", "MMU_RECOVER LOADED=0",
                      "MMU_UNLOAD", "MMU_LOAD", "RESUME", "MMU_NFC GATE=0", "MMU_STATS RESET=1")
        self.busy = True
        self.rejected("MMU_CHECK_GATE")
        self.busy = False
        self.hot["target"] = 260.
        self.rejected("MMU_CHECK_GATES")
        self.hot["target"] = 0.
        self.assertEqual([f.encode() for f in self.port.frames], list(GATE_REQUESTS)*2)
        self.assertEqual((self.moves, self.heat, self.writes), ([], [], []))
        self.clean()

    def test_native_ui_recover_and_gate_selection(self):
        self.run_code("MMU_SELECT TOOL=3")
        self.run_code("MMU_RECOVER")
        self.assertEqual(self.status()["filament"], "Unknown")
        self.assertTrue(any("Verify empty|MMU_RECOVER LOADED=0" in line for line in self.p.output))
        self.empty()
        self.assertEqual(self.status()["tool"], 3)
        self.assertIn("// action:prompt_end", self.p.output)
        self.assertEqual(self.writes, [])
        self.run_code("MMU_LOAD")
        self.assertEqual((self.status()["tool"], self.status()["gate"]), (3, 2))
        self.clean()

    def test_native_subscription_before_reused_toolhead_switch_is_attached(self):
        # Moonraker can subscribe before the klippy:connect sensor binding.
        with patch.dict(self.p.mmu.cfs_inputs, {}, clear=True):
            status = self.status()
            self.assertEqual((status["gate"], status["filament_pos"], status["bowden_progress"]), (-1, -1, -1))
            self.assertIsNone(status["sensors"].get("toolhead"))
            self.assertTrue(status["motion_locked"])
        self.assertIs(self.status()["sensors"]["toolhead"], False)
        self.assertEqual(self.port.opened, [])

    def strand_at_arrival(self):
        self.empty()
        original = self.port.respond
        def relax(frame):
            if frame.function == Command.MEASURING_WHEEL and self.box.buffer_state == 1:
                self.box.wheel_position += .005
            return original(frame)
        self.port.respond = relax
        with self.assertRaisesRegex(gcode.CommandError, "did not settle"):
            self.run_code("MMU_LOAD TOOL=0")
        self.port.respond = original
        s = self.status()
        self.assertEqual((s["filament"], s["filament_pos"], s["gate"]), ("Unknown", 8, 2))
        self.assertEqual((s["tool"], s["cfs_confirmed_gate"], s["bowden_progress"]), (-1, -1, -1))
        self.assertGreater(s["filament_position"], 1000)
        self.assertTrue(s["cfs_faulted"] and s["is_paused"])
        self.assertEqual(s["cfs_cold_rewind"]["stage"], "START")
        self.moves_before = list(self.moves)
        self.idle["state"] = "Ready"  # manual load script has released the G-code mutex
        self.writes.clear()

    def cold_button(self):
        return next(line.split("|")[1] for line in reversed(self.p.output)
                    if "footer_button" in line and "TICKET=" in line)

    def test_cold_rewind_after_arrival_does_not_heat_move_head_or_resume(self):
        self.strand_at_arrival()
        self.rejected("RESUME", "MMU_UNLOCK", "MMU_LOAD", "MMU_RECOVER LOADED=0", "T0")
        self.run_code("MMU_UNLOAD")
        first = self.cold_button()
        self.assertEqual(self.writes, [])
        self.rejected(first+" TICKET=1", first.replace("GATE=2", "GATE=0"), first+" RESTORE=1",
                      first.replace("START", "FINISH"))
        self.assertEqual(self.writes, [])
        self.run_code(first)
        self.assertEqual(self.writes, [(Command.BOX_MODE, 0, 1), (Command.RETRACT, 4, 0)])
        self.rejected(first)
        second = self.cold_button()
        self.assertTrue(self.status()["motion_locked"])
        self.run_code(second)
        self.assertEqual(self.writes[-1], (Command.RETRACT, 4, 1))
        self.rejected(second, first, "MMU_LOAD", "RESUME")
        self.assertTrue(self.p.pause.is_paused)
        self.run_code(self.cold_button())
        self.assertEqual((self.status()["filament"], self.status()["tool"]), ("Unloaded", 0))
        self.assertFalse(self.p.pause.is_paused or self.p.pause.pause_command_sent or self.status()["cfs_faulted"])
        self.assertEqual((len(self.writes), self.moves, self.heat), (3, self.moves_before, []))
        self.clean()

    def test_cold_rewind_import_read_only_until_confirmation_and_fresh_sensor_checks(self):
        self.setup_printer(profiles=self.profiles, gates="0, 1, 2, 3", mapping=(0, 1, 2, 3))
        self.box.inlet_mask, self.box.connected_mask, self.box.buffer_state = 14, 4, 1
        self.geometry["homed_axes"] = ""
        self.pos[:] = [0., 0., 0., 0.]
        self.p.objects["stepper_enable"] = SimpleNamespace(get_status=lambda _: {"steppers": {"extruder": False}})
        sensor = self.p.mmu.cfs_inputs["toolhead_runout_pin"]
        # A startup level contains no new edge or proof of how it got there.
        sensor.level = True
        sensor._count = 0
        sensor._edges.clear()
        cmd = "MMU_UNLOAD RECOVERY_GATE=2 CONFIRM=IMPORT_ARRIVAL"
        self.rejected("MMU_UNLOAD", "MMU_LOAD", cmd.replace("GATE=2", "GATE=0"))
        evidence = dict(gate=2, tool=2, travel=1043.47, wheel=self.box.wheel_position, inlets=14, buffer=1)
        with patch("klippy.extras.cfs_happy_hare.arrival_handoff.consume", return_value=evidence) as receipt:
            self.run_code(cmd)
            self.rejected(cmd)
            self.run_code("MMU_UNLOAD")
            receipt.assert_called_once()
        self.assertEqual(self.port.frames, [])
        self.assertEqual((self.status()["filament_pos"], self.status()["gate"]), (8, 2))
        self.assertTrue(self.status()["motion_locked"])
        self.box.connected_mask = 2
        self.rejected(self.cold_button())
        self.assertEqual((self.writes, self.heat, self.moves), ([], [], []))
        self.assertEqual(self.status()["cfs_cold_rewind"], {})

    def test_cold_legacy_arrival_can_pull_35_mm_only_with_a_fresh_clear_tip(self):
        for fault in ("none", "present", "neutral", "overtravel"):
            with self.subTest(fault=fault):
                self.setup_printer(profiles=self.profiles, gates="0, 1, 2, 3", mapping=(0, 1, 2, 3))
                self.box.inlet_mask, self.box.connected_mask, self.box.buffer_state = 14, 4, 1
                self.geometry["homed_axes"] = ""
                self.pos[:] = [0.] * 4
                self.p.objects["stepper_enable"] = SimpleNamespace(get_status=lambda _: {"steppers": {"extruder": False}})
                sensor = self.p.mmu.cfs_inputs["toolhead_runout_pin"]
                sensor.level = True
                sensor._count = 0
                sensor._edges.clear()
                evidence = dict(gate=2, tool=2, travel=1043.31, wheel=self.box.wheel_position,
                                inlets=14, buffer=1, settled_travel_fault=True)
                with patch("klippy.extras.cfs_happy_hare.arrival_handoff.consume", return_value=evidence):
                    self.run_code("MMU_UNLOAD RECOVERY_GATE=2 CONFIRM=IMPORT_ARRIVAL")
                original = self.port.respond
                writes = []
                def respond(frame):
                    if frame.function in (Command.RETRACT, Command.BOX_MODE):
                        writes.append((frame.function, *frame.data))
                        if frame.function == Command.RETRACT:
                            self.assertEqual(frame.data, bytes((4, 0)))
                            self.box.wheel_position += 40. if fault == "overtravel" else 35.28
                            self.box.buffer_state = 0 if fault == "neutral" else 2
                            if fault != "present":
                                self.pc14(False)
                        return Frame(1, 0, frame.function)
                    self.assertNotEqual(frame.function, Command.FEED)
                    return original(frame)
                self.port.respond = respond
                self.run_code("MMU_UNLOAD")
                if fault == "none":
                    self.run_code(self.cold_button())
                    self.assertEqual(self.status()["cfs_cold_rewind"]["stage"], "FINISH")
                else:
                    self.rejected(self.cold_button())
                    self.assertFalse(self.status()["cfs_cold_rewind"])
                self.assertEqual(writes, [(Command.BOX_MODE, 0, 1), (Command.RETRACT, 4, 0)])
                self.assertEqual((self.moves, self.heat), ([], []))

    def test_cold_rewind_imported_pull_sends_finish_once_and_verifies_empty(self):
        self.setup_printer(profiles=self.profiles, gates="0, 1, 2, 3", mapping=(0, 1, 2, 3))
        self.box.inlet_mask, self.box.connected_mask, self.box.buffer_state = 14, 4, 2
        self.geometry["homed_axes"] = ""
        self.pos[:] = [0.] * 4
        self.p.objects["stepper_enable"] = SimpleNamespace(get_status=lambda _: {"steppers": {"extruder": False}})
        sensor = self.p.mmu.cfs_inputs["toolhead_runout_pin"]
        sensor._count = 0
        sensor._edges.clear()
        evidence = dict(gate=2, tool=2, travel=1043.47, wheel=self.box.wheel_position,
                        inlets=14, buffer=2, reverse_mm=35.28)
        with patch("klippy.extras.cfs_happy_hare.arrival_handoff.consume", return_value=evidence) as receipt:
            self.run_code("MMU_UNLOAD RECOVERY_GATE=2 CONFIRM=IMPORT_PULL")
            receipt.assert_called_once()
            self.assertTrue(receipt.call_args.kwargs["pulled"])
        self.run_code("MMU_UNLOAD")
        cmd = self.cold_button()
        self.rejected(cmd.replace("FINISH", "START"))
        self.assertEqual(self.port.frames, [])
        original = self.port.respond
        def finish_only(frame):
            if frame.function == Command.RETRACT:
                self.assertEqual(frame.data, bytes((4, 1)))
                self.box.connected_mask = 0
                self.box.wheel_position += 1010.
                return Frame(1, 0, Command.RETRACT)
            self.assertNotIn(frame.function, (Command.FEED, Command.BOX_MODE))
            return original(frame)
        self.port.respond = finish_only
        self.run_code(cmd)
        self.rejected(cmd)
        self.run_code(self.cold_button())
        s = self.status()
        self.assertEqual((s["filament"], s["cfs_faulted"], s["is_paused"]), ("Unloaded", False, False))
        self.assertEqual([f.data for f in self.port.frames if f.function == Command.RETRACT], [bytes((4, 1))])
        self.assertEqual((self.moves, self.heat, len(self.port.opened)), ([], [], self.port.closed))

    def test_cold_rewind_changed_history_or_station_never_dispatches(self):
        for fault in ("pc14", "cancel", "spool", "mode", "e", "hot", "busy", "wheel", "expired", "dismiss"):
            with self.subTest(fault=fault):
                self.setup_printer()
                self.strand_at_arrival()
                self.run_code("MMU_UNLOAD")
                cmd = self.cold_button()
                if fault == "pc14":
                    self.pc14(False)
                    self.pc14(True)
                    self.assertEqual(self.status()["filament_pos"], -1)
                elif fault == "cancel":
                    self.run_code("CANCEL_PRINT")
                elif fault == "spool":
                    self.box.inlet_mask = 15
                elif fault == "mode":
                    self.box.print_enabled = True
                elif fault == "e":
                    self.pos[3] += .5
                elif fault == "hot":
                    self.hot["target"] = 260.
                elif fault == "busy":
                    self.busy = True
                elif fault == "wheel":
                    self.box.wheel_position += 4.
                elif fault == "expired":
                    self.p.clock.time += 121.
                elif fault == "dismiss":
                    self.p.gcode.respond_info("action:prompt_end")
                self.rejected(cmd)
                self.assertEqual(self.writes, [])
                self.assertTrue(self.status()["motion_locked"])

    def test_cold_rewind_uncertain_stage_never_repeats_or_resumes(self):
        for fault in ("lost_start", "lost_finish", "inlet_change", "hub_stuck", "missing_clear", "cancel_start"):
            with self.subTest(fault=fault):
                self.setup_printer()
                self.strand_at_arrival()
                self.run_code("MMU_UNLOAD")
                first = self.cold_button()
                original, self.fault = self.port.respond, fault
                def inject(frame):
                    result = original(frame)
                    if frame.function == Command.RETRACT:
                        if fault == "lost_start":
                            return None
                        if fault == "cancel_start":
                            self.p.webhooks.endpoints["pause_resume/cancel"](None)
                    return result
                self.port.respond = inject
                if fault == "missing_clear":
                    self.pc14 = lambda level: None
                if fault in ("lost_start", "cancel_start"):
                    self.rejected(first)
                else:
                    self.run_code(first)
                    self.rejected(self.cold_button())
                self.rejected(first, self.cold_button(), "MMU_UNLOAD", "RESUME")
                self.assertEqual(self.writes, [(Command.BOX_MODE, 0, 1), (Command.RETRACT, 4, 0)]
                                 + ([] if fault in ("lost_start", "cancel_start") else [(Command.RETRACT, 4, 1)]))
                self.assertEqual(self.status()["filament"], "Unknown")
                self.assertTrue(self.status()["motion_locked"])
                self.assertFalse(self.status()["cfs_serial_open"])
                self.assertEqual((self.moves, self.heat), (self.moves_before, []))

    def test_native_sensor_views_during_mapped_load_change_and_unload(self):
        def cycle():
            self.empty()
            self.run_code("MMU_LOAD TOOL=0")
            self.run_code("MMU_CHANGE_TOOL TOOL=1")
            self.run_code("MMU_UNLOAD")
            self.clean()

        cycle()
        frames = list(self.port.frames)
        self.setup_printer()
        original = self.port.respond
        seen = set()
        progress = set()
        idle_samples = {0: 0, 2: 0}

        def observe(frame):
            move = self.p.mmu.native.current
            stage = move.cycle["stage"]
            if (frame.function == Command.FEED and frame.data[1] == 5
                    or frame.function == Command.RETRACT):
                hub = None
            elif stage == "purge" and move.nozzle.get("idle_ack"):
                stage = "idle_check"
                hub = True if idle_samples[move.gate] else None
                if frame.function == Command.MEASURING_WHEEL:
                    idle_samples[move.gate] += 1
            elif stage == "gear_release" or (stage in ("grip", "purge") and self.hot["target"]):
                hub = True
            else:
                return original(frame)
            gate = move.gate
            s = self.status()
            seen.add((gate, stage))
            self.assertTrue(s["motion_locked"])
            self.assertEqual((s["filament"], s["tool"], s["cfs_confirmed_gate"]), ("Unknown", -1, -1))
            self.assertEqual((s["gate"], s["cfs_sensor_gate"]), (gate, gate))
            if stage == "feed" and s["filament_position"] > 0.:
                self.assertEqual(s["filament_pos"], 3)
                self.assertEqual(s["bowden_progress"],
                                 min(99, round(s["filament_position"] * 100 / move.feed_limit_mm)))
                progress.add("feed")
            elif stage == "feed":
                self.assertEqual((s["filament_pos"], s["bowden_progress"]), (2, 0))
            if stage == "gear_release" and s["filament_position"] < 0.:
                progress.add("reverse")
            if stage == "grip" and s["action"] == "Heating":
                self.assertEqual(s["filament_pos"], 8)
                self.assertEqual(s["filament_position"], move.result["forward_mm"])
                progress.add("arrival")
            if stage == "purge":
                self.assertEqual(s["filament_pos"], 9)
                progress.add("grip")
            self.assertIsNone(self.p.mmu.panel.snapshot)
            for name in ("mmu_pre_gate", "mmu_entry"):
                self.assertIs(s["sensors"][name], True)
            for name in ("mmu_gate", "mmu_exit", "mmu_shared_exit"):
                self.assertIs(s["sensors"][name], hub)
            if hub is None:
                self.assertEqual(s["cfs_gates"], {})
                self.assertIsNone(s["sensors"]["filament_compression"])
            else:
                self.assertEqual(s["gate_status"], [1, 0, 1, 0])
                self.assertEqual(s["cfs_gates"]["hub_gate"], gate)
                s["cfs_gates"]["inlet_present"][gate] = False
                self.assertTrue(self.status()["sensors"]["mmu_pre_gate"])
            return original(frame)

        self.port.respond = observe
        cycle()
        self.assertEqual(seen, {(g, stage) for g in (0, 2)
                                for stage in ("feed", "grip", "purge", "idle_check", "pull", "gear_release", "reel")})
        self.assertEqual(self.port.frames, frames)
        self.assertEqual(progress, {"feed", "reverse", "arrival", "grip"})
        self.assertEqual(self.status()["filament_position"], 0.)
        self.assertTrue(all(n > 1 for n in idle_samples.values()))
        sensors = self.status()["sensors"]
        self.assertIs(sensors["mmu_gate"], False)
        self.assertIs(sensors["mmu_pre_gate"], True)
        self.p.clock.time += 121.
        self.assertIsNone(self.status()["sensors"]["mmu_pre_gate"])
        self.assertIsNone(self.status()["sensors"]["mmu_gate"])

    def test_native_load_settles_small_reverse_travel_after_reopening_the_link(self):
        self.setup_printer(gates="2")
        self.empty()
        respond = self.port.respond
        offsets = iter((.004, .005, .004, .003))

        def recoil(frame):
            move = self.p.mmu.native.current
            if (frame.function == Command.MEASURING_WHEEL and move and move.result
                    and move.cycle["stage"] == "feed"):
                self.assertEqual(self.hot["target"], 0.)
                self.box.wheel_position += next(offsets, 0.)
            return respond(frame)

        self.port.respond = recoil
        self.run_code("MMU_LOAD TOOL=0")
        status = self.status()
        self.assertEqual(status["filament"], "Loaded")
        cycle = status["cfs_load"]["cycle"]
        self.assertAlmostEqual(cycle["arrival_handoff"]["reverse_mm"], .016, delta=.000123)
        self.assertGreaterEqual(cycle["windows"]["ARRIVAL"]["seconds"], 1.)
        self.assertEqual([stage for command, _, stage, *_ in self.writes if command == Command.FEED].count(6), 1)
        self.clean()

    def test_t2_keeps_one_heat_target_from_grip_through_purge(self):
        for fault in (False, True):
            with self.subTest(fault=fault):
                self.setup_printer(gates="2", mapping=(0, 1, 2, 3))
                self.empty()
                heater = self.p.objects["extruder"].get_heater()
                set_temp = heater.set_temp
                respond = self.port.respond

                def thermal_cycle(value):
                    set_temp(value)
                    if value and self.heat.count(260) > 1:
                        self.hot["temperature"] = 265.2

                def purge_precheck(frame):
                    reply = respond(frame)
                    move = self.p.mmu.native.current
                    if (fault and frame.function == Command.BOX_STATE and move
                            and move.cycle["stage"] == "purge" and move.capture["phase"] == "preheat"):
                        self.assertEqual(self.hot["target"], 260)
                        return replace(reply, data=bytes((0, 0, 0, 2)))
                    return reply

                heater.set_temp = thermal_cycle
                self.port.respond = purge_precheck
                if fault:
                    self.rejected("T2")
                    self.assertEqual(self.status()["filament"], "Unknown")
                    self.assertNotIn((4, 4, 0), self.writes)
                else:
                    self.run_code("T2")
                    self.assertEqual(self.status()["filament"], "Loaded")
                    self.assertTrue(self.status()["cfs_load"]["nozzle"]["idle_verified"])
                self.assertEqual(self.heat, [260, 0])
                self.clean()

    def test_native_sensor_readings_clear_on_warmup_wheel_fault(self):
        self.setup_printer(gates="2")
        self.empty()
        self.assertEqual(self.status()["gate"], -1)
        self.assertIs(self.status()["sensors"]["mmu_pre_gate"], True)
        self.assertIs(self.status()["sensors"]["mmu_gate"], False)
        original = self.port.respond
        def drift(frame):
            if self.hot["target"] and frame.function == Command.MEASURING_WHEEL:
                s = self.status()
                self.assertEqual(s["gate"], 2)
                self.assertIs(s["sensors"]["mmu_gate"], True)
                self.assertIs(s["sensors"]["filament_compression"], True)
                self.box.wheel_position += 3.2
            return original(frame)
        self.port.respond = drift
        self.rejected("MMU_LOAD TOOL=0")
        s = self.status()
        self.assertTrue(s["motion_locked"] and s["cfs_faulted"])
        self.assertEqual((s["gate"], s["filament"], s["cfs_gates"]), (-1, "Unknown", {}))
        self.assertIs(s["sensors"]["toolhead"], True)
        self.assertIsNone(s["sensors"]["mmu_gate"])
        self.assertIsNone(s["sensors"]["mmu_pre_gate"])
        self.assertEqual(s["cfs_load"]["capture"]["phase"], "warmup")
        self.assertGreater(s["cfs_load"]["capture_samples"][-1]["span_mm"], .003)
        self.assertEqual((self.pos[3], self.hot["target"]), (66.5, 0.))
        self.clean()

    def test_native_mode_change_during_grip_heating(self):
        self.empty()
        self.fault = "mode_on_heat"
        self.rejected("T0")
        self.assertEqual(self.pos[3], 66.5)
        self.assertFalse(any(fn == Command.BOX_MODE for fn, *_ in self.writes))
        self.clean()

    def test_native_mode_change_at_park(self):
        self.empty()
        self.fault = "mode_at_park"
        self.rejected("T0")
        self.assertEqual((self.writes, self.heat), ([], []))
        self.clean()

    def test_native_rejects_sensor_actions(self):
        for option, section in (
                ("cutter_button: Cutter", "[gcode_button Cutter]\npin: ToolHead:PC13\npress_gcode: G28"),
                ("toolhead_sensor: toolhead_sensor",
                 "[filament_switch_sensor toolhead_sensor]\nswitch_pin: !ToolHead:PC14\ninsert_gcode:"),
                ("toolhead_sensor: toolhead_sensor",
                 "[filament_switch_sensor toolhead_sensor]\nswitch_pin: !ToolHead:PC14\ncheck_on_print_start: True")):
            with self.subTest(section=section), self.assertRaises(configfile.error):
                FixturePrinter(pinned=True, unit_options=self.layout + "native_gates: 2\n" + option,
                               extra_config=section)

    def test_native_unconfirmed_grip(self):
        self.empty()
        self.fault = "no_grip"
        self.rejected("MMU_LOAD TOOL=0", "MMU_UNLOAD", "MMU_LOAD TOOL=0", "RESUME")
        self.assertEqual(self.status()["filament"], "Unknown")
        self.assertFalse(any(fn == Command.BOX_MODE for fn, *_ in self.writes))
        self.clean()

    def test_native_pc14_edge_before_park(self):
        self.empty()
        self.fault = "edge_on_z"
        self.rejected("MMU_LOAD TOOL=0")
        self.assertEqual((len(self.moves), self.writes), (1, []))
        self.clean()

    def test_native_no_reload_after_uncertain_rewind(self):
        for self.fault in ("lost_finish", "hub_stuck", "inlet_change"):
            with self.subTest(fault=self.fault):
                self.loaded()
                self.writes.clear()
                self.rejected("T1", "MMU_LOAD", "MMU_RECOVER LOADED=0", "RESUME")
                self.assertEqual(self.writes, [(4, 0, 1), (17, 4, 0), (17, 4, 1)])
                self.assertTrue(self.status()["cfs_faulted"])
                self.assertTrue(self.status()["is_paused"])
                self.clean()
            self.setUp()

    def test_native_no_route_after_mismatched_identity(self):
        self.loaded()
        self.box.uid = self.box.uid[:-1] + b"X"
        count = len(self.writes)
        self.rejected("MMU_UNLOAD", "T1")
        self.assertEqual(len(self.writes), count)
        self.assertEqual(self.status()["filament"], "Unknown")
        self.clean()

    def test_native_no_setup_override_for_occupied_machine(self):
        self.pc14(True)
        self.box.connected_mask = 4
        self.run_code("MMU_RECOVER TOOL=0 GATE=2 LOADED=0")
        self.assertFalse(self.p.mmu.native.empty_prompt)
        self.rejected("MMU_RECOVER LOADED=1", "MMU_RECOVER LOADED=0", "T0")
        self.assertTrue(self.status()["motion_locked"])
        self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))

    def test_native_cancel_dismisses_only_its_own_empty_prompt(self):
        self.run_code("MMU_RECOVER")
        self.assertTrue(self.p.mmu.native.empty_prompt)
        self.p.webhooks.endpoints["pause_resume/cancel"](None)
        self.assertFalse(self.p.mmu.native.empty_prompt)
        self.assertIn("// action:prompt_end", self.p.output)
        self.p.gcode.respond_info("action:prompt_begin Another dialog")
        self.p.output.clear()
        self.run_code("_CFS_CANCEL_PRINT")
        self.assertNotIn("// action:prompt_end", self.p.output)
        self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))
        self.assertTrue(self.status()["motion_locked"])

    def test_native_flowguard_settings_and_passive_status(self):
        self.assertTrue(self.status()["flowguard"]["enabled"])
        self.assertFalse(self.status()["flowguard"]["active"])
        for cmd in ("MMU_FLOWGUARD", "MMU_FLOWGUARD ENABLE=0 UNIT=ALL",
                    "MMU_SYNC_FEEDBACK UNIT=cfs", "MMU_FLOWGUARD UNIT=0"):
            self.run_code(cmd)
        self.assertFalse(self.status()["flowguard"]["enabled"])
        self.run_code("MMU_FLOWGUARD ENABLE=1")
        self.rejected("MMU_FLOWGUARD ENABLE=2", "MMU_FLOWGUARD UNIT=1", "MMU_FLOWGUARD RESET=1",
                      "MMU_FLOWGUARD ENABLE=1 ENABLE=0", "MMU_FLOWGUARD UNIT=1 UNIT=0 ENABLE=0",
                      "MMU_SYNC_FEEDBACK ENABLE=1", "MMU_SYNC_FEEDBACK RELEASE=1",
                      "MMU_SYNC_FEEDBACK AUTOTUNE=1", "MMU_SYNC_FEEDBACK ADJUST_TENSION=1",
                      "MMU_SYNC_GEAR_MOTOR SYNC=1", "MMU_CALIBRATE_ENCODER")
        self.assertTrue(self.status()["flowguard"]["enabled"])
        self.assertIsNone(self.status()["sync_feedback_enabled"])
        self.assertIsNone(self.status()["encoder"])
        self.assertIsNone(self.status()["sync_feedback_flow_rate"])
        self.assertEqual((self.moves, self.port.frames, self.heat), ([], [], []))
        self.p.vsd.current_file = "printing"
        self.rejected("MMU_FLOWGUARD ENABLE=0")
        self.assertTrue(self.status()["flowguard"]["enabled"])
        with self.assertRaisesRegex(configfile.error, "requires native_gates"):
            FixturePrinter(unit_options="flowguard_enabled: True")
        p = FixturePrinter(pinned=True, unit_options=self.layout + "native_gates: 2\nflowguard_enabled: 0")
        self.assertFalse(p.mmu.get_status(0)["flowguard"]["enabled"])
        self.assertEqual(p.endpoint.opened, 0)

    def test_flowguard_stream_uses_pinned_extruder_step_history(self):
        from klippy.kinematics.extruder import PrinterExtruder, ExtruderStepper
        from klippy.extras.cfs_happy_hare.flowguard import PrintStream
        stamps = []
        ext = PrinterExtruder.__new__(PrinterExtruder)
        ext.trapq = object()
        ext.extruder_stepper = ExtruderStepper.__new__(ExtruderStepper)
        ext.extruder_stepper.stepper = SimpleNamespace(
            get_trapq=lambda: ext.trapq,
            get_past_mcu_position=lambda t: stamps.append(t) or int(round(t*1000)),
            mcu_to_commanded_position=lambda pos: pos/100.)
        head = SimpleNamespace(get_extruder=lambda: ext)
        mcu = SimpleNamespace(estimated_print_time=lambda now: now+3.)
        self.pc14(True)
        stream = PrintStream(2, 15, head, mcu, self.p.mmu.cfs_inputs["toolhead_runout_pin"])
        for now in (1., 1.1, 1.2):
            stream.sample(now, started=now-.05, mode=2, hub=4, inlets=15, buffer=0, wheel=-10.)
        self.assertEqual(stamps, [4., 4.1, 4.2])
        self.assertEqual(stream.draw, 2.)
        self.assertEqual((self.moves, self.port.frames, self.heat), ([], [], []))

    def test_native_flowguard_has_no_bus_writes_or_extra_polling(self):
        traces = []
        for enabled in (False, True):
            self.setup_printer()
            if not enabled:
                self.run_code("MMU_FLOWGUARD ENABLE=0")
            readings = []
            original = self.port.respond

            def observe(frame):
                if self.box.print_enabled:
                    readings.append(self.status())
                return original(frame)

            self.port.respond = observe
            self.loaded()
            self.clean()
            traces.append(list(self.port.frames))
            self.assertTrue(readings)
            self.assertEqual(any(s["flowguard"]["active"] for s in readings), enabled)
            if enabled:
                live = [s for s in readings if s["flowguard"]["active"]]
                self.assertTrue(all(s["action"] == "Purging" for s in live))
                self.assertIn("compressed", [s["sync_feedback_state"] for s in live])
                self.assertIn("neutral", [s["sync_feedback_state"] for s in live])
                self.assertEqual(self.status()["cfs_flowguard"]["refills"], 5)
                self.assertEqual(self.status()["cfs_flowguard"]["gate"], 2)
                self.assertGreater(self.status()["flowguard"]["max_clog"], 0.)
            self.assertFalse(self.status()["flowguard"]["active"])
            self.assertFalse(self.status()["flowguard"]["trigger"])
        self.assertEqual(traces[0], traces[1])

    def test_native_flowguard_faults_latch_and_idle_without_auto_recovery(self):
        for failure, trigger in (("starved", "tangle"), ("compressed", "clog"), ("missing", "fault"),
                                 ("route", "fault"), ("switch", "fault"), ("overfeed", "fault"),
                                 ("disabled", "")):
            with self.subTest(failure=failure):
                self.setup_printer()
                if failure == "disabled":
                    self.run_code("MMU_FLOWGUARD ENABLE=0")
                self.empty()
                original = self.move
                attempted = []

                def stalled(target, speed):
                    original(target, speed)
                    if not self.box.print_enabled:
                        return
                    draw = self.pos[3] - self.start_e
                    attempted.append(draw)
                    if failure == "compressed" and draw >= 27:
                        self.box.buffer_state = 1
                    if failure in ("starved", "missing", "disabled"):
                        self.box.wheel_position = self.start_wheel
                        self.box.buffer_state = int(draw >= 26 and failure != "missing") * 2
                    if failure == "route":
                        self.box.connected_mask = 8
                    if failure == "switch":
                        self.pc14(False)
                    if failure == "overfeed" and draw >= 27:
                        self.box.wheel_position = self.start_wheel - 37.

                self.p.objects["toolhead"].manual_move = stalled
                self.rejected("MMU_LOAD TOOL=0")
                s = self.status()
                self.assertEqual(s["flowguard"]["trigger"], trigger)
                self.assertEqual(s["sync_feedback_state"], "inactive" if trigger else "disabled")
                self.assertFalse(s["flowguard"]["active"])
                self.assertTrue(s["cfs_faulted"] and s["motion_locked"] and s["is_paused"])
                self.assertEqual(s["filament"], "Unknown")
                self.assertEqual([w for w in self.writes if w[0] == Command.BOX_MODE],
                                 [(4, 4, 0), (4, 0, 1)])
                self.assertEqual(attempted[-1], {"starved": 26, "disabled": 26, "missing": 32,
                                                 "compressed": 33, "overfeed": 27}.get(failure, 2))
                self.assertEqual(self.pos[:3], [188., 303.5, 40.])
                self.clean()
                before = (list(self.moves), list(self.port.frames))
                self.run_code("MMU_FLOWGUARD")
                self.rejected("MMU_FLOWGUARD ENABLE=0", "RESUME", "T0", "MMU_LOAD")
                self.assertEqual((self.moves, self.port.frames), before)
                self.assertEqual(self.status()["flowguard"], s["flowguard"])

    def test_native_flowguard_does_not_retry_mode_writes_on_link_fault(self):
        for failure in ("lost_print", "lost_idle", "drifting_idle", "lost_wheel"):
            with self.subTest(failure=failure):
                self.setup_printer()
                self.empty()
                original = self.port.respond

                def fault(frame):
                    reply = original(frame)
                    if frame.function == Command.BOX_MODE:
                        if self.box.print_enabled and failure == "lost_print":
                            return None
                        if not self.box.print_enabled:
                            if failure == "lost_idle":
                                return None
                            self.box.wheel_position -= 4.
                    if (frame.function == Command.MEASURING_WHEEL and self.box.print_enabled
                            and failure == "lost_wheel"):
                        return None
                    return reply

                self.port.respond = fault
                self.rejected("MMU_LOAD TOOL=0")
                s = self.status()
                self.assertEqual(s["flowguard"]["trigger"], "fault")
                self.assertFalse(s["flowguard"]["active"])
                self.assertTrue(s["is_paused"] and s["motion_locked"] and s["cfs_faulted"])
                self.assertFalse(s["cfs_serial_open"])
                self.assertEqual(self.hot["target"], 0.)
                expected = [(4, 4, 0)]
                if failure in ("lost_idle", "drifting_idle"):
                    expected.append((4, 0, 1))
                self.assertEqual([w for w in self.writes if w[0] == Command.BOX_MODE], expected)
                # A lost reply cannot establish mode or stop, even on a quiet wheel.
                self.assertEqual(self.pos[:3], [188., 303.5, 40.])

    def test_native_cancel_during_active_feed(self):
        self.empty()
        queued = []
        self.p.gcode.run_script = queued.append
        self.fault = "cancel_after_prepare"
        self.rejected("T0")
        self.assertEqual(queued, ["CANCEL_PRINT"])
        self.assertEqual([w[2] for w in self.writes if w[2] != 5], [0, 4, 6])
        before = (list(self.writes), list(self.moves))
        self.run_code(queued.pop())
        self.assertEqual(self.status()["print_state"], "cancelled")
        self.assertEqual(self.status()["filament"], "Unknown")
        self.rejected("RESUME", "MMU_LOAD", "MMU_RECOVER LOADED=0")
        self.assertEqual((self.writes, self.moves), before)
        self.assertEqual(self.heat, [])
        self.assertTrue(self.status()["cfs_faulted"])
        self.clean()

    def held_arrival(self, home, *, receipt=True, gates="2", feed_options=""):
        self.setup_printer(gates=gates, mapping=(0, 1, 2, 3), feed_options=feed_options)
        self.p.clock.time = 110.
        self.box.connected_mask, self.box.inlet_mask, self.box.buffer_state = 4, 15, 1
        self.pos[3] = 0.
        self.saved_e = self.coords._get_gcode_position()[3]
        self.stepper = {"extruder": False}
        self.p.objects["stepper_enable"] = SimpleNamespace(get_status=lambda now: dict(steppers=self.stepper))
        # A real legacy PC14 watcher starts high with no edge since startup.
        sensor = self.p.mmu.cfs_inputs["toolhead_runout_pin"]
        sensor.level = True
        sensor._edges.clear()
        sensor._count = 0
        self.recovery = "MMU_LOAD RECOVERY_GATE=2 CONFIRM=ARRIVED_AT_CUTOFF"
        self.run_code("MMU_CHECK_GATES")
        directory = Path(home)/".cfs-happy-hare"
        directory.mkdir(mode=0o700, exist_ok=True)
        self.receipt = directory/"warmup.json"
        self.payload = dict(pid=os.getpid(), checked=self.status()["cfs_gates"]["captured_at"],
                            identity=warmup_recovery.identity_tag((UID, VERSION)), history=warmup_history())
        if receipt:
            self.receipt.write_text(json.dumps(self.payload))
            self.receipt.chmod(0o600)
        self.marker = warmup_recovery.incident_path(directory, 10.)

    def held_neutral(self, home):
        self.held_arrival(home)
        self.box.wheel_position = -129.844
        self.box.buffer_state = 0
        self.run_code("MMU_CHECK_GATES")
        self.payload.update(checked=self.status()["cfs_gates"]["captured_at"],
                            operator="SLOT3_PETG_NEUTRAL_QUIET", neutral=[])
        for t in (70., 90.):
            check = json.loads(json.dumps(self.payload["history"]["checks"][0]))
            check["pc14"]["cfs_pc14_watch"].update(edge_count=0, edges=[])
            check["state"]["mmu"].update(cfs_faulted=False, print_state="ready")
            check["state"]["toolhead"].update(print_time=0, position=[0.]*4)
            check["state"]["extruder"].update(temperature=30.)
            check["readings"] = [[t+i*.2, 4, 15, 0, -129.844] for i in range(17)]
            self.payload["neutral"].append(check)
        self.receipt.write_text(json.dumps(self.payload))
        self.recovery = self.recovery.replace("ARRIVED_AT_CUTOFF", "NEUTRAL_AT_CUTOFF")

    def test_normal_load_uses_neutral_grip_only_after_qualified_capture(self):
        for grip_succeeds in (True, False):
            with self.subTest(grip_succeeds=grip_succeeds):
                self.setup_printer(gates="2", mapping=(0, 1, 2, 3))
                self.empty()
                origin = self.pos[3]
                move = self.p.objects["toolhead"].manual_move
                respond = self.port.respond
                settling_reads = 0
                captured = False

                def tension(target, speed):
                    move(target, speed)
                    if grip_succeeds and not self.box.print_enabled and self.pos[3] == origin + 22.:
                        self.box.buffer_state = 2

                def wire(frame):
                    nonlocal settling_reads, captured
                    if frame.function == Command.BUFFER_STATE and captured and not self.heat:
                        settling_reads += 1
                        if settling_reads == 5:
                            self.box.buffer_state = 0
                    reply = respond(frame)
                    if frame.function == Command.FEED and frame.data[1] == 6:
                        captured = True
                    if frame.function == Command.BOX_MODE and self.box.print_enabled:
                        self.assertEqual(self.pos[3], origin + 22.)
                        self.assertTrue(self.status()["cfs_load"]["grip"]["neutral_to_tension"])
                        self.start_wheel -= 26.
                        self.box.wheel_position = self.start_wheel
                        self.box.buffer_state = 1
                    return reply

                self.p.objects["toolhead"].manual_move = tension
                self.port.respond = wire
                if grip_succeeds:
                    self.run_code("MMU_LOAD TOOL=2")
                    status = self.status()
                    self.assertEqual((status["filament"], status["tool"], status["gate"]), ("Loaded", 2, 2))
                    self.assertEqual(status["cfs_load"]["arrival"]["buffer_state"], 0)
                    self.assertEqual(status["cfs_load"]["nozzle"]["refills"][0]["e"], 0)
                else:
                    self.rejected("MMU_LOAD TOOL=2")
                    self.assertTrue(self.status()["cfs_faulted"])
                    self.assertEqual(self.pos[3], origin + 26.)
                    self.assertTrue(all(f[0] == Command.FEED for f in self.writes))
                stages = [f[2] for f in self.writes if f[0] == Command.FEED]
                self.assertEqual(stages[:2], [0, 4])
                self.assertEqual(stages[-1], 6)
                self.assertEqual(stages.count(6), 1)
                self.clean()

    def test_resumed_neutral_draw_reuses_16_mm_and_never_repeats_feed(self):
        for tension, restarted in ((True, False), (False, False), (True, True)):
            with self.subTest(tension=tension, restarted=restarted), TemporaryDirectory() as home, patch.object(
                    warmup_recovery.Path, "home", return_value=Path(home)):
                self.held_arrival(home, receipt=False, gates="0, 1, 2, 3")
                prior = neutral_macro_stop()
                edge, _, _, arrival = warmup_recovery.settled_neutral_arrival(prior)
                evidence = stopped_neutral_draw(arrival)
                wheel, _, _ = warmup_recovery.partial_neutral_draw(evidence, edge, arrival)
                self.box.wheel_position, self.box.inlet_mask, self.box.buffer_state = wheel, 14, 0
                if restarted:
                    self.p.clock.time = 8.
                self.run_code("MMU_CHECK_GATES")
                self.payload.pop("history")
                self.payload.update(checked=self.status()["cfs_gates"]["captured_at"],
                                    operator="SLOT3_PETG_NEUTRAL_QUIET", settled_neutral=prior,
                                    partial_neutral_draw=evidence)
                if restarted:
                    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                    self.payload["host_reboot"] = restart_readings(boot_id)
                self.receipt.write_text(json.dumps(self.payload))
                self.receipt.chmod(0o600)
                cmd = self.recovery.replace("ARRIVED_AT_CUTOFF", "NEUTRAL_AT_CUTOFF")
                self.rejected(cmd)  # Requires the original consumed-arrival marker.
                self.assertEqual(self.writes, [])
                marker = warmup_recovery.incident_path(self.receipt.parent, edge)
                marker.touch(mode=0o600)
                move, respond = self.p.objects["toolhead"].manual_move, self.port.respond

                def draw(target, speed):
                    move(target, speed)
                    if tension and not self.box.print_enabled and self.pos[3] == 6.:
                        self.box.buffer_state = 2

                def refill(frame):
                    self.assertNotIn(frame.function, (Command.FEED, Command.RETRACT))
                    reply = respond(frame)
                    if frame.function == Command.BOX_MODE and self.box.print_enabled:
                        self.assertEqual(self.status()["cfs_load"]["grip"]["extruded_mm"], 22)
                        self.start_wheel -= 26.
                        self.box.wheel_position = self.start_wheel
                        self.box.buffer_state = 1
                    return reply

                self.p.objects["toolhead"].manual_move = draw
                self.port.respond = refill
                if tension:
                    self.run_code(cmd)
                    self.assertEqual(self.status()["filament"], "Loaded")
                    self.assertEqual(self.pos[3], 134.)
                    self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
                else:
                    self.rejected(cmd)
                    self.assertEqual(self.pos[3], 10.)
                    self.assertEqual(self.writes, [])
                self.assertTrue(marker.with_name(marker.name+"-draw16").exists())
                self.rejected(cmd)
                self.clean()

    def test_held_purge_counts_the_previous_refill_and_skips_feed_and_grip(self):
        for start_buffer in (0, 1):
            with self.subTest(start_buffer=start_buffer):
                self.check_held_purge(start_buffer)

    def test_partial_purge_finishes_only_the_remaining_80_mm(self):
        self.check_held_purge(0, partial=True)

    def test_partial_purge_finishes_eight_mm_in_idle_after_the_sixth_refill(self):
        self.check_held_purge(0, partial=True, idle_tail=True)

    def check_held_purge(self, start_buffer, *, partial=False, idle_tail=False):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False, gates="0, 1, 2, 3")
            prior = neutral_macro_stop()
            edge, _, _, arrival = warmup_recovery.settled_neutral_arrival(prior)
            earlier = stopped_neutral_draw(arrival)
            finished_refill = stopped_refill()
            released, _, first, grip = warmup_recovery.stopped_first_refill(
                finished_refill, -530.004, (-530.003173828125, -530.))
            evidence = stopped_after_48(first, grip, released) if partial else finished_refill
            self.box.wheel_position = evidence["checks"][-1]["wheel"] + (.004 if start_buffer == 0 else 0.)
            self.box.inlet_mask = 14
            self.box.buffer_state = start_buffer
            self.run_code("MMU_CHECK_GATES")
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            self.payload.pop("history")
            self.payload.update(checked=self.status()["cfs_gates"]["captured_at"],
                                operator="SLOT3_PETG_NEUTRAL_QUIET", settled_neutral=prior,
                                partial_neutral_draw=earlier, host_reboot=restart_readings(boot_id),
                                stopped_first_refill=finished_refill)
            if start_buffer == 0:
                latest = self.status()["cfs_gates"]
                self.payload["neutral_purge_checks"] = [dict(latest, captured_at=latest["captured_at"]-2.), latest]
            if partial:
                self.payload["stopped_partial_purge"] = evidence
            self.receipt.write_text(json.dumps(self.payload))
            self.receipt.chmod(0o600)
            marker = warmup_recovery.incident_path(self.receipt.parent, edge)
            marker.touch(mode=0o600)
            command = "MMU_LOAD RECOVERY_GATE=2 CONFIRM=PURGE_AT_CUTOFF"
            self.rejected(command)  # The completed-grip marker is mandatory.
            self.assertEqual(self.writes, [])
            marker = marker.with_name(marker.name + "-draw16")
            marker.touch(mode=0o600)
            if partial:
                marker = marker.with_name(marker.name + "-purge")
                marker.touch(mode=0o600)
            respond = self.port.respond
            idle_at = []

            def wire(frame):
                self.assertNotIn(frame.function, (Command.FEED, Command.RETRACT))
                if frame.function == Command.BOX_MODE and frame.data[1] == 0:
                    self.assertEqual(self.pos[3], 0.)
                if frame.function == Command.BOX_MODE and frame.data[1] == 1:
                    idle_at.append(self.pos[3])
                return respond(frame)

            self.port.respond = wire
            if idle_tail:
                move = self.p.objects["toolhead"].manual_move
                def short_refills(target, speed):
                    previous = self.pos[3]
                    move(target, speed)
                    if self.box.print_enabled and previous != self.pos[3]:
                        count, remainder = divmod(self.pos[3]-self.start_e, 24.)
                        self.box.wheel_position = self.start_wheel - 24.*count
                        self.box.buffer_state = int(count > 0 and remainder <= 2.)
                self.p.objects["toolhead"].manual_move = short_refills
            self.run_code(command)
            self.rejected(command)
            status = self.status()
            self.assertTrue(marker.with_name(marker.name+("-48" if partial else "-purge")).exists())
            self.assertEqual(status["filament"], "Loaded")
            self.assertEqual(self.pos[3], 80. if partial else 128.)
            self.assertEqual(self.heat, [260, 0])
            report = status["cfs_load"]["nozzle"]
            self.assertTrue(report["recovered_initial_refill"])
            self.assertEqual(report["start_buffer"], start_buffer)
            self.assertEqual(report["refill_count"], len(report["refills"]))
            self.assertAlmostEqual(report["refills"][0]["forward_mm"], 23.6)
            self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
            if idle_tail:
                self.assertEqual((idle_at, report["refill_count"]), ([72.], 6))
            self.clean()

    def test_resume_settled_neutral_slot_three_without_dispatching_feed(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False, gates="0, 1, 2, 3")
            self.box.wheel_position, self.box.inlet_mask, self.box.buffer_state = -530., 14, 0
            self.run_code("MMU_CHECK_GATES")
            self.payload.pop("history")
            self.payload.update(checked=self.status()["cfs_gates"]["captured_at"],
                                operator="SLOT3_PETG_NEUTRAL_QUIET", settled_neutral=neutral_macro_stop())
            self.receipt.write_text(json.dumps(self.payload))
            self.receipt.chmod(0o600)
            self.rejected("MMU_LOAD TOOL=2", self.recovery)
            move, respond = self.p.objects["toolhead"].manual_move, self.port.respond

            def draw(target, speed):
                move(target, speed)
                if not self.box.print_enabled and self.pos[3] == 22.:
                    self.box.buffer_state = 2

            def refill(frame):
                self.assertNotIn(frame.function, (Command.FEED, Command.RETRACT))
                reply = respond(frame)
                if frame.function == Command.BOX_MODE and self.box.print_enabled:
                    self.assertTrue(self.status()["cfs_load"]["grip"]["neutral_to_tension"])
                    self.start_wheel -= 26.
                    self.box.wheel_position = self.start_wheel
                    self.box.buffer_state = 1
                return reply

            self.p.objects["toolhead"].manual_move = draw
            self.port.respond = refill
            command = self.recovery.replace("ARRIVED_AT_CUTOFF", "NEUTRAL_AT_CUTOFF")
            self.run_code(command)
            self.rejected(command)
            self.assertEqual((self.status()["filament"], self.status()["tool"]), ("Loaded", 2))
            self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
            self.assertTrue(warmup_recovery.incident_path(self.receipt.parent, 13.5).exists())
            self.clean()

    def test_resume_slot_two_warmup_release_through_happy_hare_without_feed(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False, gates="0, 1, 2, 3", feed_options="native_feed_max_mm: 1500\n")
            history = released_warmup_record()
            for sample in (*history["before_home"], *history["after_home"]):
                sample["captured_at"] += 45.
            self.box.connected_mask, self.box.inlet_mask, self.box.buffer_state = 2, 14, 0
            self.start_wheel = self.box.wheel_position = history["after_home"][-1]["wheel"]
            self.run_code("MMU_CHECK_GATES")
            command = "MMU_LOAD RECOVERY_GATE=1 CONFIRM=NEUTRAL_AT_CUTOFF"
            self.rejected(command, "T1")
            self.assertEqual((self.writes, self.moves, self.heat), ([], [], []))
            self.payload.update(checked=self.status()["cfs_gates"]["captured_at"],
                                operator="SLOT2_PETG_NEUTRAL_QUIET", released_warmup=history)
            self.run_code("MMU_CHECK_GATES")
            self.payload["checked"] = self.status()["cfs_gates"]["captured_at"]
            self.receipt.write_text(json.dumps(self.payload))
            self.receipt.chmod(0o600)
            move, respond = self.p.objects["toolhead"].manual_move, self.port.respond

            def draw(target, speed):
                move(target, speed)
                if not self.box.print_enabled and self.pos[3] == 24.:
                    self.box.buffer_state = 2

            def refill(frame):
                self.assertNotIn(frame.function, (Command.FEED, Command.RETRACT))
                reply = respond(frame)
                if frame.function == Command.BOX_MODE and self.box.print_enabled:
                    self.assertTrue(self.status()["cfs_load"]["grip"]["neutral_to_tension"])
                    self.start_wheel -= 24.
                    self.box.wheel_position = self.start_wheel
                    self.box.buffer_state = 1
                return reply

            self.p.objects["toolhead"].manual_move = draw
            self.port.respond = refill
            self.run_code(command)
            self.rejected(command)
            status = self.status()
            self.assertEqual((status["filament"], status["tool"], status["gate"]), ("Loaded", 1, 1))
            self.assertEqual(self.writes, [(4, 2, 0), (4, 0, 1)])
            self.assertEqual(self.heat, [260, 0])
            self.assertTrue(self.marker.exists())
            self.clean()

    def test_native_warmup_neutral_requires_grip_then_counted_refill(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_neutral(home)
            self.rejected(self.recovery.replace("NEUTRAL", "ARRIVED"), "MMU_LOAD TOOL=2", "T2")
            move = self.p.objects["toolhead"].manual_move
            respond = self.port.respond

            def tension(target, speed):
                move(target, speed)
                if not self.box.print_enabled and self.pos[3] == 22.:
                    self.box.buffer_state = 2

            def refill(frame):
                reply = respond(frame)
                if frame.function == Command.BOX_MODE and self.box.print_enabled:
                    self.assertEqual(self.pos[3], 22.)
                    self.assertTrue(self.status()["cfs_load"]["grip"]["neutral_to_tension"])
                    self.start_wheel -= 26.
                    self.box.wheel_position = self.start_wheel
                    self.box.buffer_state = 1
                return reply

            self.p.objects["toolhead"].manual_move = tension
            self.port.respond = refill
            self.run_code(self.recovery)
            self.clean()
            s = self.status()
            self.assertEqual((s["filament"], s["tool"], s["gate"]), ("Loaded", 2, 2))
            self.assertEqual(self.pos, [188., 285., 40., 150.])
            self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
            self.assertEqual(self.heat, [260, 0])
            self.assertTrue(self.marker.exists())
            self.assertEqual(s["cfs_load"]["nozzle"]["refills"][0]["e"], 0)
            self.assertNotIn("warmup", s["cfs_load"]["cycle"])
            self.held_arrival(home)
            self.rejected(self.recovery)

    def test_slot_two_warmup_switches_to_neutral_grip_before_the_first_e_step(self):
        for transition in ("stays_neutral", "compression_returns", "tension", "switch_clears"):
            with self.subTest(transition=transition):
                self.setup_printer(gates="1", mapping=(0, 1, 2, 3))
                self.box.inlet_mask = 14
                self.empty()
                origin = self.pos[3]
                move, respond = self.p.objects["toolhead"].manual_move, self.port.respond
                samples = 0

                def draw(target, speed):
                    previous = self.pos[3]
                    move(target, speed)
                    if self.pos[3] != previous and not self.box.print_enabled:
                        capture = self.status()["cfs_load"]["capture"]
                        self.assertEqual(capture["kind"], "neutral_grip")
                        if self.pos[3] == origin + 24.:
                            self.box.buffer_state = 2

                def wire(frame):
                    nonlocal samples
                    owner = self.p.mmu.native.current
                    if (frame.function == Command.BUFFER_STATE and owner.capture.get("phase") == "warmup"
                            and owner.cycle["stage"] == "grip"):
                        samples += 1
                        self.assertEqual(self.pos[3], origin)
                        self.hot["temperature"] = 60. if samples < 5 else 260.
                        if samples == 3:
                            self.box.buffer_state = 2 if transition == "tension" else 0
                            if transition == "switch_clears":
                                self.pc14(False)
                        elif samples == 4 and transition == "compression_returns":
                            self.box.buffer_state = 1
                    reply = respond(frame)
                    if frame.function == Command.BOX_MODE and self.box.print_enabled:
                        self.assertEqual(self.pos[3], origin + 24.)
                        self.box.wheel_position = self.start_wheel = self.start_wheel - 24.
                        self.box.buffer_state = 1
                    return reply

                self.p.objects["toolhead"].manual_move = draw
                self.port.respond = wire
                if transition == "stays_neutral":
                    self.run_code("T1")
                    s = self.status()
                    self.assertEqual((s["filament"], s["gate"]), ("Loaded", 1))
                    load = s["cfs_load"]
                    self.assertTrue(load["cycle"]["warmup_buffer_released"])
                    self.assertEqual(load["grip"]["extruded_mm"], 24)
                    self.assertTrue(load["grip"]["neutral_to_tension"])
                    self.assertEqual(load["nozzle"]["refills"][0]["e"], 0)
                    self.assertEqual([w for w in self.writes if w[0] == Command.BOX_MODE],
                                     [(4, 2, 0), (4, 0, 1)])
                else:
                    self.rejected("T1")
                    s = self.status()
                    self.assertEqual((s["filament"], s["motion_locked"]), ("Unknown", True))
                    self.assertEqual(self.pos[3], origin)
                    self.assertFalse(any(w[0] == Command.BOX_MODE for w in self.writes))
                self.assertEqual(self.heat, [260, 0])
                self.assertEqual(self.writes.count((Command.FEED, 2, 6, 0)), 1)
                self.clean()

    def test_native_purge_finishes_a_short_sixth_refill_remainder_only_in_idle(self):
        for result in ("neutral", "long_remainder", "tension", "stays_compressed"):
            with self.subTest(result=result), TemporaryDirectory() as home, patch.object(
                    warmup_recovery.Path, "home", return_value=Path(home)):
                self.held_neutral(home)
                move = self.p.objects["toolhead"].manual_move
                respond = self.port.respond
                last_refill = 116 if result == "long_remainder" else 122
                refill_draws = (0, 24, 48, 74, 98, last_refill)
                idle_at = []
                tail_steps = []
                final_step_time = None

                def draw(target, speed):
                    nonlocal final_step_time
                    old = self.pos[3]
                    move(target, speed)
                    if self.pos[3] == old:
                        return
                    if self.box.print_enabled:
                        e = self.pos[3] - self.start_e
                        self.box.wheel_position = self.start_wheel - 24. * sum(x <= e for x in refill_draws)
                        self.box.buffer_state = int(e in refill_draws)
                    elif idle_at:
                        tail_steps.append(self.pos[3] - old)
                        self.box.buffer_state = 2 if result == "tension" else 1
                        final_step_time = self.p.clock.now()
                    elif self.pos[3] == 24.:
                        self.box.buffer_state = 2

                def wire(frame):
                    if (frame.function == Command.BUFFER_STATE and result == "neutral"
                            and len(tail_steps) == 4 and self.p.clock.now() - final_step_time >= 1.5):
                        self.box.buffer_state = 0
                    reply = respond(frame)
                    if frame.function == Command.BOX_MODE:
                        if self.box.print_enabled:
                            self.assertEqual(self.pos[3], 24.)
                            self.box.wheel_position = self.start_wheel - 24.
                            self.box.buffer_state = 1
                        else:
                            idle_at.append(self.pos[3])
                    return reply

                self.p.objects["toolhead"].manual_move = draw
                self.port.respond = wire
                if result == "neutral":
                    self.run_code(self.recovery)
                else:
                    self.rejected(self.recovery)
                status = self.status()
                nozzle = status["cfs_load"]["nozzle"]
                self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
                self.assertEqual(idle_at, [24. + last_refill])
                self.assertEqual(nozzle["refill_count"], 6)
                expected_steps = {"neutral": 4, "long_remainder": 0, "tension": 1, "stays_compressed": 4}[result]
                self.assertEqual(tail_steps, [1.] * expected_steps)
                self.assertEqual(nozzle["commanded_mm"], last_refill + expected_steps)
                self.assertEqual(self.heat, [260, 0])
                if result == "neutral":
                    self.assertEqual((status["filament"], status["tool"]), ("Loaded", 2))
                    self.assertFalse(status["is_paused"])
                    self.assertEqual(nozzle["idle_tail_mm"], 4)
                    self.assertEqual(nozzle["buffer"], 0)
                else:
                    self.assertEqual(status["filament"], "Unknown")
                    self.assertTrue(status["is_paused"] and status["motion_locked"])
                self.clean()

    def test_native_warmup_neutral_no_tension_never_starts_print(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_neutral(home)
            self.rejected(self.recovery, self.recovery)
            self.assertTrue(self.status()["cfs_faulted"])
            self.assertEqual(self.pos[3], 26.)
            self.assertEqual(self.writes, [])
            self.clean()

    def test_native_warmup_neutral_rejects_unverified_change(self):
        for fault in ("missing", "short", "gap", "changed", "advance", "reverse", "edge", "operator",
                      "hot", "drive", "expired", "level", "inlet", "wheel", "early"):
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.object(
                    warmup_recovery.Path, "home", return_value=Path(home)):
                self.held_neutral(home)
                first, last = self.payload["neutral"]
                if fault == "missing":
                    self.payload["neutral"].pop()
                if fault == "short":
                    first["readings"].pop()
                    first["readings"].pop()
                if fault == "gap":
                    first["readings"].pop(5)
                if fault == "changed":
                    first["readings"][0][4] -= .004
                if fault in ("advance", "reverse"):
                    for w in (first, last):
                        for r in w["readings"]:
                            r[4] = -130.01 if fault == "advance" else -129.74
                    self.box.wheel_position = r[4]
                    self.run_code("MMU_CHECK_GATES")
                    self.payload["checked"] = self.status()["cfs_gates"]["captured_at"]
                if fault == "edge":
                    last["pc14"]["cfs_pc14_watch"]["edge_count"] = 2
                if fault == "operator":
                    self.payload["operator"] = "unknown"
                if fault == "hot":
                    last["state"]["extruder"]["target"] = 260.
                if fault == "drive":
                    first["state"]["stepper_enable"]["steppers"]["extruder"] = True
                if fault == "expired":
                    self.p.clock.time += 1801.
                    self.run_code("MMU_CHECK_GATES")
                    self.payload["checked"] = self.status()["cfs_gates"]["captured_at"]
                if fault == "level":
                    last["readings"][1][3] = 1
                if fault == "inlet":
                    first["readings"][2][2] = 7
                if fault == "wheel":
                    self.box.wheel_position += 3.1
                if fault == "early":
                    self.box.buffer_state = 2
                self.receipt.write_text(json.dumps(self.payload))
                self.rejected(self.recovery)
                self.assertFalse(self.moves or self.heat or self.writes)
                self.assertEqual(self.marker.exists(), fault in ("wheel", "early"))

    def _warmup_drift(self, total):
        # Force a slow ramp while the compressed path is in IDLE. Hold
        # the resulting wheel position across grip and leave PRINT alone.
        original = self.port.respond
        sample = 0
        def drift(frame):
            nonlocal sample
            if (self.hot["target"] and frame.function == Command.MEASURING_WHEEL
                    and self.p.mmu.native.current.cycle["stage"] == "grip" and sample < 50):
                sample += 1
                self.box.wheel_position += total / 50
                self.hot["temperature"] = 120. if sample < 50 else 260.
            return original(frame)
        self.port.respond = drift

    def test_native_warmup_qualifies_only_compressed_slot3_petg(self):
        for gate in (0, 2):
            with self.subTest(gate=gate):
                self.setup_printer()
                self.empty()
                self._warmup_drift(3.008)
                if gate == 2:
                    self.run_code("MMU_LOAD TOOL=0")
                    s = self.status()
                    self.assertEqual(s["filament"], "Loaded")
                    # The two endpoints are float32 on the wire (one ULP at
                    # this fixture's wheel position is about 0.000122 mm).
                    self.assertAlmostEqual(s["cfs_load"]["cycle"]["warmup"]["span_mm"], 3.008, delta=.000123)
                    self.assertLessEqual(s["cfs_load"]["grip"]["wheel_span"], .003)
                else:
                    self.rejected("MMU_LOAD TOOL=1")
                    self.assertEqual(self.pos[3], 66.5)
                    self.assertTrue(self.status()["cfs_faulted"])
                self.clean()

    def test_native_warmup_recovery_bounds_drift_from_original_anchor(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home)
            self._warmup_drift(3.02)
            self.rejected(self.recovery)
            self.assertTrue(self.marker.exists() and self.status()["cfs_faulted"])
            self.assertFalse(self.writes)
            self.assertEqual(self.pos[3], 0.)
            self.assertLessEqual(self.status()["cfs_load"]["capture_samples"][-1]["span_mm"], 3.02)
            self.clean()

    def test_native_recovery_after_arrival_handoff_only_runs_grip_and_purge(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False)
            self.box.inlet_mask, self.box.wheel_position = 14, -529.978
            self.run_code("MMU_CHECK_GATES")
            self.payload.pop("history")
            self.payload.update(stopped_arrival_handoff=arrival_handoff_stop(),
                                operator="SLOT3_PETG_ARRIVAL_QUIET",
                                checked=self.status()["cfs_gates"]["captured_at"])
            self.receipt.write_text(json.dumps(self.payload))
            self.receipt.chmod(0o600)
            self.run_code(self.recovery)
            status = self.status()
            self.assertEqual((status["filament"], status["gate"], status["tool"]), ("Loaded", 2, 2))
            self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
            self.assertTrue(warmup_recovery.incident_path(self.receipt.parent, 13.5).is_file())
            self.rejected(self.recovery)
            self.clean()

    def test_native_arrival_grip_resumes_after_eleven_mm(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False)
            history, prior, draw = partial_arrival_draw()
            self.box.inlet_mask, self.box.buffer_state = 14, 0
            self.box.wheel_position = draw["checks"][-1]["wheel"]
            self.run_code("MMU_CHECK_GATES")
            self.payload.pop("history")
            self.payload.update(stopped_arrival_handoff=history, arrival_reading=prior, partial_arrival_draw=draw,
                                operator="SLOT3_PETG_ARRIVAL_QUIET", checked=self.status()["cfs_gates"]["captured_at"])
            self.receipt.write_text(json.dumps(self.payload))
            self.receipt.chmod(0o600)
            cmd = self.recovery.replace("ARRIVED_AT_CUTOFF", "NEUTRAL_AT_CUTOFF")
            self.rejected(cmd)
            self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))
            marker = warmup_recovery.incident_path(self.receipt.parent, 13.5)
            marker.touch(mode=0o600)
            move, respond = self.p.objects["toolhead"].manual_move, self.port.respond

            def draw_remaining(target, speed):
                old = self.pos[3]
                move(target, speed)
                if not self.box.print_enabled and self.pos[3] != old:
                    # Each observed step stays in its local band, but the
                    # encoder drift across steps exceeds the old 0.003 mm.
                    self.box.wheel_position -= .0007
                    if self.pos[3] == 11.:
                        self.box.buffer_state = 2

            def refill(frame):
                self.assertNotIn(frame.function, (Command.FEED, Command.RETRACT))
                reply = respond(frame)
                if frame.function == Command.BOX_MODE and self.box.print_enabled:
                    self.assertEqual(self.status()["cfs_load"]["grip"]["extruded_mm"], 22)
                    self.start_wheel -= 26.
                    self.box.wheel_position = self.start_wheel
                    self.box.buffer_state = 1
                return reply

            self.p.objects["toolhead"].manual_move = draw_remaining
            self.port.respond = refill
            self.run_code(cmd)
            self.assertEqual(self.status()["filament"], "Loaded")
            self.assertEqual(self.pos, [188., 285., 40., 139.])
            self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
            self.assertTrue(marker.with_name(marker.name + "-draw11").exists())
            self.rejected(cmd)
            self.clean()

    def test_native_reconciles_observed_purge_with_only_idle_reads(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False)
            self.pos[:] = [0.] * 4
            self.geometry["homed_axes"] = ""
            self.box.inlet_mask, self.box.buffer_state = 14, 0
            self.box.wheel_position = -921.62
            self.box.air = (28, 30)
            stop, leave = visible_purge_records()
            receipt = self.receipt.with_name("loaded.json")
            original = warmup_recovery.incident_path(self.receipt.parent, 13.5)
            marker = original.with_name(original.name + "-draw11-purge")
            command = "MMU_RECOVER LOADED=1"
            self.rejected(command)
            record = dict(pid=os.getpid(), identity=self.payload["identity"], checked=self.p.clock.now(),
                          operator="VISIBLE_SLOT3_PETG", edge=13.5, stop=stop, exit=leave)
            receipt.write_text(json.dumps(record))
            receipt.chmod(0o600)
            self.rejected(command)
            marker.touch(mode=0o600)
            self.box.connected_mask = 2
            self.rejected(command)
            self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))
            self.assertEqual(self.status()["filament"], "Unknown")
            self.box.connected_mask = 4
            self.run_code(command)
            s = self.status()
            self.assertEqual((s["filament"], s["tool"], s["gate"], s["cfs_loaded_slot"]), ("Loaded", 2, 2, 3))
            self.assertEqual(s["cfs_nozzle_residual"], dict(material="PETG", temperature=260))
            self.assertTrue(s["motion_locked"] and marker.with_name(marker.name+"-loaded").exists())
            self.assertIsNone(self.p.mmu.native.print_source)
            self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))
            self.rejected(command)
            self.assertEqual(len(self.port.opened), self.port.closed)

    def test_native_reconciles_a_witnessed_purge_after_trace_loss_on_restart(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False)
            self.pos[:] = [0.] * 4
            self.geometry["homed_axes"] = ""
            self.box.inlet_mask, self.box.buffer_state, self.box.wheel_position = 14, 0, -1025.
            self.box.air = (28, 30)
            self.run_code("MMU_CHECK_GATES")
            latest = self.status()["cfs_gates"]
            before = dict(latest, captured_at=latest["captured_at"]-2.)
            watch = dict(available=True, level=True, edge_count=0, edges=[])
            state = dict(webhooks=dict(state="ready"), print_stats=dict(state="standby"),
                         virtual_sdcard=dict(is_active=False, file_path=None), pause_resume=dict(is_paused=False),
                         toolhead=dict(homed_axes="", position=[0.]*4, print_time=0.),
                         stepper_enable=dict(steppers=self.stepper), extruder=dict(target=0.), heater_bed=dict(target=0.),
                         cfs_pc14_watch=watch, mmu=dict(filament="Unknown", motion_locked=True, cfs_faulted=False,
                           cfs_serial_open=False, operation=None, flowguard=dict(active=False), cfs_gates=latest,
                           cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False)))
            path = self.receipt.with_name("loaded.json")
            witness = "1" * 32
            record = dict(pid=os.getpid(), identity=self.payload["identity"], checked=self.p.clock.now()+.01,
                          operator="VISIBLE_SLOT3_PETG_AFTER_RESTART", witness_id=witness, boot_id="wrong",
                          restart_check=dict(state=state, reads=[before, latest]))
            path.write_text(json.dumps(record))
            path.chmod(0o600)
            command = "MMU_RECOVER LOADED=1"
            self.rejected(command)
            record["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            path.write_text(json.dumps(record))
            self.run_code(command)
            stamp = path.with_name("loaded-witness-"+witness)
            self.assertTrue(stamp.is_file())
            self.assertEqual(self.status()["filament"], "Loaded")
            self.assertEqual(self.status()["cfs_loaded_slot"], 3)
            self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))
            self.assertTrue(self.status()["motion_locked"])
            self.assertIsNone(self.p.mmu.native.print_source)
            self.rejected(command)

    def test_native_purge_carries_the_actual_grip_and_the_stopped_initial_refill(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home, receipt=False)
            history, prior, draw, refill = stopped_arrival_refill()
            self.box.inlet_mask, self.box.buffer_state = 14, 1
            self.box.wheel_position = refill["checks"][-1]["wheel"]
            self.run_code("MMU_CHECK_GATES")
            self.payload.pop("history")
            self.payload.update(stopped_arrival_handoff=history, arrival_reading=prior, partial_arrival_draw=draw,
                                stopped_first_refill=refill, operator="SLOT3_PETG_ARRIVAL_QUIET",
                                checked=self.status()["cfs_gates"]["captured_at"])
            self.receipt.write_text(json.dumps(self.payload))
            self.receipt.chmod(0o600)
            cmd = "MMU_LOAD RECOVERY_GATE=2 CONFIRM=PURGE_AT_CUTOFF"
            original = warmup_recovery.incident_path(self.receipt.parent, 13.5)
            original.touch(mode=0o600)
            self.rejected(cmd)
            self.assertEqual((self.moves, self.writes, self.heat), ([], [], []))
            marker = original.with_name(original.name + "-draw11")
            marker.touch(mode=0o600)
            self.run_code(cmd)
            status = self.status()
            self.assertEqual(status["filament"], "Loaded")
            self.assertEqual(self.pos, [188., 285., 40., 127.])
            self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
            self.assertEqual(self.heat, [260, 0])
            report = status["cfs_load"]["nozzle"]
            self.assertEqual(report["initial_draw_mm"], 23)
            self.assertAlmostEqual(report["refills"][0]["forward_mm"], 23.705)
            self.assertTrue(marker.with_name(marker.name + "-purge").exists())
            self.rejected(cmd)
            self.clean()

    def test_native_warmup_recovery_no_feed_and_durable_one_use(self):
        with TemporaryDirectory() as home, patch.object(warmup_recovery.Path, "home", return_value=Path(home)):
            self.held_arrival(home)
            self.rejected("T2", "MMU_LOAD", "MMU_LOAD TOOL=2", "MMU_RECOVER LOADED=1",
                          self.recovery.replace("=2", "=1"), self.recovery.replace("ARRIVED", "GRIPPED"),
                          self.recovery+" TOOL=2", self.recovery+" RECOVERY_GATE=2", self.recovery+" SKIP_PURGE=1")
            self.assertFalse(self.marker.exists() or self.heat or self.moves or self.writes)
            original = self.port.respond
            def observed(frame):
                self.assertTrue(self.marker.is_file())
                if frame.function == Command.BOX_MODE and not self.box.print_enabled:
                    self.assertEqual(self.pos[3], 1.)
                    self.assertTrue(self.status()["cfs_load"]["grip"]["neutral"])
                return original(frame)
            self.port.respond = observed
            self.run_code(self.recovery)
            self.clean()
            s = self.status()
            self.assertEqual((s["filament"], s["tool"], s["cfs_confirmed_gate"]), ("Loaded", 2, 2))
            self.assertEqual(s["cfs_loaded_slot"], 3)
            self.assertEqual((s["cfs_counts"]["loads"], s["cfs_counts"]["unloads"]), (1, 0))
            self.assertEqual(self.writes, [(4, 4, 0), (4, 0, 1)])
            self.assertEqual(self.pos, [188., 285., 40., 150.])
            self.assertEqual(self.heat, [260, 0])
            self.assertNotIn("Cutting Tip", self.actions)
            self.assertEqual(s["cfs_load"]["trace"], [])
            self.assertTrue(s["cfs_load"]["nozzle"]["idle_verified"])
            self.rejected(self.recovery)
            self.held_arrival(home)
            self.rejected(self.recovery)
            self.assertFalse(self.writes or self.heat or self.moves)

    def test_native_warmup_recovery_invalid_approval_never_moves(self):
        for fault in ("missing", "wrong_pid", "mismatch", "stale", "identity", "permission", "pc14",
                      "prior_e", "hot", "changed_e", "extruder", "other_gate", "neutral", "unhomed"):
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.object(
                    warmup_recovery.Path, "home", return_value=Path(home)):
                self.held_arrival(home, receipt=fault != "missing")
                if fault == "wrong_pid":
                    self.payload["pid"] += 1
                elif fault == "mismatch":
                    self.payload["checked"] -= .1
                elif fault == "stale":
                    self.p.clock.time += 61.
                elif fault == "identity":
                    self.payload["identity"] = "wrong"
                elif fault == "permission":
                    self.receipt.chmod(0o644)
                elif fault == "pc14":
                    self.pc14(False)
                    self.pc14(True)
                    self.run_code("MMU_CHECK_GATES")
                    self.payload["checked"] = self.status()["cfs_gates"]["captured_at"]
                elif fault == "prior_e":
                    self.payload["history"]["stop"]["state"]["toolhead"]["position"][3] = 1.
                elif fault == "hot":
                    self.hot["temperature"] = 80.
                elif fault == "changed_e":
                    self.pos[3] = 1.
                elif fault == "extruder":
                    self.stepper["extruder"] = True
                elif fault == "other_gate":
                    self.p.mmu.gate_maps.ttg_map = [2, 1, 0, 3]
                elif fault == "neutral":
                    self.box.buffer_state = 0
                    self.run_code("MMU_CHECK_GATES")
                    self.payload["checked"] = self.status()["cfs_gates"]["captured_at"]
                elif fault == "unhomed":
                    self.geometry["homed_axes"] = ""
                if fault != "missing":
                    self.receipt.write_text(json.dumps(self.payload))
                self.rejected(self.recovery)
                self.assertFalse(self.writes or self.moves or self.heat or self.marker.exists())
                self.assertTrue(self.status()["motion_locked"])

    def test_native_warmup_recovery_spent_on_failure(self):
        for fault in ("route", "buffer", "inlet", "wheel", "mode_on_heat", "no_grip", "edge_on_z"):
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.object(
                    warmup_recovery.Path, "home", return_value=Path(home)):
                self.held_arrival(home)
                self.fault = fault
                if fault == "route":
                    self.box.connected_mask = 8
                elif fault == "buffer":
                    self.box.buffer_state = 0
                elif fault == "inlet":
                    self.box.inlet_mask = 4
                elif fault == "wheel":
                    self.box.wheel_position -= 3.1
                elif fault == "edge_on_z":
                    original = self.p.objects["toolhead"].manual_move
                    def bounce(*args):
                        self.pc14(False)
                        original(*args)
                    self.p.objects["toolhead"].manual_move = bounce
                self.rejected(self.recovery, self.recovery, "MMU_LOAD TOOL=2", "RESUME")
                self.assertTrue(self.marker.exists())
                self.assertEqual(self.pos[3], 5. if fault == "no_grip" else 0.)
                self.assertFalse(self.writes)
                self.assertTrue(self.status()["cfs_faulted"])
                self.assertEqual(self.status()["filament"], "Unknown")
                self.clean()
                self.held_arrival(home)
                self.rejected(self.recovery)
                self.assertFalse(self.moves or self.writes or self.heat)

    def startup_grip(self):
        self.setup_printer(profiles=self.profiles, gates="2", mapping=(0, 1, 2, 3))
        self.box.connected_mask = 4
        self.pc14(True)
        self.recovery = "MMU_UNLOAD RECOVERY_GATE=2 CONFIRM=GRIPPED_AT_CUTOFF"
        self.run_code("MMU_CHECK_GATES")
        self.assertTrue(self.status()["motion_locked"])

    def test_gripped_recovery_rewind_only(self):
        self.startup_grip()
        self.rejected("MMU_UNLOAD", "MMU_LOAD TOOL=2", "MMU_RECOVER LOADED=1",
                      self.recovery + " RESTORE=1", self.recovery.replace("=2", "=1"),
                      self.recovery.replace("GRIPPED_AT_CUTOFF", "OK"))
        self.assertFalse(self.moves or self.heat or self.writes)
        self.run_code(self.recovery)
        self.assertEqual(self.writes, [(4, 0, 1), (17, 4, 0), (17, 4, 1)])
        self.assertEqual(self.pos, [188., 285., 40., 54.5])
        self.assertEqual(self.heat, [260, 0, 260, 0])
        self.assertEqual(self.status()["filament"], "Unknown")
        self.assertEqual(self.status()["cfs_nozzle_residual"], dict(material="PETG", temperature=260))
        self.assertEqual(self.status()["cfs_gates"]["hub_mask"], 0)
        self.rejected(self.recovery, "T2")
        self.run_code("MMU_RECOVER LOADED=0")
        self.assertEqual(self.status()["filament"], "Unloaded")
        self.clean()

    def test_gripped_recovery_rejects_changed_evidence(self):
        for fault in ("expired", "bounce", "wheel", "new_inlet", "hot", "compression"):
            with self.subTest(fault=fault):
                self.startup_grip()
                if fault == "expired":
                    self.p.clock.time += 61.
                elif fault == "bounce":
                    self.pc14(False)
                    self.pc14(True)
                elif fault == "wheel":
                    self.box.wheel_position -= 3.1
                elif fault == "new_inlet":
                    self.box.inlet_mask = 4
                elif fault == "hot":
                    self.hot["temperature"] = 90.
                elif fault == "compression":
                    self.box.buffer_state = 1
                self.rejected(self.recovery)
                self.assertFalse(self.moves or self.heat or self.writes)
                self.clean()

    def test_gripped_recovery_never_retries(self):
        for fault in ("early_clear_start", "lost_finish"):
            with self.subTest(fault=fault):
                self.startup_grip()
                self.fault = fault
                self.rejected(self.recovery, self.recovery, "MMU_LOAD", "MMU_RECOVER LOADED=0")
                self.assertTrue(self.status()["cfs_faulted"])
                if fault == "early_clear_start":
                    self.assertEqual(self.writes, [(4, 0, 1), (17, 4, 0)])
                    self.assertEqual(self.pos[3], 66.5)
                else:
                    self.assertEqual(self.writes, [(4, 0, 1), (17, 4, 0), (17, 4, 1)])
                self.clean()

    def test_native_api_pause_while_heating(self):
        self.empty()
        queued = []
        self.p.gcode.run_script = queued.append  # real handler waits for the G-code mutex
        actual = self.temperature

        def interrupt(value):
            actual(value)
            if value:
                self.p.webhooks.endpoints["pause_resume/pause"](None)

        self.p.objects["extruder"].get_heater().set_temp = interrupt
        self.rejected("T0", "T0", "RESUME")
        self.assertEqual(queued, ["PAUSE"])
        self.assertEqual(self.pos, [188., 303.5, 40., 66.5])
        self.assertTrue(self.status()["cfs_faulted"])
        self.clean()

    def test_native_reentry_pause_restart(self):
        self.empty()
        self.p.clock.callback = lambda: self.rejected("MMU_CHECK_GATES", "T1", "MMU_PAUSE FORCE_IN_PRINT=0")
        self.run_code("MMU_CHANGE_TOOL TOOL=0")
        before = (len(self.moves), len(self.writes))
        self.run_code("PAUSE")
        self.rejected("RESUME", "MMU_LOAD", "MMU_UNLOAD")
        self.p.send_event("gcode:request_restart", 0.)
        self.assertEqual(self.status()["filament"], "Unknown")
        self.assertEqual((len(self.moves), len(self.writes)), before)
        self.clean()


class PinnedLifecycleTests(unittest.TestCase):
    def test_attended_slot3_cold_arrival_then_separately_authorized_grip(self):
        for fault in ("none", "unhomed", "hub", "stale", "wrong_start", "no_compression", "dropout",
                      "cold", "drift", "tension", "no_grip", "cancel", "displaced"):
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
                p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
                    "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\nsafe_y: 285\n"
                    "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\npurge_position: 188,303.5\n"))
                position, moves, heat = [153., 153., 3., 0.], [], []
                state = dict(homed_axes="xy" if fault == "unhomed" else "xyz",
                             axis_minimum=(-2., -2., -10.), axis_maximum=(306.5, 306., 300.))
                hot = dict(temperature=30., target=0.)
                def temperature(value):
                    heat.append(value)
                    hot["target"] = value
                    if value and fault != "cold":
                        hot["temperature"] = value
                heater = SimpleNamespace(set_temp=temperature, can_extrude=True,
                                         get_temp=lambda now: (hot["temperature"], hot["target"]))
                def move(target, speed):
                    for i, v in enumerate(target):
                        if v is not None:
                            position[i] = v
                    moves.append(tuple(position))
                    if len(target) == 4 and target[3] is not None:
                        self.assertEqual(position[:3], [188., 303.5, 40.])
                        self.assertEqual(hot["temperature"], 260.)
                        self.assertEqual(speed, 1.)
                        if fault == "tension":
                            box.buffer_state = 2
                        elif position[3] >= 2 and fault != "no_grip":
                            box.buffer_state = 0
                        if fault == "cancel":
                            p.mmu._cancel_slot3_trial()
                p.objects["toolhead"] = SimpleNamespace(get_status=lambda now: state, get_position=lambda: position,
                    manual_move=move, wait_moves=lambda: None, get_extruder=lambda: p.objects["extruder"])
                for key, value in (("idle_timeout", {"state": "Ready"}), ("print_stats", {"state": "standby"}),
                                   ("extruder", hot), ("heater_bed", {"target": 0})):
                    p.objects[key] = SimpleNamespace(get_status=lambda now, v=value: v)
                p.objects["extruder"].get_heater = lambda: heater
                p.ready()
                pc14 = p.buttons[("!ToolHead:PC14",)]
                pc14(0, False)
                p.buttons[("ToolHead:PC13",)](0, False)
                rig = Rig()
                box = rig.box
                box.uid, box.version, box.connected_mask, box.buffer_state = UID, VERSION, int(fault == "hub"), 2
                def respond(frame):
                    self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                    if frame.function == Command.FEED:
                        self.assertEqual(position[:3], [188., 303.5, 40.])
                        self.assertEqual(hot["target"], 0)
                        self.assertEqual(frame.data[0], 4)
                    reply = box.handle(frame)
                    if frame.function == Command.FEED:
                        if frame.data[1] == 0:
                            return replace(reply, data=b"x" if fault == "wrong_start" else b"\0")
                        if frame.data[1] == 5 and box.polls == 3:
                            pc14(p.clock.now(), True)
                        if frame.data[1] == 6:
                            box.buffer_state = 0 if fault == "no_compression" else 1
                            if fault == "dropout":
                                pc14(p.clock.now(), False)
                                pc14(p.clock.now(), True)
                    return reply

                port = MotionPort(respond)
                p.mmu.hardware.opener = port.open
                def offer(op):
                    proof = "c" * 64
                    args = dict(operation=op, proof=proof,
                                confirmation="CLEAR_AT_CUTOFF" if op == "ARRIVAL" else "QUIET_AT_CUTOFF")
                    self.assertFalse(p.webhooks.request("cfs_load/attend", **args)["accepted"])
                    marker = Path(home) / (".cfs-hh-attended-" + op.lower())
                    marker.write_text(proof)
                    marker.chmod(0o600)
                    result = p.webhooks.request("cfs_load/attend", **args)
                    marker.unlink()
                    return ("CFS_SUPERVISED_TRIAL OP=" + op + " PERMIT=" + result["permit"]
                            if result["accepted"] else None)
                self.assertIsNone(offer("GRIP"))
                cold = offer("ARRIVAL")
                if fault == "unhomed":
                    self.assertIsNone(cold)
                    self.assertFalse(moves or port.frames)
                    continue
                self.assertTrue(cold)
                if fault in ("hub", "wrong_start", "no_compression", "dropout"):
                    with self.assertRaises(gcode.CommandError):
                        p.run(cold)
                    self.assertIsNone(offer("GRIP"))
                    self.assertFalse(heat)
                    self.assertTrue(port.closed)
                    continue
                p.run(cold)
                self.assertFalse(heat)
                self.assertEqual(moves[:3], [(153.,153.,40.,0.), (188.,153.,40.,0.), (188.,303.5,40.,0.)])
                self.assertEqual([f.data[1] for f in port.frames if f.function == Command.FEED], [0,4,5,5,5,6])
                self.assertTrue(all(f.function in (0xA2,0x14,0x08,0x05,0x0E,0x10) for f in port.frames))
                self.assertEqual(p.mmu.get_status(0)["filament"], "Unknown")
                self.assertIsNone(offer("ARRIVAL"))
                with self.assertRaises(gcode.CommandError):
                    p.run(cold)
                if fault == "stale":
                    pc14(p.clock.now(), False)
                    pc14(p.clock.now(), True)
                if fault == "displaced":
                    position[1] = 280.
                if fault == "drift":
                    box.wheel_position -= 1
                before = len(port.frames)
                grip = offer("GRIP")
                if fault in ("stale", "displaced"):
                    self.assertIsNone(grip)
                    self.assertFalse(heat)
                    continue
                self.assertTrue(grip)
                if fault != "none":
                    with self.assertRaises(gcode.CommandError):
                        p.run(grip)
                    self.assertEqual(position[3], dict(cold=0, drift=0, tension=1, no_grip=5, cancel=1)[fault])
                else:
                    p.run(grip)
                    self.assertEqual(heat, [260.,0.])
                    self.assertEqual(position, [188.,285.,40.,2.])
                    self.assertEqual(p.mmu.get_status(0)["cfs_load"]["grip"]["extruded_mm"], 2.)
                self.assertTrue(all(f.function in (0xA2,0x14,0x08,0x05,0x0E) for f in port.frames[before:]))
                self.assertEqual(hot["target"], 0)
                self.assertEqual(port.closed, 2)
                self.assertEqual(p.mmu.get_status(0)["filament"], "Unknown")
                self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                self.assertIsNone(offer("GRIP"))

    def test_attended_slot3_nozzle_after_restart(self):
        invalid_refills = ("prime_missing_idle", "prime_stale", "prime_prior_e",
                           "prime_missing_ack", "prime_not_quiet", "prime_neutral_no_prior",
                           "prime_neutral_drift", "prime_neutral_edge", "prime_neutral_prior_hub",
                           "prime_late_no_prior", "prime_late_route", "prime_late_not_quiet", "prime_late_edge")
        bad_start = ("wrong_hub", "continue_wrong_buffer", "prime_wrong_buffer", "prime_wrong_wheel")
        for fault in ("none", "stale", "wrong_hub", "no_refill", "pc14_loss", "tension", "overfeed",
                      "cold", "cancel", "bad_mode", "lost_print", "lost_idle", "continue_ok",
                      "continue_no_refill", "continue_wrong_buffer", "continue_stale_exit", "prime_ok",
                      "prime_six", "prime_witness", "prime_neutral", "prime_no_demand", "prime_no_compression",
                      "prime_late", "prime_late_no_refill",
                      "prime_wrong_buffer", "prime_wrong_wheel", "prime_unrequested_advance", *invalid_refills):
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
                continuing = fault.startswith("continue_")
                priming = fault.startswith("prime_")
                neutral = fault.startswith("prime_neutral")
                late = fault.startswith("prime_late")
                success = fault in ("none", "continue_ok", "prime_ok", "prime_six", "prime_witness",
                                    "prime_neutral", "prime_late")
                budget = 54. if continuing else 80.
                if late:
                    budget = 96.  # 150 mm less the 2 mm grip and two 26 mm advances.
                elif priming:
                    # Stop on a witness, the sixth refill or 150 mm total E.
                    # One refill and 2 + 26 mm E precede this permit.
                    budget = {"prime_witness": 30., "prime_six": 110.}.get(fault, 122.)
                p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
                    "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\nsafe_y: 285\n"
                    "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\npurge_position: 188,303.5\n"))
                position, moves, heat = [153., 153., 3., 0.], [], []
                state = dict(homed_axes="xyz", axis_minimum=(-2., -2., -10.), axis_maximum=(306.5, 306., 300.))
                hot = dict(temperature=30., target=0.)
                box = Rig().box
                box.uid, box.version, box.inlet_mask, box.buffer_state = UID, VERSION, 15, 0
                box.wheel_position, box.connected_mask = 0.34148, 2 if fault == "wrong_hub" else 4
                if continuing:
                    box.wheel_position = 0.301
                    box.buffer_state = 0 if fault == "continue_wrong_buffer" else 2
                elif late:
                    box.wheel_position, box.buffer_state = -25.633, 2
                elif priming:
                    box.wheel_position = -26.64 if fault == "prime_wrong_wheel" else -25.64
                    box.buffer_state = 0 if neutral or fault == "prime_wrong_buffer" else 1

                def temperature(value):
                    if value:
                        self.assertEqual(position[:3], [188., 303.5, 40.])
                        self.assertEqual(value, 260.)
                        hot["temperature"] = value
                    heat.append(value)
                    hot["target"] = value

                heater = SimpleNamespace(set_temp=temperature, can_extrude=True,
                                         get_temp=lambda now: (hot["temperature"], hot["target"]))

                def move(target, speed):
                    before = position[3]
                    for i, value in enumerate(target):
                        if value is not None:
                            position[i] = value
                    moves.append(tuple(position))
                    if position[3] == before:
                        return
                    self.assertTrue(box.print_enabled)
                    self.assertEqual(position[:3], [188., 303.5, 40.])
                    self.assertEqual((hot["temperature"], hot["target"]), (260., 260.))
                    step = position[3] - before
                    self.assertIn(step, (1., 2.))
                    self.assertEqual(speed, 2.)
                    self.assertLessEqual(position[3], budget)
                    p.clock.time += step / speed
                    if fault == "pc14_loss":
                        pc14(p.clock.now(), False)
                    if fault == "cold":
                        hot["temperature"] = 200.
                    if fault == "cancel":
                        p.mmu._cancel_slot3_trial()
                    if late:
                        self.assertNotEqual(fault, "prime_late_no_refill", "Extrusion before initial refill")
                        if before == 0:
                            self.assertEqual(box.buffer_state, 1)
                            self.assertAlmostEqual(box.wheel_position, -25.633 - 26.)
                        if before % 30 >= 28:
                            self.assertEqual(step, 1.)
                        refills, remainder = divmod(position[3], 30.)
                        box.wheel_position = -25.633 - 26. - 30. * refills
                        box.buffer_state = int(remainder <= 2.)
                    elif continuing or priming:
                        self.assertNotEqual(fault, "continue_no_refill", "Extrusion before initial refill")
                        self.assertNotEqual(fault, "prime_unrequested_advance", "Extrusion after unexpected advance")
                        interval = 22. if fault == "prime_six" else 26.
                        refills, remainder = divmod(position[3], interval)
                        if fault == "prime_no_demand":
                            refills, remainder = 0, position[3]
                        box.wheel_position = (-25.64 if priming else 0.301 - 26.) - interval * refills
                        box.buffer_state = int(remainder <= 2. and not (refills and fault == "prime_no_compression"))
                        if neutral and not refills:
                            box.buffer_state = 0
                        if fault == "prime_witness" and position[3] == 30.:
                            for proof, accepted in (("e", False), ("d", True), ("d", False)):
                                reply = p.webhooks.request("cfs_load/witness", proof=proof * 64)
                                self.assertIs(reply["accepted"], accepted)
                    elif fault != "no_refill":
                        refills, remainder = divmod(position[3], 10.)
                        box.wheel_position = 0.34148 - 10. * refills
                        box.buffer_state = int(refills > 0 and remainder <= 2.)
                    if fault == "tension":
                        box.buffer_state = 2
                    if fault == "overfeed":
                        box.wheel_position -= 40.

                p.objects["toolhead"] = SimpleNamespace(get_status=lambda now: state, get_position=lambda: position,
                    manual_move=move, wait_moves=lambda: None, get_extruder=lambda: p.objects["extruder"])
                for key, value in (("idle_timeout", {"state": "Ready"}), ("print_stats", {"state": "standby"}),
                                   ("extruder", hot), ("heater_bed", {"target": 0})):
                    p.objects[key] = SimpleNamespace(get_status=lambda now, v=value: v)
                p.objects["extruder"].get_heater = lambda: heater
                p.ready()
                pc14 = p.buttons[("!ToolHead:PC14",)]
                pc14(0, True)
                p.buttons[("ToolHead:PC13",)](0, False)

                def respond(frame):
                    self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                    self.assertIn(frame.function, (0xA2, 0x14, Command.FILAMENT_SENSORS, Command.BUFFER_STATE,
                                                   Command.MEASURING_WHEEL, Command.BOX_STATE, Command.BOX_MODE))
                    if frame.function == Command.BOX_MODE and frame.data == b"\x04\x00":
                        self.assertEqual((hot["target"], position), (260., [188., 303.5, 40., 0.]))
                        if ((continuing and fault != "continue_no_refill")
                                or (late and fault != "prime_late_no_refill")):
                            box.wheel_position -= 26.
                            box.buffer_state = 1
                        elif fault == "prime_unrequested_advance":
                            box.wheel_position -= 4.
                    reply = box.handle(frame)
                    if frame.function == Command.BOX_MODE:
                        if fault == ("lost_print" if box.print_enabled else "lost_idle"):
                            return None
                    if box.print_enabled and fault == "bad_mode" and frame.function == Command.BOX_STATE:
                        return replace(reply, data=b"\x00\x00\x00\x00")
                    return reply

                port = MotionPort(respond)
                p.mmu.hardware.opener = port.open
                previous = dict(motion_locked=True, cfs_serial_open=False, cfs_slot3_trial="complete",
                    filament="Unknown", ttg_map=[0, 1, 2, 3],
                    cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False),
                    cfs_load=dict(arrival=dict(stage6_completed=True, buffer_state=1, pc14="present",
                        hub_mask="0x04", wheel=0.34148, parked=[188., 303.5, 40.],
                        wheel_settled_seconds=1.1, settled_span_mm=0.001),
                        trace=[dict(event="baseline", inlets=15)],
                        grip=dict(neutral=True, extruded_mm=2, temperature=261., wheel_span=0.001)))
                recorded = time.time() - (86400. if fault == "stale" else 0.)
                args = dict(operation="NOZZLE", confirmation="AT_CUTOFF", proof="d" * 64,
                            grip_record=json.dumps(dict(recorded=recorded, mmu=previous)))
                if continuing:
                    previous.update(cfs_slot3_trial="failed",
                        reason_for_pause="CFS replenishment outside the observed buffer envelope")
                    previous["cfs_load"].update(trace=[], nozzle=dict(commanded_mm=26, idle_ack=True,
                        idle_verified=False, samples=[dict(e=e, buffer=0, forward_mm=e * .001)
                                                      for e in range(0, 27, 2)]))
                    exit_time = time.time() - (86400. if fault == "continue_stale_exit" else 0.)
                    stopped = dict(recorded=time.time()-2., mmu=previous, exit=dict(recorded=exit_time,
                        reading=dict(pc14_present=True, hub_mask=4, inlet_mask=15, buffer=2, wheel=.301, wheel_span=0.)))
                    args = dict(operation="CONTINUE", confirmation="AT_CUTOFF", proof="d" * 64,
                                stopped_record=json.dumps(stopped))
                elif late:
                    previous.update(cfs_slot3_trial="failed",
                        reason_for_pause="No qualifying slot 3 refill within the observation window")
                    # Neutral at the last observation. Tension appeared only after returning to IDLE.
                    start = time.monotonic() - 30.
                    samples = [dict(e=e, t=start + i * 1.34, buffer=0, forward_mm=.014 * e / 26.)
                               for i, e in enumerate(range(0, 27, 2))]
                    end = samples[-1]["t"]
                    samples.extend(dict(e=26, t=end + i * .083, buffer=0, forward_mm=.014)
                                   for i in range(1, 23))
                    previous["cfs_load"].update(trace=[], nozzle=dict(previous_mm=26, commanded_mm=26,
                        idle_ack=True, idle_verified=False, start_buffer=0, refill_count=1, refills=[], samples=samples))
                    now = time.time()
                    settled = dict(recorded=now - 1., quiet=fault != "prime_late_not_quiet",
                        no_edges=fault != "prime_late_edge",
                        reading=dict(pc14_present=True, hub_mask=4, inlet_mask=15, buffer=2, wheel=-25.633, wheel_span=0.),
                        modes=[dict(mode=0, hub=4, buffer=2, wheel=-25.633) for _ in range(2)])
                    if fault != "prime_late_no_prior":
                        prior = dict(pc14_present=True, hub_mask=2 if fault == "prime_late_route" else 4,
                                     inlet_mask=15, buffer=0, wheel=-25.618, wheel_span=0.)
                        settled["prior"] = dict(recorded=now - 15., reading=prior)
                    refill = dict(recorded=now - 10., mmu=previous, settled=settled)
                    args = dict(operation="PRIME", confirmation="AT_CUTOFF", proof="d" * 64,
                                refill_record=json.dumps(refill))
                elif priming:
                    previous.update(cfs_slot3_trial="failed",
                        reason_for_pause="No settled compression refill from the stopped tension state")
                    # The stopped refill relaxed slightly while the extruder remained stationary.
                    observations = [(2, 5.84), (0, 12.08), (0, 24.02)]
                    observations.extend((1, 26.036 - .065 * i / 19.) for i in range(20))
                    start = time.monotonic() - 12.
                    samples = [dict(t=start + i * .083, e=0, buffer=state, forward_mm=distance)
                               for i, (state, distance) in enumerate(observations)]
                    if fault == "prime_prior_e":
                        samples[8]["e"] = 2
                    previous["cfs_load"].update(trace=[], nozzle=dict(commanded_mm=0, previous_mm=26,
                        idle_ack=fault != "prime_missing_ack", idle_verified=False, samples=samples))
                    recorded_buffer = 0 if neutral else 1
                    modes = [dict(mode=0, hub=4, buffer=recorded_buffer, wheel=-25.64) for _ in range(2)]
                    if fault == "prime_missing_idle":
                        modes.pop()
                    now = time.time() - (86400. if fault == "prime_stale" else 0.)
                    settled = dict(recorded=now - 1., modes=modes, quiet=fault != "prime_not_quiet",
                        reading=dict(pc14_present=True, hub_mask=4, inlet_mask=15,
                                     buffer=recorded_buffer, wheel=-25.64, wheel_span=0.))
                    if neutral:
                        settled["no_edges"] = fault != "prime_neutral_edge"
                        if fault != "prime_neutral_no_prior":
                            compressed = dict(pc14_present=True, hub_mask=4, inlet_mask=15,
                                              buffer=1, wheel=-25.641, wheel_span=0.)
                            if fault == "prime_neutral_drift":
                                compressed["wheel"] = -25.644
                            if fault == "prime_neutral_prior_hub":
                                compressed["hub_mask"] = 2
                            settled["compressed"] = dict(recorded=now - 5., reading=compressed)
                    refill = dict(recorded=now - 10., mmu=previous, settled=settled)
                    args = dict(operation="PRIME", confirmation="AT_CUTOFF", proof="d" * 64,
                                refill_record=json.dumps(refill))
                self.assertFalse(p.webhooks.request("cfs_load/attend", **args)["accepted"])
                marker = Path(home) / (".cfs-hh-attended-" + args["operation"].lower())
                marker.write_text(args["proof"])
                marker.chmod(0o600)
                result = p.webhooks.request("cfs_load/attend", **args)
                marker.unlink()
                if fault in ("stale", "continue_stale_exit", *invalid_refills):
                    self.assertFalse(result["accepted"])
                    self.assertFalse(moves or heat or port.opened)
                    continue
                self.assertTrue(result["accepted"], result)
                command = "CFS_SUPERVISED_TRIAL OP=" + args["operation"] + " PERMIT=" + result["permit"]
                if success:
                    p.run(command)
                    self.assertEqual(moves[:3], [(153., 153., 40., 0.), (188., 153., 40., 0.), (188., 303.5, 40., 0.)])
                    self.assertEqual(moves[-2:], [(188., 303.5, 40., budget), (188., 285., 40., budget)])
                    prime_advance = {"prime_witness": 26., "prime_six": 110.}.get(fault, 104.)
                    expected_wheel = {"NOZZLE": 0.34148 - 80., "CONTINUE": 0.301 - 78.,
                                      "PRIME": -25.633 - 26. - 90. if late else -25.64 - prime_advance}
                    self.assertAlmostEqual(box.wheel_position, expected_wheel[args["operation"]])
                else:
                    with self.assertRaises(gcode.CommandError):
                        p.run(command)
                    if fault in bad_start:
                        self.assertFalse(heat)
                        self.assertEqual(position[3], 0.)
                    elif fault in ("lost_print", "bad_mode", "continue_no_refill", "prime_unrequested_advance"):
                        self.assertEqual(position[3], 0.)
                    elif fault == "prime_late_no_refill":
                        self.assertEqual(position[3], 0.)
                        self.assertAlmostEqual(box.wheel_position, -25.633)
                    elif fault == "lost_idle":
                        self.assertEqual(position, [188., 303.5, 40., 80.])
                    elif fault == "prime_no_demand":
                        self.assertGreaterEqual(position[3], 4.)
                        self.assertLessEqual(position[3], 28.)
                        self.assertAlmostEqual(box.wheel_position, -25.64)
                    elif fault == "prime_no_compression":
                        self.assertEqual(position[3], 26.)
                        self.assertAlmostEqual(box.wheel_position, -25.64 - 26.)
                        self.assertEqual(box.buffer_state, 0)
                    else:
                        self.assertGreater(position[3], 0.)
                        self.assertLess(position[3], 80.)
                        if fault == "pc14_loss":
                            self.assertLessEqual(position[3], 2.)
                if fault not in bad_start:
                    self.assertEqual(heat, [260., 0.])
                self.assertEqual(hot["target"], 0.)
                self.assertEqual(box.print_enabled, fault == "lost_print")
                status = p.mmu.get_status(0)
                self.assertEqual(status["cfs_load"]["nozzle"].get("idle_verified", False), success)
                if priming and success:
                    nozzle = status["cfs_load"]["nozzle"]
                    self.assertEqual(nozzle["refill_count"], {"prime_witness": 2, "prime_six": 6}.get(fault, 5))
                    if late:
                        self.assertEqual(nozzle["commanded_mm"], 96.)
                    if fault == "prime_witness":
                        self.assertTrue(nozzle["output_seen"])
                        self.assertEqual(nozzle["commanded_mm"], 30.)
                        self.assertFalse(p.webhooks.request("cfs_load/witness", proof="d" * 64)["accepted"])
                expected_state = "complete" if success else "cancelled" if fault == "cancel" else "failed"
                self.assertEqual(status["cfs_slot3_trial"], expected_state)
                self.assertEqual(status["filament"], "Unknown")
                self.assertTrue(status["motion_locked"])
                self.assertFalse(status["cfs_serial_open"])
                self.assertEqual(port.closed, len(port.opened))
                with self.assertRaises(gcode.CommandError):
                    p.run(command)
                self.assertEqual([f.data for f in port.frames if f.function == Command.BOX_MODE],
                                 [] if fault in bad_start
                                 else [b"\x04\x00"] if fault == "lost_print"
                                 else [b"\x04\x00", b"\x00\x01"])

    def test_single_load_from_stationary_arrival(self):
        self._arrival_cases(neutral=False, faults=("none", "wheel", "neutral", "lost_after_park", "no_grip", "abort"))

    def test_single_load_from_neutral_arrival(self):
        self._arrival_cases(neutral=True, faults=("none", "wheel", "compression", "hot_tension", "grip_drift",
                            "no_grip", "first_missing", "first_short", "early_six", "abort"))

    def test_single_load_after_neutral_grip_thermal_stop(self):
        self._arrival_cases(neutral=True, partial=True, faults=("none",))

    def test_single_load_after_interrupted_neutral_draw(self):
        self._arrival_cases(neutral=True, draw=True, faults=("none", "grip_jump", "late_jump", "no_grip"))

    def _arrival_cases(self, *, neutral, faults, partial=False, draw=False):
        # Exercise the local client, proof, native dispatch, live sensor owners
        # and actual recovery validator together. All I/O ends in this fixture.
        with patch.object(sys, "path", [str(EXAMPLE.parents[1] / "tools"), *sys.path]):
            import cfs_load_operator as helper
        for fault in faults:
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
                # Klippy restarted with E at zero, but each prior grip still
                # counts against the allowed draw and 150 mm total.
                if draw:
                    record, previous_mm = draw_record(), 7
                    names = ("gear-hold-0.json", "gear-hold-1.json", "gear-hold-2.json", "gear-exit.json")
                elif partial:
                    record, previous_mm = partial_grip_record(), 3
                    names = ("thermal-hold.json", "thermal-exit.json")
                else:
                    record, previous_mm = arrival_record(), 0
                    names = ("after-stage6-0.json", "after-stage6-1.json", "settled-after-exit.json")
                grip_mm = 18 if draw else 12
                first_refill_mm = grip_mm + previous_mm + .75
                refill_target = first_refill_mm - 9. if fault == "first_short" else first_refill_mm
                final_e = 150. - previous_mm
                source = Path(home) / "cycle.json"
                files = [("cycle.json", dict(complete=False, mmu=record["mmu"]))]
                files.extend(zip(names, record["checks"], strict=True))
                for name, data in files:
                    path = Path(home) / name
                    path.write_text(json.dumps(data))
                    path.chmod(0o600)
                    recorded = data.get("recorded", record["recorded"])
                    os.utime(path, (recorded, recorded))
                p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
                    "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\nsafe_y: 285\n"
                    "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\n"
                    "toolhead_sensor: toolhead_sensor\ncutter_button: Cutter\n"
                    "cut_start_position: 39, 290\ncut_position: 39, 302\npurge_position: 188, 303.5\n"),
                    extra_config=("\n[filament_switch_sensor toolhead_sensor]\nswitch_pin: !ToolHead:PC14\n"
                                  "[gcode_button Cutter]\npin: ToolHead:PC13\n"))
                pos, moves, heat = [153., 153., 3., 0.], [], []
                box = Rig().box
                box.uid, box.version = UID, VERSION
                box.inlet_mask, box.connected_mask = 15, 4
                box.buffer_state = int(fault == "compression" if neutral else fault != "neutral")
                box.wheel_position = record["checks"][-1]["reading"]["wheel"] + (.01 if fault == "wheel" else 0)
                origin = box.wheel_position
                print_origin = origin - (grip_mm * .00079 if draw else 0.)
                # The earlier compression report is unchanged. Only an explicitly
                # authorized continuation may find the same parked wheel at neutral.
                tension_at = compressed_at = None
                grip_steps, initial_refill = [], []
                sensor = dict(filament_detected=True, enabled=True, smart=False)
                p.objects["filament_switch_sensor toolhead_sensor"] = SimpleNamespace(
                    get_status=lambda now: sensor, runout_helper=SimpleNamespace(sensor_enabled=True, min_event_systime=0.))
                p.objects["gcode_button Cutter"] = SimpleNamespace(get_status=lambda now: {"state": "RELEASED"})
                p.gcode.register_command("SET_FILAMENT_SENSOR", lambda cmd: sensor.update(smart=bool(cmd.get_int("SMART"))))
                hot = dict(temperature=35., target=0.)
                def set_temp(value):
                    self.assertIn(value, (0., 260.))
                    if neutral and value and not heat:
                        self.assertEqual((box.buffer_state, box.wheel_position, pos), (0, origin, [188.,303.5,40.,0.]))
                        if fault == "hot_tension":
                            box.buffer_state = 2
                    heat.append(value)
                    hot.update(target=value, temperature=value or hot["temperature"])
                heater = SimpleNamespace(set_temp=set_temp, can_extrude=True,
                                         get_temp=lambda now: (hot["temperature"], hot["target"]))
                def move(target, speed):
                    nonlocal tension_at
                    old_e = pos[3]
                    for i, value in enumerate(target):
                        if value is not None:
                            pos[i] = value
                    self.assertEqual(pos[2], 40.)
                    if pos[3] == old_e:
                        moves.append(tuple(pos[:3]))
                        if fault == "lost_after_park" and pos[1] == 303.5:
                            sensor["filament_detected"] = False
                            p.send_event("filament:runout", p.clock.now(), "toolhead_sensor")
                        return
                    self.assertEqual(pos[:3], [188.,303.5,40.])
                    self.assertTrue(0 < pos[3] - old_e <= 2.)
                    self.assertEqual(hot["target"], 260.)
                    if neutral and box.print_enabled:
                        self.assertIsNotNone(compressed_at)
                        self.assertGreaterEqual(p.clock.now() - compressed_at, .5)
                        self.assertEqual(speed, 2.)
                        self.assertLessEqual(pos[3], final_e)
                    p.clock.time += (pos[3] - old_e) / speed
                    if neutral and not box.print_enabled:
                        self.assertEqual((box.buffer_state, pos[3]-old_e, speed), (0, 1., 1.))
                        grip_steps.append(pos[3])
                        if draw:
                            # Isolate missing tension from the .016 mm span
                            # limit by keeping all 21 simulated steps below it.
                            box.wheel_position -= {"grip_jump": .004, "no_grip": .00070}.get(fault, .00079)
                            if fault == "late_jump" and pos[3] == 12:
                                # Synthetic step excursion at the K1 Max stop
                                # distance. The live peak was not recorded.
                                box.wheel_position -= .0024
                        if fault == "grip_drift":
                            box.wheel_position += .01
                        elif pos[3] == grip_mm and fault != "no_grip":
                            box.buffer_state = 2
                            tension_at = p.clock.now()
                    elif neutral:
                        # Four normal draws follow the first stationary refill.
                        interval = 22. if fault == "early_six" else 28.
                        refills, remainder = divmod(pos[3]-grip_mm, interval)
                        box.wheel_position = print_origin - first_refill_mm - interval*refills
                        box.buffer_state = int(remainder == 0.)
                    elif not box.print_enabled:
                        if fault != "no_grip":
                            box.buffer_state = 0
                    elif (pos[3] - 1) % 27 == 0:
                        box.wheel_position -= 27
                        box.buffer_state = 1
                    else:
                        box.buffer_state = 0
                p.objects["toolhead"] = SimpleNamespace(get_position=lambda: pos, manual_move=move,
                    get_status=lambda now: dict(homed_axes="xyz", axis_minimum=(-2.,-2.,-10.),
                                                axis_maximum=(306.5,306.,300.)),
                    wait_moves=lambda: None, get_extruder=lambda: p.objects["extruder"])
                for name, state in (("extruder",hot), ("heater_bed",dict(target=0.)),
                                    ("idle_timeout",dict(state="Ready")), ("print_stats",dict(state="standby"))):
                    p.objects[name] = SimpleNamespace(get_status=lambda now, s=state: s)
                p.objects["extruder"].get_heater = lambda: heater
                p.ready()

                def respond(frame):
                    nonlocal compressed_at
                    if frame.function == Command.BOX_MODE and frame.data == b"\x04\x00":
                        self.assertEqual(grip_steps, list(range(1, grip_mm+1)))
                        self.assertEqual((pos[3], hot["target"], box.buffer_state), (grip_mm, 260., 2))
                        self.assertAlmostEqual(box.wheel_position, print_origin)
                        self.assertGreaterEqual(p.clock.now() - tension_at, .5)
                    if frame.function == Command.BUFFER_STATE and box.print_enabled and pos[3] == grip_mm:
                        # Stock refill while E is stopped. Read tension, neutral,
                        # then compression with matching signed encoder displacement.
                        if fault != "first_missing" and len(initial_refill) < 3:
                            distance = (refill_target / 4, refill_target / 2, refill_target)[len(initial_refill)]
                            box.buffer_state = (2, 0, 1)[len(initial_refill)]
                            box.wheel_position = print_origin - distance
                            initial_refill.append(distance)
                            if box.buffer_state == 1:
                                compressed_at = p.clock.now()
                    return box.handle(frame)

                port = MotionPort(respond if neutral else box.handle)
                p.mmu.hardware.opener = port.open
                def query(sock, name, params=None, **kwargs):
                    if name == "objects/query":
                        return dict(status={"mmu": p.mmu.get_status(0), "extruder": hot, "heater_bed": dict(target=0.),
                            "pause_resume": dict(is_paused=p.pause.is_paused), "print_stats": dict(state="standby"),
                            "virtual_sdcard": dict(file_path=None, is_active=False), "webhooks": dict(state="ready"),
                            "motion_report": dict(live_velocity=0.,live_extruder_velocity=0.)})
                    return p.webhooks.request(name, **(params or {}))
                def observe():
                    prompt = p.webhooks.request("cfs_rewind/stop_prompt")
                    if prompt["pending"]:
                        self.assertEqual(prompt["stage"], "OUTPUT")
                        self.assertEqual((pos, hot["target"]), ([188.,285.,40.,final_e], 0.))
                        self.assertFalse(box.print_enabled)
                        args = SimpleNamespace(klippy_socket=None, action="confirm", after_arrival=True, mmu_cycle=False,
                            fluidd_load=False, fluidd_unload=False,
                            stage="OUTPUT", challenge=prompt["challenge"], answer="ABORT" if fault == "abort" else "PURGED")
                        self.assertTrue(helper._operator_prompt(args)["accepted"])
                    p.clock.callback = observe
                p.clock.callback = observe
                with (patch.object(helper, "_preflight"), patch.object(helper, "assert_released"),
                      patch.object(helper, "query", side_effect=query)):
                    def run():
                        if draw:
                            return helper.run_local(None, "AFTER_ARRIVAL", from_draw=source,
                                                    watching_both_stops=True, neutral_at_cutoff=True)
                        if partial:
                            return helper.run_local(None, "AFTER_ARRIVAL", from_partial_grip=source,
                                                    watching_both_stops=True, neutral_at_cutoff=True)
                        options = {"neutral_at_cutoff": True} if neutral else {}
                        return helper.run_local(None, "AFTER_ARRIVAL", from_arrival=source, watching_both_stops=True,
                                                **options)
                    if fault == "none":
                        mmu = run()
                        self.assertEqual(mmu["cfs_load"]["cycle"]["commands"], [LOAD])
                        self.assertAlmostEqual(prior_wheel(json.dumps(dict(recorded=time.time(),mmu=mmu)),
                                                          p.mmu.hardware.layout), box.wheel_position, places=3)
                        self.assertEqual((mmu["filament"], mmu["tool"], mmu["gate"]), ("Loaded", 2, 2))
                        if neutral:
                            load = mmu["cfs_load"]
                            self.assertIs(load["cycle"]["neutral_at_cutoff"], True)
                            self.assertIs(load["grip"]["neutral_to_tension"], True)
                            self.assertEqual(load["grip"]["extruded_mm"], grip_mm + previous_mm)
                            if draw or partial:
                                self.assertEqual(load["cycle"]["partial_grip_mm"], 3)
                                self.assertEqual(load["cycle"]["previous_commands"], [UNLOAD, LOAD])
                                self.assertIs(load["cycle"]["output_confirmed"], True)
                            if draw:
                                self.assertEqual(load["cycle"]["prior_draw_mm"], 7)
                                self.assertAlmostEqual(load["grip"]["draw_span_mm"], .00079 * 18, delta=.00004)
                                self.assertLessEqual(load["grip"]["draw_span_mm"], .016)
                                self.assertTrue(0 <= load["grip"]["wheel_span"] <= .003)
                            self.assertEqual(initial_refill, [first_refill_mm / 4, first_refill_mm / 2,
                                                              first_refill_mm])
                            nozzle = load["nozzle"]
                            self.assertEqual((nozzle["start_buffer"], nozzle["commanded_mm"], nozzle["buffer"]),
                                             (2, final_e - grip_mm, 0))
                            self.assertIs(nozzle["idle_ack"], True)
                            self.assertIs(nozzle["idle_verified"], True)
                            self.assertEqual(nozzle["refill_count"], 5)
                            self.assertEqual([r["e"] for r in nozzle["refills"]], [0, 28, 56, 84, 112])
                            self.assertAlmostEqual(nozzle["refills"][0]["forward_mm"], first_refill_mm)
                            self.assertAlmostEqual(nozzle["forward_mm"], first_refill_mm + 112.)
                            self.assertEqual((pos[3], box.buffer_state), (final_e, 0))
                    else:
                        with self.assertRaises(RuntimeError):
                            run()
                        self.assertEqual(p.mmu.get_status(0)["filament"], "Unknown")
                    with self.assertRaisesRegex(RuntimeError, "already been consumed"):
                        run()
                self.assertEqual(port.closed, len(port.opened))
                self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                self.assertFalse(sensor["smart"] or hot["target"] or box.print_enabled)
                allowed = (0xA2, 0x14, Command.BUFFER_STATE, Command.MEASURING_WHEEL, Command.FILAMENT_SENSORS,
                           Command.BOX_STATE, Command.BOX_MODE)
                self.assertTrue(all(frame.function in allowed for frame in port.frames))
                modes = [frame.data for frame in port.frames if frame.function == Command.BOX_MODE]
                printed = fault in ("none", "abort", "first_missing", "first_short", "early_six")
                self.assertEqual(modes, [b"\x04\x00", b"\x00\x01"] if printed else [])
                expected = [(153.,153.,40.), (188.,153.,40.), (188.,303.5,40.)]
                if fault in ("neutral", "compression", "wheel"):
                    self.assertFalse(heat or moves)
                elif fault in ("none", "abort", "early_six"):
                    self.assertEqual(moves, expected + [(188.,285.,40.)])
                else:
                    self.assertEqual(moves, expected)
                if neutral:
                    if draw and fault != "none":
                        expected_steps = {"grip_jump": 1, "late_jump": 12, "no_grip": 21}[fault]
                        self.assertEqual(grip_steps, list(range(1, expected_steps+1)))
                        self.assertEqual(pos[3], expected_steps)
                        self.assertFalse(initial_refill)
                        if fault == "late_jump":
                            samples = p.mmu.get_status(0)["cfs_load"]["grip_samples"]
                            self.assertEqual((samples[0]["e"], samples[-1]["e"]), (7, 19))
                            self.assertGreater(samples[-1]["high"] - samples[-1]["low"], .003)
                            self.assertNotIn("buffer", samples[-1])
                            self.assertLess(samples[0]["wheel"] - samples[-1]["wheel"], .016)
                    elif fault == "early_six":
                        self.assertEqual(p.mmu.get_status(0)["cfs_load"]["nozzle"]["refill_count"], 6)
                        self.assertEqual(pos[3], 122.)
                    elif fault not in ("none", "abort"):
                        self.assertEqual(pos[3], {"grip_drift": 1., "no_grip": 26.,
                                                  "first_missing": 12., "first_short": 12.}.get(fault, 0.))

    def test_paired_mmu_commands(self):
        self._roundtrip_cases(paired=True, faults=("none", "no_cutoff", "bad_history", "stale_wheel",
            "already_cut", "missing_trigger", "lost_start", "no_tension", "late_pull", "failed_finish",
            "pc14_present", "unload_cancel", "changed_inlet", "changed_wheel", "clear_bounce",
            "arrival_motion", "no_grip", "early_six", "reject_output", "missing_output", "final_drift",
            "lost_at_start", "lost_during_feed", "lost_in_print", "late_refill"))

    def test_attended_slot3_roundtrip(self):
        invalid_pull = ("pull_clear", "pull_missing_idle", "pull_failed_cut", "pull_stale",
                        "pull_edge", "pull_not_quiet")
        self._roundtrip_cases(paired=False, invalid_pull=invalid_pull, faults=(
                      "none", "already_cut", "missing_trigger", "stuck_cutter", "lost_start", "no_tension",
                      "decline_start", "failed_finish", "pc14_present", "decline_finish", "decline_arrival",
                      "pull_ok", "pull_wheel", "pull_hub", "pull_decline_start", *invalid_pull))

    def test_fluidd_supervised_two_separate_button_commands(self):
        self._roundtrip_cases(paired=True, buttons=True, faults=("none", "fresh_load"))

    def test_fluidd_button_and_authorization_faults(self):
        self._roundtrip_cases(paired=True, buttons=True, faults=(
            "no_cutoff", "bad_history", "wrong_gate", "wrong_profile", "stale_wheel", "already_cut",
            "button_timeout", "prompt_timeout", "cancel_prompt", "dismiss", "lost_operator", "pause_prompt",
            "pc14_bounce", "position_change", "restart_prompt", "sd_prompt", "busy_prompt", "hub_change",
            "cancel_hot", "invalid_click", "replaced_prompt"))

    def test_fluidd_independent_motion_and_observation_failures(self):
        self._roundtrip_cases(paired=True, buttons=True, faults=(
            "missing_trigger", "lost_at_start", "lost_start", "no_tension", "failed_finish", "pc14_present",
            "decline_finish", "unload_drift", "clear_bounce", "disabled_pc14", "changed_wheel",
            "changed_inlet", "lost_during_feed",
            "no_grip", "lost_in_print", "reject_output", "missing_output", "final_drift"))

    def _roundtrip_cases(self, *, paired, faults, invalid_pull=(), buttons=False):
        for fault in faults:
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
                after_pull = fault.startswith("pull_")
                success = fault in ("none", "pull_ok")
                p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
                    "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\nsafe_y: 285\n"
                    "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\n"
                    "toolhead_sensor: toolhead_sensor\ncutter_button: Cutter\n"
                    "cut_start_position: 39, 290\ncut_position: 39, 302\npurge_position: 188, 303.5\n"),
                    extra_config=("\n[filament_switch_sensor toolhead_sensor]\nswitch_pin: !ToolHead:PC14\n"
                                  "[gcode_button Cutter]\npin: ToolHead:PC13\n"))
                position, xy, heat, reports, extrusion = [153., 153., 3., 0.], [], [], [], []
                geometry = dict(homed_axes="xyz", axis_minimum=(-2., -2., -10.), axis_maximum=(306.5, 306., 300.))
                hot = dict(temperature=30., target=0.)
                box = Rig().box
                box.uid, box.version = UID, VERSION
                box.inlet_mask, box.connected_mask, box.buffer_state, box.wheel_position = 15, 4, 0, -131.251
                if paired:
                    box.wheel_position = -268.53946 if fault != "stale_wheel" else -268.
                if after_pull:
                    box.wheel_position = -119.408 if fault == "pull_wheel" else -120.408
                    box.connected_mask = 2 if fault == "pull_hub" else 4
                    box.buffer_state = 2
                proof = "a" * 64
                bucket = [188., 303.5, 40.]
                stroke = [(39., 290.), (39., 302.), (39., 290.)]
                prime_origin = None
                uptake = 1 if paired else 2
                dispatches, selections = [], []

                def observed():
                    if buttons:
                        windows = p.mmu._fluidd.cycle["windows"]
                        return (["START", "FINISH"] if p.mmu._fluidd.loading else []) + [
                            name for name in ("START", "FINISH", "ARRIVAL") if name in windows]
                    if paired:
                        windows = p.mmu._attended_load.cycle["windows"]
                        return [name for name in ("START", "FINISH", "ARRIVAL") if name in windows]
                    return reports

                def temperature(value):
                    self.assertIn(value, (0., 260.))
                    hot["target"] = value
                    if value:
                        hot["temperature"] = value
                    heat.append(value)

                heater = SimpleNamespace(set_temp=temperature, can_extrude=True,
                                         get_temp=lambda now: (hot["temperature"], hot["target"]))

                def move(target, speed):
                    before = position[3]
                    for i, value in enumerate(target):
                        if value is not None:
                            position[i] = value
                    self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                    if position[3] == before:
                        self.assertGreaterEqual(position[2], 40.)
                        if target[0] is not None or target[1] is not None:
                            point = tuple(position[:2])
                            xy.append(point)
                            if after_pull:
                                self.assertNotIn(point, stroke)
                            if point == (39., 302.):
                                self.assertEqual(xy[-2:], stroke[:2])
                                self.assertEqual((hot["temperature"], hot["target"]), (260., 260.))
                                if fault != "missing_trigger":
                                    cutter(p.clock.now(), True)
                            elif xy[-3:] == stroke and fault != "stuck_cutter":
                                cutter(p.clock.now(), False)
                        return
                    self.assertEqual(position[:3], bucket)
                    self.assertEqual((hot["temperature"], hot["target"]), (260., 260.))
                    step = position[3] - before
                    extrusion.append(step)
                    if step < 0:
                        self.assertEqual((observed(), extrusion, speed), (["START"], [-12.], 5.))
                        self.assertEqual(box.buffer_state, 2)
                    elif not box.print_enabled:
                        self.assertEqual(observed(), ["START", "FINISH", "ARRIVAL"])
                        self.assertEqual((step, speed, box.buffer_state), (1., 1., 1))
                        if len(extrusion) == int(fault != "fresh_load") + uptake and fault != "no_grip":
                            box.buffer_state = 0
                    else:
                        release = [] if fault == "fresh_load" else [-12.]
                        self.assertEqual(extrusion[:len(release)+uptake], release + [1.] * uptake)
                        self.assertIn(step, (1., 2.))
                        self.assertEqual(speed, 2.)
                        draw = position[3] - sum(release) - uptake
                        self.assertLessEqual(draw, 150. - uptake)
                        if paired and fault != "early_six":
                            # Replay demand positions from the previous geared
                            # reload, with synthetic individual wheel increments.
                            points = [28, 56, 83, 111, 139]
                            refills = sum(draw >= e for e in points)
                            remainder = draw - (points[refills-1] if refills else 0.)
                            box.wheel_position = prime_origin - 27.175632 * refills
                        else:
                            interval = 22. if fault == "early_six" else 27.
                            refills, remainder = divmod(draw, interval)
                            box.wheel_position = prime_origin - interval * refills
                        box.buffer_state = int(refills > 0 and remainder <= 2.)
                    p.clock.time += abs(step) / speed

                p.objects["toolhead"] = SimpleNamespace(get_status=lambda now: geometry, get_position=lambda: position,
                    manual_move=move, wait_moves=lambda: None, get_extruder=lambda: p.objects["extruder"])
                for key, value in (("idle_timeout", {"state": "Ready"}), ("print_stats", {"state": "standby"}),
                                   ("extruder", hot), ("heater_bed", {"target": 0})):
                    p.objects[key] = SimpleNamespace(get_status=lambda now, v=value: v)
                p.objects["extruder"].get_heater = lambda: heater
                sensor = dict(enabled=True, smart=False)
                levels = dict(filament=False, cutter=False)
                p.objects["filament_switch_sensor toolhead_sensor"] = SimpleNamespace(
                    runout_helper=SimpleNamespace(sensor_enabled=True, min_event_systime=0.),
                    get_status=lambda now: dict(sensor, filament_detected=levels["filament"]))
                p.objects["gcode_button Cutter"] = SimpleNamespace(
                    get_status=lambda now: dict(state="PRESSED" if levels["cutter"] else "RELEASED"))
                p.ready()
                def pc14(now, value):
                    levels["filament"] = value
                    p.send_event("filament:insert" if value else "filament:runout", now, "toolhead_sensor")
                def cutter(now, value):
                    levels["cutter"] = value
                pc14(p.clock.now(), fault != "pull_clear")
                cutter(p.clock.now(), fault == "already_cut")

                def wait(stage, deadline, active, *, proof=None):
                    self.assertEqual(proof, args["proof"])
                    self.assertTrue(active())
                    self.assertGreater(deadline, p.clock.now())
                    self.assertEqual(stage.name, ("START", "FINISH", "ARRIVAL")[len(reports)])
                    self.assertEqual(extrusion, [] if stage.name == "START" else [-12.])
                    self.assertEqual(box.connected_mask, 0 if stage.name == "FINISH" else 4)
                    if after_pull and stage.name == "START":
                        self.assertEqual(position[:3], bucket)
                        self.assertEqual((box.buffer_state, box.wheel_position), (2, -120.408))
                    reports.append(stage.name)
                    return fault != ("pull_" if after_pull else "") + "decline_" + stage.name.lower()

                def respond(frame):
                    nonlocal prime_origin
                    self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                    if buttons:
                        self.assertTrue(p.gcode.get_mutex().test())
                    if buttons and frame.function == 0xA2:
                        action = p.mmu._fluidd
                        if action.loading and action.phase == "running":
                            if fault == "changed_inlet":
                                box.inlet_mask = 4
                            if fault == "changed_wheel":
                                box.wheel_position += .01
                        if fault == "final_drift" and reports == ["FINISH", "OUTPUT"]:
                            box.wheel_position -= 1.
                        if fault == "unload_drift" and reports == ["FINISH"]:
                            box.wheel_position += .01
                    elif paired and frame.function == 0xA2:
                        if len(port.opened) == 3:
                            if fault == "changed_inlet":
                                box.inlet_mask = 4
                            elif fault == "changed_wheel":
                                box.wheel_position += .01
                            elif fault == "clear_bounce":
                                pc14(p.clock.now(), True)
                                pc14(p.clock.now(), False)
                        elif len(port.opened) == 4 and fault == "arrival_motion":
                            box.wheel_position += .01
                        elif len(port.opened) == 5 and fault == "final_drift":
                            box.wheel_position -= 1.
                    if (fault == "late_pull" and frame.function == Command.MEASURING_WHEEL
                            and "start_wheel" in p.mmu._attended_load.cycle):
                        box.wheel_position += .01
                    self.assertIn(frame.function, (0xA2, 0x14, Command.FILAMENT_SENSORS, Command.BUFFER_STATE,
                        Command.MEASURING_WHEEL, Command.BOX_STATE, Command.BOX_MODE, Command.RETRACT, Command.FEED))
                    reply = box.handle(frame)
                    if frame.function == Command.RETRACT:
                        self.assertEqual(position[:3], bucket)
                        if after_pull:
                            self.assertEqual(frame.data, b"\x04\x01")
                            self.assertEqual(xy, [(188., 153.), (188., 303.5)])
                        else:
                            self.assertEqual(xy[-6:], stroke + [(39., 285.), (188., 285.), (188., 303.5)])
                        self.assertFalse(p.mmu.cfs_inputs["cutter_pin"].level)
                        if frame.data == b"\x04\x00":
                            self.assertFalse(reports or extrusion)
                            if paired:
                                p.clock.time += .542
                            box.wheel_position += 10.842 if paired else 24.09
                            box.buffer_state = 0 if fault == "no_tension" else 2
                            if fault == "lost_start":
                                return None
                            if fault == "lost_at_start":
                                p.webhooks.closed = True
                        else:
                            self.assertEqual(frame.data, b"\x04\x01")
                            self.assertEqual((observed(), extrusion), (["START"], [-12.]))
                            if paired:
                                p.clock.time += 9.50
                            box.wheel_position += 1028.95 if paired else 1018.4
                            if fault != "pc14_present":
                                pc14(p.clock.now(), False)
                            if fault == "failed_finish":
                                return replace(reply, status=0x13)
                    elif frame.function == Command.FEED:
                        self.assertEqual(position[:3], bucket)
                        self.assertEqual(observed(), ["START", "FINISH"])
                        self.assertEqual(frame.data[0], 4)
                        if frame.data[1] == 0:
                            return replace(reply, data=b"\0")
                        if frame.data[1] == 4 and fault == "lost_during_feed":
                            p.webhooks.closed = True
                        if frame.data[1] == 5 and box.polls == 104:
                            pc14(p.clock.now(), True)
                        if frame.data[1] == 6:
                            box.buffer_state = 1
                    elif frame.function == Command.BOX_MODE and box.print_enabled:
                        release = [] if fault == "fresh_load" else [-12.]
                        self.assertEqual((frame.data, extrusion), (b"\x04\x00", release + [1.] * uptake))
                        prime_origin = box.wheel_position
                        if fault == "lost_in_print":
                            p.webhooks.closed = True
                    return reply

                if not paired:
                    p.mmu._rewind_operator.wait = wait
                # Exercise the existing K1 Max switch owner. Manual moves must
                # not look like a print runout, including on the failure path.
                def set_sensor(gcmd):
                    self.assertEqual(gcmd.get("SENSOR"), "toolhead_sensor")
                    sensor["smart"] = bool(gcmd.get_int("SMART"))
                p.mmu.gcode.register_command("SET_FILAMENT_SENSOR", set_sensor)
                port = MotionPort(respond)
                p.mmu.hardware.opener = port.open
                previous = dict(motion_locked=True, cfs_serial_open=False, cfs_slot3_trial="complete",
                    filament="Unknown", ttg_map=[0, 1, 2, 3],
                    cfs_sensor_levels=dict(toolhead_runout_pin=True, cutter_pin=False),
                    cfs_load=dict(trace=[], arrival=dict(stage6_completed=True, buffer_state=1, pc14="present",
                        hub_mask="0x04", wheel=0.34148, parked=[188., 303.5, 40.],
                        wheel_settled_seconds=1.1, settled_span_mm=0.001),
                        grip=dict(neutral=True, extruded_mm=2, temperature=261., wheel_span=0.001),
                        nozzle=dict(commanded_mm=96, previous_mm=52, forward_mm=105.617, refill_count=5,
                            buffer=0, settled_seconds=1.065, wheel_span=0., idle_ack=True, idle_verified=True)))
                args = dict(operation="ROUNDTRIP", confirmation="LOADED_AT_CUTOFF", proof=proof,
                            loaded_record=json.dumps(dict(recorded=time.time() - 10., mmu=previous)))
                if paired:
                    prior = history()
                    if fault == "bad_history":
                        prior["cfs_load"]["nozzle"]["commanded_mm"] = 148
                    if buttons:
                        self._button_pair(p, home, fault, prior, hot, box, port, position, pc14, sensor,
                                          xy, heat, extrusion, reports)
                        continue
                    args.update(operation="MMU_CYCLE", supervision="" if fault == "no_cutoff" else "WATCHING_BOTH_STOPS",
                                loaded_record=json.dumps(dict(recorded=time.time()-86400., mmu=prior)))
                if after_pull:
                    cycle = dict(baseline=-131.25042724609375, full_depth=fault != "pull_failed_cut",
                                 released_after_cut=True, released_before_cut=True, stage="pull",
                                 start_seconds=.541623917)
                    previous.update(cfs_slot3_trial="failed",
                        reason_for_pause="Unexpected wheel travel or sample gap after retract",
                        cfs_load=dict(cycle=cycle, nozzle={}, grip={}, arrival={}, motion_attempted=True))
                    now = time.time() - (86400. if fault == "pull_stale" else 0.)
                    modes = [dict(mode=0, hub=4, buffer=2, wheel=-120.408) for _ in range(2)]
                    if fault == "pull_missing_idle":
                        modes.pop()
                    settled = dict(recorded=now - 1., modes=modes, quiet=fault != "pull_not_quiet",
                        no_edges=fault != "pull_edge", reading=dict(pc14_present=True, hub_mask=4,
                            inlet_mask=15, buffer=2, wheel=-120.408, wheel_span=0.))
                    args = dict(operation="AFTER_PULL", confirmation="QUIET_AT_CUTOFF", proof=proof,
                        pull_record=json.dumps(dict(recorded=now - 10., mmu=previous, settled=settled)))
                self.assertFalse(p.webhooks.request("cfs_load/attend", **args)["accepted"])
                marker = Path(home) / (".cfs-hh-attended-" + args["operation"].lower())
                marker.write_text(proof)
                marker.chmod(0o600)
                result = p.webhooks.request("cfs_load/attend", **args)
                marker.unlink()
                if fault in ("already_cut", "no_cutoff", "bad_history") or fault in invalid_pull:
                    self.assertFalse(result["accepted"])
                    self.assertFalse(xy or heat or port.opened)
                    continue
                self.assertTrue(result["accepted"], result)
                command = "CFS_SUPERVISED_TRIAL OP=" + args["operation"] + " PERMIT=" + result["permit"]
                if paired:
                    # A valid local offer never unlocks a console command. Observe
                    # the actual registered Kalico handlers and the HH selection
                    # at entry. Re-entering the same command during a wait fails.
                    for line in (command, UNLOAD, LOAD, "MMU_LOAD TOOL=1", "MMU_CHANGE_TOOL TOOL=2", "T2"):
                        with self.assertRaises(gcode.CommandError):
                            p.run(line)
                    self.assertFalse(port.opened or xy or heat)
                    for name in ("MMU_LOAD", "MMU_UNLOAD"):
                        original = p.gcode.gcode_handlers[name]
                        def tracked(gcmd, original=original):
                            if p.mmu._pending_filament is None:
                                return original(gcmd)
                            state = p.mmu.get_status(0)
                            dispatches.append(gcmd.get_commandline())
                            selections.append((state["filament"], state["tool"], state["gate"]))
                            original(gcmd)
                            if fault == "unload_cancel" and len(dispatches) == 1:
                                p.run("PAUSE")
                        p.gcode.gcode_handlers[name] = tracked

                    def on_wait():
                        if dispatches and len(dispatches) > len(probes):
                            probes.append(dispatches[-1])
                            with self.assertRaises(gcode.CommandError):
                                p.run(dispatches[-1])
                            with self.assertRaises(gcode.CommandError):
                                p.run("MMU_RECOVER LOADED=0")
                        if fault == "late_refill" and box.print_enabled and box.buffer_state == 1:
                            p.clock.time += .6
                        prompt = p.webhooks.request("cfs_rewind/stop_prompt")
                        if prompt["pending"]:
                            self.assertEqual(prompt["stage"], "OUTPUT")
                            self.assertEqual(position[:3], [188., 285., 40.])
                            self.assertEqual((hot["target"], box.print_enabled, sensor["smart"]), (0., False, False))
                            self.assertEqual(port.closed, len(port.opened))
                            self.assertEqual(p.mmu.get_status(0)["filament"], "Unknown")
                            if fault != "missing_output":
                                params = dict(stage="OUTPUT", challenge=prompt["challenge"], proof=proof)
                                def answer(value):
                                    return p.webhooks.request("cfs_rewind/confirm_stop", **params,
                                                               answer=value)["accepted"]
                                self.assertFalse(answer("STOPPED"))
                                self.assertTrue(answer("ABORT" if fault == "reject_output" else "PURGED"))
                                self.assertFalse(answer("PURGED"))
                                reports.append("OUTPUT")
                        p.clock.callback = on_wait
                    probes = []
                    p.clock.callback = on_wait
                    run = lambda token: p.webhooks.request("cfs_load/run_cycle", permit=token)
                    self.assertFalse(run("0")["complete"])
                    response = run(result["permit"])
                    self.assertEqual(response["complete"], success, response)
                    self.assertFalse(run(result["permit"])["complete"])
                    self.assertIsNone(p.mmu._pending_filament)
                    self.assertIsNone(p.mmu._filament_commands)
                    self.assertIsNone(p.mmu._motion)
                    if fault == "stale_wheel":
                        self.assertEqual(dispatches, [])
                        self.assertFalse(xy or heat)
                    elif fault in ("missing_trigger", "lost_start", "no_tension", "late_pull", "failed_finish",
                                   "pc14_present", "unload_cancel", "lost_at_start"):
                        self.assertEqual(dispatches, [UNLOAD])
                    else:
                        self.assertEqual(dispatches, [UNLOAD, LOAD])
                    self.assertEqual(selections, [("Loaded", 2, 2), ("Unloaded", 2, 2)][:len(dispatches)])
                    self.assertEqual(xy.count((39., 302.)), int(fault != "stale_wheel"))
                    if fault in ("stale_wheel", "missing_trigger", "lost_start", "no_tension", "late_pull", "lost_at_start"):
                        self.assertFalse(extrusion)
                    elif fault in ("lost_in_print", "late_refill"):
                        self.assertEqual(sum(extrusion[1:]), 1. if fault == "lost_in_print" else 29.)
                    elif fault not in ("none", "reject_output", "missing_output", "final_drift", "early_six", "no_grip"):
                        self.assertEqual(extrusion, [-12.])
                    if success:
                        self.assertEqual(probes, [UNLOAD, LOAD])
                        self.assertEqual(reports, ["OUTPUT"])
                        self.assertEqual(position, [188., 285., 40., 138.])
                        self.assertEqual(sum(extrusion[2:]), 149.)
                        load_report = p.mmu.get_status(0)["cfs_load"]
                        self.assertEqual([item["e"] for item in load_report["nozzle"]["refills"]],
                                         [28, 56, 83, 111, 139])
                        self.assertAlmostEqual(load_report["cycle"]["start_seconds"], .542)
                        self.assertAlmostEqual(load_report["cycle"]["finish_seconds"], 9.5)
                        self.assertIs(load_report["cycle"]["hub_idle_confirmed"], False)
                        recorded = json.dumps(dict(recorded=time.time(), mmu=p.mmu.get_status(0)))
                        self.assertAlmostEqual(prior_wheel(recorded, p.mmu.hardware.layout), box.wheel_position, places=3)
                    if fault == "no_grip":
                        self.assertEqual(extrusion, [-12.] + [1.] * 5)
                    if fault == "early_six":
                        self.assertLess(sum(extrusion[1:]), 150.)
                        self.assertEqual(reports, [])
                elif success:
                    p.run(command)
                    self.assertEqual(reports, ["START", "FINISH", "ARRIVAL"])
                    self.assertEqual(sum(extrusion[3:]), 148.)
                    self.assertAlmostEqual(box.wheel_position, prime_origin - 135.)
                    self.assertEqual(position, [188., 285., 40., 138.])
                    if after_pull:
                        # Check the exact historical shape emitted by the prior
                        # two-part operation as well as the one-step grip fixture.
                        record = json.dumps(dict(recorded=time.time(), mmu=p.mmu.get_status(0)))
                        self.assertAlmostEqual(prior_wheel(record, p.mmu.hardware.layout), box.wheel_position, places=3)
                else:
                    with self.assertRaises(gcode.CommandError):
                        p.run(command)
                    self.assertIsNone(prime_origin)
                    self.assertEqual(extrusion, [-12.] if fault in
                        ("failed_finish", "pc14_present", "decline_finish", "decline_arrival") else [])
                retracts = [f.data for f in port.frames if f.function == Command.RETRACT]
                self.assertEqual(sensor, dict(enabled=True, smart=False))
                if after_pull:
                    self.assertEqual(retracts, [b"\x04\x01"] if success else [])
                    if fault in ("pull_wheel", "pull_hub"):
                        self.assertFalse(reports or heat)
                    if fault == "pull_decline_start":
                        self.assertEqual(reports, ["START"])
                elif fault == "stale_wheel":
                    self.assertFalse(retracts)
                elif fault in ("missing_trigger", "stuck_cutter"):
                    self.assertIn((39., 302.), xy)
                    self.assertFalse(retracts)
                elif fault in ("lost_start", "no_tension", "decline_start", "late_pull", "lost_at_start"):
                    self.assertEqual(retracts, [b"\x04\x00"])
                else:
                    self.assertEqual(retracts, [b"\x04\x00", b"\x04\x01"])
                stages = [f.data[1] for f in port.frames if f.function == Command.FEED]
                fed = success or fault in ("decline_arrival", "arrival_motion", "no_grip", "early_six",
                                             "lost_during_feed", "lost_in_print", "late_refill",
                                             "reject_output", "missing_output", "final_drift")
                self.assertEqual(stages, [0, 4] + [5] * 104 + [6] if fed else [])
                modes = [f.data for f in port.frames if f.function == Command.BOX_MODE]
                if after_pull:
                    self.assertEqual(modes, [b"\x04\x00", b"\x00\x01"] if success else [])
                elif fault in ("none", "early_six", "reject_output", "missing_output", "final_drift",
                               "lost_in_print", "late_refill"):
                    self.assertEqual(modes, [b"\x00\x01", b"\x04\x00", b"\x00\x01"])
                else:
                    self.assertIn(modes, ([], [b"\x00\x01"]))
                self.assertEqual(hot["target"], 0.)
                self.assertFalse(box.print_enabled)
                status = p.mmu.get_status(0)
                failed = "cancelled" if fault == "unload_cancel" else "failed"
                self.assertEqual(status["cfs_slot3_trial"], "complete" if success else failed)
                self.assertEqual(status["filament"], "Loaded" if paired and success else "Unknown")
                self.assertTrue(status["motion_locked"])
                self.assertFalse(status["cfs_serial_open"])
                self.assertEqual(port.closed, len(port.opened))
                with self.assertRaises(gcode.CommandError):
                    p.run(command)

    def _button_pair(self, p, home, fault, prior, hot, box, port, position, pc14, sensor,
                     xy, heat, extrusion, reports):
        """Drive Fluidd's exact bare G-code and the buttons emitted by the controller."""
        def status():
            return p.mmu.get_status(p.clock.now())

        def blocked(*lines):
            for line in lines:
                with self.subTest(line=line), self.assertRaises(gcode.CommandError):
                    if p.gcode.get_mutex().test():
                        p.run(line)
                    else:
                        p.gcode.run_script(line)

        def commands(fn):
            return [f.data for f in port.frames if f.function == fn]

        p.gcode.mutex = reactor.ReactorMutex(p.clock, False)
        subscribed = set(status())
        self.assertEqual(status()["cfs_fluidd"]["phase"], "unavailable")
        p.mmu.panel.path = Path(home) / "cfs-gate-profiles.json"
        p.gcode.run_script(FluiddGateTests.edit.replace("260", "250" if fault == "wrong_profile" else "260"))
        p.gcode.run_script("MMU_SELECT GATE=" + ("1" if fault == "wrong_gate" else "2"))
        blocked("MMU_LOAD", "MMU_UNLOAD", "CFS_FLUIDD_CONFIRM ACTION=UNLOAD ID=stale")
        self.assertFalse(port.opened or heat or xy)
        clicks, dispatches = [], []
        for name in ("MMU_LOAD", "MMU_UNLOAD"):
            original = p.gcode.gcode_handlers[name]

            def observe(gcmd, original=original):
                if p.mmu._pending_filament is not None:
                    dispatches.append(gcmd.get_commandline())
                return original(gcmd)
            p.gcode.gcode_handlers[name] = observe

        def supervise(verb, source):
            loading = verb == "LOAD"
            op = "FLUIDD_" + verb
            proof = ("b" if loading else "a") * 64
            args = dict(operation=op, proof=proof,
                        confirmation="CLEAR_AT_CUTOFF" if loading else "LOADED_AT_CUTOFF",
                        supervision="" if fault == "no_cutoff" else "WATCHING_BOTH_STOPS",
                        record=json.dumps(dict(recorded=time.time(), mmu=source)))
            marker = Path(home) / (".cfs-hh-attended-" + op.lower())
            endpoint = "cfs_fluidd/attend"
            self.assertFalse(p.webhooks.request(endpoint, **args)["complete"])
            marker.write_text(proof)
            marker.chmod(0o600)
            self.assertFalse(p.webhooks.request("cfs_load/attend", **args)["accepted"])
            self.assertFalse(p.webhooks.request("cfs_load/run_cycle", operation=op, permit="0")["complete"])
            before = (list(xy), list(heat), list(extrusion))
            notified = False

            def on_wait():
                nonlocal notified
                phase = status()["cfs_fluidd"]["phase"]
                if phase == "button" and fault != "button_timeout":
                    self.assertEqual(subscribed, set(status()))
                    self.assertEqual(status()["action"], "Idle")
                    self.assertIn("Click " + verb.title(), status()["cfs_fluidd"]["message"])
                    self.assertFalse(p.gcode.get_mutex().test())
                    self.assertEqual(status()["filament_pos"], 0 if loading else 10)
                    self.assertEqual(status()["gate"], 2)
                    self.assertFalse(status()["cfs_serial_open"])
                    self.assertEqual((xy, heat, extrusion), before)
                    wrong = "MMU_UNLOAD" if loading else "MMU_LOAD"
                    bare = "MMU_" + verb
                    blocked(wrong, bare + " RESTORE=0", bare + " TOOL=2", "MMU_UNLOAD SKIP_TIP=1",
                            "MMU_LOAD SKIP_PURGE=1", "T2", "MMU_CHANGE_TOOL GATE=2", "MMU_SELECT GATE=1",
                            "MMU_CHECK_GATES", "CFS_READ MODE=PINNED", "CFS_REWIND_CHECK",
                            "CFS_SUPERVISED_TRIAL OP=" + op + " PERMIT=0")
                    p.gcode.run_script(bare)
                    self.assertEqual(status()["cfs_fluidd"]["phase"], "confirm")
                    blocked("MMU_TTG_MAP RESET=1", "MMU_RECOVER")
                    self.assertEqual((xy, heat, extrusion), before)
                    buttons = [line.split("|")[1] for line in p.output if "action:prompt_footer_button " in line]
                    cancel, accept = buttons[-2:]
                    self.assertTrue(accept.startswith("CFS_FLUIDD_CONFIRM ACTION=" + verb + " ID="))
                    self.assertNotIn(proof, str(p.output) + str(status()))
                    blocked(bare, accept + " EXTRA=1", accept[:-1], accept.replace(verb, "WRONG"), *clicks)
                    clicks.append(accept)
                    if fault == "prompt_timeout":
                        pass
                    elif fault == "dismiss":
                        p.gcode.respond_info("action:prompt_end")
                        blocked(accept)
                    elif fault == "replaced_prompt":
                        p.gcode.respond_info("action:prompt_begin Other")
                        blocked(accept)
                        self.assertTrue(p.mmu.panel.other_dialog)
                    elif fault in ("cancel_hot", "invalid_click"):
                        hot["target"] = 10.
                        if fault == "cancel_hot":
                            p.gcode.run_script(cancel)
                        else:
                            blocked(accept)
                        hot["target"] = 0.
                        blocked(accept)
                    elif fault == "pause_prompt":
                        p.run("PAUSE")
                    elif fault == "restart_prompt":
                        p.send_event("gcode:request_restart", "restart")
                    elif fault == "lost_operator":
                        p.webhooks.closed = True
                    else:
                        p.gcode.run_script(cancel if fault == "cancel_prompt" else accept)
                        blocked(accept, cancel, bare)
                        if fault == "position_change":
                            position[0] += 1.
                        if fault == "hub_change":
                            box.connected_mask = 1
                        if fault == "pc14_bounce":
                            pc14(p.clock.now(), False)
                            pc14(p.clock.now(), True)
                        if fault == "sd_prompt":
                            p.vsd.current_file = object()
                        if fault == "busy_prompt":
                            p.objects["idle_timeout"] = SimpleNamespace(get_status=lambda t: {"state": "Printing"})
                if phase == "running" and not notified:
                    notified = True
                    blocked("MMU_LOAD", "MMU_UNLOAD", *clicks)
                prompt = p.webhooks.request("cfs_rewind/stop_prompt")
                if prompt["pending"] and not (loading and fault == "missing_output"):
                    self.assertTrue(p.gcode.get_mutex().test())
                    self.assertIn("Witness", status()["action"])
                    stage = "OUTPUT" if loading else "FINISH"
                    self.assertEqual(prompt["stage"], stage)
                    self.assertEqual(position[:3], [188., 285. if loading else 303.5, 40.])
                    self.assertEqual((hot["target"], box.print_enabled, sensor["smart"]), (0., False, False))
                    self.assertEqual(port.closed, len(port.opened))
                    self.assertEqual(status()["filament"], "Unknown")
                    answer = "PURGED" if loading else "STOPPED"
                    if (loading and fault == "reject_output") or (not loading and fault == "decline_finish"):
                        answer = "ABORT"
                    params = dict(stage=stage, challenge=prompt["challenge"], answer=answer)
                    confirm = "cfs_rewind/confirm_stop"
                    self.assertFalse(p.webhooks.request(confirm, proof="wrong", **params)["accepted"])
                    self.assertTrue(p.webhooks.request(confirm, proof=proof, **params)["accepted"])
                    self.assertFalse(p.webhooks.request(confirm, proof=proof, **params)["accepted"])
                    reports.append(stage)
                p.clock.callback = on_wait

            p.clock.callback = on_wait
            if fault == "none":
                # Exercise both sides of the operator API with the real
                # credential, receipt checks, HH handlers and mock hardware.
                with patch.object(sys, "path", [str(EXAMPLE.parents[1] / "tools"), *sys.path]):
                    import cfs_load_operator as helper
                marker.unlink()
                path = Path(home) / (verb + "-source.json")
                path.write_text(json.dumps(source))
                path.chmod(0o600)

                def query(sock, method, params, **kwargs):
                    if method == "objects/query":
                        return dict(status=dict(mmu=status(), extruder=hot, heater_bed=dict(target=0),
                            webhooks=dict(state="ready"), print_stats=dict(state="standby"),
                            pause_resume=dict(is_paused=False), virtual_sdcard=dict(is_active=False, file_path=None),
                            motion_report=dict(live_velocity=0., live_extruder_velocity=0.)))
                    self.assertEqual(method, endpoint)
                    return p.webhooks.request(method, **params)

                options = {"from_unload" if loading else "from_cycle": path}
                with (patch.object(helper, "_preflight"), patch.object(helper, "assert_released"),
                      patch.object(helper, "token_hex", return_value=proof),
                      patch.object(helper, "query", side_effect=query)):
                    self.assertEqual(helper.run_local(None, op, watching_both_stops=True, **options), status())
                self.assertFalse(marker.exists())
                response = dict(complete=True)
            else:
                response = p.webhooks.request(endpoint, **args)
                marker.unlink()
            p.clock.callback = None
            self.assertTrue(status()["motion_locked"])
            self.assertFalse(status()["cfs_serial_open"])
            self.assertIsNone(p.mmu._pending_filament)
            self.assertEqual(port.closed, len(port.opened))
            self.assertEqual(hot["target"], 0.)
            self.assertFalse(box.print_enabled or sensor["smart"])
            blocked("MMU_LOAD", "MMU_UNLOAD", *clicks)
            if not response["complete"]:
                self.assertEqual(status()["filament"], "Unknown")
            return response

        load_cases = ("none", "clear_bounce", "disabled_pc14", "changed_wheel", "changed_inlet", "lost_during_feed",
                      "no_grip", "lost_in_print", "reject_output", "missing_output", "final_drift")
        if fault == "fresh_load":
            from test_fluidd_evidence import unloaded
            source = unloaded()
            pc14(p.clock.now(), False)
            box.wheel_position, box.connected_mask = 769., 0
        else:
            result = supervise("UNLOAD", prior)
            self.assertEqual(result["complete"], fault in load_cases, result)
            self.assertFalse(commands(Command.FEED))
            self.assertNotIn(b"\x04\x00", commands(Command.BOX_MODE))
            if fault in ("no_cutoff", "bad_history", "wrong_gate", "wrong_profile", "already_cut"):
                self.assertFalse(port.opened)
            if fault not in load_cases:
                if fault not in ("missing_trigger", "lost_start", "lost_at_start", "no_tension",
                                 "failed_finish", "pc14_present", "decline_finish", "unload_drift"):
                    self.assertFalse(heat or xy or extrusion or commands(Command.BOX_MODE) or commands(Command.RETRACT))
                self.assertTrue(len(commands(Command.RETRACT)) <= 2)
                return
            self.assertEqual(commands(Command.RETRACT), [b"\x04\x00", b"\x04\x01"])
            self.assertEqual(dispatches, [UNLOAD])
            self.assertEqual(reports, ["FINISH"])
            self.assertEqual(extrusion, [-12.])
            self.assertEqual(position, [188., 285., 40., -12.])
            source = status()
            self.assertEqual(source["filament_pos"], 0)
            self.assertFalse(source["cfs_sensor_levels"]["toolhead_runout_pin"])
            if fault == "none":
                p.gcode.run_script("MMU_RECOVER TOOL=2 GATE=2 LOADED=0")
                self.assertEqual(status()["filament"], "Unloaded")
                blocked("MMU_RECOVER TOOL=2 GATE=2 LOADED=1", "MMU_TTG_MAP RESET=1")
            if fault == "clear_bounce":
                pc14(p.clock.now(), True)
                pc14(p.clock.now(), False)
                self.assertEqual(status()["filament_pos"], -1)
            if fault == "disabled_pc14":
                switch = p.objects["filament_switch_sensor toolhead_sensor"].runout_helper
                switch.sensor_enabled = False
                self.assertEqual(status()["filament_pos"], -1)
                switch.sensor_enabled = True
                self.assertEqual(status()["filament_pos"], -1)
        hot["temperature"] = 30.
        cuts, pulls, prior_e = xy.count((39., 302.)), commands(Command.RETRACT), sum(extrusion)
        result = supervise("LOAD", source)
        self.assertEqual(result["complete"], fault in ("none", "fresh_load"), result)
        self.assertEqual(cuts, xy.count((39., 302.)))
        self.assertEqual(pulls, commands(Command.RETRACT))
        feed = commands(Command.FEED)
        if fault in ("changed_inlet", "changed_wheel", "clear_bounce", "disabled_pc14"):
            self.assertFalse(feed)
            return
        self.assertTrue(all(data[0] == 4 for data in feed))
        self.assertEqual([data[1] for data in feed], [0, 4] + [5] * 104 + [6])
        self.assertEqual(dispatches[-1], LOAD)
        if result["complete"]:
            self.assertEqual(position[:3], [188., 285., 40.])
            self.assertEqual(sum(extrusion) - prior_e, 150.)
            self.assertEqual(status()["filament_pos"], 10)
            self.assertEqual(status()["cfs_counts"]["loads"], 1)
            self.assertEqual(status()["cfs_counts"]["unloads"], int(fault != "fresh_load"))
            self.assertEqual(reports[-1], "OUTPUT")
            record = json.dumps(dict(recorded=time.time(), mmu=status()))
            self.assertAlmostEqual(prior_path("FLUIDD_UNLOAD", record, p.mmu.hardware.layout),
                                   box.wheel_position, places=3)
            p.gcode.run_script("MMU_CHECK_GATES")
            self.assertEqual(status()["gate_status"], [1] * 4)
            self.assertEqual(status()["filament_pos"], 10)
            p.gcode.run_script("MMU_RECOVER TOOL=2 GATE=2 LOADED=1")
            self.assertEqual(status()["filament"], "Loaded")
            blocked("MMU_RECOVER TOOL=2 GATE=2 LOADED=0", "MMU_SELECT GATE=1",
                    "CFS_READ MODE=PINNED", "CFS_REWIND_CHECK")
            box.connected_mask = 0
            blocked("MMU_CHECK_GATE", "MMU_UNLOAD")
            self.assertEqual(status()["filament_pos"], -1)

    def test_read_only_reconciliation_after_attended_finish(self):
        for fault in ("none", "missing_finish", "changed_map", "inlet", "hub", "edge", "drift", "stale"):
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
                p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
                    "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\n"
                    "toolhead_runout_pin: !ToolHead:PC14\n"))
                for obj, status in (("idle_timeout", {"state": "Idle"}), ("print_stats", {"state": "standby"}),
                                    ("extruder", {"target": 0}), ("heater_bed", {"target": 0}),
                                    ("stepper_enable", {"steppers": {"extruder": False}})):
                    p.objects[obj] = SimpleNamespace(get_status=lambda t, s=status: s)
                p.ready()
                pc14 = p.buttons[("!ToolHead:PC14",)]
                pc14(p.clock.now(), False)
                box = Rig().box
                box.uid, box.version, box.buffer_state = UID, VERSION, 2
                box.wheel_position = 1042.513671875 if fault != "drift" else 1042.5
                if fault == "hub":
                    box.connected_mask = 4
                if fault == "inlet":
                    box.inlet_mask = 11
                port = MotionPort(box.handle)
                p.mmu.hardware.opener = port.open
                measured = {
                    "baseline": dict(inlet=15, hub=4, pc14=True, wheel=23.913183212280273),
                    "dispatch": dict(finish_requested=True),
                    "finish": dict(inlet=15, hub=0, pc14=False, wheel=1042.5159912109375, buffer=2,
                                   wheel_delta=1018.6028079986572, reply_seconds=9.295, pc14_clear_after_motion_s=.482)}
                if fault == "missing_finish":
                    del measured["finish"]
                record = {"recorded": time.time() - (3600 if fault == "stale" else 0), "status": {"mmu": {
                    "motion_locked": True, "cfs_serial_open": False, "cfs_slot3_trial": "failed",
                    "ttg_map": [0, 2, 1, 3] if fault == "changed_map" else [0, 1, 2, 3],
                    "filament": "Unknown", "cfs_rewind": measured,
                    "reason_for_pause": "FINISH needs fresh reverse travel followed by a stationary wheel"}}}
                marker = Path(home) / ".cfs-hh-attended-rewind"
                proof = "a" * 64
                marker.write_text(proof)
                marker.chmod(0o600)
                if fault == "edge":
                    p.clock.callback = lambda: pc14(p.clock.now(), True)
                params = dict(proof=proof, finish_record=json.dumps(record))
                self.assertFalse(p.webhooks.request("cfs_rewind/verify", observation="ABORT", **params)["accepted"])
                self.assertFalse(port.opened)
                result = p.webhooks.request("cfs_rewind/verify", observation="STOPPED", **params)
                self.assertEqual(result["accepted"], fault == "none")
                self.assertTrue(all(f.function in (0xa2, 0x14, 0x05, 0x08, 0x0e) for f in port.frames))
                self.assertEqual(port.closed, len(port.opened))
                status = p.mmu.get_status(0)
                self.assertTrue(status["motion_locked"])
                self.assertFalse(status["cfs_serial_open"])
                self.assertEqual(status["filament"], "Unloaded" if fault == "none" else "Unknown")
                if fault == "none":
                    self.assertEqual((port.closed, status["tool"], status["gate"]), (2, 2, 2))
                    self.assertEqual(status["cfs_slot3_trial"], "reconciled")
                    self.assertFalse(p.webhooks.request("cfs_rewind/attend", proof=proof)["accepted"])
                    with self.assertRaisesRegex(gcode.CommandError, "motion locked"):
                        p.run("MMU_LOAD TOOL=2")

    def test_attended_rewind_requires_local_authority_and_fresh_phase_reports(self):
        for fault in ("none", "early_clear", "abort", "expired", "tension", "wrong_route", "error",
                      "free_end", "free_abort", "no_reverse", "other_error", "invalid_status_data",
                      "finish_only", "finish_settled", "finish_wheel", "finish_buffer", "finish_bounce", "start_bounce",
                      "timeout", "forward", "creep", "settling", "run_on", "no_edge", "hub_stuck", "inlet_changed"):
            with self.subTest(fault=fault), TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
                p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
                    "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\n"
                    "toolhead_runout_pin: !ToolHead:PC14\n"))
                for obj, status in (("idle_timeout", {"state": "Idle"}), ("print_stats", {"state": "standby"}),
                                    ("extruder", {"target": 0}), ("heater_bed", {"target": 0}),
                                    ("stepper_enable", {"steppers": {"extruder": False}})):
                    p.objects[obj] = SimpleNamespace(get_status=lambda t, s=status: s)
                p.ready()
                pc14 = p.buttons[("!ToolHead:PC14",)]
                pc14(p.clock.now(), True)
                rig = Rig()
                box = rig.box
                box.uid, box.version, box.connected_mask = UID, VERSION, 4
                continuation = fault.startswith("finish_")
                if continuation:
                    box.buffer_state = 0 if fault == "finish_buffer" else 2
                    # The record, like the live read, contains a decoded binary32 value.
                    box.wheel_position = {"finish_wheel": 6., "finish_settled": 4.75}.get(fault, 5.)
                if fault == "tension":
                    box.buffer_state = 2
                reports = []

                def respond(frame):
                    self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                    reply = box.handle(frame)
                    if frame.function == Command.RETRACT:
                        if frame.data == b"\x04\x00":
                            self.assertEqual(reports, ["BASELINE"])
                            if fault == "timeout":
                                return None
                            box.wheel_position = {"forward": -5., "no_reverse": 0.}.get(fault, 5.)
                            if fault in ("early_clear", "free_end", "free_abort", "no_reverse",
                                         "other_error", "invalid_status_data"):
                                pc14(p.clock.now(), False)
                            if fault in ("error", "free_end", "free_abort", "no_reverse"):
                                return replace(reply, status=0x13)
                            if fault == "other_error":
                                return replace(reply, status=0x1a)
                            if fault == "invalid_status_data":
                                return replace(reply, status=0x13, data=b"x")
                            if fault == "wrong_route":
                                box.connected_mask = 5
                        else:
                            self.assertEqual(reports, ["FINISH_ONLY"] if continuation else
                                             ["BASELINE", "FREE_END" if fault == "free_end" else "START"])
                            if fault not in ("no_edge", "early_clear"):
                                pc14(p.clock.now(), False)
                            box.wheel_position, box.buffer_state = 1700., 2
                            if fault == "hub_stuck":
                                box.connected_mask = 4
                            if fault == "inlet_changed":
                                box.inlet_mask = 11
                    return reply

                port = MotionPort(respond)
                p.mmu.hardware.opener = port.open
                proof = "b" * 64
                api = p.webhooks.request
                params = {"proof": proof}
                if continuation:
                    prior = {"baseline": {"pc14": True, "inlet": 15, "hub": 4, "buffer": 0, "wheel": 0.},
                             "start": {"pc14": True, "inlet": 15, "hub": 4, "buffer": 2, "wheel": 5.,
                                       "wheel_delta": 5., "status": 0}}
                    record = {"recorded": time.time(), "status": {"mmu": {
                        "cfs_slot3_trial": "failed", "motion_locked": True, "cfs_serial_open": False,
                        "filament": "Unknown", "cfs_rewind": prior,
                        "reason_for_pause": "The PC14 rewind transition was missing, stale or reversed"}}}
                    if fault == "finish_settled":
                        record["settled_after_buffer_contact"] = {
                            "inlet_mask": 15, "hub_mask": 4, "buffer": 2, "pc14_present": True,
                            "wheel_span": 0., "wheel": 4.75}
                    params["start_record"] = json.dumps(record)
                prepare = lambda: api("cfs_rewind/attend", **params)
                self.assertFalse(prepare()["accepted"])
                marker = Path(home) / ".cfs-hh-attended-rewind"
                marker.write_text(proof)
                marker.chmod(0o600)
                if continuation:
                    self.assertFalse(api("cfs_rewind/attend", proof=proof, start_record="{}")["accepted"])
                    if fault == "finish_settled":
                        for key, value in (("wheel_span", .1), ("wheel", 0), ("wheel", 5.1), ("hub_mask", 5),
                                           ("pc14_present", False), ("buffer", 0)):
                            invalid = json.loads(params["start_record"])
                            invalid["settled_after_buffer_contact"][key] = value
                            self.assertFalse(api("cfs_rewind/attend", proof=proof,
                                                 start_record=json.dumps(invalid))["accepted"])
                    self.assertFalse(api("cfs_rewind/attend", proof=proof, start_record=json.dumps(
                        dict(record, recorded=time.time()-3600)))["accepted"])
                    prior["dispatch"] = {"finish_requested": True}
                    self.assertFalse(api("cfs_rewind/attend", proof=proof, start_record=json.dumps(record))["accepted"])
                offer = prepare()
                self.assertTrue(offer["accepted"])
                self.assertFalse(prepare()["accepted"])
                self.assertFalse(port.opened)

                def operator():
                    prompt = api("cfs_rewind/stop_prompt")
                    if prompt["pending"]:
                        stage = prompt["stage"]
                        answer = "ABORT" if stage == "START" and fault == "abort" else "STOPPED"
                        params = dict(stage=stage, challenge=prompt["challenge"], answer=answer)
                        self.assertFalse(api("cfs_rewind/confirm_stop", proof="invalid", **params)["accepted"])
                        if stage == "FREE_END":
                            self.assertFalse(api("cfs_rewind/confirm_stop", proof=proof, **params)["accepted"])
                            params["answer"] = "RECOVER" if fault == "free_end" else "ABORT"
                        if stage == "FINISH_ONLY":
                            self.assertFalse(api("cfs_rewind/confirm_stop", proof=proof, **params)["accepted"])
                            params["answer"] = "CONTINUE"
                        if (stage, fault) in (("START", "start_bounce"), ("FINISH_ONLY", "finish_bounce")):
                            pc14(p.clock.now(), False)
                            pc14(p.clock.now(), True)
                        if fault == "expired" and stage == "START":
                            return
                        self.assertTrue(api("cfs_rewind/confirm_stop", proof=proof, **params)["accepted"])
                        reports.append(stage)
                        if stage == "START" and fault == "creep":
                            box.wheel_position += 1.
                        if stage == "FINISH" and fault in ("settling", "run_on"):
                            box.wheel_position -= .00232 if fault == "settling" else .005
                    p.clock.callback = operator

                p.clock.callback = operator
                command = "CFS_SUPERVISED_TRIAL OP=REWIND PERMIT=" + offer["permit"]
                success = fault in ("none", "early_clear", "free_end", "finish_only", "finish_settled", "settling")
                with nullcontext() if success else self.assertRaises(gcode.CommandError):
                    p.run(command)
                with self.assertRaisesRegex(gcode.CommandError, "No unused"):
                    p.run(command)
                expected = [] if fault == "tension" else [(Command.BOX_MODE, b"\0\1"), (Command.RETRACT, b"\4\0")]
                if fault == "free_end":
                    expected.append((Command.BOX_MODE, b"\0\1"))
                if continuation:
                    expected = [(Command.BOX_MODE, b"\0\1")] if success else []
                if success or fault in ("no_edge", "hub_stuck", "inlet_changed", "run_on"):
                    expected.append((Command.RETRACT, b"\4\1"))
                reads = {0xa2, 0x14, Command.FILAMENT_SENSORS, Command.MEASURING_WHEEL, Command.BUFFER_STATE}
                self.assertEqual([(f.function, f.data) for f in port.frames if f.function not in reads], expected)
                status = p.mmu.get_status(0)
                self.assertEqual(status["filament"], "Unloaded" if success else "Unknown")
                self.assertTrue(status["motion_locked"])
                self.assertFalse(status["cfs_serial_open"])
                self.assertEqual(port.closed, 1)
                if success:
                    self.assertEqual(reports, ["FINISH_ONLY", "FINISH"] if continuation else
                                     ["BASELINE", "FREE_END" if fault == "free_end" else "START", "FINISH"])
                    delta = 1695.25 if fault == "finish_settled" else 1695. if continuation else 1700.
                    self.assertEqual(status["cfs_rewind"]["finish"]["wheel_delta"], delta)
                    self.assertEqual(status["cfs_rewind"]["finish"]["hub"], 0)

    def slot3_fixture(self, *, occupied=True):
        p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3),
                           unit_options="hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\n")
        p.ready()
        rig = Rig()
        rig.box.uid, rig.box.version = UID, VERSION
        if occupied:
            rig.box.connected_mask = 0x04
            rig.mechanism.filament.observe(True)
            rig.mechanism.path_clear = False

        from_wire = rig.box.handle

        def respond(frame):
            self.assertTrue(p.mmu.get_status(0)["motion_locked"])
            return from_wire(frame)

        class ClosableTransport(SimTransport):
            def close(self):
                self.closed += 1
                self.offline = True

        transport = ClosableTransport(rig.clock, respond)
        transport.closed = 0
        opened = []

        def open_transport():
            opened.append(True)
            return transport

        execute = rig.mechanism.execute
        current_action = None
        rig.mechanism.unit = SimpleNamespace(permits=lambda action: action is current_action)

        def execute_checked(action, extrusion, deadline):
            nonlocal current_action
            status = p.mmu.get_status(0)
            self.assertTrue(status["motion_locked"])
            self.assertTrue(status["cfs_serial_open"])
            self.assertGreater(deadline, rig.clock.now())
            current_action = action
            try:
                execute(action, extrusion, deadline)
            finally:
                current_action = None

        rig.mechanism.execute = execute_checked
        backend = QualifiedSlot3Backend(rig.clock, PROFILE, CALIBRATION, rig.mechanism, open_transport,
                                       safe_to_continue=lambda: True, loaded_path_verified=lambda: occupied)
        return p, rig, backend, transport, opened

    def test_hardware_bridge_uses_configured_serial_and_native_pc14(self):
        p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
            "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\n"
            "toolhead_runout_pin: !ToolHead:PC14\n"))
        p.ready()
        pc14 = p.buttons[("!ToolHead:PC14",)]
        pc14(p.clock.now(), True)
        rig = Rig()
        rig.box.uid, rig.box.version = UID, VERSION
        rig.box.connected_mask = 0x04
        rig.mechanism.path_clear = False
        rig.mechanism.safe_to_continue = lambda: True
        rig.mechanism.loaded_path_verified = lambda: False
        cutoff = []
        setup = RewindQualification(lambda: True, lambda: cutoff.append("armed") is None,
                                    lambda: cutoff.append("tripped"), lambda: cutoff.append("disarmed"),
                                    1., 1., 0., 120.)

        def respond(frame):
            status = p.mmu.get_status(p.clock.now())
            self.assertTrue(status["motion_locked"] and status["cfs_serial_open"])
            reply = rig.box.handle(frame)
            if frame.function == Command.RETRACT:
                if frame.data[1] == Retract.START:
                    rig.mechanism.motor_idle = True
                    rig.box.wheel_position = 8.
                else:
                    rig.box.wheel_position = 110.
                    pc14(p.clock.now(), False)
            return reply

        endpoint = MotionPort(respond)
        p.mmu.hardware.opener = endpoint.open
        token = p.mmu._offer_hardware_slot3_trial("REWIND", PROFILE, CALIBRATION, rig.mechanism,
                                                deadline=p.clock.now() + 15., rewind=setup, operator_timeout=1.)
        accepted = []

        def report_stop():
            prompt = p.webhooks.request("cfs_rewind/stop_prompt")
            if prompt["pending"]:
                reply = p.webhooks.request("cfs_rewind/confirm_stop", stage=prompt["stage"],
                                           challenge="stale", answer="STOPPED")
                self.assertFalse(reply["accepted"])
                reply = p.webhooks.request("cfs_rewind/confirm_stop", stage=prompt["stage"],
                                           challenge=prompt["challenge"], answer="STOPPED")
                self.assertTrue(reply["accepted"])
                accepted.append(prompt["stage"])
            if len(accepted) < 3:
                p.clock.callback = report_stop

        self.assertEqual(endpoint.opened, [])
        p.clock.callback = report_stop
        p.run(f"CFS_SUPERVISED_TRIAL OP=REWIND PERMIT={token}")
        self.assertEqual(accepted, ["BASELINE", "START", "FINISH"])
        self.assertFalse(p.webhooks.request("cfs_rewind/stop_prompt")["pending"])
        self.assertEqual(endpoint.opened, ["/dev/fixture-never-opened"])
        self.assertEqual(endpoint.closed, 1)
        self.assertEqual([frame.data for frame in endpoint.frames if frame.function == Command.RETRACT],
                         [b"\x04\x00", b"\x04\x01"])
        self.assertEqual(cutoff, ["armed", "disarmed"])
        status = p.mmu.get_status(p.clock.now())
        self.assertEqual((status["filament"], status["cfs_slot3_trial"]), ("Unloaded", "complete"))
        self.assertFalse(status["cfs_sensor_levels"]["toolhead_runout_pin"])
        self.assertTrue(status["motion_locked"])
        self.assertFalse(status["cfs_serial_open"])

    def test_live_rewind_check_reports_starting_conditions_with_read_frames_only(self):
        p = FixturePrinter(pinned=True, unit_options=(
            "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\n"
            "toolhead_runout_pin: !ToolHead:PC14\n"))
        p.ready()
        pc14 = p.buttons[("!ToolHead:PC14",)]
        pc14(p.clock.now(), True)
        rig = Rig()
        rig.box.uid, rig.box.version = UID, VERSION
        rig.box.connected_mask = 4
        port = MotionPort(rig.box.handle)
        p.mmu.hardware.opener = port.open
        with self.assertRaisesRegex(gcode.CommandError, "takes no parameters"):
            p.run("CFS_REWIND_CHECK MODE=RUN")
        self.assertEqual(port.opened, [])
        p.run("CFS_REWIND_CHECK")
        prefix = "CFS rewind check "
        payload = p.output[-1].partition(prefix)[2]
        self.assertEqual(json.loads(payload), {"pc14_present": True, "inlet_mask": 15, "hub_mask": 4,
                                               "buffer": 0, "wheel": 0., "wheel_span": 0., "slot3_path_present": True,
                                               "permit": "unavailable"})
        self.assertEqual(port.closed, 1)
        self.assertEqual({frame.function for frame in port.frames}, {0xa2, 0x14, 0x08, 0x05, 0x0e})
        status = p.mmu.get_status(p.clock.now())
        self.assertTrue(status["motion_locked"])
        self.assertFalse(status["cfs_serial_open"])
        self.assertEqual(status["cfs_read_state"], "unread")

    def test_normal_happy_hare_commands_use_native_motion_bridge(self):
        p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3), unit_options=(
            "hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\nsafe_y: 285\n"
            "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\n"
            "cut_start_position: 39, 290\ncut_position: 39, 302\npurge_position: 188, 303.5\n"))
        rig = Rig()
        rig.box.uid, rig.box.version = UID, VERSION
        rig.mechanism.safe_to_continue = lambda: True
        status = {"homed_axes": "xyz", "axis_minimum": (-2., -2., -10.), "axis_maximum": (306.5, 306., 300.)}
        position = [100., 75., 4., 0.]
        extrusion = []
        pc14 = p.buttons[("!ToolHead:PC14",)]
        cutter = p.buttons[("ToolHead:PC13",)]
        pc14(p.clock.now(), False)
        cutter(p.clock.now(), False)

        def manual_move(coords, _speed):
            previous_e = position[3]
            for axis, value in enumerate(coords):
                if value is not None:
                    position[axis] = value
            if coords[0] is not None:
                self.assertGreaterEqual(position[2], 40.)
                cutter(p.clock.now(), position[:2] == [39., 302.])
            if position[3] != previous_e:
                extrusion.append(position[3] - previous_e)
                if extrusion[-1] > 0:
                    rig.mechanism.grip_count += 1
                else:
                    pc14(p.clock.now(), False)

        p.objects["toolhead"] = SimpleNamespace(get_status=lambda _: status, get_position=lambda: position,
                                                 manual_move=manual_move, wait_moves=lambda: None,
                                                 get_extruder=lambda: SimpleNamespace(
                                                     get_heater=lambda: SimpleNamespace(can_extrude=True)))
        p.ready()

        def respond(frame):
            if frame.function in (Command.FEED, Command.RETRACT):
                self.assertEqual(position[:3], [188., 303.5, 40.])
            reply = rig.box.handle(frame)
            if frame.function == Command.FEED and frame.data[1] == 5 and rig.box.polls == 3:
                pc14(p.clock.now(), True)
            return reply

        port = MotionPort(respond)
        p.mmu.hardware.opener = port.open
        self.assertEqual(port.opened, [])
        motion = p.mmu._connect_hardware_motion(PROFILE, CALIBRATION, rig.mechanism,
                                                xy_speed=100., z_speed=10., purge=Extrusion(6., 2.))
        rig.mechanism.unit = motion
        self.assertEqual([frame.encode() for frame in port.frames], list(TX[:2]))
        self.assertTrue(p.mmu.get_status(p.clock.now())["motion_locked"])
        with self.assertRaisesRegex(gcode.CommandError, "locked or busy"):
            p.run("MMU_LOAD TOOL=2")
        p.run("MMU_RECOVER LOADED=0")
        p.run("MMU_LOAD TOOL=2 SKIP_PURGE=1")
        self.assertEqual(p.mmu.get_status(p.clock.now())["gate"], 2)
        p.run("MMU_UNLOAD")
        self.assertEqual(p.mmu.get_status(p.clock.now())["filament"], "Unloaded")
        self.assertEqual(extrusion, [2., 1., -1.5])
        p.run("PAUSE")
        status = p.mmu.get_status(p.clock.now())
        self.assertTrue(status["motion_locked"])
        self.assertFalse(status["cfs_serial_open"])
        self.assertEqual(port.closed, 1)

    def test_pc14_only_rewind_follows_stock_stages_and_never_calls_toolhead(self):
        p, rig, backend, transport, opened = self.slot3_fixture()
        with self.assertRaisesRegex(CfsError, "requires qualified PC14-only evidence"):
            p.mmu._offer_slot3_trial("REWIND", backend, deadline=rig.clock.now() + 45)
        cutoff = []
        stop_observations = []
        setup = RewindQualification(lambda: True, lambda: cutoff.append("arm") is None,
                                    lambda: cutoff.append("trip"), lambda: cutoff.append("disarm"),
                                    2., 27., 0., 105.,
                                    confirm_drive_stopped=lambda stage: stop_observations.append(stage) is None)
        backend = replace(backend, profile=replace(PROFILE, motor_timeout=28.), rewind=setup)
        # A level-only cutter is sufficient for the box-only path. The fixture
        # gives neither the cut path nor any toolhead callback to the rewind.
        rig.mechanism.cutter = SimpleNamespace(level=False)
        rig.mechanism.execute = lambda *_: self.fail("Box-only rewind called the toolhead")
        rig.mechanism.motion_idle = lambda: self.fail("Operator witness should provide the stop observation")
        respond = transport.on_frame

        def replay(frame):
            transport.delay = 0.01
            if frame.function == Command.RETRACT:
                self.assertEqual(cutoff, ["arm"])
                if frame.data == b"\x04\x00":
                    self.assertEqual(stop_observations, [None])
                    transport.delay = 0.946
                    rig.box.wheel_position = 5.0
                else:
                    self.assertEqual(frame.data, b"\x04\x01")
                    self.assertEqual(stop_observations, [None, Retract.START])
                    transport.delay = 24.899
                    rig.clock.schedule(0.3, lambda: rig.mechanism.filament.observe(False))
                    rig.box.wheel_position = 100.0
            return respond(frame)

        transport.on_frame = replay
        token = p.mmu._offer_slot3_trial("REWIND", backend, deadline=rig.clock.now() + 45)
        run = f"CFS_SUPERVISED_TRIAL OP=REWIND PERMIT={token}"
        p.run(run)
        with self.assertRaisesRegex(gcode.CommandError, "No unused"):
            p.run(run)
        self.assertEqual(opened, [True])
        self.assertEqual(transport.closed, 1)
        self.assertEqual(cutoff, ["arm", "disarm"])
        self.assertEqual(stop_observations, [None, Retract.START, Retract.FINISH])
        reads = {0xa2, 0x14, Command.FILAMENT_SENSORS, Command.MEASURING_WHEEL}
        self.assertEqual([(frame.function, frame.data) for frame in transport.sent if frame.function not in reads],
                         [(Command.BOX_MODE, b"\x00\x01"), (Command.RETRACT, b"\x04\x00"),
                          (Command.RETRACT, b"\x04\x01")])
        self.assertFalse(rig.mechanism.filament.level)
        self.assertEqual(rig.box.connected_mask, 0)
        state = p.mmu.get_status(0)
        self.assertEqual((state["cfs_slot3_trial"], state["filament"]), ("complete", "Unloaded"))
        self.assertTrue(state["motion_locked"])
        self.assertFalse(state["cfs_serial_open"])

    def test_pc14_only_rewind_stops_on_failed_evidence(self):
        cases = (
            ("unproven", "clear of the extruder", [], []),
            ("cutoff", "did not arm", ["arm"], []),
            ("start_idle", "Independent CFS drive idle", ["arm", "trip"], [0]),
            ("wrong_hub", "expected route", ["arm", "trip"], [0]),
            ("forward", "qualified travel envelope", ["arm", "trip"], [0]),
            ("start_timeout", "timed out", ["arm", "trip"], [0]),
            ("finish_timeout", "timed out", ["arm", "trip"], [0, 1]),
            ("pc14", "PC14 rewind transition", ["arm", "trip"], [0, 1]),
            ("stale_pc14", "PC14 rewind transition", ["arm", "trip"], [0, 1]),
            ("end_idle", "Independent CFS drive idle", ["arm", "trip"], [0, 1]),
            ("operator_start", "Independent CFS drive idle", ["arm", "trip"], [0]),
            ("operator_finish", "Independent CFS drive idle", ["arm", "trip"], [0, 1]),
            ("operator_creep", "stationary band", ["arm", "trip"], [0]),
            ("creep", "stationary band", ["arm", "trip"], [0, 1]),
            ("interlock", "conditions were lost", ["arm", "trip"], [0, 1]),
            ("pause", "cancelled", ["arm", "trip"], [0, 1]),
        )
        for fault, message, expected_cutoff, expected_stages in cases:
            with self.subTest(fault=fault):
                p, rig, backend, transport, opened = self.slot3_fixture()
                cutoff = []
                supervision = SimpleNamespace(active=True)

                def arm():
                    cutoff.append("arm")
                    return fault != "cutoff"

                setup = RewindQualification(lambda: fault != "unproven", arm, lambda: cutoff.append("trip"),
                                            lambda: cutoff.append("disarm"), 1., 1., 0., 105.)
                if fault.startswith("operator_"):
                    missing_stop = {"operator_start": Retract.START, "operator_finish": Retract.FINISH}.get(fault)
                    setup = replace(setup, confirm_drive_stopped=lambda stage: missing_stop is None or stage is not missing_stop)
                backend = replace(backend, rewind=setup, safe_to_continue=lambda: supervision.active)
                rig.mechanism.execute = lambda *_: self.fail("Box-only rewind called the toolhead")
                respond = transport.on_frame

                def inject_fault(frame):
                    response = respond(frame)
                    if frame.function != Command.RETRACT:
                        return response
                    if frame.data == b"\x04\x00":
                        rig.mechanism.motor_idle = fault != "start_idle"
                        rig.box.connected_mask = 0x05 if fault == "wrong_hub" else 0x04
                        rig.box.wheel_position = -1.0 if fault == "forward" else 5.0
                        if fault == "operator_creep":
                            rig.clock.schedule(0.2, lambda: setattr(rig.box, "wheel_position", 6.))
                        return None if fault == "start_timeout" else response
                    if fault == "finish_timeout":
                        return None
                    if fault == "interlock":
                        rig.clock.schedule(0.1, lambda: setattr(supervision, "active", False))
                        return None
                    if fault != "pc14":
                        rig.mechanism.filament.observe(False, eventtime=0 if fault == "stale_pc14" else None)
                    rig.mechanism.motor_idle = fault != "end_idle"
                    rig.box.wheel_position = 100.
                    if fault == "creep":
                        rig.clock.schedule(0.3, lambda: setattr(rig.box, "wheel_position", 101.))
                    if fault == "pause":
                        rig.clock.schedule(0.005, lambda: p.run("PAUSE"))
                    return response

                transport.on_frame = inject_fault
                token = p.mmu._offer_slot3_trial("REWIND", backend, deadline=rig.clock.now() + 15)
                run = f"CFS_SUPERVISED_TRIAL OP=REWIND PERMIT={token}"
                with self.assertRaisesRegex(gcode.CommandError, message):
                    p.run(run)
                self.assertEqual(cutoff, expected_cutoff)
                self.assertEqual(transport.closed, len(opened))
                self.assertEqual([frame.data for frame in transport.sent if frame.function == Command.RETRACT],
                                 [bytes((0x04, stage)) for stage in expected_stages])
                state = p.mmu.get_status(0)
                self.assertEqual(state["filament"], "Unknown")
                self.assertTrue(state["motion_locked"])
                self.assertFalse(state["cfs_serial_open"])

    def test_slot3_recovery_unloads_once_without_enabling_the_normal_dispatcher(self):
        p, rig, backend, transport, opened = self.slot3_fixture()
        with self.assertRaisesRegex(gcode.CommandError, "No unused"):
            p.run("CFS_SUPERVISED_TRIAL OP=UNLOAD PERMIT=unissued")
        offer = p.mmu._offer_slot3_trial
        token = offer("UNLOAD", backend, deadline=rig.clock.now() + 10)
        run = f"CFS_SUPERVISED_TRIAL OP=UNLOAD PERMIT={token}"
        with self.assertRaisesRegex(gcode.CommandError, "does not match"):
            p.run(f"CFS_SUPERVISED_TRIAL OP=CYCLE PERMIT={token}")
        self.assertFalse(opened)

        def during_retract():
            for command in ("MMU_LOAD TOOL=2", "MMU_UNLOAD", "T2", "RESUME"):
                with self.assertRaisesRegex(gcode.CommandError, "motion locked"):
                    p.run(command)
            for command in (run, "CFS_READ MODE=PINNED"):
                with self.assertRaisesRegex(gcode.CommandError, "owns"):
                    p.run(command)

        respond = transport.on_frame

        def check_during_retract(frame):
            if frame.function == Command.RETRACT:
                during_retract()
            return respond(frame)

        transport.on_frame = check_during_retract
        p.run(run)
        with self.assertRaisesRegex(gcode.CommandError, "No unused"):
            p.run(run)
        with self.assertRaisesRegex(CfsError, "cannot be issued again"):
            offer("UNLOAD", backend, deadline=rig.clock.now() + 10)
        self.assertEqual(opened, [True])
        self.assertEqual(transport.closed, 1)
        self.assertFalse(any(frame.function == Command.FEED for frame in transport.sent))
        self.assertEqual([frame.data for frame in transport.sent if frame.function == Command.RETRACT],
                         [b"\x04\x00", b"\x04\x01"])
        self.assertEqual(rig.box.connected_mask, 0)
        self.assertFalse(rig.mechanism.filament.level)
        state = p.mmu.get_status(0)
        self.assertEqual((state["cfs_slot3_trial"], state["filament"]), ("complete", "Unloaded"))
        self.assertTrue(state["motion_locked"])
        self.assertFalse(state["cfs_serial_open"])
        p.send_event("klippy:disconnect")
        fresh, *_ = self.slot3_fixture()
        with self.assertRaisesRegex(gcode.CommandError, "No unused"):
            fresh.run(run)

    def test_slot3_cycle_faults_consume_permit_and_preserve_normal_lock(self):
        for fault, expected in ((None, None), ("finish", "timed out"), ("pause", "cancelled")):
            with self.subTest(fault=fault):
                p, rig, backend, transport, opened = self.slot3_fixture(occupied=False)
                if fault == "finish":
                    rig.faults.omitted_replies.add((Command.RETRACT, b"\x04\x01"))
                if fault == "pause":
                    respond = transport.on_frame

                    def pause_after_start(frame):
                        if frame.function == Command.RETRACT:
                            rig.clock.schedule(0.001, lambda: p.run("PAUSE"))
                        return respond(frame)

                    transport.on_frame = pause_after_start
                token = p.mmu._offer_slot3_trial("CYCLE", backend, deadline=rig.clock.now() + 10)
                run = f"CFS_SUPERVISED_TRIAL OP=CYCLE PERMIT={token}"
                if expected is None:
                    p.run(run)
                else:
                    with self.assertRaisesRegex(gcode.CommandError, expected):
                        p.run(run)
                with self.assertRaisesRegex(gcode.CommandError, "No unused"):
                    p.run(run)
                self.assertEqual(opened, [True])
                self.assertEqual(transport.closed, 1)
                motion_frames = [f for f in transport.sent if f.function in (Command.FEED, Command.RETRACT)]
                self.assertTrue(all(f.data[0] == 0x04 for f in motion_frames))
                self.assertEqual([f.data[1] for f in motion_frames if f.function == Command.FEED], [0, 4, 5, 5, 5, 6])
                self.assertEqual([f.data[1] for f in motion_frames if f.function == Command.RETRACT],
                                 [0] if fault == "pause" else [0, 1])
                if expected is not None:
                    self.assertEqual(transport.sent[-1].function, Command.RETRACT)
                state = p.mmu.get_status(0)
                self.assertEqual(state["filament"], "Unloaded" if expected is None else "Unknown")
                self.assertTrue(state["motion_locked"])
                self.assertFalse(state["cfs_serial_open"])

    def test_slot3_recovery_withholds_motion_on_unverified_start(self):
        for fault, expected in (("expired", "expired"), ("wrong_hub", "slot 3 only"),
                                ("unproven", "independent confirmation"), ("uid", "ID mismatch"),
                                ("cutter", "edge recorder"), ("cold", "conditions were lost")):
            with self.subTest(fault=fault):
                p, rig, backend, transport, opened = self.slot3_fixture()
                now = rig.clock.now()
                if fault == "wrong_hub":
                    rig.box.connected_mask = 0x0c
                elif fault == "unproven":
                    backend = replace(backend, loaded_path_verified=lambda: False)
                elif fault == "uid":
                    rig.box.uid = b"unexpected"
                elif fault == "cutter":
                    rig.mechanism.cutter = SimpleNamespace(level=False)
                elif fault == "cold":
                    backend = replace(backend, safe_to_continue=lambda: False)
                token = p.mmu._offer_slot3_trial("UNLOAD", backend, deadline=now + 10)
                if fault == "expired":
                    rig.clock.sleep(10)
                with self.assertRaisesRegex(gcode.CommandError, expected):
                    p.run(f"CFS_SUPERVISED_TRIAL OP=UNLOAD PERMIT={token}")
                self.assertFalse(any(f.function in (Command.FEED, Command.RETRACT, Command.BOX_MODE)
                                     for f in transport.sent))
                self.assertEqual(transport.closed, len(opened))
                self.assertEqual(p.mmu.get_status(0)["filament"], "Unknown")
                self.assertTrue(p.mmu.get_status(0)["motion_locked"])

    def test_locked_klippy_backend_binds_sensors_and_keeps_serial_closed_until_read(self):
        options = ("hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\n"
                   "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\n")
        with self.assertRaisesRegex(configfile.error, "requires pinned identity"):
            FixturePrinter(unit_options=options)
        p = FixturePrinter(pinned=True, unit_options=options)
        p.ready()
        status = p.mmu.get_status(0)
        self.assertIsInstance(p.mmu.cfs, KlippyHardwareBackend)
        self.assertEqual(status["cfs_hardware_backend"], "klippy")
        self.assertTrue(status["motion_locked"])
        self.assertFalse(status["cfs_serial_open"])
        self.assertEqual(p.endpoint.opened, 0)
        self.assertIsNone(p.mmu.hardware.toolhead_adapter.filament.level)
        p.buttons[("!ToolHead:PC14",)](2., False)
        self.assertFalse(p.mmu.hardware.toolhead_adapter.filament.level)
        with self.assertRaisesRegex(CfsError, "motion locked"):
            p.mmu.hardware.toolhead_adapter.execute(Action.PARK, None, None)
        for command in ("MMU_LOAD TOOL=0", "MMU_UNLOAD", "MMU_RECOVER LOADED=0", "T0"):
            with self.subTest(command=command), self.assertRaisesRegex(gcode.CommandError, "motion locked"):
                p.run(command)
        p.run("CFS_READ MODE=PINNED")
        self.assertEqual(p.endpoint.writes, list(TX))
        self.assertEqual(p.endpoint.closed, 1)
        self.assertTrue(p.mmu.get_status(0)["motion_locked"])
        p.run("RESTART")
        self.assertIsNone(p.mmu.hardware.toolhead_adapter.filament.level)
        self.assertEqual(p.mmu.cfs.state, "stopped")

    def test_locked_backend_reuses_existing_sensor_owners(self):
        options = ("hardware_backend: klippy\nk1_purge_bucket: True\nsafe_z: 40\nsafe_y: 285\n"
                   "toolhead_runout_pin: !ToolHead:PC14\ncutter_pin: ToolHead:PC13\n"
                   "toolhead_sensor: toolhead_sensor\ncutter_button: Cutter\n"
                   "cut_start_position: 39, 290\ncut_position: 39, 302\npurge_position: 188, 303.5\n")
        owners = ("\n[filament_switch_sensor toolhead_sensor]\nswitch_pin: !ToolHead:PC14\n"
                  "[gcode_button Cutter]\npin: ToolHead:PC13\n")
        with self.assertRaisesRegex(configfile.error, "same cutter_pin"):
            FixturePrinter(pinned=True, unit_options=options, extra_config=owners.replace("PC13", "PC15"))
        p = FixturePrinter(pinned=True, unit_options=options, extra_config=owners)
        p.objects["filament_switch_sensor toolhead_sensor"] = SimpleNamespace(
            runout_helper=SimpleNamespace(sensor_enabled=True, min_event_systime=0),
            get_status=lambda _time: {"filament_detected": False},
        )
        p.objects["gcode_button Cutter"] = SimpleNamespace(get_status=lambda _time: {"state": "RELEASED"})
        p.ready()
        self.assertEqual(p.buttons, {})
        unit = p.machine.units[0]
        self.assertEqual(p.mmu.get_status(0)["cfs_sensor_levels"],
                         {"toolhead_runout_pin": False, "cutter_pin": False})
        self.assertNotIn("sensor_levels", p.machine.get_status(0)["unit_0"])
        self.assertEqual((unit.toolhead.safe_y, unit.toolhead.safe_z), (285., 40.))
        self.assertEqual(p.endpoint.opened, 0)

    def test_hardware_actions_use_native_toolhead_coordinates_and_fail_closed(self):
        p = FixturePrinter(unit_options="""toolhead_runout_pin: !ToolHead:PC14
cutter_pin: ToolHead:PC13
k1_purge_bucket: True
safe_y: 285
cut_start_position: 39, 290
cut_position: 39, 302
purge_position: 188, 303.5
""")
        unit = p.machine.units[0]
        calls, position = [], [100., 75., 4., 11.]
        status = {"homed_axes": "xyz", "axis_minimum": (-2, -2, -10), "axis_maximum": (306.5, 306, 300)}
        heater = SimpleNamespace(can_extrude=True)
        allowed = True

        def move(coords, speed):
            for axis, value in enumerate(coords):
                if value is not None:
                    position[axis] = value
            calls.append(tuple(position))
            if coords[0] is not None:
                self.assertGreaterEqual(position[2], 40.)
                p.buttons[("ToolHead:PC13",)](p.clock.now(), position[:2] == [39., 302.])

        extruder = SimpleNamespace(get_heater=lambda: heater)
        toolhead = SimpleNamespace(get_status=lambda _time: status, get_position=lambda: position,
                                   manual_move=move, wait_moves=lambda: None, get_extruder=lambda: extruder)
        adapter = KlippyToolhead(toolhead, ReactorClock(p.clock), unit.toolhead, unit.inputs, permit_motion=lambda: allowed,
                                 xy_speed=100., z_speed=10., purge=Extrusion(6., 2.))
        p.buttons[("ToolHead:PC13",)](p.clock.now(), False)
        heater.can_extrude = False
        with self.assertRaisesRegex(CfsError, "minimum extrusion"):
            adapter.execute(Action.PURGE, None, None)
        self.assertEqual(calls, [])
        heater.can_extrude = True
        adapter.execute(Action.PARK, None, None)
        adapter.execute(Action.CUT_ADVANCE, None, None)
        self.assertTrue(adapter.cutter.level)
        adapter.execute(Action.CUT_WITHDRAW, None, None)
        self.assertFalse(adapter.cutter.level)
        with self.assertRaisesRegex(CfsError, "parking at the purge bucket"):
            adapter.execute(Action.PURGE, None, None)
        adapter.park_for_load(None)
        adapter.execute(Action.PURGE, None, None)
        adapter.execute(Action.RESTORE, None, None)
        self.assertEqual(p.clock.now(), 1.)
        self.assertEqual(calls, [(100., 75., 40., 11.), (39., 75., 40., 11.), (39., 290., 40., 11.),
                                 (39., 302., 40., 11.), (39., 290., 40., 11.), (39., 285., 40., 11.),
                                 (188., 285., 40., 11.), (188., 303.5, 40., 11.), (188., 303.5, 40., 17.),
                                 (188., 285., 40., 17.), (100., 285., 40., 17.), (100., 75., 40., 17.),
                                 (100., 75., 4., 17.)])
        allowed = False
        with self.assertRaisesRegex(CfsError, "motion locked"):
            adapter.execute(Action.RELEASE, Extrusion(-1., 1.), None)
        self.assertEqual(len(calls), 13)

    def test_installed_controller_routes_translation_through_real_gcode(self):
        p = FixturePrinter(pinned=True)
        p.ready()
        rig = Rig()
        motion = p.mmu._attach_motion(rig.unit.driver, rig.mechanism, CALIBRATION)
        rig.mechanism.unit = motion
        motion.reconnect(SimTransport(rig.clock, rig.box.handle))
        with self.assertRaisesRegex(gcode.CommandError, "locked or busy"):
            p.run("T0")
        with self.assertRaisesRegex(gcode.CommandError, "motion backend owns"):
            p.run("CFS_READ MODE=PINNED")
        p.run("MMU_RECOVER LOADED=0")
        p.run("MMU_LOAD TOOL=0 SKIP_PURGE=1 RESTORE=0")
        status = p.mmu.get_status(0)
        self.assertEqual((status["tool"], status["gate"], status["filament"]), (0, 2, "Loaded"))
        self.assertFalse(any(action[0] == "move" and action[1] == Action.PURGE for action in rig.log))
        with self.assertRaisesRegex(gcode.CommandError, "different gate"):
            p.run("MMU_LOAD TOOL=1")
        p.run("MMU_UNLOAD RESTORE=0")
        self.assertEqual(p.mmu.get_status(0)["filament"], "Unloaded")
        p.run("MMU_LOAD SKIP_PURGE=1")
        p.run("T1")
        self.assertEqual(p.mmu.get_status(0)["gate"], 0)
        rig.faults.cutter_trigger = "missing"
        with self.assertRaisesRegex(gcode.CommandError, "full-depth"):
            p.run("MMU_UNLOAD")
        self.assertEqual((p.mmu.get_status(0)["filament"], p.mmu.psm.print_state), ("Unknown", "pause_locked"))
        self.assertTrue(p.mmu.get_status(0)["motion_locked"])
        self.assertTrue(p.pause.is_paused)
        self.assertEqual(p.endpoint.opened, 0)

    def test_k1_max_slot3_load_unload_rehearsal(self):
        for finish_replies in (True, False):
            with self.subTest(finish_replies=finish_replies):
                p = FixturePrinter(pinned=True, ttg_map=(0, 1, 2, 3))
                p.ready()
                rig = Rig()
                motion = p.mmu._attach_motion(rig.unit.driver, rig.mechanism, CALIBRATION)
                rig.mechanism.unit = motion
                transport = SimTransport(rig.clock, rig.box.handle)
                motion.reconnect(transport)
                p.run("MMU_RECOVER LOADED=0")
                rig.log.clear()

                p.run("MMU_LOAD TOOL=2 SKIP_PURGE=1 RESTORE=1")
                state = p.mmu.get_status(0)
                self.assertEqual((state["tool"], state["gate"], state["filament"]), (2, 2, "Loaded"))
                finish = (Command.RETRACT, b"\x04\x01")
                if finish_replies:
                    p.run("MMU_UNLOAD RESTORE=1")
                    self.assertEqual(p.mmu.get_status(0)["filament"], "Unloaded")
                    self.assertFalse(rig.mechanism.filament.level)
                    self.assertEqual(rig.box.connected_mask, 0)
                    self.assertTrue(rig.mechanism.motion_idle())
                else:
                    rig.faults.omitted_replies.add(finish)
                    with self.assertRaisesRegex(gcode.CommandError, "timed out"):
                        p.run("MMU_UNLOAD RESTORE=1")
                    self.assertEqual(rig.log[-1], ("tx", *finish))
                    self.assertEqual(p.mmu.get_status(0)["filament"], "Unknown")
                    self.assertTrue(p.mmu.get_status(0)["motion_locked"])

                requests = [(entry[1], entry[2]) for entry in rig.log if entry[0] == "tx"]
                stages = [(fn, data[0], data[1]) for fn, data in requests if fn in (Command.FEED, Command.RETRACT)]
                self.assertEqual(stages, [(Command.FEED, 0x04, stage) for stage in (0, 4, 5, 5, 5, 6)] +
                                 [(Command.RETRACT, 0x04, 0), (Command.RETRACT, 0x04, 1)])
                actions = [entry[1] for entry in rig.log if entry[0] == "move"]
                self.assertEqual(actions, [Action.PARK, Action.CAPTURE_FIRST, Action.CAPTURE_SECOND, Action.RESTORE,
                                           Action.PARK, Action.CUT_ADVANCE, Action.CUT_WITHDRAW, Action.RELEASE] +
                                 ([Action.RESTORE] if finish_replies else []))

                p.send_event("klippy:disconnect")
                self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                self.assertEqual(p.endpoint.opened, 0)

    def test_layout_uses_configured_pins_and_protects_k1_clearance(self):
        p = FixturePrinter(unit_options="""toolhead_runout_pin: !toolhead:PC14
cutter_pin: toolhead:PC13
bypass_runout_pin: ^PA1
k1_purge_bucket: True
safe_y: 185
cut_start_position: 25, 20
cut_position: 27, 20
purge_position: 3, 200
""")
        self.assertEqual(set(p.buttons), {("!toolhead:PC14",), ("toolhead:PC13",), ("^PA1",)})
        p.buttons[("!toolhead:PC14",)](4.0, True)
        unit = p.machine.units[0]
        self.assertTrue(p.mmu.get_status(0)["cfs_sensor_levels"]["toolhead_runout_pin"])
        self.assertEqual(unit.toolhead.safe_z, 40.0)

        calls = []
        settings = {"homed_axes": "xyz", "axis_minimum": (0, 0, 0), "axis_maximum": (220, 220, 220)}
        position = [40, 40, 5]
        toolhead = SimpleNamespace(get_status=lambda _time: settings, get_position=lambda: position,
                                   manual_move=lambda point, speed: calls.append((point, speed)),
                                   wait_moves=lambda: None)
        unit.toolhead.move_to(toolhead, 0, "purge_position", xy_speed=100, z_speed=10)
        self.assertEqual(calls, [([None, None, 40.0], 10), ([3.0, 40, None], 100), ([3.0, 200.0, None], 100)])
        calls.clear()
        position[2] = 62
        unit.toolhead.move_to(toolhead, 0, "cut_position", xy_speed=100, z_speed=10)
        self.assertEqual(calls, [([27.0, 20.0, None], 100)])
        calls.clear()
        settings["homed_axes"] = "xy"
        with self.assertRaisesRegex(CfsError, "Home X, Y and Z"):
            unit.toolhead.move_to(toolhead, 0, "cut_position", xy_speed=100, z_speed=10)
        settings["homed_axes"] = "xyz"
        settings["axis_maximum"] = (220, 100, 220)
        with self.assertRaisesRegex(CfsError, "axis limits"):
            unit.toolhead.move_to(toolhead, 0, "purge_position", xy_speed=100, z_speed=10)
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(configfile.error, "at least 40 mm"):
            FixturePrinter(unit_options="k1_purge_bucket: True\nsafe_z: 39.9\n")
        with self.assertRaisesRegex(configfile.error, "below safe_z"):
            FixturePrinter(unit_options="toolhead_runout_pin: PC14\nk1_purge_bucket: True\n"
                                        "purge_position: 3, 200, 30\n")

        # Exercise the layout through the same registered load and unload commands.
        rig = Rig()
        position[:] = [40, 40, 5]
        settings["axis_maximum"] = (220, 220, 220)

        def move(point, speed):
            for axis, value in enumerate(point):
                if value is not None:
                    position[axis] = value
            calls.append(tuple(position))
            if point[0] is not None:
                self.assertGreaterEqual(position[2], 40.0)
                rig.mechanism.cutter.observe(tuple(position[:2]) == (27.0, 20.0))

        toolhead.manual_move = move
        p.objects["toolhead"] = toolhead
        p.ready()
        motion = p.mmu._attach_motion(rig.unit.driver, rig.mechanism, CALIBRATION,
                                      xy_speed=100, z_speed=10)
        rig.mechanism.unit = motion
        motion.reconnect(SimTransport(rig.clock, rig.box.handle))
        p.run("MMU_RECOVER LOADED=0")
        p.run("MMU_LOAD TOOL=0 RESTORE=0")
        self.assertEqual(calls, [(40, 40, 40.0), (3.0, 40, 40.0), (3.0, 200.0, 40.0)])
        p.run("MMU_UNLOAD RESTORE=0")
        self.assertEqual(calls[-3:], [(25.0, 20.0, 40.0), (27.0, 20.0, 40.0), (25.0, 20.0, 40.0)])
        self.assertEqual(p.mmu.get_status(0)["filament"], "Unloaded")

    def test_native_boundaries_startup_pause_recovery_and_restart(self):
        p = FixturePrinter()
        p.ready()
        self.assertEqual(p.mmu.get_status(0)["ttg_map"], [2, 0, 3, 1])
        self.assertEqual(p.machine.get_status(0)["unit_0"]["vendor"], "Creality CFS")
        self.assertFalse(hasattr(p.machine.units[0], "drive"))
        self.assertFalse(hasattr(p.machine.units[0], "selector"))
        self.assertEqual(p.mmu.get_status(0)["filament"], "Unknown")
        self.assertFalse(p.mmu.get_status(0)["cfs_serial_open"])
        self.assertEqual(p.endpoint.opened, 0)
        for command in ("MMU_CHANGE_TOOL TOOL=0", "MMU_CHANGE_TOOL GATE=0", "T1", "MMU_LOAD",
                        "MMU_UNLOAD", "MMU_RECOVER", "MMU_SYNC_GEAR_MOTOR", "MMU_CALIBRATE_GATE",
                        "MMU_PRELOAD", "MMU_PRINT_START", "RESUME", "M24", "CLEAR_PAUSE",
                        "SDCARD_PRINT_FILE FILENAME=sample.gcode"):
            with self.subTest(command=command), self.assertRaisesRegex(gcode.CommandError, "motion locked"):
                p.run(command)
        p.vsd.current_file = "printing"
        with self.assertRaisesRegex(gcode.CommandError, "Cancel the virtual SD job"):
            p.run("CFS_READ MODE=DISCOVER")
        p.webhooks.endpoints["pause_resume/pause"](None)
        self.assertEqual(p.vsd.calls, ["pause"])
        self.assertTrue(p.pause.is_paused)
        self.assertEqual(p.mmu.get_status(0)["print_state"], "pause_locked")
        with self.assertRaisesRegex(gcode.CommandError, "motion locked"):
            p.webhooks.endpoints["pause_resume/resume"](None)
        p.webhooks.endpoints["pause_resume/cancel"](None)
        self.assertEqual(p.vsd.calls, ["pause", "cancel"])
        self.assertEqual(p.mmu.get_status(0)["print_state"], "cancelled")
        self.assertEqual(p.endpoint.opened, 0)
        p.run("MMU_STATUS")
        p.run("CFS_READ MODE=DISCOVER")
        self.assertIn("identity=discovered", p.output[-1])
        self.assertIn("connection_mask=0x05; serial closed; motion locked", p.output[-1])
        self.assertEqual(p.endpoint.writes, list(TX))
        p.run("RESTART")
        self.assertEqual((p.exit_requested, p.mmu.cfs.state), ("restart", "stopped"))
        with self.assertRaisesRegex(gcode.CommandError, "already attempted or shut down"):
            p.run("CFS_READ MODE=DISCOVER")
        p.send_event("klippy:shutdown")
        p.send_event("klippy:disconnect")
        self.assertEqual(p.endpoint.closed, 1)

        restarted = FixturePrinter(pinned=True)
        restarted.ready()
        status = restarted.mmu.get_status(0)
        self.assertEqual((status["filament"], status["cfs_read_state"]), ("Unknown", "unread"))
        self.assertTrue(status["motion_locked"])
        with self.assertRaisesRegex(gcode.CommandError, "requires MODE=PINNED"):
            restarted.run("CFS_READ MODE=DISCOVER")
        self.assertEqual(restarted.endpoint.opened, 0)
        restarted.run("CFS_READ MODE=PINNED")
        self.assertIn("identity=matched", restarted.output[-1])
        with self.assertRaisesRegex(gcode.CommandError, "motion locked"):
            restarted.run("MMU_RECOVER")
        self.assertEqual(restarted.endpoint.writes, list(TX))

    def test_failed_read_state_only_then_restart_is_closed_and_locked(self):
        p = FixturePrinter()
        p.ready()
        p.endpoint.replies = (REPLIES[0] * 2,)
        # Deliver the duplicate together, including its extra bytes.
        with self.assertRaisesRegex(gcode.CommandError, "extra bytes"):
            p.run("CFS_READ MODE=DISCOVER")
        for command in ("MMU_RECOVER", "RESUME", "MMU_UNLOAD", "T0"):
            with self.assertRaisesRegex(gcode.CommandError, "motion locked"):
                p.run(command)
        with self.assertRaisesRegex(gcode.CommandError, "already attempted"):
            p.run("CFS_READ MODE=DISCOVER")
        state = p.mmu.get_status(0)
        self.assertEqual((state["cfs_read_state"], state["print_state"]), ("failed", "pause_locked"))
        self.assertIn("extra bytes", state["reason_for_pause"])
        self.assertEqual((p.endpoint.writes, p.endpoint.closed), ([TX[0]], 1))
        p.send_event("klippy:disconnect")
        restarted = FixturePrinter()
        restarted.ready()
        self.assertEqual(restarted.endpoint.opened, 0)
        self.assertEqual(restarted.mmu.get_status(0)["filament"], "Unknown")
        self.assertTrue(restarted.mmu.get_status(0)["motion_locked"])

    def test_conflicting_configs_rejected(self):
        for name in ("AFC", "AFC_CFS wired", "creality_cfs", "gcode_macro PAUSE", "gcode_macro T0"):
            with self.subTest(name=name), self.assertRaisesRegex(configfile.error, "Disable"):
                FixturePrinter(extra_config=f"\n[{name}]\n")

    def test_fluidd_cancel_macro_order_and_legacy_configs(self):
        for order in ("before", "after", None):
            with self.subTest(order=order):
                p = FixturePrinter(cancel_macro=order)
                p.ready()
                if order:
                    # Even a subsequent template reload must not redirect cancel.
                    p.objects[CANCEL_SECTION].template.reload("gcode", "G1 X99")
                commands = ["CANCEL_PRINT", None] + (["_CFS_CANCEL_PRINT"] if order else [])
                for command in commands:
                    p.vsd.current_file = "printing"
                    p.run("PAUSE")
                    if command:
                        p.run(command)
                    else:
                        p.webhooks.endpoints["pause_resume/cancel"](None)
                    self.assertFalse(p.pause.is_paused)
                    self.assertEqual(p.mmu.get_status(0)["print_state"], "cancelled")
                    self.assertTrue(p.mmu.get_status(0)["motion_locked"])
                self.assertEqual(p.vsd.calls, ["pause", "cancel"] * len(commands))
                self.assertEqual(p.endpoint.opened, 0)

    def test_fluidd_rejects_other_cancel_macros(self):
        for alias, body in (("CANCEL_PRINT_BASE", "_CFS_CANCEL_PRINT"),
                            ("_CFS_CANCEL_PRINT", "_CFS_CANCEL_PRINT\n    G1 Y300"),
                            ("_CFS_CANCEL_PRINT", "_CFS_CANCEL_PRINT {rawparams}"),
                            ("_CFS_CANCEL_PRINT", "RESTORE_GCODE_STATE NAME=PAUSE_STATE MOVE=1")):
            with self.subTest(body=body), self.assertRaisesRegex(configfile.error, "CANCEL_PRINT"):
                FixturePrinter(cancel_macro="after", extra_config=(
                    f"[{CANCEL_SECTION}]\nrename_existing: {alias}\ngcode:\n    {body}\n"))
        with self.assertRaisesRegex(configfile.error, "_CFS_CANCEL_PRINT"):
            FixturePrinter(extra_config="[gcode_macro _CFS_CANCEL_PRINT]\ngcode: G1 X99\n")

    @unittest.skipUnless(os.environ.get("CFS_KALICO_DICTIONARY"), "Set CFS_KALICO_DICTIONARY for full Klippy startup")
    def test_full_klippy_starts_with_dummy_mcu_and_no_cfs_device(self):
        self._full_klippy(False)

    @unittest.skipUnless(os.environ.get("CFS_KALICO_DICTIONARY"), "Set CFS_KALICO_DICTIONARY for full Klippy startup")
    def test_full_klippy_native_mmu_and_persistent_map(self):
        self._full_klippy(True)

    @unittest.skipUnless(os.environ.get("CFS_KALICO_DICTIONARY"), "Set CFS_KALICO_DICTIONARY for full Klippy startup")
    def test_full_klippy_native_gates_closed_until_recovery(self):
        self._full_klippy(True, native=True)

    @unittest.skipUnless(os.environ.get("CFS_KALICO_DICTIONARY"), "Set CFS_KALICO_DICTIONARY for full Klippy startup")
    def test_full_klippy_sd_flowguard_startup(self):
        self._full_klippy(True, native=True, monitor=True)

    def _full_klippy(self, panel, native=False, monitor=False):
        header = """[mcu]
serial: /dev/null

[printer]
kinematics: none
max_velocity: 100
max_accel: 300

[pause_resume]
"""
        files = {p.name: p.read_text(encoding="utf-8") for p in EXAMPLE.parent.glob("mmu*.cfg")}
        hardware = files["mmu_hardware_cfs.cfg"].replace(
            "REPLACE_WITH_CONFIRMED_LINUX_DEVICE_PATH", "/dev/nonexistent-cfs-offline-fixture"
        )
        script = ""
        if panel:
            header += "\n[respond]\n"
            hardware = hardware.replace("identity_mode: discover", "identity_mode: pinned")
            hardware += (f"expected_uid_hex: {UID.hex()}\nexpected_version_serial_hex: {VERSION.hex()}\n"
                         "hardware_backend: klippy\n")
            files["mmu_macro_vars.cfg"] += "safe_z: 40\n"
            if native:
                hardware += "toolhead_runout_pin: !gpio1\ncutter_pin: gpio2\n"
                files["mmu_macro_vars.cfg"] += (
                    "k1_purge_bucket: True\nsafe_y: 285\ncut_start_position: 39, 290\n"
                    "cut_position: 39, 302\npurge_position: 188, 303.5\n"
                    "service_min: 0, 0, 40\nservice_max: 306, 306, 300\n")
                files["mmu_parameters_cfs.cfg"] += "native_gates: 2\n"
            script = ('MMU_SLICER_TOOL_MAP SKIP_AUTOMAP=0\nMMU_TTG_MAP MAP="0,2,2,3" QUIET=1\n'
                      'MMU_ENDLESS_SPOOL GROUPS="0,0,1,1" QUIET=1\nMMU__SELECT_TOOL TOOL=2\n'
                      'MMU_HELP CMD=MMU_CHECK_GATE\nMMU__STATUS\nMMU_ENCODER\nMMU_STATS SHOWCOUNTS=1\n')
        with TemporaryDirectory(prefix="cfs-full-klippy-") as temporary:
            root = Path(temporary)
            config, commands = root / "printer.cfg", root / "commands.gcode"
            if monitor:
                files["mmu_parameters_cfs.cfg"] += "flowguard_print: True\nenvironment_sensor: CFS\n"
                header += f"\n[virtual_sdcard]\npath: {root}\n"
            files["mmu_hardware_cfs.cfg"] = hardware
            folder = root / "mmu/cfs"
            folder.mkdir(parents=True)
            for name, text in files.items():
                (folder / name).write_text(text, encoding="utf-8")
            config.write_text(header + "\n[include mmu/cfs/mmu.cfg]\n", encoding="utf-8")
            commands.write_text(script + "MMU_STATUS\nPAUSE\nMMU_STATUS\nCANCEL_PRINT\nMMU_STATUS\n", encoding="utf-8")
            result = subprocess.run([
                sys.executable, "-m", "klippy", str(config),
                "-d", os.environ["CFS_KALICO_DICTIONARY"],
                "-i", str(commands), "-o", str(root / "mcu-output.bin"),
            ], capture_output=True, text=True, timeout=20)
            log = result.stderr + result.stdout
            self.assertEqual(result.returncode, 0, log)
            self.assertIn("link=unread; print_state=ready", log)
            self.assertIn("link=unread; print_state=pause_locked", log)
            self.assertIn("link=unread; print_state=cancelled", log)
            if panel:
                self.assertNotIn("action:prompt_begin", log)
                self.assertIn("MMU_CHECK_GATE [GATE=n", log)
                self.assertIn("No fresh encoder reading", log)
                self.assertIn("map_saves=1", log)
                self.assertIn("tool_to_gate_map=[0, 2, 2, 3]", log)
                self.assertEqual(json.loads((root / "cfs-tool-map.json").read_text())["groups"], [0, 0, 1, 1])
            self.assertNotIn("Shutdown", log)

    def test_linux_pyserial_and_real_reactor_against_pty(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, slave)
        self.addCleanup(os.close, master)
        result = []
        wire = bytearray()
        errors = []

        def box():
            try:
                for request, reply in zip(TX, REPLIES):
                    incoming = bytearray()
                    while len(incoming) < len(request):
                        ready, _, _ = select.select([master], [], [], 3.0)
                        if not ready:
                            raise AssertionError("Read-only handshake stopped before expected request")
                        incoming.extend(os.read(master, 64))
                    wire.extend(incoming)
                    if incoming != request:
                        raise AssertionError(f"Unexpected bytes {incoming.hex()}")
                    active = termios.tcgetattr(slave)
                    assert active[4:6] == [termios.B230400, termios.B230400]
                    os.write(master, reply[:2])
                    time.sleep(0.015)
                    os.write(master, reply[2:])
            except Exception as error:
                errors.append(error)

        loop = reactor.Reactor()
        self.addCleanup(loop.finalize)
        client = ReadFirstCfs(None, ReactorClock(loop), os.ttyname(slave))

        def exercise(eventtime):
            try:
                result.append(client.run("DISCOVER"))
            except Exception as error:
                errors.append(error)
            finally:
                loop.end()

        worker = Thread(target=box, daemon=True)
        worker.start()
        loop.register_callback(exercise)
        loop.run()
        worker.join(timeout=4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(wire, b"".join(TX))
        self.assertFalse(select.select([master], [], [], 0)[0], "Extra request after final reply")
        self.assertEqual(result[0].connection_mask, 5)
        self.assertIsNone(client.transport)


if __name__ == "__main__":
    unittest.main()
