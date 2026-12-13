# SPDX-License-Identifier: GPL-3.0-only
"""One monitored virtual SD print on a verified native Happy Hare gate."""

import logging
from math import isfinite

from .flowguard import PrintStream
from .print_job import load_job
from .print_link import PrintLink
from .protocol import CfsError
from .slot3_rewind import ENCODER_DISTANCE_SLOP_MM, MAX_SAMPLE_GAP, QUIET_SECONDS, STOPPED_SPAN_MM
from .unit import Path


POLL = .075
MAX_JOB_SECONDS = 900.
DRAIN_SECONDS = 10.


class PrintMonitor:
    """Single owner from the last purge anchor through the final quiet window.

    The virtual SD worker alone dispatches file commands. A reactor timer
    samples independently of the G-code mutex, even inside a long move.
    Pause/cancel callbacks can interrupt a serial yield. Only the owner
    may send IDLE, and a lost connection is never reopened.
    """

    @classmethod
    def register(cls, host):
        def event(name):
            def callback(*args):
                if host.print_job:
                    host.print_job.event(name)
            return callback

        for signal in ("start_printing", "complete_printing", "paused_printing",
                       "cancelled_printing", "error_printing", "reset"):
            host.printer.register_event_handler("print_stats:" + signal, event(signal))
        host.printer.register_event_handler("gcode:command_error", event("command_error"))
        host.printer.register_event_handler("klippy:ready", lambda: cls._bind(host))

    SD_CODES = ("G0", "G1", "G90", "M83", "M400")
    # Other registered commands include aliases and direct motion handlers
    # (arcs, restore, stepper changes). Keep only stop and status controls.
    PASS_THROUGH = frozenset((
        "M112", "RESTART", "FIRMWARE_RESTART", "TURN_OFF_HEATERS", "PAUSE",
        "CANCEL_PRINT", "_CFS_CANCEL_PRINT", "MMU_PAUSE", "MMU_STATUS",
        "MMU_FLOWGUARD", "MMU_SYNC_FEEDBACK", "MMU_SENSORS", "M105", "M114", "M27", "STATUS",
    ))

    @classmethod
    def _bind(cls, host):
        register = host.gcode.register_command
        register("SDCARD_PRINT_FILE", None)
        register("SDCARD_PRINT_FILE", lambda gcmd: cls.launch(host, gcmd),
                 desc="Start a verified single-gate print with continuous CFS FlowGuard")

    def _claim_dispatch(self):
        # Pinned Kalico dispatches each line via this table, including commands
        # that bypass its mutex. Never change the base or ready tables in place.
        gcode = self.host.gcode
        self.previous_handlers = original = gcode.gcode_handlers
        if not all(code in original for code in self.SD_CODES):
            raise CfsError("Missing standard SD motion handlers")

        def guarded(gcmd):
            name = gcmd.get_command()
            if name == "M25":
                return self.host.pause(gcmd)
            return self.dispatch(name, gcmd, original[name])

        self.handlers = {cmd: func if cmd in self.PASS_THROUGH else guarded
                         for cmd, func in original.items()}
        gcode.gcode_handlers = self.handlers

    @classmethod
    def launch(cls, host, gcmd):
        try:
            if (set(gcmd.get_command_parameters()) != {"FILENAME"}
                    or gcmd.get_commandline().count("=") != 1):
                raise CfsError("Use SDCARD_PRINT_FILE FILENAME=<verified file>")
            host.panel._require_idle()
            if host.panel.print_map_blocked or host.panel.pending is not None:
                raise CfsError("Print blocked. Resubmit the unchanged Fluidd tool map or unload and remap")
            native = host.native
            if (not host.print_enabled or not host.flowguard.enabled or host.flowguard.active
                    or native.failed or native.print_source is None or host.selection.path != Path.LOADED):
                raise CfsError("A verified native load, healthy path and enabled FlowGuard are required")
            job = cls(host, gcmd.get("FILENAME"))
            host.print_job = job
            try:
                job.start()
            except Exception as error:
                job.fail(error)
                raise
        except (CfsError, OSError, ValueError, ImportError) as error:
            raise gcmd.error(str(error)) from error

    def __init__(self, host, filename):
        self.host, self.native = host, host.native
        self.reactor = host.reactor
        self.clock = host.hardware.clock
        self.sd = host.printer.lookup_object("virtual_sdcard")
        self.heaters = host.printer.lookup_object("heaters")
        self.head = host.hardware.toolhead_adapter.toolhead
        self.coords = host.printer.lookup_object("gcode_move")
        self.source = host.selection
        self.mapping = tuple(host.ttg_map)
        self.edge, self.wheel, self.e = self.native.anchor
        self.profile = self.native.residual
        self.bed = host.printer.lookup_object("heater_bed")
        self.bed_target = self.bed.get_status(self.clock.now())["target"]
        self.phase = "checking"
        self.timer = self.error = self.drain_by = self.handlers = None
        self.opened = self.cancelled = self.idle_ack = self.idle_verified = False
        self.samples = 0
        self.last_line = -1
        self.deadline = self.clock.now() + MAX_JOB_SECONDS
        self.station = tuple(self.head.get_position())
        inlets, draw = self.native.print_source
        self.watch = PrintStream(self.source.gate, inlets, self.head, host.printer.lookup_object("mcu"),
                                 host.cfs_inputs["toolhead_runout_pin"], initial_draw=draw)
        self.link = PrintLink(host.hardware, self.source.gate, inlets, self.active, air=host.air)
        self._conditions()
        self.file = load_job(self.sd, filename, host.print_digest, host.hardware.layout,
                             self.head.get_status(self.clock.now()))

    def status(self):
        return dict(phase=self.phase, gate=self.source.gate, samples=self.samples,
                    started_with_mm=self.watch.initial_draw, digest=self.file.sha256,
                    refills=self.watch.report["refill_count"], error=self.error,
                    print_attempted=self.link.attempted, idle_ack=self.idle_ack,
                    idle_verified=self.idle_verified)

    def _drained(self):
        queued, estimated, empty = self.head.check_busy(self.clock.now())
        return empty and queued < estimated

    def _conditions(self):
        host, now = self.host, self.clock.now()
        arrival = self.watch.arrival
        bypass = host.cfs_inputs.get("bypass_runout_pin")
        if (self.error or host.printer.is_shutdown() or self.native.failed or not host.is_enabled
                or self.handlers is not None and host.gcode.gcode_handlers is not self.handlers
                or now >= self.deadline or self.native.current or self.native.anchor is None
                or host.pause_resume.is_paused or host.pause_resume.pause_command_sent
                or self.source.gate not in self.native.gates or not host.flowguard.enabled
                or self.native.residual != self.profile or self.native.last._profile(self.source.gate) != self.profile
                or tuple(host.ttg_map) != self.mapping
                or self.source != host._selection or host.panel.other_dialog
                or host.cfs_inputs["cutter_pin"].level is not False
                or (bypass and bypass.level is not False) or arrival.level is not True
                or arrival.checkpoint() != self.edge):
            raise CfsError(self.error or "CFS print owner, time limit, route or switch changed")
        legacy = host.hardware.legacy_inputs.get("toolhead_runout_pin")
        if legacy and not host.printer.lookup_object(legacy).get_status(now)["enabled"]:
            raise CfsError("Toolhead sensor disabled during CFS print")
        xyz = self.head.get_status(now)
        pos = tuple(self.head.get_position())
        move = self.coords.get_status(now)
        if (set(xyz["homed_axes"]) != set("xyz") or len(pos) != 4 or not all(map(isfinite, pos))
                or pos[1] > host.hardware.layout.safe_y or move["speed_factor"] != 1.
                or move["extrude_factor"] != 1. or move["position"][:3] != move["gcode_position"][:3]):
            raise CfsError("CFS print requires homing, safe Y, zero XYZ offsets and normal speed/flow")
        hot = self.head.get_extruder().get_heater()
        temp, target = hot.get_temp(now)
        if (not self.profile or target != self.profile[1] or not hot.can_extrude
                or not isfinite(temp) or abs(temp - target) > 5.
                or self.bed.get_status(now)["target"] != self.bed_target):
            raise CfsError("Stabilize the loaded profile temperature and keep bed target unchanged")
        if self.phase == "checking" and (self.sd.is_active() or self.sd.current_file is not None
                or pos != self.station or pos[3] != self.e or not self._drained()):
            raise CfsError("Changed initial position or queue during CFS print setup")

    def active(self):
        if self.host.print_job is not self:
            return False
        self._conditions()
        return True

    def _check(self):
        if not self.active():
            raise CfsError("CFS print ownership lost")

    def start(self):
        self._claim_dispatch()
        self.host.flowguard.begin(self.watch)
        self.host.panel.clear()
        self.host.psm.set_read_only_print_state("started")
        self.opened = True
        self.link.open()
        self._quiet(self.wheel)
        self._check()
        first = self.link.enter()
        self._check()
        if abs(first["wheel"] - self.wheel) > STOPPED_SPAN_MM + ENCODER_DISTANCE_SLOP_MM or first["buffer"] != 0:
            raise CfsError("CFS moved or left neutral while entering PRINT")
        self._sample(first)
        # Kalico's virtual_sdcard reads from current_file by byte offset.
        # Publish a checked, seekable snapshot; never reopen the approved path.
        self.phase = "starting"
        self.sd.file_position = self.sd.next_file_position = 0
        self.sd.file_size = self.file.size
        self.sd.current_file = self.file
        self.sd.print_stats.set_current_file(self.file.name.rsplit("/", 1)[-1])
        self.host.printer.send_event("virtual_sdcard:load_file")
        self._check()
        if self.sd.current_file is not self.file or self.sd.file_position or self.sd.is_active():
            raise CfsError("SD file changed before start")
        self.timer = self.reactor.register_timer(self.tick, self.clock.now() + POLL)
        self.sd.do_resume()

    def event(self, name):
        if name == "reset" and self.phase == "starting":
            return
        if (name == "start_printing" and self.phase == "starting" and not self.error
                and self.sd.current_file is self.file and self.sd.file_position == 0):
            self.phase = "printing"
            self.host.psm.set_read_only_print_state("printing")
        elif (name == "complete_printing" and self.phase == "printing" and not self.error
              and self.sd.current_file is None and self.file.closed and self.sd.file_position == self.file.size):
            self.phase = "draining"
            self.drain_by = self.clock.now() + DRAIN_SECONDS
        else:
            self.interrupt("CFS print interrupted by " + name, cancelled=name == "cancelled_printing")

    def dispatch(self, name, gcmd, handler):
        sd = self.sd
        try:
            if (self.phase != "printing" or not sd.is_cmd_from_sd() or sd.current_file is not self.file
                    or sd.file_position <= self.last_line or name not in self.SD_CODES
                    or self.file.getvalue()[sd.file_position:sd.next_file_position].strip() != gcmd.get_commandline()):
                raise CfsError("Only the selected virtual SD job can move during CFS monitoring")
            self._check()
            if self.clock.now() - self.watch.started > MAX_SAMPLE_GAP:
                raise CfsError("Stale CFS observation before SD command")
            move = self.coords.get_status(self.clock.now())
            if name in ("G0", "G1") and (not move["absolute_coordinates"] or move["absolute_extrude"]):
                raise CfsError("Expected absolute XYZ and relative E")
            self.last_line = sd.file_position
            handler(gcmd)
            if name == "M400":
                # Never let the next block start without a new sample taken
                # after the barrier, including any unfinished stock refill.
                end = self.clock.now()
                while not self.error and (self.watch.started < end or self.watch.waiting):
                    if self.clock.now() - end > 2.5:
                        raise CfsError("No fresh CFS evidence after print block")
                    self.reactor.pause(self.clock.now() + .02)
                if not self.error:
                    self._verify_demand()
        except CfsError as error:
            self.interrupt(str(error))
            raise gcmd.error(str(error)) from error

    def _verify_demand(self):
        # A finite but frozen step history must not suppress the draw limit.
        # Compare only after the commanded moves have drained.
        expected = self.head.get_position()[3] - self.e
        if not self._drained() or abs(self.watch.net_e - expected) > .05:
            raise CfsError("Extruder step history disagrees with drained SD moves")

    def _sample(self, reading):
        self._check()
        self.watch.sample(self.clock.now(), **reading)
        self.samples += 1
        self.host.panel.publish(dict(inlet_mask=reading["inlets"], hub_mask=reading["hub"],
                                     buffer=reading["buffer"], wheel=reading["wheel"]))

    def tick(self, eventtime):
        if self.host.print_job is not self:
            return self.reactor.NEVER
        try:
            self._check()
            if self.phase == "printing":
                if (not self.sd.is_active() or self.sd.must_pause_work or self.sd.current_file is not self.file):
                    raise CfsError("SD job stopped outside the FlowGuard lifecycle")
            elif self.phase != "draining":
                raise CfsError("SD job did not start")
            if self.clock.now() - self.watch.started > MAX_SAMPLE_GAP:
                raise CfsError("CFS print monitor missed its sample deadline")
            self._sample(self.link.observe(2))
            if self.phase == "draining":
                if self.clock.now() > self.drain_by:
                    raise CfsError("Print queue did not drain")
                if self._drained() and not self.watch.waiting:
                    self.finish()
                    return self.reactor.NEVER
            return self.clock.now() + POLL
        except Exception as error:
            self.fail(error)
            return self.reactor.NEVER

    def _quiet(self, wheel):
        first = None
        low = high = wheel
        last = self.clock.now()
        while True:
            self._check()
            obs = self.link.observe(0)
            self._check()
            now = self.clock.now()
            low, high = min(low, obs["wheel"]), max(high, obs["wheel"])
            if (not 0 <= now - last <= MAX_SAMPLE_GAP or obs["buffer"] != 0
                    or high - low > STOPPED_SPAN_MM + ENCODER_DISTANCE_SLOP_MM):
                raise CfsError("CFS print handoff requires stationary neutral IDLE")
            if first is None:
                first = now
            if now - first >= QUIET_SECONDS:
                return obs
            last = now
            self.clock.sleep(POLL)

    def finish(self):
        self._verify_demand()
        self.phase = self.watch.phase = "idle_check"
        if abs(self.head.get_position()[3] - self.e - self.file.net_e) > .001:
            raise CfsError("Physical E command total disagrees with SD job")
        final = tuple(self.head.get_position())
        self.link.idle()
        self.idle_ack = True
        obs = self._quiet(self.watch.wheel0 - self.watch.forward)
        self.idle_verified = True
        if final != tuple(self.head.get_position()) or not self._drained():
            raise CfsError("Movement during CFS print shutdown")
        self._release()
        self.host.flowguard.end()
        self.heaters.turn_off_all_heaters()
        self.native.anchor = self.edge, obs["wheel"], final[3]
        self.native.print_source = self.watch.inlets, self.watch.draw
        self.native.last_motion = None
        self.host.panel.publish(dict(inlet_mask=obs["inlets"], hub_mask=obs["hub"],
                                     buffer=obs["buffer"], wheel=obs["wheel"]))
        self.host.psm.set_read_only_print_state("complete")
        self._record("complete")

    def interrupt(self, reason, *, cancelled=False):
        # Event callbacks may run inside the SD worker or in a serial yield.
        # Flag immediately. Never wait on the worker or take the G-code mutex.
        self.cancelled |= cancelled
        if self.error:
            return
        self.error = str(reason) or "Unknown print interruption"
        self.sd.must_pause_work = True
        self.native.invalidate()
        if self.sd.current_file is self.file:
            self.host.pause_resume.sd_paused = True
        try:
            self.heaters.turn_off_all_heaters()
        except Exception:
            logging.exception("CFS could not turn off heaters")
            self.host.printer.invoke_shutdown("CFS could not turn off heaters")
        if self.timer is not None:
            self.reactor.update_timer(self.timer, self.reactor.NOW)

    def _release(self):
        if self.timer is not None:
            self.reactor.unregister_timer(self.timer)
            self.timer = None
        try:
            self.link.close()
        finally:
            self.opened = False

    def _record(self, phase):
        gcode = self.host.gcode
        if self.handlers is not None and gcode.gcode_handlers is self.handlers:
            gcode.gcode_handlers = self.previous_handlers
        self.phase = phase
        self.host.print_result = self.status()
        self.host.print_job = None

    def fail(self, error):
        if self.host.print_job is not self:
            return
        self.interrupt(error)
        self.host.flowguard.end(CfsError(self.error))
        try:
            if self.host.print_job is self and self.link.can_idle:
                self.link.idle()
                self.idle_ack = True
        except Exception:
            logging.exception("CFS print IDLE failed; inspect drive and cutoff")
        finally:
            try:
                self._release()
            except Exception:
                logging.exception("CFS print link close failed")
        if self.host.print_job is not self:
            return
        self._record("cancelled" if self.cancelled else "fault")
        if not self.cancelled:
            self.host.pause_unknown(self.error)
            # The SD worker may already have yielded its timer. A subsequent
            # CANCEL_PRINT must still close this suspended snapshot.
            if self.sd.current_file is self.file:
                self.host.pause_resume.sd_paused = True
        self.host.gcode.respond_info("CFS print stopped. Check the drive and path. " + self.error)

    def shutdown(self):
        self.interrupt("Klippy stopped during CFS print")
        self.host.flowguard.end(CfsError(self.error))
        try:
            self._release()
        finally:
            self._record("shutdown")
