# SPDX-License-Identifier: GPL-3.0-only
"""Optional offline KlipperScreen-Happy-Hare-Edition command contract.

Set CFS_KLIPPERSCREEN_SOURCE to the root of moggieuk/KlipperScreen-Happy-Hare-Edition
at 77e076c8a2bd669199a678887a2f6ec5368b8abf. No Gtk, Moonraker or printer required.
"""

import ast
from collections import defaultdict
from functools import lru_cache
import hashlib
import logging
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SOURCE = os.environ.get("CFS_KLIPPERSCREEN_SOURCE")
# SHA-256 of the upstream files with LF endings, also accepting Windows checkouts.
HASHES = {
    "panels/mmu_main.py": "289956815cc10ee6cebdb9b024e01edcb7ecad849ad2ca817cf2e822470a68a7",
    "panels/mmu_manage.py": "98077a70be77f62047553df22efed0e05dfec99de0388050d421c7cba7e501b2",
    "panels/mmu_filaments.py": "b937db90b301d1ac448068543f3357e258b1ee6b88494e077cc9d991b7a32175",
    "panels/mmu_toolmap.py": "b150324001b4298104f7f61fb90581ed290e7939f04997fef9fbd89071aff8f5",
    "panels/mmu_recover.py": "f25a4a2a0a2cffa42f669d3ffda91cf8d000c2db87bf772377a45140add1fc4e",
    "ks_includes/MoonrakerApi.py": "a4ef01c0d57f615f7825162b0f4e477c071c0b9e73394c331c5146f7bff1a93a",
    "ks_includes/notification_handler.py": "2b15a72003e8c2730f4e12a1815c5b487f986a437aeba5bd3efb42394ef67025",
    "ks_includes/widgets/prompts.py": "06749458970b8964d58d07e83dd89e940b1fabb83954bad0ac481673659cf3ce",
    "screen.py": "81d1ef45568d0f5af97d3a85c6f273e21d8c6308ea1d97c4fe1d46dd38103965",
}


@lru_cache(maxsize=None)
def _source(filename):
    raw = (Path(SOURCE) / filename).read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != HASHES[filename]:
        raise AssertionError(f"Expected the pinned KlipperScreen 77e076c source for {filename}")
    return ast.parse(raw, filename)


@unittest.skipUnless(SOURCE, "Set CFS_KLIPPERSCREEN_SOURCE to the pinned touchscreen checkout")
class TouchscreenTests(unittest.TestCase):
    def handlers(self, filename, name, methods):
        # Compile only verified, named handlers. Never import the application,
        # its Gtk modules or websocket implementation.
        cls = next(c for c in _source(filename).body if isinstance(c, ast.ClassDef) and c.name == name)
        selected = [f for f in cls.body if isinstance(f, ast.FunctionDef) and f.name in methods.split()]
        self.assertCountEqual([f.name for f in selected], methods.split())
        namespace = {}
        exec(compile(ast.Module(body=selected, type_ignores=[]), filename, "exec"), self.env, namespace)
        return type(name, (), namespace)

    def setUp(self):
        self.gtk = Mock(Button=Mock)
        self.env = dict(Gtk=self.gtk, Pango=Mock(), re=re, logging=logging, _=str,
                        TOOL_GATE_BYPASS=-2, GATE_EMPTY=0)
        self.scripts = []

        def send(method, params, *args):
            self.assertEqual(method, "printer.gcode.script")
            self.assertEqual(set(params), {"script"})
            self.scripts.append(params["script"])

        ws = SimpleNamespace(send_method=send)
        api = self.handlers("ks_includes/MoonrakerApi.py", "MoonrakerApi", "__init__ gcode_script")
        ws.api = api(ws)
        self.mmu = dict(enabled=True, action="Idle", is_homed=True, sync_drive=False,
                        gate=2, tool=2, filament="Unloaded", gate_status=[1]*4,
                        ttg_map=[0, 1, 2, 3], endless_spool_groups=[0, 0, 2, 2], endless_spool=False)
        printer = SimpleNamespace(state="ready", get_stat={"mmu": self.mmu}.__getitem__)
        self.screen = self.handlers("screen.py", "KlipperScreen",
            "_send_action _confirm_send_action _confirm_send_action_response process_action")()
        self.screen.__dict__.update(_ws=ws, gtk=Mock(), printer=printer, env=Mock(), windowed=False,
            screensaver=Mock(), confirm=None, prompt=None, remove_keyboard=Mock(), set_focus=Mock())

    def panel(self, file, methods):
        panel = self.handlers(f"panels/mmu_{file}.py", "Panel", methods)()
        panel.__dict__.update(_screen=self.screen, _printer=self.screen.printer, _gtk=self.screen.gtk,
                              labels=defaultdict(Mock), ui_sel_tool=2, ui_sel_gate=2, num_gates=4)
        return panel

    def respond(self, response):
        _, _, _, callback, *args = self.screen.gtk.Dialog.call_args.args
        callback(self.screen.gtk.Dialog.return_value, response, *args)

    def test_gate_menu_selection_and_selected_gate_actions(self):
        main = self.panel("main", "select_check_gates select_pending_gate select_tool")
        main.get_mmu_unit = lambda gate: None
        main.update_tool_buttons = Mock()
        main.select_check_gates(None)
        self.respond(self.gtk.ResponseType.OK)
        main.select_pending_gate()
        main.select_tool(None)
        tray = self.handlers("panels/mmu_main.py", "MmuSpoolTray",
                             "_handle_gate_action _update_popover_button_sensitivity")()
        tray._panel, tray._printer, tray._close_gate_popover = main, main._printer, Mock()
        self.mmu.update(is_homed=False)  # External unit has no Happy Hare selector to home.
        for action in ("select", "check"):
            tray._handle_gate_action(2, action)
        for state in ("Unknown", "Unloaded", "Loaded"):
            self.mmu.update(filament=state)
            for gate in (1, 2):
                tray._update_popover_button_sensitivity(gate)
                for action, required in (("load", "Unloaded"), ("unload", "Loaded")):
                    sensitive = main.labels["menu_" + action].set_sensitive.call_args.args[0]
                    self.assertIs(sensitive, gate == 2 and state == required)
                    if sensitive:
                        tray._handle_gate_action(gate, action)
        self.assertEqual(self.scripts, ["MMU_CHECK_GATE ALL=1 QUIET=1", "MMU_SELECT TOOL=2 QUIET=1",
            "MMU_CHANGE_TOOL TOOL=2 QUIET=1", "MMU_SELECT GATE=2 QUIET=1", "MMU_CHECK_GATE GATE=2",
            "MMU_LOAD", "MMU_UNLOAD"])

    def test_manage_controls_and_load_unload(self):
        manage = self.panel("manage", "select_gatebutton select_checkgate select_load select_unload_eject "
                            "update_active_buttons update_gate_buttons")
        states = next(n for n in ast.walk(_source("panels/mmu_manage.py")) if isinstance(n, ast.Assign)
                      and getattr(n.targets[0], "attr", None) == "btn_states")
        manage.btn_states = ast.literal_eval(states.value)
        manage.min_gate = 0
        manage.get_selector_type = lambda: "VirtualSelector"
        for action, homed, enabled in (("Busy", True, False), ("Idle", False, False), ("Idle", True, True)):
            self.mmu.update(action=action, is_homed=homed)
            manage.update_active_buttons()
            manage.labels["load"].set_sensitive.assert_called_with(enabled)
        manage.select_gatebutton(None)
        manage.select_checkgate(None)
        manage.select_load(None)
        self.mmu.update(filament="Loaded")
        manage.update_active_buttons()
        manage.labels["unload"].set_sensitive.assert_called_with(True)
        manage.select_unload_eject(None)
        self.assertEqual(self.scripts, ["MMU_SELECT GATE=2", "MMU_CHECK_GATE GATE=2 QUIET=1",
                                       "MMU_LOAD", "MMU_UNLOAD"])

    def test_filament_and_tool_map_save_cancel_reset(self):
        edit = self.panel("filaments", "select_save")
        edit.ui_gate_color, edit.ui_gate_material = "ffa500", "PETG"
        edit.ui_gate_status, edit.ui_gate_spool_id = 1, -1
        edit.select_save(None)
        mapping = self.panel("toolmap", "activate selected_gate selected_group select_es_toggle "
                             "select_reset_save reset_save_confirm")
        mapping.update_all, mapping.update_es_group = Mock(), Mock()
        mapping.activate()
        mapping.ui_ttg_map[1] = 2
        mapping.select_reset_save(None, "save")
        self.respond(self.gtk.ResponseType.CANCEL)
        self.assertEqual(len(self.scripts), 1)
        mapping.select_reset_save(None, "save")
        self.respond(self.gtk.ResponseType.APPLY)
        mapping.labels["endless_spool"].get_active.return_value = False
        mapping.select_es_toggle(None)
        for action in ("save", "reset"):
            mapping.select_reset_save(None, action)
            self.respond(self.gtk.ResponseType.APPLY)
        self.assertEqual(self.scripts, [
            "MMU_GATE_MAP GATE=2 COLOR=ffa500 MATERIAL=PETG AVAILABLE=1 SPOOLID=-1 QUIET=1",
            "MMU_TTG_MAP MAP=0,2,2,3 QUIET=1", "MMU_ENDLESS_SPOOL GROUPS=0,0,2,2 QUIET=1 ENABLE=False",
            "MMU_TTG_MAP MAP=0,2,2,3 QUIET=1", "MMU_ENDLESS_SPOOL GROUPS=0,0,2,2 QUIET=1 ENABLE=0",
            "MMU_TTG_MAP RESET=1 QUIET=1", "MMU_ENDLESS_SPOOL RESET=1 QUIET=1"])

    def test_auto_and_confirmed_manual_recovery(self):
        recover = self.panel("recover", "get_possible_gates select_manual select_auto select_reset")
        recover.select_auto(None)
        for recover.ui_sel_loaded in (1, 0):
            recover.select_manual(None)
            self.respond(self.gtk.ResponseType.OK)
        recover.select_reset(None)
        self.respond(self.gtk.ResponseType.OK)
        self.assertEqual(self.scripts, ["MMU_RECOVER", "MMU_RECOVER TOOL=2 GATE=2 LOADED=1",
                                       "MMU_RECOVER TOOL=2 GATE=2 LOADED=0", "MMU_RESET"])

    def prompt_handler(self):
        self.env["Prompt"] = self.handlers("ks_includes/widgets/prompts.py", "Prompt",
            "__init__ decode set_button set_footer_button show _key_press_event close response end")
        handler = self.handlers("ks_includes/notification_handler.py", "NotificationHandler", "_gcode_response")()
        handler._screen = self.screen
        return handler._gcode_response

    def test_grouped_read_button_from_cfs_panel(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
            from klippy.extras.cfs_happy_hare import fluidd_panel
        receive = self.prompt_handler()
        self.screen.enable_widget = Mock()
        groups = []

        def flow_box(**kwargs):
            children = []
            groups.append(children)
            return Mock(add=children.append, get_children=lambda: children)

        self.gtk.FlowBox.side_effect = flow_box
        self.screen.gtk.Button.side_effect = lambda *a, **kw: Mock(label=kw.get("label"))
        panel = Mock(target=2, other_dialog=False)
        panel.begin.side_effect = lambda title: receive("// action:prompt_begin " + title)
        panel.host._slot3_trial.state = "unavailable"
        panel.host.ttg_map = self.mmu["ttg_map"]
        panel.host.gate_maps.gate_material = ["", "", "PETG", ""]
        panel.host.gate_maps.gate_temperature = [0, 0, 260, 0]
        panel.host.gcode.respond_info.side_effect = lambda line: receive("// " + line)
        panel._route.return_value = "Slot 3"
        panel.describe.return_value = "All inlets occupied"
        panel.status.return_value = self.mmu
        fluidd_panel.show(panel, None, "HOME")
        self.assertEqual([[b.label for b in row] for row in groups], [
            ["Slot 1 in", "Slot 2 in", "Slot 3 in", "Slot 4 in"], ["Read gates", "Tool map", "Stats"]])
        self.assertEqual(self.scripts, [])
        read = groups[1][0]
        event, callback, *args = read.connect.call_args.args
        self.assertEqual(event, "clicked")
        callback(read, *args)
        self.assertEqual(self.scripts, ["CFS_PANEL VIEW=CHECK"])

    def test_action_prompt_footer_clicks_and_dismissal(self):
        receive = self.prompt_handler()
        for verb in ("LOAD", "UNLOAD"):
            for choice in ("CANCEL", verb, "close"):
                challenge = "a" * 32
                for line in (f"begin {verb.title()} slot 3 only?", "text Stay at both stops.",
                             f"footer_button Cancel|CFS_FLUIDD_CONFIRM ACTION=CANCEL ID={challenge}|secondary",
                             f"footer_button {verb.title()} slot 3|CFS_FLUIDD_CONFIRM ACTION={verb} ID={challenge}|warning",
                             "show"):
                    self.assertTrue(receive("// action:prompt_" + line))
                self.assertEqual(self.scripts, [])
                if choice == "close":
                    self.screen.prompt.close()
                    self.assertEqual(self.scripts, ['RESPOND type="command" msg="action:prompt_end"'])
                else:
                    buttons = self.screen.gtk.Dialog.call_args.args[1]
                    self.assertEqual([b["name"] for b in buttons], ["Cancel", verb.title() + " slot 3"])
                    self.respond(buttons[0 if choice == "CANCEL" else 1]["response"])
                    self.assertEqual(self.scripts, [f"CFS_FLUIDD_CONFIRM ACTION={choice} ID={challenge}"])
                self.scripts.clear()
                receive("// action:prompt_end")
                self.assertIsNone(self.screen.prompt)


if __name__ == "__main__":
    unittest.main()
