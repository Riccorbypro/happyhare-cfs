# SPDX-License-Identifier: GPL-3.0-only
"""One-shot read-only handshake for the already-addressed original CFS."""

from dataclasses import dataclass
import logging

from .protocol import CfsError, Frame, HEAD, LinkError, ReplyTimeout, crc8


ADDRESS = 1
ONLINE = Frame(ADDRESS, 0, 0xA2)
VERSION = Frame(ADDRESS, 0xFF, 0x14)
CONNECTIONS = Frame(ADDRESS, 0xFF, 0x08, b"\x01")
READ_FRAMES = frozenset(frame.encode() for frame in (ONLINE, VERSION, CONNECTIONS))
REPLY_TIMEOUT = 0.35
INITIAL_QUIET = 1.0
REPLY_QUIET = 0.05
MOTION_LOCKED = "CFS is in read-only mode with normal motion locked"


def valid_uid(data):
    return len(data) in (12, 14) and data[-12:] not in (bytes(12), b"\xff" * 12)


def valid_version(data):
    return (4 <= len(data) <= 252 and data.startswith(b"113")
            and all(32 <= byte <= 126 for byte in data)
            and any(chr(byte).isalnum() for byte in data[3:]))


class ReactorClock:
    def __init__(self, reactor):
        self.reactor = reactor

    def now(self):
        return self.reactor.monotonic()

    def wait_until(self, deadline):
        self.reactor.pause(deadline)

    def sleep(self, seconds):
        self.wait_until(self.now() + seconds)


def open_serial(path):
    # Imported and opened only for the intentional read. pySerial uses a
    # nonblocking descriptor on Linux, and exclusive=True takes a flock.
    import fcntl
    import termios
    import serial

    port = serial.Serial(
        path, baudrate=230400, bytesize=8, parity="N", stopbits=1,
        timeout=0, write_timeout=0, xonxoff=False, rtscts=False,
        dsrdtr=False, exclusive=True,
    )
    try:
        # Prevent later non-cooperating opens too. Prior owners must already
        # have released the adapter during cutover.
        fcntl.ioctl(port.fileno(), termios.TIOCEXCL)
    except OSError:
        port.close()
        raise
    return port


class SerialIO:
    """Bounded byte I/O shared by the read-only and supervised transports."""

    def __init__(self, path, clock, opener=open_serial):
        self.clock = clock
        self.port = opener(path)

    def close(self):
        port, self.port = self.port, None
        if port is not None:
            port.close()

    def write(self, data):
        if self.port is None:
            raise LinkError("CFS serial is closed")
        if self.port.write(data) != len(data):
            raise LinkError("Partial CFS serial write")

    def read_until(self, deadline):
        while True:
            if self.port is None:
                raise LinkError("CFS serial closed during the read")
            now = self.clock.now()
            # Poll once at the deadline to catch buffered input. The protocol
            # rejects a reply observed at or beyond its own reply deadline.
            data = self.port.read(259)
            if data:
                return data
            if now >= deadline:
                return None
            self.clock.wait_until(min(deadline, now + 0.005))


class ReadSerial(SerialIO):
    """Keep the normal CFS reader restricted to the address-1 read allowlist."""

    allowed_frames = READ_FRAMES

    def write(self, data):
        if data not in self.allowed_frames:
            raise LinkError("CFS write is outside the address-1 read allowlist")
        super().write(data)


@dataclass(frozen=True)
class ReadResult:
    uid: bytes
    version_serial: bytes
    connection_mask: int


class ReadFirstCfs:
    def __init__(self, host, clock, path, expected_identity=None, *, opener=open_serial):
        self.host = host
        self.clock = clock
        self.path = path
        self.expected_identity = expected_identity
        self.opener = opener
        self.transport = None
        self.state = "unread"
        self.result = None

    def change_tool(self, tool, *, purge=True, restore=True):
        raise CfsError(MOTION_LOCKED)

    def close(self):
        transport, self.transport = self.transport, None
        if transport is not None:
            transport.close()

    def stop(self, *_event_args):
        self.state = "stopped"
        self.result = None
        try:
            self.close()
        except OSError:
            logging.exception("CFS serial close failed during shutdown")

    def run(self, mode):
        expected_mode = "DISCOVER" if self.expected_identity is None else "PINNED"
        if mode != expected_mode:
            raise CfsError(f"CFS config requires MODE={expected_mode}")
        if self.state != "unread":
            raise CfsError("CFS read already attempted or shut down. Inspect the result before restarting")
        self.state = "reading"
        try:
            try:
                self.transport = ReadSerial(self.path, self.clock, self.opener)
                self._require_quiet(INITIAL_QUIET)
                uid = self._query(ONLINE, valid_uid)
                if self.expected_identity is not None and uid != self.expected_identity[0]:
                    raise LinkError("CFS UID mismatch")
                version = self._query(VERSION, valid_version)
                if self.expected_identity is not None and version != self.expected_identity[1]:
                    raise LinkError("CFS version/serial mismatch")
                connections = self._query(CONNECTIONS, lambda data: len(data) == 1 and data[0] <= 15)
            finally:
                self.close()
        except (CfsError, OSError, ImportError) as error:
            if self.state != "stopped":
                self.state = "failed"
            if isinstance(error, CfsError):
                raise
            raise LinkError(f"CFS serial unavailable: {error}") from error
        self.result = ReadResult(uid, version, connections[0])
        self.state = "discovered" if self.expected_identity is None else "matched"
        return self.result

    def _require_quiet(self, duration):
        if self.transport.read_until(self.clock.now() + duration) is not None:
            raise LinkError("Unexpected serial bytes in CFS quiet window")

    def _query(self, request, validate, *, insert_events=()):
        deadline = self.clock.now() + REPLY_TIMEOUT
        wire = bytearray()
        try:
            self.transport.write(request.encode())
            while True:
                chunk = self.transport.read_until(deadline)
                if chunk is None or self.clock.now() >= deadline:
                    raise ReplyTimeout("CFS reply timed out")
                wire.extend(chunk)
                if wire[:1] != HEAD or (len(wire) >= 2 and wire[1] != ADDRESS):
                    raise LinkError("Unexpected CFS frame header or address")
                if len(wire) < 3:
                    continue
                end = wire[2] + 3
                if end < 6 or len(wire) > end:
                    raise LinkError("Invalid CFS frame length or extra bytes")
                if len(wire) < end:
                    continue
                if crc8(wire[2:-1]) != wire[-1]:
                    raise LinkError("Invalid CFS reply CRC")
                if (request.function == wire[4] == 0x0a and wire[3] == 0x30
                        and bytes(wire[5:-1]) in insert_events):
                    self._require_quiet(REPLY_QUIET)
                    return None
                if wire[4] != request.function or wire[3] != 0:
                    raise LinkError(f"Unexpected CFS reply function 0x{wire[4]:02x} or status 0x{wire[3]:02x}")
                data = bytes(wire[5:-1])
                if not validate(data):
                    raise LinkError("Invalid CFS reply payload")
                self._require_quiet(REPLY_QUIET)
                return data
        except CfsError as error:
            raise type(error)(f"CFS read 0x{request.function:02x}: {error} (RX={wire.hex() or 'empty'})") from error
