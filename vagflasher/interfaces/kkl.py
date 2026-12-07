"""
KKLInterface — KWP2000 over K-line through a dumb KKL cable (FTDI / CH340
USB-serial with a K-line transceiver), no J2534 driver, no firmware.

The cable is a plain UART on the K-line, so this module does what a J2534
device or the Cerberus K-line head does in hardware:

  * ISO 14230-2 fast init: bus idle (W5, 300 ms), K-line low 25 ms through
    the serial break, high 25 ms, then StartCommunication (0x81) with a
    3-byte physical header.  Header targets are tried in order
    (``kwp.FASTINIT_PHYSICAL_TARGETS``: 0x10, 0x01, 0x11).
  * 5-baud slow init as the alternative: the address is bit-banged with the
    break at 200 ms per bit as 8N1 (8 data bits, bit 7 = 0, no parity bit:
    the ME7 5-baud receiver compares the whole byte with its address table
    and ignores parity, so 7O1 would send 0x11 as 0x91, which never matches;
    NefMoto/NefMotoOpenSource issue #125, docs/KWP2000.md), the ECU answers
    ``55 KB1 KB2``, the tester returns ``~KB2`` after W4 and the ECU may echo
    the inverted address.  KWP1281 key bytes (01 8A) are refused: this
    interface speaks KWP2000 only.
  * Framing with ``kwp.build_frame`` / ``kwp.split_frame``: the 3-byte header
    for StartCommunication, then the 1-byte header when key byte 1 has HB0
    set (an ME7.5 with EF 8F answers ``02 10 81 93`` with ``02 50 81 D3``),
    otherwise the 3-byte header with the length in the format byte.  Replies
    in any header form are parsed.
  * K-line echo: the cable's RX sees its own TX.  Whether this adapter
    echoes is decided on the first frame written and then trusted.
  * A fast init that gets no reply falls back once to 5-baud at 0x01: an
    ME7 left in its programming kernel answers only there.
  * ``receive()`` waits for a further reply without sending (after
    ``7F xx 78`` responsePending), ``reconnect()`` redoes the init on the
    address that answered (ME7.1.1 drops the link after 0x85).

Bench, 2026-12-02: FT232R KKL on Linux (/dev/ttyUSB0), Bosch ME7.5
06AUNI032BT.  Fast init answers only at header 0x10 and only with the
length in the format byte (``80 10 F1 01 81 03`` gets ``7F 81 11``);
``81 10 F1 81 03`` -> ``83 F1 10 C1 EF 8F C3`` (KW 2031); 1-byte header
accepted afterwards; StopCommunication 0x82 -> C2 frees the ECU at once
while stopDiagnosticSession 0x20 is refused (NRC 0x11).  The timing was
measured on the wire: break held 25.8 ms, request 51 ms after the falling
edge.  A 16 ms FTDI latency timer is fine at 10400 baud.

Serial work is blocking pyserial run in a worker thread under one lock, so
the async interface contract holds and two coroutines cannot interleave
bytes on the K-line.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import serial
import serial.tools.list_ports

from ..protocols import kwp2000 as kwp
from .base import BaseInterface, InterfaceError

log = logging.getLogger(__name__)

DEFAULT_BAUD = 10400
READ_POLL_S = 0.05            # fixed Serial.timeout; deadlines loop over it
W5_IDLE_S = 0.300             # bus idle before the fast-init wake-up pattern
TINIL_S = 0.025               # K-line low
TWUP_S = 0.025                # K-line high before StartCommunication
SLOW_RETRY_GAP_S = 2.0        # before the next 5-baud address (generous; not measured)
W4_S = 0.030                  # key byte 2 -> inverted key byte 2 (25..50 ms)
SLOW_BIT_S = 0.200            # 5 baud
P3_MIN_S = 0.0                # extra gap before a request; the bench ECU needs none
FAST_INIT_REPLY_MS = 1000
RECONNECT_GAP_S = 0.300
KERNEL_WAKE_ADDRESS = 0x01     # 5-baud address an ME7 programming kernel answers
STOP_COMMUNICATION = getattr(kwp.Service, "STOP_COMMUNICATION", 0x82)   # ISO 14230-2 §6.3

KKL_USB_IDS = {(0x0403, 0x6001): "FTDI FT232R", (0x1A86, 0x7523): "CH340"}


class KKLError(InterfaceError):
    pass


class KKLNoResponse(KKLError):
    """No frame arrived within the timeout."""


@dataclass
class KKLPort:
    device: str
    description: str
    vid: int | None
    pid: int | None

    @property
    def kind(self) -> str:
        return KKL_USB_IDS.get((self.vid, self.pid), "")


def list_ports() -> list[KKLPort]:
    """Serial ports, KKL-looking ones (FTDI / CH340 USB serial) first."""
    out = []
    for p in serial.tools.list_ports.comports():
        out.append(KKLPort(p.device, p.description or "", p.vid, p.pid))
    out.sort(key=lambda k: (not k.kind, k.device))
    return out


def find_port() -> str:
    """The one KKL-looking port, or an error that names the candidates."""
    kkl = [p for p in list_ports() if p.kind]
    if len(kkl) == 1:
        return kkl[0].device
    if not kkl:
        raise KKLError("No FTDI/CH340 USB-serial port found; pass --port")
    raise KKLError("Several KKL-looking ports: " + ", ".join(f"{p.device} ({p.kind})" for p in kkl)
                   + "; pass --port")


class KKLInterface(BaseInterface):
    """KWP2000 over K-line on a dumb KKL cable (see module docstring)."""

    def __init__(
        self,
        port: str = "auto",
        *,
        baud: int = DEFAULT_BAUD,
        init: str = "fast",
        targets: tuple[int, ...] = kwp.FASTINIT_PHYSICAL_TARGETS,
        slow_address: int | None = None,
        tester_address: int = kwp.TESTER_ADDRESS,
        p3_s: float = P3_MIN_S,
        kernel_fallback: bool = True,
    ):
        if init not in ("fast", "slow"):
            raise KKLError("KKL: init must be 'fast' or 'slow'")
        self.port = port
        self.baud = baud
        self.init = init
        self.targets = tuple(targets)
        self.slow_address = slow_address
        self.tester_address = tester_address
        self.p3_s = p3_s
        self.kernel_fallback = kernel_fallback
        self.woke_kernel = False
        self.ecu_address: int = self.targets[0] if self.targets else kwp.ECU_PHYSICAL_ADDRESS
        self.key_bytes: bytes = b""
        self.one_byte_header: bool = False
        self._ser: serial.Serial | None = None
        self._echo: bool | None = None
        self._pending: bytes = b""
        self._lock: asyncio.Lock | None = None

    # ── lifecycle ───────────────────────────────────────────────────────────

    async def open(self) -> None:
        if self.port == "auto":
            self.port = find_port()
        self._lock = asyncio.Lock()
        try:
            self._ser = await asyncio.to_thread(
                serial.Serial, self.port, self.baud, bytesize=8, parity="N",
                stopbits=1, timeout=READ_POLL_S)
        except (serial.SerialException, OSError) as e:
            raise KKLError(f"KKL: cannot open {self.port}: {e}") from e
        try:
            if self.init == "slow":
                await self.five_baud_init(self.slow_address)
            else:
                try:
                    await self.fast_init(self.targets)
                except KKLError as fast_err:
                    if not self.kernel_fallback:
                        raise
                    await self._kernel_wake(fast_err)
        except Exception:
            await self.close()
            raise

    async def _kernel_wake(self, fast_err: KKLError) -> None:
        """An ME7 left in its programming kernel (after 10 85, until the next
        power cycle) ignores fast init and answers only a 5-baud init at 0x01
        (bench 4B0906018CM and 06A906032DL).  Try that once before giving up;
        later reconnects then use the same wake."""
        log.info("KKL: no fast-init reply; trying 5-baud at 0x%02X (ME7 programming kernel)", KERNEL_WAKE_ADDRESS)
        await asyncio.sleep(SLOW_RETRY_GAP_S)
        try:
            await self.five_baud_init(KERNEL_WAKE_ADDRESS)
        except KKLError as e:
            raise KKLError(f"{fast_err}; 5-baud at 0x{KERNEL_WAKE_ADDRESS:02X} (programming kernel): {e}") from e
        self.init, self.slow_address = "slow", KERNEL_WAKE_ADDRESS
        self.woke_kernel = True

    async def close(self) -> None:
        ser = self._ser
        if ser is None:
            return
        try:
            if self.key_bytes:
                # StopCommunication frees the ECU at once (bench: C2); the
                # ME7.5 refuses stopDiagnosticSession 0x20 and stays busy.
                try:
                    await asyncio.to_thread(self._exchange, self._frame(bytes([STOP_COMMUNICATION])), 500)
                except KKLError:
                    pass
        finally:
            self._ser = None
            self.key_bytes = b""
            self._echo = None
            await asyncio.to_thread(ser.close)

    # ── init ────────────────────────────────────────────────────────────────

    def _wake_fast(self) -> None:
        ser = self._require()
        time.sleep(W5_IDLE_S)
        ser.reset_input_buffer()
        self._pending = b""
        ser.break_condition = True
        time.sleep(TINIL_S)
        ser.break_condition = False
        time.sleep(TWUP_S)
        ser.reset_input_buffer()          # the break itself shows up as a stray 00

    def _start_communication(self, tgt: int) -> bytes | None:
        """Wake-up pattern + StartCommunication at header target ``tgt``.
        Returns the key bytes, or None when the target does not answer."""
        self._wake_fast()
        req = kwp.build_frame(kwp.req_start_communication(), target=tgt,
                              source=self.tester_address, one_byte_header=False)
        reply = self._exchange(req, FAST_INIT_REPLY_MS, allow_empty=True)
        if not reply:
            log.debug("KKL: no StartCommunication reply at 0x%02X", tgt)
            return None
        try:
            payload, _ = kwp.split_frame(reply)
            resp = kwp.parse_response(payload)
        except ValueError as e:
            log.debug("KKL: bad StartCommunication reply at 0x%02X: %s (%s)", tgt, reply.hex(), e)
            return None
        if not resp.ok or resp.service != kwp.Service.START_COMMUNICATION or len(resp.data) < 2:
            log.debug("KKL: unexpected StartCommunication reply at 0x%02X: %s", tgt, payload.hex())
            return None
        return resp.data[:2]

    async def fast_init(self, targets: tuple[int, ...] | None = None) -> bytes:
        order = tuple(targets) if targets else self.targets
        for tgt in order:
            kb = await self._locked(self._start_communication, tgt)
            if kb is not None:
                self.ecu_address = tgt
                self._apply_key_bytes(kb)
                log.info("KKL: fast init at header 0x%02X, key bytes %s (KW %d)",
                         tgt, kb.hex(" "), kwp_keyword(kb))
                return self.key_bytes
        raise KKLError(f"KKL: fast init got no StartCommunication reply at header targets "
                       f"{[f'0x{t:02X}' for t in order]} on {self.port}; ECU off, K-line not "
                       "connected, or the ECU only speaks KWP1281 (try --init slow or KWPBridge)")

    def _slow_init(self, address: int) -> bytes:
        ser = self._require()
        if not 0 <= address <= 0x7F:
            raise KKLError(f"KKL: 5-baud address 0x{address:02X} out of range (0x00-0x7F)")
        bits = [(address >> i) & 1 for i in range(8)]  # 8N1, LSB first; bit 7 is 0
        time.sleep(W5_IDLE_S)
        ser.reset_input_buffer()
        self._pending = b""
        for level in [0] + bits + [1]:
            ser.break_condition = (level == 0)
            time.sleep(SLOW_BIT_S)
        ser.break_condition = False
        ser.reset_input_buffer()
        sync = self._read_exact(1, 1.0)
        if sync != b"\x55":
            raise KKLError(f"KKL: 5-baud init at 0x{address:02X}: no sync byte "
                           f"(got {sync.hex() or 'nothing'})")
        kb = self._read_exact(2, 1.0)
        if len(kb) < 2:
            raise KKLError(f"KKL: 5-baud init at 0x{address:02X}: key bytes incomplete ({kb.hex()})")
        if (kb[0] & 0x7F, kb[1] & 0x7F) == tuple(b & 0x7F for b in kwp.KWP1281_KEY_BYTES):
            raise KKLError(f"KKL: 5-baud init at 0x{address:02X} answered KWP1281 (keys {kb.hex()}), "
                           "not KWP2000; use fast init, or KWPBridge for KWP1281")
        time.sleep(W4_S)
        self._write(bytes([~kb[1] & 0xFF]))
        inv = self._read_exact(1, 0.3)                 # ISO 14230-2: ECU may send ~address
        if inv and inv[0] != (~address & 0xFF):
            self._pending = inv + self._pending
        return bytes(kb)

    async def five_baud_init(self, address: int | None = None) -> bytes:
        """5-baud init at ``address``, else ``slow_address``, else each of
        ``kwp.SLOWINIT_AUTO_ORDER`` until one answers KWP2000."""
        if address is None:
            address = self.slow_address
        order = (address,) if address is not None else kwp.SLOWINIT_AUTO_ORDER
        errors = []
        for i, addr in enumerate(order):
            if i:
                await asyncio.sleep(SLOW_RETRY_GAP_S)   # let a refused wake time out
            try:
                kb = await self._locked(self._slow_init, addr)
                break
            except KKLError as e:
                errors.append(str(e))
                log.info("%s", e)
        else:
            raise KKLError("; ".join(errors) if len(errors) > 1 else errors[0])
        self.ecu_address = addr
        self._apply_key_bytes(kb)
        log.info("KKL: 5-baud init at 0x%02X, key bytes %s (KW %d)", addr, kb.hex(" "), kwp_keyword(kb))
        return self.key_bytes

    async def reconnect(self) -> None:
        await asyncio.sleep(RECONNECT_GAP_S)
        if self.init == "slow":
            await self.five_baud_init(self.ecu_address)
        else:
            await self.fast_init((self.ecu_address,) + tuple(t for t in self.targets if t != self.ecu_address))

    def _apply_key_bytes(self, kb: bytes) -> None:
        self.key_bytes = bytes(kb)
        self.one_byte_header = kwp.one_byte_header_supported(self.key_bytes)

    # ── BaseInterface ───────────────────────────────────────────────────────

    async def transact(self, request: bytes, timeout_ms: int = 2000) -> bytes:
        request = bytes(request)
        if not request:
            raise KKLError("KKL: empty KWP request")
        if len(request) > kwp.MAX_PAYLOAD:
            raise KKLError(f"KKL: KWP payload of {len(request)} bytes exceeds ISO 14230-2's {kwp.MAX_PAYLOAD}")
        reply = await self._locked(self._exchange, self._frame(request), timeout_ms)
        return self._unframe(reply)

    async def receive(self, timeout_ms: int = 2000) -> bytes:
        """Wait for a further reply without sending (after 7F xx 78)."""
        reply = await self._locked(self._read_frame, timeout_ms / 1000.0)
        if not reply:
            raise KKLNoResponse(f"KKL: no further K-line reply within {timeout_ms} ms")
        return self._unframe(reply)

    # ── framing ─────────────────────────────────────────────────────────────

    def _frame(self, payload: bytes) -> bytes:
        return kwp.build_frame(payload, target=self.ecu_address, source=self.tester_address,
                               one_byte_header=self.one_byte_header, with_checksum=True)

    @staticmethod
    def _unframe(reply: bytes) -> bytes:
        try:
            payload, _ = kwp.split_frame(reply, has_checksum=True)
        except ValueError as e:
            raise KKLError(f"KKL: bad KWP frame {reply.hex()}: {e}") from e
        return payload

    # ── blocking serial layer (worker thread, under self._lock) ─────────────

    async def _locked(self, fn, *args):
        assert self._lock is not None, "KKL: open() first"
        async with self._lock:
            return await asyncio.to_thread(fn, *args)

    def _require(self) -> serial.Serial:
        if self._ser is None:
            raise KKLError("KKL: port not open")
        return self._ser

    def _write(self, data: bytes) -> None:
        """Write and swallow the K-line echo.  Echo presence is decided on the
        first write after an init and then trusted, so a reply that happens
        to start with the bytes just sent is never mistaken for an echo."""
        ser = self._require()
        ser.write(data)
        if self._echo is False:
            return
        got = self._read_exact(len(data), 0.2)
        if got == data:
            if self._echo is None:
                self._echo = True
                log.debug("KKL: K-line echo present")
            return
        if self._echo is None:
            self._echo = False
            log.debug("KKL: no K-line echo on this adapter")
        self._pending = got + self._pending

    def _read_exact(self, n: int, timeout_s: float) -> bytes:
        ser = self._require()
        out = self._pending[:n]
        self._pending = self._pending[n:]
        deadline = time.monotonic() + timeout_s
        while len(out) < n:
            chunk = ser.read(n - len(out))
            if chunk:
                out += chunk
            elif time.monotonic() >= deadline:
                break
        return out

    def _read_frame(self, timeout_s: float) -> bytes:
        """One ISO 14230-2 frame in any header form, or b"" on timeout."""
        fmt = self._read_exact(1, timeout_s)
        if not fmt:
            return b""
        frame = bytearray(fmt)
        mode = fmt[0] & 0xC0
        if mode != kwp.AddressMode.NONE:
            frame += self._read_exact(2, 0.3)             # target, source
        length = fmt[0] & 0x3F
        if length == 0:
            lb = self._read_exact(1, 0.3)
            if not lb:
                raise KKLError(f"KKL: truncated frame {bytes(frame).hex()}")
            frame += lb
            length = lb[0]
        body = self._read_exact(length + 1, 0.5)          # payload + checksum
        frame += body
        if len(body) < length + 1:
            raise KKLError(f"KKL: truncated frame {bytes(frame).hex()} (expected {length} payload bytes)")
        return bytes(frame)

    def _exchange(self, frame: bytes, timeout_ms: int, *, allow_empty: bool = False) -> bytes:
        ser = self._require()
        if self.p3_s:
            time.sleep(self.p3_s)
        if self._echo is not None:
            ser.reset_input_buffer()
            self._pending = b""
        self._write(frame)
        reply = self._read_frame(timeout_ms / 1000.0)
        if not reply and not allow_empty:
            raise KKLNoResponse(f"KKL: no K-line reply to 0x{frame_sid(frame):02X} within {timeout_ms} ms")
        return reply

    def __repr__(self) -> str:
        state = f"{self.port} KW {kwp_keyword(self.key_bytes)}" if self.key_bytes else self.port
        return f"KKLInterface({state}, header 0x{self.ecu_address:02X})"


def kwp_keyword(kb: bytes) -> int:
    """Keyword from two key bytes (2031 for EF 8F)."""
    if len(kb) < 2:
        return 0
    return ((kb[1] & 0x7F) << 7) | (kb[0] & 0x7F)


def frame_sid(frame: bytes) -> int:
    """Service ID inside a built request frame, for messages."""
    try:
        payload, _ = kwp.split_frame(frame, has_checksum=True)
        return payload[0]
    except (ValueError, IndexError):
        return 0
