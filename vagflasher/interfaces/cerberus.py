"""
CerberusCAN interface: drives a CerberusCAN / Orthrus board (Teensy 4.x
tri-head VCI, https://github.com/dspl1236/CerberusCAN, MIT) through its ASCII
command port over USB serial, so all three VAGFlasher platforms can use it:

  mode="uds"    ME17 / EDC17: UDS over ISO-TP, framed on the board (Head 1 or 2)
  mode="tp20"   MED9.1: KWP2000 over VW TP 2.0, transport on the board
  mode="kline"  ME7: KWP2000 over K-line (Head 3), PROVISIONAL / bench-untested

Wire protocol (CerberusCAN firmware 0.9.25, ``src/main.cpp``; line numbers
below refer to commit d630c4c, re-read 2026-12-01):

  USB CDC at 115200, ASCII, one command per line terminated by ``\\n``
  (``loop()``: the line buffer ``inbuf`` is dispatched on ``\\n``).  Replies
  are one line each: ``OK:<hex>`` | ``ERR:<reason>`` | ``RX:<id>:<hex>``...
  then ``DONE:<n>`` | ``PONG`` | ``CERBERUS:<ver> board=T4.0|T4.1 product=...
  CAN1=<baud> CAN2=<baud> tmo=<ms> respmax=4096 monring=<n> [kline2=raw]``
  (``INFO`` handler, main.cpp 1026-1043).  Commands are split on ``:`` into
  at most 6 parts (main.cpp 769-775, 961-962).

  UDS   ``UDS:<bus>:<TX>:<RX>:<HEX>`` (main.cpp 1437-1448; IDs hex, bus 1|2;
        request buffer 520 bytes, ``ERR:hex (too long / odd)`` beyond it).
        ``do_uds`` answers ``OK:<hex>`` with the response payload, a negative
        response as ``OK:7F....``, handles 0x78 pending on the board, waits
        UDS_TIMEOUT_MS = 6000 per frame (``include/cerberus_config.h:27``),
        response buffer 4096 bytes (also reported as ``respmax`` by INFO).
        Errors: ``ERR:tx-fail``, ``ERR:no-flow-control``, ``ERR:no-response
        (...)``, ``ERR:partial:<got>/<total> (...)``.
  TP20  ``TP20:<bus>:<DEST hex>:<HEX>`` -> ``OK:<hex>`` KWP payload (main.cpp
        1371-1435; transport 655-770).  Request buffer 520, response buffer
        1024 bytes, per-request window UDS_TIMEOUT_MS.  Errors:
        ``ERR:tp20-connect (...)``, ``ERR:tp20-send (no block ack)``,
        ``ERR:tp20-timeout``.  The channel stays open across requests with a
        firmware keep-alive; ``TP20:CLOSE`` -> ``OK:tp20-closed``; a bare
        ``TP20`` reports ``TP20:bus=.. dest=.. rx=.. tx=..`` or
        ``TP20:closed``.  Verified live on 958.2 Cayenne comfort modules
        (commits f8a8c0c, d630c4c), not yet on an engine ECU.
  KWP   Head 3, main.cpp 780-852 (transport) and 970-1000 (handler).
        **BENCH-UNTESTED in the firmware itself** (its own words, line 781;
        the K-line transceiver is not fitted yet), so everything in
        ``mode="kline"`` is PROVISIONAL.
        ``KWP:baud:<n>`` -> ``OK:kwp-baud=<n>`` (default 10400).
        ``KWP:fast[:tgt hex]`` -> ``OK:kwp-fast-ready ...``: the board only
        does the wake-up pattern (300 ms idle high, 25 ms low, 25 ms high,
        UART up, 300 ms wait); the host must then send StartCommunication
        itself.  ``KWP:slow:<addr hex>`` -> ``OK:kwp-slowinit <hex>``: 5-baud
        address, then whatever arrived within 600 ms (sync 0x55 + key bytes);
        the board does NOT send the inverted key byte 2 that ISO 14230-2
        §5.2.4.2.2 requires within W4, so the 5-baud init is incomplete.
        ``KWP:<hex>`` -> the board wraps the payload as ``80 tgt F1 len
        payload cks`` (fixed 4-byte header with explicit length byte), waits
        500 ms for the first reply byte (60 ms inter-byte gap), and answers
        ``OK:<hex>`` with the reply payload or ``ERR:no-response``.  It
        assumes the reply also has the 4-byte header and reads the length
        from byte 3 (``kl_kwp``, lines 835-850); a reply with the length in
        the format byte (``83 F1 01 C1 EF 8F cks``) is therefore returned
        without its first payload byte.
        ``KWP:raw:<hex>`` -> sends the bytes as given (echo swallowed) and
        answers ``OK:<hex>`` with everything that arrived in the same 500 ms
        window, or ``OK:(no response)``.  Buffers are 264 bytes each way.
        ``KWP:off``; ``ERR:kwp-not-initialized``; ``ERR:kline-busy`` while
        the second USB CDC port (the always-transparent KKL cable) is open.

K-line framing choice.  The ME7 platform and ``protocols/kwp2000.py`` work in
service payloads (SID + parameters), exactly what ``KWP:<hex>`` takes and
returns; but the firmware's reply parser (above) cannot be trusted with the
header form the ECU actually uses, which no capture of this project pins
down.  ``kline_framing="raw"`` (default) therefore builds the ISO 14230-2
frame on the host with ``kwp.build_frame`` (same header rules as the J2534
path: 1-byte header when the key bytes allow it, software checksum) and
sends it with ``KWP:raw``, then ``kwp.split_frame`` parses whatever header
form comes back.  ``kline_framing="firmware"`` sends ``KWP:<hex>`` and
trusts the board.  Fast init always uses ``KWP:raw`` for the
StartCommunication frame, because its reply (``83 F1 tgt C1 KB1 KB2``) is
exactly the form the firmware parser mangles.

What the Cerberus K-line head cannot carry for ME7 (PROVISIONAL list, from
the firmware constants, not from a bench run):

  * Any reply whose first byte arrives later than 500 ms after the request
    (``kl_recv(..., 500)``): the ECU normally answers within P2 (<= 50 ms)
    and signals a slow step with 7F xx 78, so the normal flash steps fit;
    the host ``timeout_ms`` cannot extend the board's window.  A later
    7F xx 78 final answer is collected by ``receive()``, which polls
    ``KWP:raw:`` (send nothing, listen 500 ms) until ``timeout_ms``.
  * Frames longer than 264 bytes.  ME7 TransferData blocks are at most
    ``kwp.MAX_PAYLOAD`` = 255 payload bytes = 260 bytes framed, so they fit;
    the limit is enforced before sending with a clear error.
  * The fast-init timing: ISO 14230-2 §5.2.4.2.3 has the StartCommunication
    request follow the 25 ms / 25 ms wake-up pattern directly; the board
    waits 300 ms and then a USB round trip before the host's frame goes
    out.  Whether ME7 still answers is PROVISIONAL.
  * 5-baud init: incomplete on the board (no inverted KB2), see above.
  * A faster programming baud: ``KWP:baud`` reconfigures the UART, but the
    ME7 platform stays at 10400 anyway.

All serial I/O runs on a reader thread plus ``asyncio.to_thread`` for each
command, so the event loop is never blocked.  Tests inject a fake serial
object through ``serial_factory`` and never open a real port.

Device identity for ``port="auto"``: PJRC VID 0x16C0, PID 0x048B (dual
serial), USB product string "CerberusCAN" (T4.1) or "Orthrus" (T4.0),
manufacturer "dspl1236" (``host/detect_teensy.py``).  The board enumerates
two COM ports; the command port is the first interface, the other is the
transparent K-line CDC.  The Console pairs them by USB serial number and
probes with ``INFO`` to tell which is which (``host/cerberus_console.py``
397-420, 524-533); this module does the same.
"""
from __future__ import annotations

import asyncio
import queue
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..protocols import kwp2000 as kwp
from ..protocols.tp20 import LOGICAL_ADDRESS_ENGINE
from .base import BaseInterface, InterfaceError

# ── Firmware constants (CerberusCAN d630c4c) ─────────────────────────────────

SERIAL_BAUD = 115200            # Serial.begin(115200), main.cpp setup()
PJRC_VID = 0x16C0               # host/detect_teensy.py PJRC_VID
DUAL_SERIAL_PID = 0x048B        # host/detect_teensy.py PJRC_PID: "Dual Serial <-- CerberusCAN/Orthrus"
PRODUCT_WORDS = ("cerberus", "orthrus")

UDS_REQUEST_MAX = 520           # main.cpp 1442: static uint8_t req[520]
UDS_RESPONSE_MAX = 4096         # main.cpp 336: do_uds resp[4096]; INFO respmax=4096
UDS_FIRMWARE_TIMEOUT_MS = 6000  # include/cerberus_config.h:27 UDS_TIMEOUT_MS (INFO tmo=)
TP20_REQUEST_MAX = 520          # main.cpp 1392: static uint8_t req[520]
TP20_RESPONSE_MAX = 1024        # main.cpp 1426: static uint8_t resp[1024]
KLINE_BUFFER = 264              # main.cpp 838/843/993/996: uint8_t msg[264], r[264], d[264]
KLINE_WINDOW_MS = 500           # main.cpp 843, 994: kl_recv(r, 264, 500)
KLINE_DEFAULT_BAUD = 10400      # main.cpp 784: kl_baud = 10400

DEFAULT_TX_ID = 0x7E0
DEFAULT_RX_ID = 0x7E8
DEFAULT_BUS = 1

COMMAND_TIMEOUT_S = 8.0         # host/cerberus_console.py _cmd default
COMMAND_MARGIN_S = 2.0          # added to the board's own window before we give up on a reply
PROBE_TIMEOUT_S = 1.6           # host/cerberus_console.py _probe_port default
PROBE_SETTLE_S = 0.25           # host/cerberus_console.py _probe_port: sleep after open

# First tokens of a line that ends a command (host/cerberus_console.py 654-660, plus TP20 status).
_TERMINAL_PREFIXES = ("OK:", "ERR", "DONE", "PONG", "CERBERUS:", "TP20:", "STATS:", "MODE:")

MODES = ("uds", "tp20", "kline")


# ── Exceptions ───────────────────────────────────────────────────────────────

class CerberusError(InterfaceError):
    """Any failure talking to the board (the ``ERR:`` line is in the message)."""


class CerberusTimeout(CerberusError):
    """The board did not answer a command in time."""


class CerberusTP20ConnectError(CerberusError):
    """``ERR:tp20-connect``: no D0 channel-setup reply (module absent, asleep, not routed)."""


class CerberusTP20SendError(CerberusError):
    """``ERR:tp20-send (no block ack)``: the ECU did not acknowledge a data block."""


class CerberusTP20TimeoutError(CerberusError):
    """``ERR:tp20-timeout``: no KWP reply within the board's window."""


class CerberusKLineNoResponse(CerberusError):
    """Nothing arrived on the K-line within the board's 500 ms window."""


# ── INFO line ────────────────────────────────────────────────────────────────

@dataclass
class CerberusInfo:
    """Parsed ``CERBERUS:<ver> key=value ...`` line (main.cpp 1026-1043)."""
    version: str
    board: str = ""
    product: str = ""
    can1: int | None = None
    can2: int | None = None
    tmo_ms: int = UDS_FIRMWARE_TIMEOUT_MS
    respmax: int = UDS_RESPONSE_MAX
    monring: int | None = None
    kline2: str = ""
    raw: str = ""
    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, line: str) -> CerberusInfo:
        line = line.strip()
        if not line.startswith("CERBERUS:"):
            raise ValueError(f"not an INFO line: {line!r}")
        tokens = line[len("CERBERUS:"):].split()
        if not tokens:
            raise ValueError(f"INFO line without a version: {line!r}")
        info = cls(version=tokens[0], raw=line)
        for tok in tokens[1:]:
            key, sep, val = tok.partition("=")
            if not sep:
                info.extra[tok] = ""
                continue
            k = key.lower()
            if k == "board":
                info.board = val
            elif k == "product":
                info.product = val
            elif k == "kline2":
                info.kline2 = val
            elif k in ("can1", "can2", "tmo", "respmax", "monring"):
                try:
                    n = int(val)
                except ValueError:
                    info.extra[key] = val
                    continue
                if k == "can1":
                    info.can1 = n
                elif k == "can2":
                    info.can2 = n
                elif k == "tmo":
                    info.tmo_ms = n
                elif k == "respmax":
                    info.respmax = n
                else:
                    info.monring = n
            else:
                info.extra[key] = val
        return info


# ── Serial port discovery ────────────────────────────────────────────────────

def _default_comports() -> list:
    try:
        from serial.tools import list_ports
    except ImportError as e:
        raise CerberusError("pyserial is not installed (pip install pyserial)") from e
    return list(list_ports.comports())


def _default_serial_factory(port: str, baudrate: int, timeout: float):
    try:
        import serial
    except ImportError as e:
        raise CerberusError("pyserial is not installed (pip install pyserial)") from e
    return serial.Serial(port, baudrate, timeout=timeout)


def _natural_key(name: str) -> tuple:
    return tuple(int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name))


def looks_like_cerberus(port_info) -> bool:
    """True for a PJRC dual-serial port or one whose product/description names the board."""
    vid = getattr(port_info, "vid", None)
    pid = getattr(port_info, "pid", None)
    if vid == PJRC_VID and pid == DUAL_SERIAL_PID:
        return True
    text = " ".join(str(getattr(port_info, a, "") or "")
                    for a in ("product", "description", "manufacturer", "interface")).lower()
    return any(w in text for w in PRODUCT_WORDS)


def candidate_ports(ports: Iterable) -> list[list[str]]:
    """Group the Cerberus-looking ports by USB serial number, each group sorted
    naturally (COM3 before COM10): the command port is the first interface,
    so it usually is the lower-numbered one, but only an INFO probe can tell."""
    groups: dict[str, list[str]] = {}
    for p in ports:
        if not looks_like_cerberus(p):
            continue
        sn = getattr(p, "serial_number", None) or f"?{p.device}"
        groups.setdefault(sn, []).append(p.device)
    out = [sorted(devs, key=_natural_key) for devs in groups.values()]
    out.sort(key=lambda g: _natural_key(g[0]))
    return out


# ── Serial transport ─────────────────────────────────────────────────────────

class _ReaderFailure:
    def __init__(self, exc: BaseException):
        self.exc = exc


class _SerialLink:
    """A serial port with a reader thread that splits incoming bytes into
    lines.  Everything here is synchronous; the interface calls it through
    ``asyncio.to_thread``."""

    def __init__(self, ser, port: str):
        self.ser = ser
        self.port = port
        self.lines: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._reader, name=f"cerberus-rx {port}", daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        buf = bytearray()
        while not self._stop.is_set():
            try:
                waiting = getattr(self.ser, "in_waiting", 0) or 0
                chunk = self.ser.read(max(1, waiting))
            except Exception as e:  # port vanished, USB unplugged
                if not self._stop.is_set():
                    self.lines.put(_ReaderFailure(e))
                return
            if not chunk:
                continue
            buf += chunk
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                line = bytes(buf[:nl]).decode("ascii", errors="replace").strip("\r \t")
                del buf[:nl + 1]
                if line:
                    self.lines.put(line)

    def drain(self) -> None:
        while True:
            try:
                self.lines.get_nowait()
            except queue.Empty:
                return

    def write_line(self, cmd: str) -> None:
        self.ser.write((cmd + "\n").encode("ascii"))
        flush = getattr(self.ser, "flush", None)
        if flush is not None:
            flush()

    def command(self, cmd: str, timeout_s: float) -> str:
        """Drain stale lines, send ``cmd``, return the first terminal reply line
        (``OK:``, ``ERR``, ``DONE``, ``PONG``, ``CERBERUS:``, ``TP20:``...).
        Non-terminal lines (``RX:``, monitor output) are skipped."""
        self.drain()
        self.write_line(cmd)
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CerberusTimeout(
                    f"CerberusCAN on {self.port}: no reply to {cmd.split(':')[0]!r} within {timeout_s:.1f} s"
                )
            try:
                item = self.lines.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if isinstance(item, _ReaderFailure):
                raise CerberusError(f"CerberusCAN on {self.port}: serial port failed: {item.exc}")
            if item.startswith(_TERMINAL_PREFIXES):
                return item

    def close(self) -> None:
        self._stop.set()
        try:
            self.ser.close()
        except Exception:
            pass
        self._thread.join(timeout=1.0)


def _probe_info(ser, timeout_s: float = PROBE_TIMEOUT_S) -> str | None:
    """Synchronous INFO probe on a freshly opened port (host/cerberus_console.py
    _probe_port): settle, flush, send INFO, read directly until a CERBERUS: line
    or the deadline.  Returns the INFO line or None."""
    time.sleep(PROBE_SETTLE_S)
    reset = getattr(ser, "reset_input_buffer", None)
    if reset is not None:
        reset()
    ser.write(b"INFO\n")
    deadline = time.monotonic() + timeout_s
    buf = b""
    while time.monotonic() < deadline:
        chunk = ser.read(256)
        if chunk:
            buf += chunk
            for raw in buf.split(b"\n"):
                line = raw.decode("ascii", errors="replace").strip("\r \t")
                if line.startswith("CERBERUS:"):
                    return line
    return None


# ── The interface ────────────────────────────────────────────────────────────

class CerberusInterface(BaseInterface):
    """
    VAGFlasher interface over a CerberusCAN / Orthrus board.

    Examples:
        async with CerberusInterface("auto", mode="uds") as iface:        # ME17
            resp = await iface.transact(bytes([0x22, 0xF1, 0x87]))
        async with CerberusInterface("COM7", mode="tp20") as iface:       # MED9.1
            resp = await iface.transact(bytes([0x1A, 0x9B]))
        async with CerberusInterface("auto", mode="kline") as iface:      # ME7, PROVISIONAL
            resp = await iface.transact(bytes([0x1A, 0x87]))

    ``transact`` takes and returns service payloads in every mode (UDS
    payload, or KWP SID + parameters with no header/checksum), as the other
    interfaces do.  A negative response (``7F ..``) is returned, not raised,
    so the platforms' ``parse_response`` sees it; ``ERR:`` lines raise
    ``CerberusError`` (an ``InterfaceError``).
    """

    def __init__(
        self,
        port: str = "auto",
        mode: str = "uds",
        *,
        bus: int = DEFAULT_BUS,
        tx_id: int = DEFAULT_TX_ID,
        rx_id: int = DEFAULT_RX_ID,
        tp20_dest: int = LOGICAL_ADDRESS_ENGINE,
        kline_init: str = "fast",
        kline_baud: int = KLINE_DEFAULT_BAUD,
        kline_targets: tuple[int, ...] = kwp.FASTINIT_PHYSICAL_TARGETS,
        kline_slow_address: int = kwp.SLOWINIT_KWP2000_ADDRESS,
        kline_framing: str = "raw",
        tester_address: int = kwp.TESTER_ADDRESS,
        command_timeout_s: float = COMMAND_TIMEOUT_S,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        comports: Callable[[], list] | None = None,
    ):
        mode = mode.lower()
        if mode not in MODES:
            raise CerberusError(f"CerberusCAN: unknown mode {mode!r}; use uds, tp20 or kline")
        if bus not in (1, 2):
            raise CerberusError("CerberusCAN: bus must be 1 or 2")
        if kline_init not in ("fast", "slow"):
            raise CerberusError("CerberusCAN: kline_init must be 'fast' or 'slow'")
        if kline_framing not in ("raw", "firmware"):
            raise CerberusError("CerberusCAN: kline_framing must be 'raw' or 'firmware'")
        self.port = port
        self.mode = mode
        self.bus = bus
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.tp20_dest = tp20_dest
        self.kline_init = kline_init
        self.kline_baud = kline_baud
        self.kline_targets = tuple(kline_targets)
        self.kline_slow_address = kline_slow_address
        self.kline_framing = kline_framing
        self.tester_address = tester_address
        self.command_timeout_s = command_timeout_s
        self._serial_factory = serial_factory or _default_serial_factory
        self._comports = comports or _default_comports
        self.info: CerberusInfo | None = None
        self.device: str | None = None          # the port actually opened
        self.ecu_address: int = kwp.ECU_PHYSICAL_ADDRESS
        self.key_bytes: bytes = b""
        self.one_byte_header: bool = True
        self._link: _SerialLink | None = None
        self._lock: asyncio.Lock | None = None

    # ── Open / close ────────────────────────────────────────────────────────

    def _open_port(self, device: str):
        try:
            return self._serial_factory(device, SERIAL_BAUD, 0.1)
        except CerberusError:
            raise
        except Exception as e:
            raise CerberusError(f"CerberusCAN: cannot open {device}: {e}") from e

    def _open_and_probe(self, device: str):
        """Open ``device`` and require an INFO answer; (serial, info_line) or raise."""
        ser = self._open_port(device)
        try:
            line = _probe_info(ser)
        except Exception as e:
            ser.close()
            raise CerberusError(f"CerberusCAN: {device} failed during the INFO probe: {e}") from e
        if line is None:
            ser.close()
            raise CerberusError(
                f"CerberusCAN: {device} did not answer INFO. Is this the board's command port? "
                "The board shows two COM ports; the other one is the transparent K-line CDC."
            )
        return ser, line

    def _autodetect(self):
        groups = candidate_ports(self._comports())
        if not groups:
            raise CerberusError(
                "CerberusCAN: no board found (looked for PJRC VID 16C0 / PID 048B or a product "
                "string containing Cerberus/Orthrus). Plug it in with a data cable or pass --port COMx."
            )
        failures = []
        for group in groups:
            for device in group:
                try:
                    return self._open_and_probe(device)
                except CerberusError as e:
                    failures.append(str(e))
        raise CerberusError("CerberusCAN: candidate ports found but none answered INFO:\n  "
                            + "\n  ".join(failures))

    def _connect_sync(self):
        if self.port.lower() == "auto":
            ser, line = self._autodetect()
        else:
            ser, line = self._open_and_probe(self.port)
        return ser, line

    async def open(self) -> None:
        if self._link is not None:
            return
        self._lock = asyncio.Lock()
        ser, line = await asyncio.to_thread(self._connect_sync)
        self.device = getattr(ser, "port", None) or getattr(ser, "name", None) or self.port
        try:
            self.info = CerberusInfo.parse(line)
        except ValueError as e:
            ser.close()
            raise CerberusError(f"CerberusCAN on {self.device}: {e}") from e
        self._link = _SerialLink(ser, str(self.device))
        try:
            pong = await self._cmd("PING", self.command_timeout_s)
            if pong != "PONG":
                raise CerberusError(f"CerberusCAN on {self.device}: PING answered {pong!r}")
            if self.mode == "kline":
                await self._kline_open()
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        link, self._link = self._link, None
        if link is None:
            return
        try:
            if self.mode == "tp20":
                await asyncio.to_thread(link.command, "TP20:CLOSE", self.command_timeout_s)
            elif self.mode == "kline" and self.key_bytes:
                await asyncio.to_thread(link.command, "KWP:off", self.command_timeout_s)
        except CerberusError:
            pass
        finally:
            await asyncio.to_thread(link.close)

    # ── Command plumbing ────────────────────────────────────────────────────

    def _require_link(self) -> _SerialLink:
        if self._link is None:
            raise CerberusError("CerberusCAN: not connected (call open() first)")
        return self._link

    async def _cmd(self, cmd: str, timeout_s: float) -> str:
        link = self._require_link()
        assert self._lock is not None
        async with self._lock:
            return await asyncio.to_thread(link.command, cmd, timeout_s)

    def _window_s(self, timeout_ms: int, firmware_ms: int) -> float:
        """How long to wait for the board: its own window or the caller's,
        whichever is longer, plus a margin, so a reply the board is still
        waiting for is never left in the pipe to be read as the next answer."""
        return max(timeout_ms, firmware_ms) / 1000.0 + COMMAND_MARGIN_S

    @staticmethod
    def _ok_bytes(line: str, what: str) -> bytes:
        """``OK:<hex>`` -> bytes.  Raises CerberusError on anything else."""
        if not line.startswith("OK:"):
            raise CerberusError(f"CerberusCAN: {what}: {line}")
        hexpart = line[3:].strip()
        if hexpart.startswith("(") or not hexpart:
            return b""
        try:
            return bytes.fromhex(hexpart)
        except ValueError as e:
            raise CerberusError(f"CerberusCAN: {what}: unparsable reply {line!r}") from e

    # ── UDS (ME17) ──────────────────────────────────────────────────────────

    async def _transact_uds(self, request: bytes, timeout_ms: int) -> bytes:
        if not request:
            raise CerberusError("CerberusCAN: empty UDS request")
        if len(request) > UDS_REQUEST_MAX:
            raise CerberusError(
                f"CerberusCAN: UDS request of {len(request)} bytes exceeds the board's "
                f"{UDS_REQUEST_MAX}-byte request buffer; use a smaller TransferData block"
            )
        cmd = f"UDS:{self.bus}:{self.tx_id:X}:{self.rx_id:X}:{request.hex().upper()}"
        fw_ms = self.info.tmo_ms if self.info else UDS_FIRMWARE_TIMEOUT_MS
        line = await self._cmd(cmd, self._window_s(timeout_ms, fw_ms))
        if line.startswith("ERR"):
            raise CerberusError(f"CerberusCAN: UDS 0x{request[0]:02X} on bus {self.bus} "
                                f"TX 0x{self.tx_id:X} RX 0x{self.rx_id:X}: {line}")
        data = self._ok_bytes(line, "UDS")
        if not data:
            raise CerberusError("CerberusCAN: UDS: empty OK reply")
        respmax = self.info.respmax if self.info else UDS_RESPONSE_MAX
        if len(data) > respmax:
            raise CerberusError(f"CerberusCAN: UDS reply of {len(data)} bytes exceeds respmax {respmax}")
        return data

    # ── TP 2.0 (MED9.1) ─────────────────────────────────────────────────────

    async def _transact_tp20(self, request: bytes, timeout_ms: int) -> bytes:
        if not request:
            raise CerberusError("CerberusCAN: empty TP 2.0 request")
        if len(request) > TP20_REQUEST_MAX:
            raise CerberusError(
                f"CerberusCAN: TP 2.0 request of {len(request)} bytes exceeds the board's "
                f"{TP20_REQUEST_MAX}-byte request buffer"
            )
        cmd = f"TP20:{self.bus}:{self.tp20_dest:02X}:{request.hex().upper()}"
        fw_ms = self.info.tmo_ms if self.info else UDS_FIRMWARE_TIMEOUT_MS
        line = await self._cmd(cmd, self._window_s(timeout_ms, fw_ms))
        if line.startswith("ERR"):
            where = f"dest 0x{self.tp20_dest:02X} on bus {self.bus}"
            if line.startswith("ERR:tp20-connect"):
                raise CerberusTP20ConnectError(
                    f"CerberusCAN: TP 2.0 channel setup to {where} got no reply ({line}). "
                    "Module absent, asleep, or not on this bus; MED9.1 destination 0x01 is PROVISIONAL."
                )
            if line.startswith("ERR:tp20-send"):
                raise CerberusTP20SendError(f"CerberusCAN: TP 2.0 {where}: ECU did not acknowledge "
                                            f"the request block ({line}); the board closed the channel")
            if line.startswith("ERR:tp20-timeout"):
                raise CerberusTP20TimeoutError(f"CerberusCAN: TP 2.0 {where}: no KWP reply within the "
                                               f"board's {fw_ms} ms window ({line})")
            raise CerberusError(f"CerberusCAN: TP 2.0 {where}: {line}")
        data = self._ok_bytes(line, "TP20")
        if not data:
            raise CerberusError("CerberusCAN: TP20: empty OK reply")
        if len(data) > TP20_RESPONSE_MAX:
            raise CerberusError(f"CerberusCAN: TP 2.0 reply of {len(data)} bytes exceeds the board's "
                                f"{TP20_RESPONSE_MAX}-byte response buffer")
        return data

    async def tp20_status(self) -> dict[str, str] | None:
        """Bare ``TP20`` report: ``{'bus':..,'dest':..,'rx':..,'tx':..}`` or None when closed."""
        line = await self._cmd("TP20", self.command_timeout_s)
        if line.strip() == "TP20:closed":
            return None
        if not line.startswith("TP20:"):
            raise CerberusError(f"CerberusCAN: TP20 status: {line}")
        out: dict[str, str] = {}
        for tok in line[5:].split():
            k, sep, v = tok.partition("=")
            if sep:
                out[k] = v
        return out

    # ── K-line (ME7), PROVISIONAL ───────────────────────────────────────────

    def _kline_frame(self, payload: bytes, *, target: int | None = None,
                     one_byte: bool | None = None) -> bytes:
        frame = kwp.build_frame(
            payload,
            target=self.ecu_address if target is None else target,
            source=self.tester_address,
            one_byte_header=self.one_byte_header if one_byte is None else one_byte,
            with_checksum=True,
        )
        if len(frame) > KLINE_BUFFER:
            raise CerberusError(
                f"CerberusCAN: K-line frame of {len(frame)} bytes exceeds the board's "
                f"{KLINE_BUFFER}-byte buffer; this step cannot be carried by the Cerberus K-line head"
            )
        return frame

    async def _kline_cmd(self, cmd: str, timeout_ms: int = KLINE_WINDOW_MS) -> str:
        line = await self._cmd(cmd, self._window_s(timeout_ms, KLINE_WINDOW_MS))
        if line.startswith("ERR:kline-busy"):
            raise CerberusError(
                "CerberusCAN: the K-line is owned by the board's second USB port (a program has "
                f"the transparent KKL COM port open); close it and retry ({line})"
            )
        if line.startswith("ERR:kwp-not-initialized"):
            raise CerberusError(f"CerberusCAN: K-line not initialised on the board ({line})")
        return line

    async def _kline_raw(self, frame: bytes, timeout_ms: int = KLINE_WINDOW_MS) -> bytes:
        """``KWP:raw:<hex>`` -> the bytes that arrived, b"" for ``OK:(no response)``."""
        line = await self._kline_cmd(f"KWP:raw:{frame.hex().upper()}", timeout_ms)
        return self._ok_bytes(line, "KWP:raw")

    def _apply_key_bytes(self, key_bytes: bytes) -> None:
        self.key_bytes = bytes(key_bytes)
        self.one_byte_header = kwp.one_byte_header_supported(self.key_bytes)

    async def _kline_open(self) -> None:
        line = await self._kline_cmd(f"KWP:baud:{self.kline_baud}")
        if not line.startswith("OK:kwp-baud"):
            raise CerberusError(f"CerberusCAN: KWP:baud:{self.kline_baud}: {line}")
        if self.kline_init == "slow":
            await self.five_baud_init(self.kline_slow_address)
        else:
            await self.fast_init(self.kline_targets)

    async def fast_init(self, targets: tuple[int, ...] | None = None) -> bytes:
        """ISO 14230-2 fast init: ``KWP:fast:<tgt>`` (board does the wake-up
        pattern) then the host's StartCommunication ``81 tgt F1 81 cks`` via
        ``KWP:raw``.  Targets are tried in order (0x10, 0x01, 0x11 as in the
        J2534 path); the first that answers ``83 F1 tgt C1 KB1 KB2`` wins.
        Returns the key bytes.  PROVISIONAL: see the module docstring on the
        board's 300 ms gap before the request."""
        order = tuple(targets) if targets else self.kline_targets
        last = None
        for tgt in order:
            line = await self._kline_cmd(f"KWP:fast:{tgt:02X}")
            if not line.startswith("OK:kwp-fast-ready"):
                raise CerberusError(f"CerberusCAN: KWP:fast:{tgt:02X}: {line}")
            req = kwp.build_frame(kwp.req_start_communication(), target=tgt,
                                  source=self.tester_address, one_byte_header=False,
                                  with_checksum=True)
            reply = await self._kline_raw(req)
            if not reply:
                last = f"target 0x{tgt:02X}: no response"
                continue
            try:
                payload, _info = kwp.split_frame(reply, has_checksum=True)
                resp = kwp.parse_response(payload)
            except ValueError as e:
                last = f"target 0x{tgt:02X}: bad StartCommunication reply {reply.hex()} ({e})"
                continue
            if not resp.ok or resp.service != kwp.Service.START_COMMUNICATION or len(resp.data) < 2:
                last = f"target 0x{tgt:02X}: unexpected reply {payload.hex()}"
                continue
            self.ecu_address = tgt
            self._apply_key_bytes(resp.data[:2])
            return self.key_bytes
        raise CerberusError(f"CerberusCAN: K-line fast init failed on {[hex(t) for t in order]}: {last}. "
                            "The Cerberus K-line head is bench-untested (TJA1021 not fitted).")

    async def five_baud_init(self, address: int | None = None) -> bytes:
        """``KWP:slow:<addr>`` -> ``OK:kwp-slowinit <hex>``; expects sync 0x55 and
        two key bytes in the hex.  PROVISIONAL and known-incomplete: the board
        does not send the inverted KB2 within W4 (ISO 14230-2 §5.2.4.2.2), so
        an ECU that insists on it will drop the link right after this."""
        addr = self.kline_slow_address if address is None else address
        line = await self._kline_cmd(f"KWP:slow:{addr:02X}", 1000)
        if not line.startswith("OK:kwp-slowinit"):
            raise CerberusError(f"CerberusCAN: KWP:slow:{addr:02X}: {line}")
        hexpart = line[len("OK:kwp-slowinit"):].strip()
        data = b"" if hexpart.startswith("(") else bytes.fromhex(hexpart) if hexpart else b""
        sync = data.find(0x55)
        if sync < 0 or len(data) < sync + 3:
            raise CerberusError(f"CerberusCAN: 5-baud init at 0x{addr:02X}: no sync/key bytes in "
                                f"{data.hex() or '(nothing)'}")
        kb = data[sync + 1:sync + 3]
        if (kb[0] & 0x7F, kb[1] & 0x7F) == (kwp.KWP1281_KEY_BYTES[0] & 0x7F,
                                            kwp.KWP1281_KEY_BYTES[1] & 0x7F):
            raise CerberusError(f"CerberusCAN: 5-baud init at 0x{addr:02X} answered KWP1281 "
                                f"(keys {kb.hex()}), not KWP2000. Use fast init, or address 0x11.")
        self.ecu_address = addr
        self._apply_key_bytes(kb)
        return self.key_bytes

    async def reconnect(self) -> None:
        """Re-initialise the K-line (ME7.1.1 drops it after the 0x85 session)."""
        if self.mode != "kline":
            return
        await asyncio.sleep(0.3)
        if self.kline_init == "slow":
            await self.five_baud_init(self.ecu_address)
        else:
            await self.fast_init((self.ecu_address,) + tuple(t for t in self.kline_targets
                                                              if t != self.ecu_address))

    async def _transact_kline(self, request: bytes, timeout_ms: int) -> bytes:
        if not request:
            raise CerberusError("CerberusCAN: empty KWP request")
        if len(request) > kwp.MAX_PAYLOAD:
            raise CerberusError(f"CerberusCAN: KWP payload of {len(request)} bytes exceeds ISO 14230-2's "
                                f"{kwp.MAX_PAYLOAD}; the ME7 platform must use smaller blocks")
        if self.kline_framing == "firmware":
            # 80 tgt F1 len payload cks: header 4 + payload + checksum must fit msg[264] (kl_kwp).
            if len(request) + 5 > KLINE_BUFFER:
                raise CerberusError(f"CerberusCAN: framed KWP request of {len(request) + 5} bytes exceeds "
                                    f"the board's {KLINE_BUFFER}-byte buffer")
            line = await self._kline_cmd(f"KWP:{request.hex().upper()}", timeout_ms)
            if line.startswith("ERR:no-response"):
                raise CerberusKLineNoResponse(
                    f"CerberusCAN: no K-line reply to 0x{request[0]:02X} within the board's "
                    f"{KLINE_WINDOW_MS} ms window ({line})")
            if line.startswith("ERR"):
                raise CerberusError(f"CerberusCAN: KWP 0x{request[0]:02X}: {line}")
            data = self._ok_bytes(line, "KWP")
            if not data:
                raise CerberusError("CerberusCAN: KWP: empty OK reply")
            return data
        reply = await self._kline_raw(self._kline_frame(request), timeout_ms)
        if not reply:
            raise CerberusKLineNoResponse(
                f"CerberusCAN: no K-line reply to 0x{request[0]:02X} within the board's "
                f"{KLINE_WINDOW_MS} ms window (the host timeout of {timeout_ms} ms cannot extend it)")
        return self._kline_unframe(reply)

    def _kline_unframe(self, data: bytes) -> bytes:
        try:
            payload, _info = kwp.split_frame(data, has_checksum=True)
        except ValueError as e:
            raise CerberusError(f"CerberusCAN: bad KWP frame {data.hex()}: {e}") from e
        return payload

    async def receive(self, timeout_ms: int = 2000) -> bytes:
        """K-line only: wait for a further reply without sending (after
        7F xx 78 responsePending).  Polls ``KWP:raw:`` with no bytes, which
        makes the board listen for one 500 ms window, until ``timeout_ms``.
        In tp20 mode the board has no listen-only command, so this raises;
        the MED9 platform then reports that it cannot wait for a later reply."""
        if self.mode != "kline":
            raise CerberusError(f"CerberusCAN: receive() is not available in {self.mode} mode "
                                "(the board's TP 2.0 command returns one reply per request)")
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            reply = await self._kline_raw(b"")
            if reply:
                return self._kline_unframe(reply)
            if time.monotonic() >= deadline:
                raise CerberusKLineNoResponse(
                    f"CerberusCAN: no further K-line reply within {timeout_ms} ms")

    # ── BaseInterface ───────────────────────────────────────────────────────

    async def transact(self, request: bytes, timeout_ms: int = 2000) -> bytes:
        self._require_link()
        if self.mode == "uds":
            return await self._transact_uds(bytes(request), timeout_ms)
        if self.mode == "tp20":
            return await self._transact_tp20(bytes(request), timeout_ms)
        return await self._transact_kline(bytes(request), timeout_ms)

    def __repr__(self) -> str:
        state = f"{self.device} {self.info.version}" if self._link and self.info else "disconnected"
        return f"CerberusInterface({self.mode}, bus {self.bus}, {state})"
