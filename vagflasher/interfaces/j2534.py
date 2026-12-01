"""
J2534 PassThru interface (SAE J2534-1 v04.04).

Wraps any PassThru DLL via ctypes.  Works with Tactrix OpenPort 2.0 and any
other device that ships a J2534 PassThru DLL.  VCDS/HEX interfaces are not
J2534 devices and cannot be used.

Three protocols are supported, selected with ``protocol=``:

  * ``"iso15765"`` — CAN with ISO-TP done by the device (ME17 / MED9 / EDC17).
    The device segments and reassembles; we set a FLOW_CONTROL_FILTER for our
    TX/RX CAN IDs and exchange whole UDS payloads.
  * ``"iso14230"`` — KWP2000 over K-line at 10400 baud (Bosch ME7.x).  The
    device does fast init (FAST_INIT ioctl) or 5-baud init (FIVE_BAUD_INIT),
    adds/strips the ISO 14230 checksum, and enforces P1-P4 timing.  We build
    the ISO 14230-2 header ourselves (``protocols/kwp2000.py``).
  * ``"can"`` — raw CAN frames, 500 kbit/s, 11-bit IDs, for transports the
    device does not know: VW TP 2.0 (Bosch MED9.1, ``protocols/tp20.py``).
    Frames are exchanged as (CAN ID, up to 8 data bytes) through
    ``can_send`` / ``can_recv``; ``can_set_rx_ids`` installs one PASS_FILTER
    per identifier.  ``transact`` is not available on a raw channel.

Constants are from SAE J2534-1 v04.04 as published in these public headers,
read 2026-11-30:
  [QT]  Qt Serial Bus j2534passthru.h (codebrowser.dev/qt6/qtserialbus/src/
        plugins/canbus/passthrucan/j2534passthru.h.html): protocol IDs, connect
        flags, SCONFIG parameter IDs, filter types, RxStatus/TxFlags bits,
        error codes, PASSTHRU_MSG layout (4128-byte data array).
  [QX]  quantexlab.com/en/develop/j2534/pt_ioctl.html and pt_ioctl_config.html:
        IOCTL IDs, FAST_INIT/FIVE_BAUD_INIT input/output, SCONFIG/SCONFIG_LIST
        structs, P1_MAX/P3_MIN/P4_MIN defaults (20/55/5 ms), FIVE_BAUD_MOD modes.
Note: the task brief said ISO14230 = 5; both headers give ISO14230 = 4 and
CAN = 5, which is what this module uses.

Checksum handling on ISO14230 (device adds on TX, verifies and strips on RX)
is the J2534-1 rule for ISO 9141/14230 channels; it is marked PROVISIONAL
until confirmed with a Tactrix capture, and ``kline_dll_checksum=False``
switches to doing it in software.

32-bit note: most PassThru DLLs (Tactrix op20pt32.dll included) are 32-bit.
A 64-bit Python cannot load them; ``open()`` detects this and raises an
InterfaceError that says so instead of failing inside ctypes.
"""
from __future__ import annotations

import asyncio
import ctypes
import struct
import sys
from pathlib import Path

from ..protocols import kwp2000 as kwp
from .base import BaseInterface, InterfaceError

# ── Protocol IDs [QT] ─────────────────────────────────────────────────────────
J1850VPW  = 1
J1850PWM  = 2
ISO9141   = 3
ISO14230  = 4
CAN       = 5
ISO15765  = 6

PROTOCOL_IDS = {"iso14230": ISO14230, "kwp2000": ISO14230, "kline": ISO14230,
                "iso15765": ISO15765, "isotp": ISO15765, "can": CAN, "rawcan": CAN}
PROTOCOL_NAMES = {ISO14230: "iso14230", ISO15765: "iso15765", CAN: "can"}

# ── Connect flags [QT] ────────────────────────────────────────────────────────
CAN_29BIT_ID        = 1 << 8
ISO9141_NO_CHECKSUM = 1 << 9
CAN_ID_BOTH         = 1 << 11
ISO9141_K_LINE_ONLY = 1 << 12

# ── IOCTL IDs [QX] ────────────────────────────────────────────────────────────
GET_CONFIG          = 0x01
SET_CONFIG          = 0x02
READ_VBATT          = 0x03
FIVE_BAUD_INIT      = 0x04
FAST_INIT           = 0x05
CLEAR_TX_BUFFER     = 0x07
CLEAR_RX_BUFFER     = 0x08
CLEAR_PERIODIC_MSGS = 0x09
CLEAR_MSG_FILTERS   = 0x0A

# ── SCONFIG parameter IDs [QT] (defaults [QX]) ───────────────────────────────
DATA_RATE      = 0x01
LOOPBACK       = 0x03
NODE_ADDRESS   = 0x04
P1_MIN         = 0x06
P1_MAX         = 0x07   # default 20 ms: max inter-byte time from ECU
P2_MIN         = 0x08
P2_MAX         = 0x09
P3_MIN         = 0x0A   # default 55 ms: response end → next request
P3_MAX         = 0x0B
P4_MIN         = 0x0C   # default 5 ms: tester inter-byte time
P4_MAX         = 0x0D
W1 = 0x0E; W2 = 0x0F; W3 = 0x10; W4 = 0x11; W5 = 0x12  # noqa: E702
TIDLE          = 0x13
TINIL          = 0x14
TWUP           = 0x15
PARITY         = 0x16
W0             = 0x19
ISO15765_BS    = 0x1E
ISO15765_STMIN = 0x1F
DATA_BITS      = 0x20
FIVE_BAUD_MOD  = 0x21   # [QX] 0 = ISO 9141-2/14230-4, 1 = KB2 inversion, 2 = address inversion
BS_TX          = 0x22
STMIN_TX       = 0x23
ISO15765_WFT_MAX = 0x25

# ── Filter types [QT] ─────────────────────────────────────────────────────────
PASS_FILTER         = 1
BLOCK_FILTER        = 2
FLOW_CONTROL_FILTER = 3

# ── RxStatus bits [QT] ────────────────────────────────────────────────────────
RX_TX_MSG_TYPE          = 1 << 0
RX_START_OF_MESSAGE     = 1 << 1   # also ISO15765_FIRST_FRAME
RX_BREAK                = 1 << 2
RX_TX_INDICATION        = 1 << 3   # TX_DONE
RX_ISO15765_PADDING_ERR = 1 << 4
RX_ISO15765_ADDR_TYPE   = 1 << 7
RX_CAN_29BIT_ID         = 1 << 8

# ── TxFlags bits [QT] ─────────────────────────────────────────────────────────
TX_ISO15765_FRAME_PAD = 1 << 6
TX_ISO15765_ADDR_TYPE = 1 << 7
TX_CAN_29BIT_ID       = 1 << 8
TX_WAIT_P3_MIN_ONLY   = 1 << 9

# ── Return codes [QT] ─────────────────────────────────────────────────────────
STATUS_NOERROR = 0
ERR_TIMEOUT    = 0x09
ERR_BUFFER_EMPTY = 0x10
ERROR_NAMES = {
    0x00: "STATUS_NOERROR", 0x01: "ERR_NOT_SUPPORTED", 0x02: "ERR_INVALID_CHANNEL_ID",
    0x03: "ERR_INVALID_PROTOCOL_ID", 0x04: "ERR_NULL_PARAMETER", 0x05: "ERR_INVALID_IOCTL_VALUE",
    0x06: "ERR_INVALID_FLAGS", 0x07: "ERR_FAILED", 0x08: "ERR_DEVICE_NOT_CONNECTED",
    0x09: "ERR_TIMEOUT", 0x0A: "ERR_INVALID_MSG", 0x0B: "ERR_INVALID_TIME_INTERVAL",
    0x0C: "ERR_EXCEEDED_LIMIT", 0x0D: "ERR_INVALID_MSG_ID", 0x0E: "ERR_DEVICE_IN_USE",
    0x0F: "ERR_INVALID_IOCTL_ID", 0x10: "ERR_BUFFER_EMPTY", 0x11: "ERR_BUFFER_FULL",
    0x12: "ERR_BUFFER_OVERFLOW", 0x13: "ERR_PIN_INVALID", 0x14: "ERR_CHANNEL_IN_USE",
    0x15: "ERR_MSG_PROTOCOL_ID", 0x16: "ERR_INVALID_FILTER_ID", 0x17: "ERR_NO_FLOW_CONTROL",
    0x18: "ERR_NOT_UNIQUE", 0x19: "ERR_INVALID_BAUDRATE", 0x1A: "ERR_INVALID_DEVICE_ID",
}

# ── Bus defaults ──────────────────────────────────────────────────────────────
# Bosch VAG CAN diagnostics: physical request 0x7E0, response 0x7E8 (ME17).
DEFAULT_TX_ID  = 0x7E0
DEFAULT_RX_ID  = 0x7E8
DEFAULT_CAN_BAUD   = 500000
DEFAULT_KLINE_BAUD = 10400   # ISO 14230-4 §4.1 default K-line rate

PASSTHRU_MSG_DATA_SIZE = 4128   # [QT] Message::maxSize
CAN_ID_BYTES = 4                # [QX] CAN and ISO15765 messages start with the 4-byte big-endian ID
CAN_MAX_DATA = 8
CAN_11BIT_MASK = 0x7FF


# J2534 is a Windows API: its ``unsigned long`` is 32 bits on every Windows
# build.  ctypes.c_ulong is 64 bits on Linux, so the structs use c_uint32.
ULONG = ctypes.c_uint32


class PASSTHRU_MSG(ctypes.Structure):
    """J2534-1 v04.04 PASSTHRU_MSG [QT]: six unsigned longs then Data[4128],
    24 + 4128 = 4152 bytes."""
    _fields_ = [
        ("ProtocolID",     ULONG),
        ("RxStatus",       ULONG),
        ("TxFlags",        ULONG),
        ("Timestamp",      ULONG),
        ("DataSize",       ULONG),
        ("ExtraDataIndex", ULONG),
        ("Data",           ctypes.c_ubyte * PASSTHRU_MSG_DATA_SIZE),
    ]

    @classmethod
    def make(cls, protocol_id: int, data: bytes = b"", tx_flags: int = 0) -> PASSTHRU_MSG:
        if len(data) > PASSTHRU_MSG_DATA_SIZE:
            raise ValueError(f"PASSTHRU_MSG data too long: {len(data)}")
        m = cls()
        m.ProtocolID = protocol_id
        m.TxFlags = tx_flags
        m.DataSize = len(data)
        ctypes.memmove(m.Data, data, len(data))
        return m

    def payload(self) -> bytes:
        return bytes(self.Data[: self.DataSize])


class SCONFIG(ctypes.Structure):
    """[QX] { unsigned long Parameter; unsigned long Value; }"""
    _fields_ = [("Parameter", ULONG), ("Value", ULONG)]


class SCONFIG_LIST(ctypes.Structure):
    """[QX] { unsigned long NumOfParams; SCONFIG *ConfigPtr; }"""
    _fields_ = [("NumOfParams", ULONG), ("ConfigPtr", ctypes.POINTER(SCONFIG))]


class SBYTE_ARRAY(ctypes.Structure):
    """[QX] FIVE_BAUD_INIT in/out: { unsigned long NumOfBytes; unsigned char *BytePtr; }"""
    _fields_ = [("NumOfBytes", ULONG), ("BytePtr", ctypes.POINTER(ctypes.c_ubyte))]


def pack_passthru_msg(protocol_id: int, data: bytes, tx_flags: int = 0) -> bytes:
    """Pure-Python rendering of PASSTHRU_MSG (for tests and logging)."""
    hdr = struct.pack("<6L", protocol_id, 0, tx_flags, 0, len(data), 0)
    return hdr + data.ljust(PASSTHRU_MSG_DATA_SIZE, b"\x00")


def python_is_32bit() -> bool:
    return struct.calcsize("P") * 8 == 32


def dll_machine(dll_path: str) -> str | None:
    """Return 'x86', 'x64' or None by reading the PE header (no DLL load)."""
    try:
        with open(dll_path, "rb") as f:
            head = f.read(0x40)
            if head[:2] != b"MZ":
                return None
            pe_off = struct.unpack_from("<L", head, 0x3C)[0]
            f.seek(pe_off)
            sig = f.read(4)
            if sig != b"PE\x00\x00":
                return None
            machine = struct.unpack("<H", f.read(2))[0]
    except OSError:
        return None
    return {0x014C: "x86", 0x8664: "x64"}.get(machine)


class J2534Interface(BaseInterface):
    """
    J2534 PassThru interface for CAN/ISO-TP (ME17) or K-line/KWP2000 (ME7).

    Example (ME7, K-line):
        async with J2534Interface(protocol="iso14230") as iface:
            resp = await iface.transact(bytes([0x1A, 0x87]))   # part number
    """

    def __init__(
        self,
        dll_path: str | Path | None = None,
        protocol: str = "iso15765",
        tx_id: int = DEFAULT_TX_ID,
        rx_id: int = DEFAULT_RX_ID,
        baud: int | None = None,
        ecu_address: int = kwp.ECU_PHYSICAL_ADDRESS,
        tester_address: int = kwp.TESTER_ADDRESS,
        init: str = "fast",
        fastinit_targets: tuple[int, ...] = kwp.FASTINIT_PHYSICAL_TARGETS,
        kline_dll_checksum: bool = True,
    ):
        proto = protocol.lower()
        if proto not in PROTOCOL_IDS:
            raise InterfaceError(f"J2534: unknown protocol {protocol!r}; use iso14230, iso15765 or can")
        self.protocol_id = PROTOCOL_IDS[proto]
        self.protocol_name = PROTOCOL_NAMES[self.protocol_id]
        self.dll_path = str(dll_path) if dll_path else self._discover_dll()
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.baud = baud or (DEFAULT_KLINE_BAUD if self.is_kline else DEFAULT_CAN_BAUD)
        self.ecu_address = ecu_address
        self.tester_address = tester_address
        if init not in ("fast", "slow", "none"):
            raise InterfaceError("J2534: init must be 'fast', 'slow' or 'none'")
        self.init = init
        self.fastinit_targets = tuple(fastinit_targets)
        self.kline_dll_checksum = kline_dll_checksum
        self.key_bytes: bytes = b""
        self.one_byte_header = True
        self._dll: ctypes.CDLL | None = None
        self._device_id: int = 0
        self._channel_id: int = 0
        self._filter_id: int = 0
        self._can_filter_ids: list[int] = []

    @property
    def is_kline(self) -> bool:
        return self.protocol_id == ISO14230

    @property
    def is_raw_can(self) -> bool:
        return self.protocol_id == CAN

    # ── Registry discovery ──────────────────────────────────────────────────

    @staticmethod
    def _discover_dll() -> str:
        devs = J2534Interface.list_installed()
        if sys.platform != "win32":
            raise InterfaceError(
                "J2534 DLL auto-discovery only works on Windows. "
                "Supply dll_path= explicitly on Linux/macOS."
            )
        if not devs:
            raise InterfaceError(
                "J2534: no PassThru DLL found under HKLM\\SOFTWARE\\PassThruSupport.04.04. "
                "Install your cable's driver (e.g. Tactrix OpenPort 2.0) or pass --dll."
            )
        return devs[0]["dll"]

    @staticmethod
    def list_installed() -> list[dict]:
        """All J2534 devices registered under PassThruSupport.04.04 (32-bit view)."""
        if sys.platform != "win32":
            return []
        devices: list[dict] = []
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\PassThruSupport.04.04",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_32KEY,
            )
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                sk = winreg.OpenKey(key, name)
                try:
                    dll, _ = winreg.QueryValueEx(sk, "FunctionLibrary")
                    devices.append({"name": name, "dll": dll})
                except OSError:
                    pass
                finally:
                    winreg.CloseKey(sk)
            winreg.CloseKey(key)
        except Exception:
            pass
        return devices

    # ── Open / close ────────────────────────────────────────────────────────

    def _load_dll(self) -> None:
        machine = dll_machine(self.dll_path)
        if machine == "x86" and not python_is_32bit():
            raise InterfaceError(
                f"J2534: {Path(self.dll_path).name} is a 32-bit DLL but this Python is 64-bit. "
                "Install a 32-bit Python (python.org 'Windows installer (32-bit)'), create the "
                "venv with it and run VAGFlasher from there, or use the 32-bit VAGFlasher.exe."
            )
        if machine == "x64" and python_is_32bit():
            raise InterfaceError(
                f"J2534: {Path(self.dll_path).name} is a 64-bit DLL but this Python is 32-bit."
            )
        try:
            self._dll = ctypes.WinDLL(self.dll_path)  # type: ignore[attr-defined]
        except OSError as e:
            raise InterfaceError(f"J2534: cannot load DLL {self.dll_path!r}: {e}") from e
        for name in ("PassThruOpen", "PassThruClose", "PassThruConnect", "PassThruDisconnect",
                     "PassThruReadMsgs", "PassThruWriteMsgs", "PassThruStartMsgFilter",
                     "PassThruStopMsgFilter", "PassThruIoctl"):
            if not hasattr(self._dll, name):
                raise InterfaceError(f"J2534: DLL {self.dll_path!r} lacks {name}")
        for name in ("PassThruOpen", "PassThruClose", "PassThruConnect", "PassThruDisconnect",
                     "PassThruReadMsgs", "PassThruWriteMsgs", "PassThruStartMsgFilter",
                     "PassThruStopMsgFilter", "PassThruIoctl"):
            getattr(self._dll, name).restype = ctypes.c_long

    async def open(self) -> None:
        self._load_dll()
        dll = self._dll
        assert dll is not None
        dev_id = ULONG(0)
        self._check(dll.PassThruOpen(None, ctypes.byref(dev_id)), "PassThruOpen")
        self._device_id = dev_id.value

        chan_id = ULONG(0)
        flags = ISO9141_K_LINE_ONLY if self.is_kline else 0
        try:
            self._check(
                dll.PassThruConnect(self._device_id, self.protocol_id, flags, self.baud,
                                    ctypes.byref(chan_id)),
                "PassThruConnect",
            )
            self._channel_id = chan_id.value
            if self.is_kline:
                self._setup_kline()
            elif self.is_raw_can:
                pass          # filters are installed by can_set_rx_ids() once the IDs are known
            else:
                self._setup_isotp_filter()
        except InterfaceError:
            await self.close()
            raise

    async def close(self) -> None:
        dll = self._dll
        if dll and self._channel_id:
            if self._filter_id:
                dll.PassThruStopMsgFilter(self._channel_id, self._filter_id)
                self._filter_id = 0
            for fid in self._can_filter_ids:
                dll.PassThruStopMsgFilter(self._channel_id, fid)
            self._can_filter_ids = []
            dll.PassThruDisconnect(self._channel_id)
            self._channel_id = 0
        if dll and self._device_id:
            dll.PassThruClose(self._device_id)
            self._device_id = 0
        self._dll = None

    # ── Configuration helpers ───────────────────────────────────────────────

    def set_config(self, params: dict[int, int]) -> None:
        """PassThruIoctl SET_CONFIG with an SCONFIG_LIST [QX]."""
        arr = (SCONFIG * len(params))()
        for i, (p, v) in enumerate(params.items()):
            arr[i].Parameter, arr[i].Value = p, v
        lst = SCONFIG_LIST(len(params), ctypes.cast(arr, ctypes.POINTER(SCONFIG)))
        self._check(self._dll.PassThruIoctl(self._channel_id, SET_CONFIG, ctypes.byref(lst), None),
                    "PassThruIoctl(SET_CONFIG)")

    def set_data_rate(self, baud: int) -> None:
        """Change the channel baud rate (SCONFIG DATA_RATE)."""
        self.set_config({DATA_RATE: baud})
        self.baud = baud

    def clear_rx(self) -> None:
        self._dll.PassThruIoctl(self._channel_id, CLEAR_RX_BUFFER, None, None)

    def _start_filter(self, ftype: int, mask: bytes, pattern: bytes,
                      flow: bytes | None, tx_flags: int = 0) -> int:
        m = PASSTHRU_MSG.make(self.protocol_id, mask, tx_flags)
        p = PASSTHRU_MSG.make(self.protocol_id, pattern, tx_flags)
        f = PASSTHRU_MSG.make(self.protocol_id, flow, tx_flags) if flow is not None else None
        fid = ULONG(0)
        self._check(
            self._dll.PassThruStartMsgFilter(
                self._channel_id, ftype, ctypes.byref(m), ctypes.byref(p),
                ctypes.byref(f) if f is not None else None, ctypes.byref(fid)),
            "PassThruStartMsgFilter",
        )
        return fid.value

    def _setup_isotp_filter(self) -> None:
        """ISO15765 FLOW_CONTROL_FILTER: mask FF FF FF FF, pattern = RX CAN ID,
        flow-control = TX CAN ID, 4-byte big-endian 11-bit IDs [QX
        pt_start_msgfilt example: pattern 00 00 07 E8, flow 00 00 07 E0]."""
        self._filter_id = self._start_filter(
            FLOW_CONTROL_FILTER,
            b"\xFF\xFF\xFF\xFF",
            self.rx_id.to_bytes(4, "big"),
            self.tx_id.to_bytes(4, "big"),
            tx_flags=TX_ISO15765_FRAME_PAD,
        )
        self.set_config({ISO15765_BS: 0, ISO15765_STMIN: 0})

    def _setup_kline(self) -> None:
        """K-line: timing, a pass-everything filter, then fast or 5-baud init."""
        # ISO 14230-2 default timing [QX defaults]; loopback off so our own
        # bytes do not come back as messages.
        self.set_config({LOOPBACK: 0, P1_MAX: 20, P3_MIN: 55, P4_MIN: 5})
        # Point-to-point K-line: pass every frame (mask 00 / pattern 00 on the
        # format byte).  [QX] "If no filter is set, all messages are blocked."
        self._filter_id = self._start_filter(PASS_FILTER, b"\x00", b"\x00", None)
        if self.init == "fast":
            self.fast_init()
        elif self.init == "slow":
            self.five_baud_init()

    # ── Raw CAN (TP 2.0) ────────────────────────────────────────────────────

    @staticmethod
    def _can_frame(can_id: int, data: bytes) -> bytes:
        """J2534 CAN message: 4-byte big-endian ID then the data bytes [QX]."""
        if not 0 <= can_id <= CAN_11BIT_MASK:
            raise InterfaceError(f"J2534: CAN ID 0x{can_id:X} is not an 11-bit identifier")
        if len(data) > CAN_MAX_DATA:
            raise InterfaceError(f"J2534: CAN frame data too long ({len(data)} bytes)")
        return can_id.to_bytes(CAN_ID_BYTES, "big") + bytes(data)

    @staticmethod
    def _can_unframe(msg: bytes) -> tuple[int, bytes]:
        if len(msg) < CAN_ID_BYTES:
            raise InterfaceError(f"J2534: CAN message shorter than its ID: {msg.hex()}")
        return int.from_bytes(msg[:CAN_ID_BYTES], "big") & CAN_11BIT_MASK, bytes(msg[CAN_ID_BYTES:])

    def _require_raw_can(self) -> None:
        if not self.is_raw_can:
            raise InterfaceError("J2534: raw CAN frames need protocol='can'")
        if not self._dll:
            raise InterfaceError("J2534: not connected")

    def _set_can_filters(self, ids: tuple[int, ...]) -> None:
        """Replace the pass filters: one PASS_FILTER per ID, mask 00 00 07 FF
        on the 4-byte ID, pattern = the ID [QX pt_start_msgfilt]."""
        for fid in self._can_filter_ids:
            self._dll.PassThruStopMsgFilter(self._channel_id, fid)
        self._can_filter_ids = []
        for can_id in ids:
            fid = self._start_filter(PASS_FILTER, CAN_11BIT_MASK.to_bytes(CAN_ID_BYTES, "big"),
                                     (can_id & CAN_11BIT_MASK).to_bytes(CAN_ID_BYTES, "big"), None)
            self._can_filter_ids.append(fid)
        self.clear_rx()

    async def can_set_rx_ids(self, ids: tuple[int, ...]) -> None:
        self._require_raw_can()
        await asyncio.to_thread(self._set_can_filters, tuple(ids))

    async def can_send(self, can_id: int, data: bytes) -> None:
        self._require_raw_can()
        frame = self._can_frame(can_id, data)
        await asyncio.to_thread(self._write, frame, 1000)

    def _read_can_frame(self, timeout_ms: int) -> tuple[int, bytes]:
        import time
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            remaining = int(max(1, (deadline - time.monotonic()) * 1000))
            msg = self._read_one(remaining)
            if msg is None:
                raise InterfaceError(f"J2534: no CAN frame within {timeout_ms} ms")
            if msg.RxStatus & (RX_TX_INDICATION | RX_TX_MSG_TYPE):
                continue
            return self._can_unframe(msg.payload())

    async def can_recv(self, timeout_ms: int) -> tuple[int, bytes]:
        self._require_raw_can()
        return await asyncio.to_thread(self._read_can_frame, timeout_ms)

    # ── K-line initialisation ───────────────────────────────────────────────

    def _kline_frame(self, payload: bytes, *, target: int | None = None,
                     one_byte: bool | None = None) -> bytes:
        return kwp.build_frame(
            payload,
            target=self.ecu_address if target is None else target,
            source=self.tester_address,
            one_byte_header=self.one_byte_header if one_byte is None else one_byte,
            with_checksum=not self.kline_dll_checksum,
        )

    def _kline_unframe(self, data: bytes) -> bytes:
        payload, _info = kwp.split_frame(data, has_checksum=not self.kline_dll_checksum)
        return payload

    def _apply_key_bytes(self, key_bytes: bytes) -> None:
        self.key_bytes = bytes(key_bytes)
        self.one_byte_header = kwp.one_byte_header_supported(self.key_bytes)

    def fast_init(self, targets: tuple[int, ...] | None = None) -> bytes:
        """ISO 14230-2 fast init via PassThruIoctl FAST_INIT.

        Input is the StartCommunication frame with a 3-byte physical header
        (81 <tgt> F1 81, as in [QX]'s example 81 10 F1 81); output is the
        ECU's StartCommunication positive response (83 F1 <ecu> C1 KB1 KB2).
        Targets are tried in order (0x10, then 0x01, then 0x11: the physical
        addresses VAG engine ECUs of this era answer on, see kwp2000.py); the
        first that answers wins and becomes ``ecu_address``.
        Returns the two key bytes.
        """
        dll = self._dll
        order = tuple(targets) if targets else self.fastinit_targets
        last_err = None
        for tgt in order:
            req = kwp.build_frame(kwp.req_start_communication(), target=tgt,
                                  source=self.tester_address, one_byte_header=False,
                                  with_checksum=not self.kline_dll_checksum)
            inp = PASSTHRU_MSG.make(ISO14230, req)
            out = PASSTHRU_MSG()
            ret = dll.PassThruIoctl(self._channel_id, FAST_INIT, ctypes.byref(inp), ctypes.byref(out))
            if ret != STATUS_NOERROR:
                last_err = f"target 0x{tgt:02X}: {self._err(ret)}"
                continue
            try:
                payload = self._kline_unframe(out.payload())
            except ValueError as e:
                last_err = f"target 0x{tgt:02X}: bad StartCommunication reply {e}"
                continue
            resp = kwp.parse_response(payload)
            if not resp.ok or resp.service != kwp.Service.START_COMMUNICATION or len(resp.data) < 2:
                last_err = f"target 0x{tgt:02X}: unexpected reply {payload.hex()}"
                continue
            self.ecu_address = tgt
            self._apply_key_bytes(resp.data[:2])
            return self.key_bytes
        raise InterfaceError(f"J2534: fast init failed on {[hex(t) for t in order]}: {last_err}")

    def five_baud_init(self, address: int | None = None) -> bytes:
        """ISO 14230-2 5-baud init via PassThruIoctl FIVE_BAUD_INIT.

        Input SBYTE_ARRAY = 1 address byte, output = 2 key bytes [QX].  The
        device handles W1-W4 and the inverted key byte.  Default address is
        0x11 (the address ME7 answers with KWP2000 key bytes EF 8F directly);
        0x01 may answer KWP1281 (keys 01 8A) first, which is reported as an
        error here rather than handled.
        """
        addr = kwp.SLOWINIT_KWP2000_ADDRESS if address is None else address
        self.set_config({FIVE_BAUD_MOD: 0})
        in_buf = (ctypes.c_ubyte * 1)(addr)
        out_buf = (ctypes.c_ubyte * 2)()
        inp = SBYTE_ARRAY(1, ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_ubyte)))
        out = SBYTE_ARRAY(2, ctypes.cast(out_buf, ctypes.POINTER(ctypes.c_ubyte)))
        self._check(self._dll.PassThruIoctl(self._channel_id, FIVE_BAUD_INIT,
                                            ctypes.byref(inp), ctypes.byref(out)),
                    "PassThruIoctl(FIVE_BAUD_INIT)")
        kb = bytes(out_buf[: out.NumOfBytes])
        if (kb[0] & 0x7F, kb[1] & 0x7F) == (kwp.KWP1281_KEY_BYTES[0] & 0x7F,
                                            kwp.KWP1281_KEY_BYTES[1] & 0x7F):
            raise InterfaceError(
                f"J2534: 5-baud init at 0x{addr:02X} answered KWP1281 (keys {kb.hex()}), "
                "not KWP2000. Use fast init, or 5-baud address 0x11."
            )
        self.ecu_address = addr
        self._apply_key_bytes(kb)
        return self.key_bytes

    async def reconnect(self) -> None:
        """Re-initialise the K-line link (used after the ECU drops it when it
        switches to the programming kernel)."""
        if not self.is_kline:
            return
        self.clear_rx()
        await asyncio.sleep(0.3)
        if self.init == "slow":
            self.five_baud_init(self.ecu_address)
        else:
            self.fast_init((self.ecu_address,) + tuple(t for t in self.fastinit_targets
                                                        if t != self.ecu_address))

    # ── Raw message I/O ─────────────────────────────────────────────────────

    def _write(self, data: bytes, timeout_ms: int, tx_flags: int = 0) -> None:
        msg = PASSTHRU_MSG.make(self.protocol_id, data, tx_flags)
        n = ULONG(1)
        self._check(self._dll.PassThruWriteMsgs(self._channel_id, ctypes.byref(msg),
                                                ctypes.byref(n), timeout_ms),
                    "PassThruWriteMsgs")

    def _read_one(self, timeout_ms: int) -> PASSTHRU_MSG | None:
        msg = PASSTHRU_MSG()
        n = ULONG(1)
        ret = self._dll.PassThruReadMsgs(self._channel_id, ctypes.byref(msg), ctypes.byref(n),
                                         timeout_ms)
        if ret in (ERR_TIMEOUT, ERR_BUFFER_EMPTY) or n.value == 0:
            return None
        self._check(ret, "PassThruReadMsgs")
        return msg

    def _read_payload(self, timeout_ms: int) -> bytes:
        """Read the next real message, skipping indications (START_OF_MESSAGE,
        TX_DONE, loopback). Raises InterfaceError on timeout."""
        import time
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            remaining = int(max(1, (deadline - time.monotonic()) * 1000))
            msg = self._read_one(remaining)
            if msg is None:
                raise InterfaceError(f"J2534: timeout after {timeout_ms}ms waiting for response")
            if msg.RxStatus & (RX_START_OF_MESSAGE | RX_TX_INDICATION | RX_TX_MSG_TYPE):
                if time.monotonic() >= deadline:
                    raise InterfaceError(f"J2534: timeout after {timeout_ms}ms waiting for response")
                continue
            data = msg.payload()
            if self.is_kline:
                try:
                    return self._kline_unframe(data)
                except ValueError as e:
                    raise InterfaceError(f"J2534: bad KWP frame {data.hex()}: {e}") from e
            # ISO15765: first 4 bytes are the CAN ID
            return data[4:]

    async def receive(self, timeout_ms: int = 2000) -> bytes:
        """Wait for a further response without sending (0x78 pending)."""
        if not self._dll:
            raise InterfaceError("J2534: not connected")
        return await asyncio.to_thread(self._read_payload, timeout_ms)

    async def transact(self, request: bytes, timeout_ms: int = 2000) -> bytes:
        """Send one service request and return the first response payload."""
        if not self._dll:
            raise InterfaceError("J2534: not connected")
        if self.is_raw_can:
            raise InterfaceError("J2534: a raw CAN channel has no request/response service; "
                                 "wrap it in TP20Interface (vagflasher.interfaces.tp20)")

        def _do() -> bytes:
            self.clear_rx()
            if self.is_kline:
                self._write(self._kline_frame(request), timeout_ms)
            else:
                self._write(self.tx_id.to_bytes(4, "big") + request, timeout_ms,
                            TX_ISO15765_FRAME_PAD)
            return self._read_payload(timeout_ms)

        return await asyncio.to_thread(_do)

    # ── Errors ──────────────────────────────────────────────────────────────

    @staticmethod
    def _err(ret: int) -> str:
        return f"{ERROR_NAMES.get(ret, 'unknown')} (0x{ret & 0xFFFFFFFF:02X})"

    def _check(self, ret: int, fn: str) -> None:
        if ret != STATUS_NOERROR:
            raise InterfaceError(f"J2534: {fn} returned {self._err(ret)}")

    def __repr__(self) -> str:
        return f"J2534Interface(dll={Path(self.dll_path).name}, protocol={self.protocol_name})"
