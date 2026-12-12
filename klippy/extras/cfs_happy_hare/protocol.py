# SPDX-License-Identifier: GPL-3.0-only
"""CFS byte framing and a single-flight session with an injected transport."""

from dataclasses import dataclass
from math import isfinite
from typing import Protocol


class CfsError(Exception):
    """A CFS operation has failed or lacks sufficient confirmation."""


class LinkError(CfsError):
    pass


class ReplyTimeout(LinkError):
    pass


class StatusError(CfsError):
    def __init__(self, reply):
        self.reply = reply
        super().__init__(f"CFS function 0x{reply.function:02x} returned 0x{reply.status:02x}")


class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class Transport(Protocol):
    """One isolated connection with an increasing epoch. I/O errors raise OSError."""

    epoch: int
    def write(self, data: bytes) -> None: ...
    def read_until(self, deadline: float) -> bytes | None:
        """Read a nonempty chunk or return None at the absolute deadline."""
        ...


HEAD = b"\xf7"
REQUEST = 0xFF


def crc8(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (0x07 if crc & 0x80 else 0)) & 0xFF
    return crc


def slot_mask(slot: int) -> int:
    if type(slot) is not int or not 0 <= slot < 4:
        raise ValueError("CFS slot must be an integer from 0 through 3")
    return 1 << slot


@dataclass(frozen=True)
class Frame:
    address: int
    status: int
    function: int
    data: bytes = b""

    def encode(self) -> bytes:
        body = bytes((len(self.data) + 3, self.status, self.function)) + self.data
        return HEAD + bytes((self.address,)) + body + bytes((crc8(body),))


class FrameParser:
    def __init__(self):
        self._pending = bytearray()

    @property
    def has_partial_frame(self):
        return bool(self._pending)

    def feed(self, chunk: bytes) -> list[Frame]:
        self._pending.extend(chunk)
        frames = []
        while self._pending:
            start = self._pending.find(HEAD)
            if start < 0:
                self._pending.clear()
                break
            del self._pending[:start]
            if len(self._pending) < 3:
                break
            length = self._pending[2]
            if length < 3:
                del self._pending[0]
                continue
            end = length + 3
            if len(self._pending) < end:
                break
            raw = self._pending[:end]
            if crc8(raw[2:-1]) != raw[-1]:
                del self._pending[0]
                continue
            frames.append(Frame(raw[1], raw[3], raw[4], bytes(raw[5:-1])))
            del self._pending[:end]
        return frames


class Session:
    """Serialize exchanges. A missing or ambiguous reply invalidates the stream."""

    ONLINE_CHECK = 0xA2
    VERSION = 0x14

    def __init__(self, clock: Clock, address: int, uid: bytes, version_serial: bytes, *, strict=False):
        if not 1 <= address <= 4 or not uid or not version_serial:
            raise ValueError("An addressed box and its full expected identity are required")
        self.clock = clock
        self.address = address
        self.strict = strict
        self._expected_identity = (uid, version_serial)
        self._transport = None
        self._last_epoch = -1
        self._parser = FrameParser()
        self._generation = 0
        self._busy = False
        self.ready = False

    def disconnect(self):
        self.ready = False
        self._generation += 1

    def reconcile(self, transport: Transport, timeout: float):
        if self._busy or transport.epoch <= self._last_epoch:
            raise LinkError("Identity reconciliation requires a fresh, isolated stream")
        self.disconnect()
        self._transport = transport
        self._last_epoch = transport.epoch
        self._parser = FrameParser()
        try:
            uid = self._exchange(self.ONLINE_CHECK, b"", timeout, request_status=0)
            if uid != self._expected_identity[0]:
                raise LinkError("CFS unique ID mismatch")
            version = self._exchange(self.VERSION, b"", timeout)
            if version != self._expected_identity[1]:
                raise LinkError("CFS version/serial mismatch")
        except CfsError:
            self.disconnect()
            raise
        self.ready = True

    def request(self, function: int, data: bytes, timeout: float, *, ok=(0,)) -> bytes:
        if not self.ready:
            raise LinkError("CFS connection identity is unverified")
        return self._exchange(function, data, timeout, ok=ok)

    def _exchange(self, function, data, timeout, *, request_status=REQUEST, ok=(0,)):
        if self._busy:
            raise LinkError("A CFS request is already in flight")
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("CFS request timeout must be positive and finite")
        self._busy = True
        generation = self._generation
        deadline = self.clock.now() + timeout
        try:
            # Discard queued traffic before writing. A partial old frame could
            # finish after the write and impersonate a new reply.
            for _ in range(32):
                chunk = self._read(self.clock.now(), generation)
                if chunk is None:
                    break
                if self.strict:
                    raise LinkError("Unexpected pending bytes before CFS request")
                self._parser.feed(chunk)
                if self.clock.now() >= deadline:
                    raise LinkError("CFS stream did not drain before dispatch")
            else:
                raise LinkError("Excessive stale traffic before CFS dispatch")
            if self._parser.has_partial_frame:
                raise LinkError("Partial stale CFS frame before dispatch")
            self._transport.write(Frame(self.address, request_status, function, data).encode())
            wire = bytearray()
            while self.clock.now() < deadline:
                chunk = self._read(deadline, generation)
                if chunk is None or self.clock.now() >= deadline:
                    break
                if self.strict:
                    wire.extend(chunk)
                    if (wire[:1] != HEAD or len(wire) > 258
                            or (len(wire) >= 3 and (wire[2] < 3 or len(wire) > wire[2] + 3))):
                        raise LinkError("Malformed or extra CFS reply bytes")
                matches = [
                    f for f in self._parser.feed(chunk)
                    if f.address == self.address and f.function == function and f.status != REQUEST
                ]
                if len(matches) > 1:
                    raise LinkError("Multiple replies to a single CFS request")
                if matches:
                    reply = matches[0]
                    if self.strict and reply.encode() != wire:
                        raise LinkError("Unexpected bytes in CFS reply")
                    if reply.status not in ok:
                        raise StatusError(reply)
                    return reply.data
                if self.strict and len(wire) >= 3 and len(wire) == wire[2] + 3:
                    raise LinkError("Invalid CFS frame during the supervised operation")
            raise ReplyTimeout(f"CFS function 0x{function:02x} timed out")
        except OSError as error:
            self.disconnect()
            raise LinkError("CFS transport disconnected") from error
        except LinkError:
            self.disconnect()
            raise
        finally:
            self._busy = False

    def _read(self, deadline, generation):
        chunk = self._transport.read_until(deadline)
        if generation != self._generation:
            raise LinkError("CFS disconnected during request")
        if chunk == b"":
            raise LinkError("CFS transport reached EOF")
        return chunk
