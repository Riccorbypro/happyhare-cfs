# SPDX-License-Identifier: GPL-3.0-only
"""One exclusive, pinned CFS connection for a single monitored PRINT interval."""

from math import isfinite

from .driver import Command
from .load_operator import PROFILE
from .nozzle_trial import NozzleDriver, NozzleSerial
from .protocol import CfsError, LinkError, ReplyTimeout, Session, slot_mask
from .read_first import ADDRESS, INITIAL_QUIET, REPLY_TIMEOUT, valid_uid, valid_version
from .slot3_rewind import MAX_SAMPLE_GAP


class _PrintSerial(NozzleSerial):
    """All five replies in a sample share one absolute deadline."""

    deadline = None

    def read_until(self, deadline):
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        try:
            reply = super().read_until(deadline)
        except AttributeError:
            # A shutdown can close the descriptor during a reactor pause.
            if self.port is None:
                raise LinkError("CFS print link closed during read") from None
            raise
        if self.deadline is not None and self.clock.now() >= self.deadline:
            raise ReplyTimeout("CFS print sample deadline elapsed")
        return reply


class PrintLink:
    """Caller owns bus exclusion, timing between samples and the final IDLE check."""

    def __init__(self, hw, gate, inlets, active, *, air=None):
        self._air = air
        self._mask = slot_mask(gate)
        if type(inlets) is not int or not 0 <= inlets <= 15 or not inlets & self._mask:
            raise CfsError("Invalid inlet mask for the CFS print gate")
        self._hw, self._gate, self._inlets = hw, gate, inlets
        self._clock, self._active = hw.clock, active
        self._serial = self._session = None
        self._used = self._busy = self._failed = False
        self._checked = None

    @property
    def attempted(self):
        # NozzleSerial changes phase immediately before the physical write.
        return self._serial is not None and self._serial.phase in ("active", "closing")

    @property
    def can_idle(self):
        return (not self._busy and self._session is not None and self._session.ready
                and self._serial.phase == "active")

    def _check(self):
        if self._active() is not True:
            raise CfsError("CFS print interlock lost")
        if self._serial is not None and self._serial.deadline is not None:
            if self._clock.now() >= self._serial.deadline:
                raise CfsError("CFS print sample deadline elapsed")
        return True

    def open(self):
        if self._used:
            raise CfsError("CFS print link cannot reconnect")
        self._used = True
        pins = self._hw.expected_identity
        if (not isinstance(pins, (tuple, list)) or len(pins) != 2
                or not all(isinstance(value, bytes) for value in pins)
                or not valid_uid(pins[0]) or not valid_version(pins[1])):
            raise CfsError("CFS print link requires a pinned identity")
        self._check()
        self._session = Session(self._clock, ADDRESS, *pins, strict=True)
        self._driver = NozzleDriver(self._session, PROFILE, air=self._air)
        self._busy = True
        try:
            self._serial = _PrintSerial(self._hw.path, self._clock, self._check, self._hw.opener, gate=self._gate)
            if self._serial.read_until(self._clock.now() + INITIAL_QUIET) is not None:
                raise LinkError("Unexpected traffic before CFS print identity check")
            self._session.reconcile(self._serial, REPLY_TIMEOUT)
            self._check()
        except BaseException:
            self.close()
            raise
        finally:
            self._busy = False

    def observe(self, expected_mode):
        return self._sample(expected_mode, enter=False)

    def enter(self):
        if self._serial is None or self._serial.phase != "observing":
            raise CfsError("CFS PRINT is not available")
        if self._checked is None:
            self.observe(0)
        if not 0 <= self._clock.now() - self._checked < MAX_SAMPLE_GAP:
            raise CfsError("Stale CFS route before PRINT")
        return self._sample(2, enter=True)

    def _sample(self, expected_mode, *, enter):
        if self._busy or self._failed or self._session is None or not self._session.ready:
            raise CfsError("CFS print link unavailable")
        if type(expected_mode) is not int or expected_mode != (2 if enter or self._serial.phase == "active" else 0):
            raise CfsError("Invalid CFS print observation mode")
        self._busy = True
        try:
            started = self._clock.now()
            if not isfinite(started):
                raise CfsError("Invalid CFS print clock")
            self._serial.deadline = started + MAX_SAMPLE_GAP
            self._check()
            if enter:
                self._serial.phase = "armed"
                if self._session.request(Command.BOX_MODE, bytes((self._mask, 0)), REPLY_TIMEOUT):
                    raise CfsError("Invalid PRINT response payload")
            self._driver.mode(expected_mode)
            hub = self._driver.connection_mask()
            if hub != self._mask:
                raise CfsError("Unexpected CFS print hub route")
            inlets = self._driver.inlet_mask()
            if inlets != self._inlets:
                raise CfsError("CFS print inlet mask changed")
            buffer = self._driver.buffer_state()
            wheel = self._driver.wheel_position()
            self._check()
            now = self._clock.now()
            if not 0 <= now - started < MAX_SAMPLE_GAP:
                raise CfsError("Invalid CFS print sample time")
            self._checked = now
            return dict(started=started, mode=expected_mode, hub=hub, inlets=inlets, buffer=buffer, wheel=wheel)
        except BaseException:
            # A semantic fault can still leave a synchronized link for IDLE.
            self._failed = True
            raise
        finally:
            self._serial.deadline = None
            self._busy = False

    def idle(self):
        if not self.can_idle:
            raise CfsError("No safe CFS PRINT exit available")
        self._busy = True
        self._failed = True
        try:
            self._driver.idle()
            # The wire guard now only permits reads. Verify IDLE separately.
            self._failed = False
        finally:
            self._busy = False

    def close(self):
        self._used = True
        if self._session is not None:
            self._session.disconnect()
        if self._serial is not None:
            self._serial.close()
