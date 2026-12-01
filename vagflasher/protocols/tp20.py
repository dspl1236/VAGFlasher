"""
VW Transport Protocol 2.0 (TP 2.0) over CAN — the segmented transport that
carries KWP2000 (ISO 14230-3 service payloads) on VAG CAN ECUs of the
2003-2008 era, Bosch MED9.1 among them.  TP 2.0 is not ISO-TP (ISO 15765-2):
a J2534 ISO15765 channel cannot carry it, so this module works on raw CAN
frames (11-bit identifiers, 500 kbit/s) supplied by an interface that
implements ``RawCANBus``.

Sources:
  [FMT]   Frame format as it follows from the frames themselves: the 4-bit
          opcode / 4-bit sequence-number split of the data-frame first byte,
          the 2-byte big-endian length prefix, 7 payload bytes per frame,
          the acknowledgement carrying the next expected sequence number,
          the 12-bit CAN ID with a validity flag in the high byte.  These
          are what the code implements and the tests exercise.
  [JAZDW] jazdw.net/tp20, a community description written from
          presentations and bus logs, read 2026-12-01 (its author: no access
          to the VW specification, "take any information with a grain of
          salt").  Every constant that is not derivable from the frame
          format itself comes from there and is PROVISIONAL until confirmed
          on this project's own bench ECU:
            - broadcast CAN ID 0x200 for channel setup, reply on
              0x200 + logical address;
            - logical address 0x01 = engine control unit;
            - application type byte 0x01 (KWP);
            - opcodes C0 setup request, D0 positive setup response,
              D6..D8 negative, A0/A1 channel parameters, A3 channel test,
              A4 break, A8 disconnect, 0..3 data, 9/B acknowledgement;
            - the parameter frame layout (block size, T1..T4) and the timing
              byte encoding (units in the top two bits: 0.1 / 1 / 10 / 100
              ms, count in the low six bits — the unit list is from the
              page, the bit split is the usual reading of its table);
            - the conventional values A0 0F 8A FF 32 FF and the ECU's habit
              of assigning the tester CAN ID 0x740 and transmitting on the
              requested 0x300.
          The official specification is SAE J2819; it was not consulted.
  Tester-side choices (block size, T1, T3, keep-alive interval, timeouts)
  are this module's own and marked PROVISIONAL as to what the ECU tolerates.

Field semantics of the 7-byte setup frames [JAZDW]: byte 0 destination
logical address, byte 1 opcode, bytes 2-3 the CAN ID the *recipient* shall
listen on (low byte first, high nibble in byte 3 bits 3..0, validity flag bit
4: set = invalid), bytes 4-5 the CAN ID the recipient shall transmit on, byte
6 application type.  So the tester's request ``01 C0 00 10 00 03 01`` says
"ECU: listen on an ID of your choosing (invalid), transmit on 0x300", and the
ECU's answer ``00 D0 00 03 40 07 01`` says "tester: listen on 0x300, transmit
on 0x740".  This reading is the one consistent with the worked example and
is PROVISIONAL until a capture confirms it.

Provenance: this module is this project's own code written from the above
descriptions.  No code from GPL projects (or any other project) is included.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import Protocol

from ..interfaces.base import InterfaceError

# ── Addressing [JAZDW] PROVISIONAL ────────────────────────────────────────────
BROADCAST_ID = 0x200              # channel setup requests go here
SETUP_RESPONSE_BASE = 0x200       # the ECU answers on BROADCAST_ID + its logical address
LOGICAL_ADDRESS_ENGINE = 0x01     # engine control unit
TESTER_LOGICAL_ADDRESS = 0x00     # byte 0 of the ECU's setup response in the example
APP_TYPE_KWP = 0x01               # "seems to always be 0x01 (maybe only for KWP)"
PREFERRED_ECU_TX_ID = 0x300       # the ID we ask the ECU to transmit on (0x300..0x310 suggested)

CAN_ID_INVALID_FLAG = 0x10        # [FMT] bit 4 of the ID high byte: ID not valid
CAN_ID_MAX = 0x7FF                # 11-bit identifiers
DATA_PER_FRAME = 7                # [FMT] 8-byte CAN frame minus the opcode/sequence byte
LENGTH_PREFIX = 2                 # [FMT] big-endian payload length in the first data frame
MAX_PAYLOAD = 0xFFFF


class Opcode(IntEnum):
    """Control opcodes (whole first byte) [JAZDW]."""
    SETUP_REQUEST       = 0xC0
    SETUP_POSITIVE      = 0xD0
    SETUP_NEGATIVE_6    = 0xD6
    SETUP_NEGATIVE_7    = 0xD7
    SETUP_NEGATIVE_8    = 0xD8
    PARAMS_REQUEST      = 0xA0
    PARAMS_RESPONSE     = 0xA1
    CHANNEL_TEST        = 0xA3
    BREAK               = 0xA4
    DISCONNECT          = 0xA8


class DataOp(IntEnum):
    """High nibble of a data or acknowledgement frame [JAZDW] [FMT]."""
    ACK_MORE        = 0x0   # waiting for ACK, more frames follow (end of a block)
    ACK_LAST        = 0x1   # waiting for ACK, last frame of the message
    NOACK_MORE      = 0x2   # not waiting for ACK, more frames follow
    NOACK_LAST      = 0x3   # not waiting for ACK, last frame of the message
    ACK_NOT_READY   = 0x9   # ACK, not ready for the next frame
    ACK_READY       = 0xB   # ACK, ready for the next frame


DATA_OPS = (DataOp.ACK_MORE, DataOp.ACK_LAST, DataOp.NOACK_MORE, DataOp.NOACK_LAST)
ACK_OPS = (DataOp.ACK_READY, DataOp.ACK_NOT_READY)

# ── Channel parameters [JAZDW] PROVISIONAL ────────────────────────────────────
# Conventional tester request A0 0F 8A FF 32 FF: block size 15, T1 = 100 ms
# (0x8A: unit 10 ms x 10), T2 unused (0xFF), T3 = 5 ms (0x32: unit 0.1 ms x
# 50), T4 unused (0xFF).  T1 must exceed 4 x T3.
DEFAULT_BLOCK_SIZE = 0x0F
DEFAULT_T1_MS = 100.0
DEFAULT_T3_MS = 5.0
UNUSED_TIME = 0xFF
TIME_UNITS_MS = (0.1, 1.0, 10.0, 100.0)   # top two bits of a timing byte
PARAMS_LENGTH = 6

# ── Tester-side policy (this module's choices; PROVISIONAL as to ECU tolerance) ─
SETUP_TIMEOUT_MS = 1000
RESPONSE_TIMEOUT_MS = 2000
KEEPALIVE_INTERVAL_S = 1.0        # send A3 when the channel has been idle this long
ACK_NOT_READY_RETRIES = 20


class TP20Error(Exception):
    pass


class RawCANBus(Protocol):
    """What the transport needs from an interface: classic CAN, 11-bit IDs.

    ``recv`` returns ``(can_id, data)`` and raises ``InterfaceError`` on
    timeout.  ``set_rx_ids`` restricts reception to the given identifiers
    (a pass filter); an interface that cannot filter may accept anything.
    """

    async def can_send(self, can_id: int, data: bytes) -> None: ...

    async def can_recv(self, timeout_ms: int) -> tuple[int, bytes]: ...

    async def can_set_rx_ids(self, ids: tuple[int, ...]) -> None: ...


# ── Pure frame helpers [FMT] ──────────────────────────────────────────────────

def encode_can_id(can_id: int | None) -> bytes:
    """12-bit CAN ID as (low byte, high byte); ``None`` = invalid flag set."""
    if can_id is None:
        return bytes([0x00, CAN_ID_INVALID_FLAG])
    if not 0 <= can_id <= CAN_ID_MAX:
        raise ValueError(f"CAN ID 0x{can_id:X} is not an 11-bit identifier")
    return bytes([can_id & 0xFF, (can_id >> 8) & 0x0F])


def decode_can_id(lo: int, hi: int) -> int | None:
    """Inverse of ``encode_can_id``; ``None`` when the validity flag is set."""
    if hi & CAN_ID_INVALID_FLAG:
        return None
    return ((hi & 0x0F) << 8) | lo


def encode_time(ms: float) -> int:
    """Timing byte: pick the smallest unit whose 6-bit count fits ``ms``."""
    if ms <= 0:
        raise ValueError("time must be positive")
    for units, step in enumerate(TIME_UNITS_MS):
        count = round(ms / step)
        if count <= 0x3F:
            return (units << 6) | max(count, 1)
    raise ValueError(f"{ms} ms does not fit a TP 2.0 timing byte (max 6300 ms)")


def decode_time(b: int) -> float | None:
    """Milliseconds for a timing byte; ``None`` for the unused marker 0xFF."""
    if b == UNUSED_TIME:
        return None
    return TIME_UNITS_MS[(b >> 6) & 0x03] * (b & 0x3F)


def build_setup_request(logical_address: int = LOGICAL_ADDRESS_ENGINE,
                        ecu_tx_id: int = PREFERRED_ECU_TX_ID,
                        ecu_rx_id: int | None = None,
                        app_type: int = APP_TYPE_KWP) -> bytes:
    """``<addr> C0 <rx lo> <rx hi|V> <tx lo> <tx hi|V> <app>`` [JAZDW]: ask the
    ECU to listen on ``ecu_rx_id`` (default: invalid, the ECU chooses) and to
    transmit on ``ecu_tx_id``.  Default: ``01 C0 00 10 00 03 01``."""
    return (bytes([logical_address & 0xFF, Opcode.SETUP_REQUEST])
            + encode_can_id(ecu_rx_id) + encode_can_id(ecu_tx_id) + bytes([app_type & 0xFF]))


@dataclass(frozen=True)
class ChannelIds:
    """CAN IDs from the tester's point of view."""
    tester_tx: int   # we send data frames here (the ECU listens on it)
    tester_rx: int   # the ECU sends its frames here


def parse_setup_response(data: bytes) -> ChannelIds:
    """Decode ``00 D0 <rx> <tx> <app>``: the ECU tells the tester which ID to
    listen on (bytes 2-3) and which to transmit on (bytes 4-5) [JAZDW].
    Example ``00 D0 00 03 40 07 01`` -> tester_rx 0x300, tester_tx 0x740."""
    if len(data) < 7:
        raise TP20Error(f"TP 2.0 setup response too short: {data.hex()}")
    op = data[1]
    if op in (Opcode.SETUP_NEGATIVE_6, Opcode.SETUP_NEGATIVE_7, Opcode.SETUP_NEGATIVE_8):
        raise TP20Error(f"TP 2.0 channel setup refused by the ECU (opcode 0x{op:02X})")
    if op != Opcode.SETUP_POSITIVE:
        raise TP20Error(f"TP 2.0 setup: unexpected opcode 0x{op:02X} in {data.hex()}")
    rx = decode_can_id(data[2], data[3])
    tx = decode_can_id(data[4], data[5])
    if rx is None or tx is None:
        raise TP20Error(f"TP 2.0 setup response carries an invalid CAN ID: {data.hex()}")
    return ChannelIds(tester_tx=tx, tester_rx=rx)


def build_params(opcode: int = Opcode.PARAMS_REQUEST, block_size: int = DEFAULT_BLOCK_SIZE,
                 t1_ms: float = DEFAULT_T1_MS, t3_ms: float = DEFAULT_T3_MS) -> bytes:
    """``A0|A1 BS T1 T2 T3 T4`` with T2 and T4 unused [JAZDW]."""
    if not 1 <= block_size <= 0xFF:
        raise ValueError("block size must be 1..255")
    return bytes([opcode, block_size, encode_time(t1_ms), UNUSED_TIME, encode_time(t3_ms), UNUSED_TIME])


@dataclass(frozen=True)
class ChannelParams:
    block_size: int
    t1_ms: float | None
    t3_ms: float | None


def parse_params(data: bytes) -> ChannelParams:
    if len(data) < PARAMS_LENGTH:
        raise TP20Error(f"TP 2.0 parameters frame too short: {data.hex()}")
    return ChannelParams(block_size=data[1], t1_ms=decode_time(data[2]), t3_ms=decode_time(data[4]))


def segment(payload: bytes, first_seq: int, block_size: int) -> list[bytes]:
    """Split ``len + payload`` into data frames with sequence numbers starting
    at ``first_seq`` [FMT].  The last frame asks for an ACK (op 1); every
    ``block_size``-th frame before it asks for one too (op 0); the rest are
    op 2.  Returns the frames; the caller advances its sequence counter by
    ``len(frames)``."""
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("TP 2.0 payload longer than 65535 bytes")
    body = len(payload).to_bytes(LENGTH_PREFIX, "big") + payload
    chunks = [body[i:i + DATA_PER_FRAME] for i in range(0, len(body), DATA_PER_FRAME)]
    frames = []
    for n, chunk in enumerate(chunks, 1):
        if n == len(chunks):
            op = DataOp.ACK_LAST
        elif n % block_size == 0:
            op = DataOp.ACK_MORE
        else:
            op = DataOp.NOACK_MORE
        seq = (first_seq + n - 1) & 0x0F
        frames.append(bytes([(op << 4) | seq]) + chunk)
    return frames


def build_ack(next_seq: int, ready: bool = True) -> bytes:
    op = DataOp.ACK_READY if ready else DataOp.ACK_NOT_READY
    return bytes([(op << 4) | (next_seq & 0x0F)])


def frame_op(data: bytes) -> int:
    return data[0] >> 4


def frame_seq(data: bytes) -> int:
    return data[0] & 0x0F


class Reassembler:
    """Collects the ECU's data frames into one KWP payload [FMT]."""

    def __init__(self, expected_seq: int = 0):
        self.expected_seq = expected_seq
        self._buf = bytearray()
        self.complete = False

    def feed(self, data: bytes) -> bool:
        """Add a data frame.  Returns True when the frame wants an ACK.
        Raises TP20Error on a sequence error."""
        op, seq = frame_op(data), frame_seq(data)
        if op not in DATA_OPS:
            raise TP20Error(f"not a data frame: {data.hex()}")
        if seq != self.expected_seq:
            raise TP20Error(f"TP 2.0 sequence error: expected {self.expected_seq}, got {seq}")
        self.expected_seq = (seq + 1) & 0x0F
        self._buf += data[1:]
        if op in (DataOp.ACK_LAST, DataOp.NOACK_LAST):
            self.complete = True
        return op in (DataOp.ACK_MORE, DataOp.ACK_LAST)

    def payload(self) -> bytes:
        if len(self._buf) < LENGTH_PREFIX:
            raise TP20Error("TP 2.0 message shorter than its length prefix")
        n = int.from_bytes(self._buf[:LENGTH_PREFIX], "big")
        body = bytes(self._buf[LENGTH_PREFIX:])
        if len(body) < n:
            raise TP20Error(f"TP 2.0 message truncated: length {n}, got {len(body)}")
        return body[:n]


# ── The channel ───────────────────────────────────────────────────────────────

class TP20Channel:
    """One TP 2.0 connection to one ECU over a ``RawCANBus``.

    Usage:
        ch = TP20Channel(bus)
        await ch.connect(LOGICAL_ADDRESS_ENGINE)
        reply = await ch.transact(bytes([0x1A, 0x87]))   # KWP service payload in and out
        await ch.disconnect()
    """

    def __init__(self, bus: RawCANBus, *, block_size: int = DEFAULT_BLOCK_SIZE,
                 t1_ms: float = DEFAULT_T1_MS, t3_ms: float = DEFAULT_T3_MS,
                 keepalive_interval_s: float = KEEPALIVE_INTERVAL_S,
                 ecu_tx_id: int = PREFERRED_ECU_TX_ID,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.bus = bus
        self.block_size = block_size          # our receive block size (what we ask the ECU)
        self.t1_ms = t1_ms
        self.t3_ms = t3_ms
        self.keepalive_interval_s = keepalive_interval_s
        self.ecu_tx_id = ecu_tx_id
        self._clock = clock
        self._sleep = sleep
        self.ids: ChannelIds | None = None
        self.ecu_params: ChannelParams | None = None
        self.logical_address = LOGICAL_ADDRESS_ENGINE
        self.tx_seq = 0
        self.rx_seq = 0
        self._last_activity = 0.0
        self.stats = {"frames_sent": 0, "frames_received": 0, "keepalives": 0}

    @property
    def connected(self) -> bool:
        return self.ids is not None

    # ── low level ─────────────────────────────────────────────────────────

    async def _send(self, can_id: int, data: bytes) -> None:
        await self.bus.can_send(can_id, data)
        self.stats["frames_sent"] += 1
        self._last_activity = self._clock()

    async def _recv_from_ecu(self, timeout_ms: int) -> bytes:
        """Next frame on our RX ID, with the ECU's own control traffic handled:
        an A3 channel test is answered with our parameters, an A1 (reply to a
        keep-alive of ours) is recorded, an A8 ends the channel."""
        assert self.ids is not None
        deadline = self._clock() + timeout_ms / 1000.0
        while True:
            remaining = max(1, int((deadline - self._clock()) * 1000))
            try:
                can_id, data = await self.bus.can_recv(remaining)
            except InterfaceError as e:
                raise TP20Error(f"TP 2.0: no frame from the ECU within {timeout_ms} ms") from e
            self.stats["frames_received"] += 1
            self._last_activity = self._clock()
            if can_id != self.ids.tester_rx or not data:
                continue
            if data[0] == Opcode.CHANNEL_TEST:
                await self._send(self.ids.tester_tx, self._our_params(Opcode.PARAMS_RESPONSE))
                continue
            if data[0] == Opcode.PARAMS_RESPONSE:
                self.ecu_params = parse_params(data)
                continue
            if data[0] == Opcode.DISCONNECT:
                self.ids = None
                raise TP20Error("TP 2.0: the ECU closed the channel (A8)")
            if data[0] == Opcode.BREAK:
                raise TP20Error("TP 2.0: the ECU sent a break (A4)")
            return data

    def _our_params(self, opcode: int) -> bytes:
        return build_params(opcode, self.block_size, self.t1_ms, self.t3_ms)

    # ── connection management ─────────────────────────────────────────────

    async def connect(self, logical_address: int = LOGICAL_ADDRESS_ENGINE) -> ChannelIds:
        """Channel setup on 0x200, then the parameter exchange A0 -> A1."""
        self.logical_address = logical_address
        response_id = SETUP_RESPONSE_BASE + logical_address
        await self.bus.can_set_rx_ids((response_id,))
        await self._send(BROADCAST_ID, build_setup_request(logical_address, self.ecu_tx_id))
        deadline = self._clock() + SETUP_TIMEOUT_MS / 1000.0
        while True:
            remaining = max(1, int((deadline - self._clock()) * 1000))
            try:
                can_id, data = await self.bus.can_recv(remaining)
            except InterfaceError as e:
                raise TP20Error(
                    f"TP 2.0: no channel setup response on 0x{response_id:03X} within "
                    f"{SETUP_TIMEOUT_MS} ms (is the ECU powered, is the bus 500 kbit/s?)") from e
            if can_id == response_id:
                break
        self.ids = parse_setup_response(data)
        self.tx_seq = self.rx_seq = 0
        await self.bus.can_set_rx_ids((self.ids.tester_rx,))
        await self._send(self.ids.tester_tx, self._our_params(Opcode.PARAMS_REQUEST))
        reply = await self._recv_control(Opcode.PARAMS_RESPONSE, RESPONSE_TIMEOUT_MS)
        self.ecu_params = parse_params(reply)
        return self.ids

    async def _recv_control(self, opcode: int, timeout_ms: int) -> bytes:
        assert self.ids is not None
        deadline = self._clock() + timeout_ms / 1000.0
        while True:
            remaining = max(1, int((deadline - self._clock()) * 1000))
            try:
                can_id, data = await self.bus.can_recv(remaining)
            except InterfaceError as e:
                raise TP20Error(f"TP 2.0: no 0x{opcode:02X} frame within {timeout_ms} ms") from e
            self.stats["frames_received"] += 1
            if can_id == self.ids.tester_rx and data and data[0] == opcode:
                self._last_activity = self._clock()
                return data
            if can_id == self.ids.tester_rx and data and data[0] == Opcode.DISCONNECT:
                self.ids = None
                raise TP20Error("TP 2.0: the ECU closed the channel (A8)")

    async def keepalive(self) -> ChannelParams:
        """Channel test A3; the ECU answers with its parameters (A1)."""
        self._require_connected()
        await self._send(self.ids.tester_tx, bytes([Opcode.CHANNEL_TEST]))
        self.stats["keepalives"] += 1
        self.ecu_params = parse_params(await self._recv_control(Opcode.PARAMS_RESPONSE,
                                                                RESPONSE_TIMEOUT_MS))
        return self.ecu_params

    async def disconnect(self) -> None:
        """A8; the ECU should answer with its own A8.  Tolerates silence."""
        if self.ids is None:
            return
        try:
            await self._send(self.ids.tester_tx, bytes([Opcode.DISCONNECT]))
            try:
                await self._recv_control(Opcode.DISCONNECT, 500)
            except TP20Error:
                pass
        finally:
            self.ids = None

    def _require_connected(self) -> None:
        if self.ids is None:
            raise TP20Error("TP 2.0 channel is not connected")

    # ── data transfer ─────────────────────────────────────────────────────

    async def _wait_ack(self, expected_next_seq: int) -> None:
        """Wait T1 for ``B<n>``; ``9<n>`` (not ready) makes us wait again."""
        timeout = int(self.t1_ms)
        for _ in range(ACK_NOT_READY_RETRIES):
            try:
                data = await self._recv_from_ecu(timeout)
            except TP20Error as e:
                raise TP20Error(f"TP 2.0: acknowledgement lost (no ACK within T1 = {self.t1_ms} ms)") from e
            op, seq = frame_op(data), frame_seq(data)
            if op in DATA_OPS:
                raise TP20Error(f"TP 2.0: ECU sent data while we waited for an ACK: {data.hex()}")
            if op not in ACK_OPS:
                continue
            if seq != expected_next_seq:
                raise TP20Error(f"TP 2.0: ACK for sequence {seq}, expected {expected_next_seq}")
            if op == DataOp.ACK_READY:
                return
            await self._sleep(self.t3_ms / 1000.0)
        raise TP20Error("TP 2.0: ECU kept answering 'not ready'")

    async def send_message(self, payload: bytes) -> None:
        """Send one KWP payload as data frames, honouring the ECU's block size."""
        self._require_connected()
        bs = self.ecu_params.block_size if self.ecu_params and self.ecu_params.block_size else self.block_size
        frames = segment(payload, self.tx_seq, bs)
        for frame in frames:
            await self._send(self.ids.tester_tx, frame)
            self.tx_seq = (frame_seq(frame) + 1) & 0x0F
            if frame_op(frame) in (DataOp.ACK_MORE, DataOp.ACK_LAST):
                await self._wait_ack(self.tx_seq)
            elif self.t3_ms:
                await self._sleep(self.t3_ms / 1000.0)

    async def receive_message(self, timeout_ms: int = RESPONSE_TIMEOUT_MS) -> bytes:
        """Receive one KWP payload, acknowledging blocks as the ECU asks."""
        self._require_connected()
        rx = Reassembler(self.rx_seq)
        first = True
        while not rx.complete:
            data = await self._recv_from_ecu(timeout_ms if first else int(self.t1_ms * 4))
            first = False
            if frame_op(data) not in DATA_OPS:
                continue          # a stray ACK or unknown control frame
            wants_ack = rx.feed(data)
            self.rx_seq = rx.expected_seq
            if wants_ack:
                await self._send(self.ids.tester_tx, build_ack(self.rx_seq))
        return rx.payload()

    async def transact(self, payload: bytes, timeout_ms: int = RESPONSE_TIMEOUT_MS) -> bytes:
        """KWP request in, KWP response out.  A keep-alive precedes the request
        when the channel has been idle for ``keepalive_interval_s``."""
        self._require_connected()
        if self._clock() - self._last_activity >= self.keepalive_interval_s:
            await self.keepalive()
        await self.send_message(payload)
        return await self.receive_message(timeout_ms)
