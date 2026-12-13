# SPDX-License-Identifier: GPL-3.0-only
"""Pinned real virtual SD, G-code, print statistics and greenlet timers.

The clock advances in select(). Step history, heater and the stock CFS are
simulated. No MCU, printer, external volume or network is used.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from klippy import reactor
from klippy.extras import print_stats, virtual_sdcard
from klippy.extras.cfs_happy_hare.driver import Command


class PrintCases:
    def _sd_objects(self):
        p, move = self.p, self.coords
        move.extrude_factor, move.speed_factor = 1., 1./60.
        move.absolute_extrude = move.absolute_coord = True
        move.homing_position = [0.] * 4
        move.axis_map = dict(X=0, Y=1, Z=2, E=3)
        move.Coord, move.speed = p.gcode.Coord, 1.
        move.move_with_transform = self._queue_sd
        del move.get_status
        reg = p.gcode.register_command
        for name in ("G1", "M24", "SDCARD_PRINT_FILE"):
            reg(name, None)
        for code in ("G0", "G1", "G90", "M83", "M82", "G91", "G92"):
            reg(code, getattr(move, "cmd_G1" if code == "G0" else "cmd_"+code))
        reg("M400", lambda gcmd: self._wait_sd())
        cfg = p.mmu.config.getsection("virtual_sdcard")
        with patch.object(p, "load_object", side_effect=lambda cfg, key: p.objects[key]):
            p.objects["print_stats"] = print_stats.PrintStats(cfg)
            p.objects["virtual_sdcard"] = p.vsd = virtual_sdcard.VirtualSD(cfg)
        p.objects["heaters"] = SimpleNamespace(turn_off_all_heaters=lambda: self.temperature(0.))
        p.objects["mcu"] = SimpleNamespace(estimated_print_time=lambda t: t+10.)
        ext = p.objects["extruder"]
        ext.get_trapq = lambda: ext
        ext.extruder_stepper = SimpleNamespace(stepper=SimpleNamespace(get_trapq=ext.get_trapq))
        ext.find_past_position = lambda t: self._sd_history(t-10.)

    def _queue_sd(self, point, speed):
        self.queued.append((self.p.clock.time, tuple(point)))
        self.pending = point[3]
        self.end_move = self.p.clock.time + .45

    def _wait_sd(self):
        if self.p.clock.time < self.end_move:
            self.p.clock.pause(self.end_move)

    def _sd_history(self, t):
        return self.pending if t >= self.end_move - 1e-6 else self.pending - 1.

    def _prepare_sd(self, fault="", *, length=50, air=False):
        folder = TemporaryDirectory(prefix="cfs-sd-")
        self.addCleanup(folder.cleanup)
        self.jobfile = Path(folder.name) / "sample.gcode"
        self.jobfile.write_bytes(("G90\r\nM83\r\n" + "G1 X180 Y200 E1 F120\r\nM400\r\n"*length).encode())
        self.setup_printer(sd_root=folder.name, air=air)
        self.loaded()
        self.queued = []
        self.pending = self.base_e = self.pos[3]
        self.end_move = 0.
        self.hot.update(temperature=260., target=260.)
        self.start_wheel = self.box.wheel_position
        self.inherited = self.p.mmu.native.print_source[1]
        self.assertGreater(self.inherited, 0.)
        self.mode_writes, self.snapshots, self.started = [], [], False
        self.sd_fault = fault
        self.port.respond = self._sd_reply
        if fault == "history":
            self.p.objects["extruder"].find_past_position = lambda stamp: self.base_e
        self.p.objects["toolhead"].check_busy = lambda now: (self.end_move, now, True)
        self.command = "SDCARD_PRINT_FILE FILENAME=sample.gcode"
        self.serial_before = len(self.port.opened)

    def _sd_reply(self, frame):
        box, fault, job = self.box, self.sd_fault, self.p.mmu.print_job
        if frame.function == Command.BOX_MODE:
            self.mode_writes.append(tuple(frame.data))
            self.started = True
        if box.print_enabled:
            e = self._sd_history(self.p.clock.time) - self.base_e
            count, rem = divmod(e+self.inherited, 27.)
            if fault == "starved" and count:
                box.buffer_state = 2
            else:
                box.wheel_position = self.start_wheel - count*27.
                box.buffer_state = int(count > 0 and rem < 3.)
            if frame.function == Command.BOX_STATE and job:
                self.snapshots.append(self.status())
                if e >= 4:
                    if fault == "route":
                        box.connected_mask = 1
                    if fault == "switch":
                        self.pc14(False)
                        self.pc14(True)
                    if fault == "heat":
                        self.hot["target"] = 0.
                    if fault == "lost":
                        return None
                    if fault == "lag":
                        self.p.clock.time += .4
                    if fault == "queue":
                        self.p.objects["extruder"].extruder_stepper = None
        reply = box.handle(frame)
        if frame.function == Command.BOX_MODE:
            if fault == ("lost_print" if box.print_enabled else "lost_idle"):
                return None
            if not box.print_enabled and fault == "drift":
                box.wheel_position -= 4.
        return reply

    def _run_sd(self, *, event=None):
        p, clock = self.p, self.p.clock
        loop = reactor.SelectReactor()
        loop.write_fds = loop._write_fds  # typo in pinned SelectReactor
        loop.monotonic = clock.now
        for key in ("update_timer", "register_timer", "unregister_timer", "pause", "NEVER", "NOW"):
            setattr(clock, key, getattr(loop, key))
        p.gcode.mutex = loop.mutex()
        start = clock.time
        errors = []

        def wait(readers, writers, exceptions, timeout):
            clock.time += max(.0001, timeout)
            if clock.time - start > 140:
                raise AssertionError("SD worker or timer failed to terminate")
            return [], [], []

        def launch(t):
            try:
                p.gcode.run_script(self.command)
                self.old_job = p.mmu.print_job
                self.jobfile.write_bytes(b"G28\n")  # immutable snapshot
            except Exception as error:
                errors.append(error)

        def poll(t):
            if p.mmu.print_job is None and not p.vsd.is_active():
                loop.end()
                return loop.NEVER
            if event and len(self.queued) >= 3 and not fired:
                fired.append(True)
                try:
                    event()
                except Exception as error:
                    errors.append(error)
            return t+.02

        fired = []
        loop.register_callback(launch)
        loop.register_timer(poll, loop.NOW)
        try:
            with patch.object(reactor.select, "select", side_effect=wait):
                loop.run()
        finally:
            loop.finalize()
        self.assertIsNone(p.mmu.print_job)
        self.assertEqual(self.serial_before+1, len(self.port.opened), errors)
        self.assertEqual(self.port.closed, len(self.port.opened))
        self.assertFalse(self.status()["cfs_serial_open"])
        self.assertEqual(self.hot["target"], 0.)
        self.assertFalse(self.status()["flowguard"]["active"])
        if self.sd_fault == "lost_print":
            self.assertTrue(errors)
        else:
            self.assertEqual(errors, [])
        return self.status()["cfs_print"]

    def test_sd_flowguard_real_worker_purge_handoff_and_eof(self):
        self._prepare_sd()
        result = self._run_sd(event=lambda: self.p.run("MMU_FLOWGUARD\nMMU_STATUS\nMMU_SYNC_FEEDBACK"))
        self.assertEqual(result["phase"], "complete", result)
        self.assertEqual(result["started_with_mm"], self.inherited)
        self.assertEqual(result["refills"], 2)
        self.assertGreater(result["samples"], 200)
        self.assertTrue(result["idle_verified"])
        self.assertEqual(self.mode_writes, [(4, 0), (0, 1)])
        self.assertEqual(len(self.queued), 50)
        self.assertEqual(self.status()["filament"], "Loaded")
        self.assertFalse(self.status()["motion_locked"])
        self.assertTrue(any(s["flowguard"]["active"] and s["print_state"] == "printing"
                            and s["motion_locked"] for s in self.snapshots))
        self.assertEqual(self.status()["print_state"], "complete")
        self.assertEqual(self.p.vsd.print_stats.state, "complete")
        self.assertEqual(self.p.vsd.file_position, self.p.vsd.file_size)
        self.assertEqual(self.p.mmu.native.anchor[2], self.pos[3])
        self.assertEqual(self.p.mmu.native.print_source[1], self.inherited + 50-54)
        self.assertEqual(self.old_job.tick(0.), self.p.clock.NEVER)
        self.assertEqual(self.mode_writes, [(4, 0), (0, 1)])
        self.run_code("MMU_STATUS")
        self.assertTrue(any("CFS SD complete" in line and "idle_verified=True" in line for line in self.p.output))

    def test_sd_flowguard_interrupted_after_post_print_check_starts(self):
        self._prepare_sd(length=5)
        reply = self.port.respond

        def cancel_on_drain(frame):
            if self.mode_writes == [(4, 0), (0, 1)] and not self.p.mmu.print_job.error:
                self.p.run("CANCEL_PRINT")
            return reply(frame)
        self.port.respond = cancel_on_drain
        result = self._run_sd()
        self.assertEqual(result["phase"], "cancelled")
        self.assertFalse(result["idle_verified"])
        self.assertEqual(self.mode_writes, [(4, 0), (0, 1)])
        self.assertEqual(self.status()["filament"], "Unknown")
        self.assertTrue(self.status()["motion_locked"])

    def test_sd_flowguard_repeat_print_then_native_unload(self):
        self._prepare_sd(length=6)
        job = self.jobfile.read_bytes()
        for number in range(2):
            self.jobfile.write_bytes(job)
            self.base_e = self.pos[3]
            self.serial_before = len(self.port.opened)
            self.hot.update(temperature=260., target=260.)
            self.inherited = self.p.mmu.native.print_source[1]
            self.start_wheel = self.box.wheel_position
            result = self._run_sd()
            self.assertEqual(result["phase"], "complete", result)
            self.assertEqual(result["started_with_mm"], self.inherited)
            self.assertIs(self.p.gcode.gcode_handlers, self.p.gcode.ready_gcode_handlers)
        self.assertEqual(self.mode_writes, [(4, 0), (0, 1)]*2)
        self.port.respond = self.respond
        self.idle["state"] = "Ready"
        self.p.clock.pause = lambda when: setattr(self.p.clock, "time", when)
        self.run_code("MMU_UNLOAD")
        self.assertEqual(self.status()["filament"], "Unloaded")
        self.assertFalse(self.status()["motion_locked"])

    def test_sd_flowguard_external_command_cannot_bypass_worker(self):
        for line in ("RESTORE_GCODE_STATE NAME=other MOVE=1", "G1 E1", "G91", "MMU_UNLOAD",
                     "MMU_FLOWGUARD ENABLE=0", "CFS_READ", "MMU_CHECK_GATES", "M24"):
            with self.subTest(line=line):
                self._prepare_sd()
                result = self._run_sd(event=lambda: self.rejected(line))
                self.assertEqual(result["phase"], "fault")
                self.assertEqual(len(self.queued), 3)
                self.assertEqual(self.mode_writes, [(4, 0), (0, 1)])
                self.assertTrue(self.status()["motion_locked"])

    def test_sd_flowguard_sensor_and_transport_faults(self):
        for fault in ("switch", "starved", "route", "lost", "lag", "queue", "heat",
                      "lost_print", "lost_idle", "drift", "history"):
            with self.subTest(fault=fault):
                self._prepare_sd(fault, length=30)
                result = self._run_sd()
                self.assertEqual(result["phase"], "fault", result)
                self.assertTrue(self.status()["motion_locked"] and self.status()["is_paused"])
                self.assertEqual(self.status()["filament"], "Unknown")
                self.assertEqual(self.status()["flowguard"]["trigger"], "tangle" if fault=="starved" else "fault")
                if fault == "starved":
                    self.assertEqual(len(self.queued), 27-self.inherited)
                elif fault not in ("lost_idle", "drift"):
                    self.assertLessEqual(len(self.queued), 5)
                self.assertEqual(self.mode_writes.count((4, 0)), 1)
                self.assertLessEqual(self.mode_writes.count((0, 1)), 1)
                if fault in ("lost", "lost_print", "lag"):
                    self.assertEqual(self.mode_writes, [(4, 0)])
                self.rejected("RESUME", "M24", "MMU_LOAD", self.command)
                self.run_code("CANCEL_PRINT")
                self.assertIsNone(self.p.vsd.current_file)
                self.assertTrue(self.status()["motion_locked"])

    def test_sd_flowguard_pauses_cancel_restart(self):
        for event in ("pause", "cancel", "restart", "shutdown"):
            with self.subTest(event=event):
                self._prepare_sd()
                def signal():
                    if event in ("pause", "cancel"):
                        self.p.webhooks.endpoints["pause_resume/"+event](None)
                    else:
                        self.p.send_event("klippy:shutdown" if event=="shutdown" else "gcode:request_restart")
                result = self._run_sd(event=signal)
                self.assertEqual(len(self.queued), 3)
                self.assertEqual(self.status()["filament"], "Unknown")
                self.assertEqual(result["phase"], {"pause":"fault", "cancel":"cancelled"}.get(event,"shutdown"))
                self.assertEqual(self.mode_writes, [(4,0)] if event in ("restart","shutdown") else [(4,0),(0,1)])
                if event == "cancel":
                    self.assertIsNone(self.p.vsd.current_file)
                    self.assertEqual(self.p.vsd.print_stats.state, "cancelled")
                self.assertFalse(result["idle_verified"])
                self.assertTrue(self.status()["motion_locked"])

    def test_sd_flowguard_preconditions_and_default_lock(self):
        self.loaded()
        self.rejected("SDCARD_PRINT_FILE FILENAME=file.gcode", "M24")
        self._prepare_sd()
        self.p.mmu.gate_maps.gate_temperature[2] = 270.
        self.rejected(self.command)
        self.p.mmu.gate_maps.gate_temperature[2] = 260.
        self.p.mmu.print_digest = "0"*64
        self.rejected(self.command)
        self.p.mmu.print_digest = None
        self.hot["target"] = 0.
        self.rejected(self.command)
        self.hot["target"] = 260.
        self.coords.extrude_factor = 1.1
        self.rejected(self.command)
        self.coords.extrude_factor = 1.
        self.run_code("MMU_FLOWGUARD ENABLE=0")
        self.rejected(self.command, "M24")
        self.assertFalse(self.status()["cfs_read_only"])
        self.assertEqual(self.serial_before, len(self.port.opened))
        self.assertFalse(self.mode_writes)
