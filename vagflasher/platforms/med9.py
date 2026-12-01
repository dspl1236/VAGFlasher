"""
Bosch MED9.1 (MPC5xx PowerPC, KWP2000 over VW TP 2.0 on CAN) — READ-ONLY,
PROVISIONAL, bench run pending.

What this platform does:
  * ``identify``: ReadEcuIdentification 0x1A [ISO 14230-3 §6.6] for a set of
    identification options over the TP 2.0 channel.
  * ``security_access_read``: SecurityAccess 0x27 [ISO 14230-3 §6.10] at the
    read level with the PROVISIONAL key ``sa2.med9_read_key``.
  * ``read_ecu``: ReadMemoryByAddress 0x23 [ISO 14230-3 §6.7] in chunks over
    the flash window.  The ECU's actual read service has NOT been determined
    (no trace, no bench run), so the live read is refused unless the caller
    passes ``allow_provisional_read=True``; the CLI only offers ``--dry-run``,
    which prints the plan and sends nothing.
  * ``flash``: refused.  The MED9.1 erase/program sequence is not known from
    any source this project holds and is not guessed.

What is taken from this project's own firmware dumps (3C0907115F, Golf V /
Passat B6 2.0 TFSI, Bosch id "57/1/MED91/5/4420.01//D9158_N41WE24", files
``115G-org.FLS`` stock and ``115G-R-Uni1.FLS`` tuned, both 2 MB; the folder is
named "115G" but both images identify as 3C0907115F — no 1K0907115G string
exists in them):
  * Flash window 0x400000..0x5FFFFF (``FLASH_BASE``/``FLASH_SIZE``): absolute
    big-endian pointers in the code point at the identification strings with
    this base — 0x5D14CE (the part number at file offset 0x1D14CE) is stored
    at 0xA3E34, 0x5D14DB ("2.0l R4/4V TFSI") at 0xA3E5C, 0x5D14F5
    ("0261S02111") at 0xA3DDC, 0x5D1500 ("1037391668") at 0xA3DE4, 0x5D14F0
    ("0030") at 0xA3DF4 and 0xA3E3C.  The 2 MB image is the whole window;
    0x1B0000-0x1BFFFF and 0x1F0000-0x1FFFFF are blank (0xFF).
  * Identification block at file offset 0x1D14CE, NUL-separated:
    ``3C0907115F  `` / ``2.0l R4/4V TFSI     `` / ``0030`` / ``0261S02111`` /
    ``1037391668`` / ``A4.8.6 `` / ``P000 `` (fixture
    tests/data/med9_3C0907115F_ident.bin = file offsets 0x1D1400..0x1D15FF).
    A second copy of the part number sits at 0x802AA, and a
    ``8P0907115B`` string at 0x1DAEE2 (coding data of the Audi A3 variant).
  * Bosch version string ``57/1/MED91/5/4420.01//D9158_N41WE24/
    D9158_N41WE24/120707/`` at 0x1C21F0 (fixture
    tests/data/med9_3C0907115F_version.bin = 0x1C21C0..0x1C223F); a short form
    ``D9158_D9158_D9158_0261S02112`` at 0x65C0.
  Which ReadEcuIdentification option returns which of these strings is NOT
  known from the dump; the option list below is PROVISIONAL.

Provenance: this module is this project's own code written against ISO
14230-3, the TP 2.0 description cited in protocols/tp20.py and the dumps
above.  No third-party flasher code is included.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from rich.console import Console

from ..interfaces.base import BaseInterface
from ..protocols import kwp2000 as kwp
from ..protocols.kwp2000 import NRC, IdentOption, KWPResponse
from ..protocols.sa2 import MED9_READ_KEY_OFFSET, med9_read_key

console = Console()

FLASH_BASE = 0x400000       # from the dump: absolute pointers to the ident strings (see module doc)
FLASH_SIZE = 0x200000       # 2 MB image = the whole window
IDENT_BLOCK_OFFSET = 0x1D14CE   # 3C0907115F only; other images differ

# ReadMemoryByAddress 0x23 [ISO 14230-3 §6.7]: 3-byte memoryAddress, 1-byte
# memorySize.  0x5FFFFF fits 24 bits, so the service can address the whole
# window.  The chunk size is a tester choice (PROVISIONAL as to what the ECU
# accepts; smaller is safer with an unknown TP 2.0 receive buffer).  It also
# stays under CerberusCAN's 1024-byte TP 2.0 response buffer should a
# Cerberus interface be added later (CerberusCAN src/main.cpp, TP20 command handler).
READ_CHUNK = 0x80
READ_SERVICE_PROVISIONAL = (
    "MED9.1 read path is PROVISIONAL: the read service (0x23 readMemoryByAddress), "
    "the security level and the key are untested against an ECU. Use --dry-run; a "
    "bench run with a CAN capture is needed before a live read."
)
FLASH_REFUSED = (
    "MED9.1 flash WRITE is not supported: the erase/program sequence for this ECU is "
    "not known from any source this project holds and will not be guessed. A bench "
    "run or a captured known-good flash is needed first."
)

# SecurityAccess accessMode for the read level.  ISO 14230-3 §6.10: odd =
# requestSeed, even = sendKey, values are manufacturer specific.  0x01 is the
# level ME7 uses and the only one this project has any claim about for MED9
# (KWPBridge README "Security access READ"); PROVISIONAL.
READ_SECURITY_LEVEL = 0x01

# Identification options to try [ISO 14230-3 §6.6 reserves 0x80-0x81 and
# 0x8A-0x97; VAG meanings per kwp2000.IdentOption].  PROVISIONAL for MED9.1:
# the dump shows the strings, not which option returns which.  Options the
# ECU rejects are tolerated.
IDENT_OPTIONS: tuple[int, ...] = (
    IdentOption.VAG_SPARE_PART_NUMBER,          # 0x87
    IdentOption.VAG_ECU_SOFTWARE_NUMBER,        # 0x88
    IdentOption.VAG_ECU_SOFTWARE_VERSION,       # 0x89
    IdentOption.VAG_ECU_HARDWARE_NUMBER,        # 0x91
    IdentOption.SUPPLIER_ECU_HARDWARE_NUMBER,   # 0x92
    IdentOption.SUPPLIER_ECU_SOFTWARE_NUMBER,   # 0x94
    IdentOption.SYSTEM_NAME_OR_ENGINE_TYPE,     # 0x97
    IdentOption.CALIBRATION_IDENTIFIER,         # 0x9B
    IdentOption.FLASH_STATUS,                   # 0x9C
)
PENDING_MAX = 60

# VAG part number as it appears in the identification block: "3C0907115F  ",
# "1K0907115AL ", "03H906032BE".  Two spaces of padding, then NUL.
PART_NUMBER_RE = re.compile(rb"([0-9][A-Z0-9][0-9A-Z]9[0-9]{5}[A-Z]{0,2}) {0,3}\x00")
BOSCH_VERSION_RE = re.compile(rb"\d\d/\d/MED9\d?/\d/[0-9.]+//[^\x00/]*/[^\x00/]*/\d+/")


class MED9Error(Exception):
    pass


@dataclass
class ROMIdentity:
    """Identification strings found in a MED9.1 image."""
    part_number: str = ""
    system_name: str = ""
    software_version: str = ""
    bosch_software_number: str = ""
    bosch_number: str = ""
    fields: list[str] = field(default_factory=list)
    bosch_version: str = ""
    offset: int = -1

    def lines(self) -> list[str]:
        return [
            f"Part number        : {self.part_number or '-'}",
            f"System name        : {self.system_name or '-'}",
            f"Software version   : {self.software_version or '-'}",
            f"Bosch SW number    : {self.bosch_software_number or '-'}",
            f"Bosch number       : {self.bosch_number or '-'}",
            f"Bosch version      : {self.bosch_version or '-'}",
        ]


def _ascii(b: bytes) -> str:
    return b.decode("ascii", errors="replace").strip()


def rom_identity(data: bytes) -> ROMIdentity:
    """Locate the identification block (part number followed by NUL-separated
    strings, as at 0x1D14CE in 3C0907115F) and the Bosch version string."""
    ident = ROMIdentity()
    for m in PART_NUMBER_RE.finditer(data):
        pos = m.end()
        fields: list[str] = []
        for _ in range(6):
            end = data.find(b"\x00", pos)
            if end < 0 or end == pos or end - pos > 40:
                break
            chunk = data[pos:end]
            if not all(0x20 <= c < 0x7F for c in chunk):
                break
            fields.append(_ascii(chunk))
            pos = end + 1
        if len(fields) >= 3:
            ident.part_number = _ascii(m.group(1))
            ident.offset = m.start()
            ident.fields = fields
            ident.system_name = fields[0]
            ident.software_version = fields[1]
            ident.bosch_software_number = fields[2]
            ident.bosch_number = fields[3] if len(fields) > 3 else ""
            break
    v = BOSCH_VERSION_RE.search(data)
    if v:
        ident.bosch_version = _ascii(v.group(0))
    return ident


@dataclass
class ReadChunk:
    address: int
    size: int


def read_plan(address: int = FLASH_BASE, size: int = FLASH_SIZE,
              chunk: int = READ_CHUNK) -> list[ReadChunk]:
    """Chunks for ReadMemoryByAddress: 24-bit addresses, 1-byte sizes."""
    if size <= 0:
        raise MED9Error("read size must be positive")
    if address < 0 or address + size - 1 > 0xFFFFFF:
        raise MED9Error(f"0x{address:X}+0x{size:X} exceeds the 24-bit address of ReadMemoryByAddress")
    if not 1 <= chunk <= 0xFF:
        raise MED9Error("ReadMemoryByAddress memorySize is one byte: chunk must be 1..255")
    out, a, end = [], address, address + size
    while a < end:
        n = min(chunk, end - a)
        out.append(ReadChunk(a, n))
        a += n
    return out


def req_read_memory_by_address(address: int, size: int) -> bytes:
    """ReadMemoryByAddress 0x23 [ISO 14230-3 §6.7]: ``23 AAAAAA SS``."""
    if not 1 <= size <= 0xFF:
        raise ValueError("memorySize must be 1..255")
    return bytes([kwp.Service.READ_MEMORY_BY_ADDRESS]) + address.to_bytes(3, "big") + bytes([size])


@dataclass
class ECUIdentity:
    part_number: str = ""
    software_number: str = ""
    software_version: str = ""
    hardware_number: str = ""
    supplier_hardware_number: str = ""
    supplier_software_number: str = ""
    system_name: str = ""
    calibration_id: str = ""
    flash_status: kwp.FlashStatus | None = None
    raw: dict[int, bytes] = field(default_factory=dict)

    def lines(self) -> list[str]:
        out = [
            f"Part number        : {self.part_number or '-'}",
            f"Software number    : {self.software_number or '-'}",
            f"Software version   : {self.software_version or '-'}",
            f"Hardware number    : {self.hardware_number or '-'}",
            f"Supplier HW number : {self.supplier_hardware_number or '-'}",
            f"Supplier SW number : {self.supplier_software_number or '-'}",
            f"System name        : {self.system_name or '-'}",
            f"Calibration id     : {self.calibration_id or '-'}",
        ]
        if self.flash_status:
            fs = self.flash_status
            out.append(f"Flash status       : consistency=0x{fs.consistency:02X} attempts={fs.attempts} "
                       f"ok={fs.successful} preconditions=0x{fs.preconditions:02X}")
        return out


_IDENT_FIELD = {
    int(IdentOption.VAG_SPARE_PART_NUMBER): "part_number",
    int(IdentOption.VAG_ECU_SOFTWARE_NUMBER): "software_number",
    int(IdentOption.VAG_ECU_SOFTWARE_VERSION): "software_version",
    int(IdentOption.VAG_ECU_HARDWARE_NUMBER): "hardware_number",
    int(IdentOption.SUPPLIER_ECU_HARDWARE_NUMBER): "supplier_hardware_number",
    int(IdentOption.SUPPLIER_ECU_SOFTWARE_NUMBER): "supplier_software_number",
    int(IdentOption.SYSTEM_NAME_OR_ENGINE_TYPE): "system_name",
    int(IdentOption.CALIBRATION_IDENTIFIER): "calibration_id",
}


class MED9Platform:
    """
    MED9.1 read-only operations over a TP 2.0 interface.

    Usage:
        bus = J2534Interface(protocol="can")
        async with TP20Interface(bus) as iface:
            platform = MED9Platform(iface)
            await platform.identify()
            await platform.read_ecu(dry_run=True)
    """

    def __init__(self, interface: BaseInterface, *,
                 on_progress: Callable[[str], None] | None = None,
                 allow_provisional_read: bool = False,
                 read_key_offset: int = MED9_READ_KEY_OFFSET):
        self.iface = interface
        self._on_progress = on_progress or (lambda msg: console.print(f"  {msg}"))
        self.allow_provisional_read = allow_provisional_read
        self.read_key_offset = read_key_offset
        self.identity: ECUIdentity | None = None
        self._unlocked = False

    def _log(self, msg: str) -> None:
        self._on_progress(msg)

    async def _send(self, request: bytes, timeout_ms: int = 2000) -> KWPResponse:
        raw = await self.iface.transact(request, timeout_ms)
        resp = kwp.parse_response(raw)
        pending = 0
        while resp.pending:
            pending += 1
            if pending > PENDING_MAX:
                raise MED9Error("Too many 0x78 responsePending replies")
            receive = getattr(self.iface, "receive", None)
            if receive is None:
                raise MED9Error("responsePending but the interface cannot wait for a later reply")
            resp = kwp.parse_response(await receive(max(timeout_ms, 5000)))
        return resp

    async def tester_present(self) -> None:
        resp = await self._send(kwp.req_tester_present(response_required=True))
        if not resp.ok:
            raise MED9Error(f"TesterPresent failed: NRC {resp.nrc_name()}")

    # ── Identification ─────────────────────────────────────────────────────

    async def identify(self) -> ECUIdentity:
        ident = ECUIdentity()
        for opt in IDENT_OPTIONS:
            resp = await self._send(kwp.req_read_ecu_identification(opt))
            if not resp.ok:
                self._log(f"ident 0x{int(opt):02X}: NRC {resp.nrc_name()}")
                continue
            if not resp.data or resp.data[0] != opt:
                self._log(f"ident 0x{int(opt):02X}: unexpected echo {resp.data.hex()}")
                continue
            value = resp.data[1:]
            ident.raw[int(opt)] = value
            if opt == IdentOption.FLASH_STATUS:
                if len(value) >= 4:
                    ident.flash_status = kwp.FlashStatus.parse(value)
            else:
                setattr(ident, _IDENT_FIELD[int(opt)], kwp.ident_ascii(value))
        self.identity = ident
        for line in ident.lines():
            self._log(line)
        self._log("Note: MED9.1 identification option mapping is PROVISIONAL (see platforms/med9.py).")
        return ident

    # ── Security access (read level) ───────────────────────────────────────

    async def security_access_read(self) -> None:
        """0x27 requestSeed / sendKey with the PROVISIONAL read key."""
        resp = await self._send(kwp.req_security_access_seed(READ_SECURITY_LEVEL))
        if not resp.ok:
            raise MED9Error(f"SecurityAccess requestSeed failed: NRC {resp.nrc_name()}")
        if not resp.data or resp.data[0] != READ_SECURITY_LEVEL:
            raise MED9Error(f"SecurityAccess: unexpected seed reply {resp.data.hex()}")
        seed = resp.data[1:]
        if len(seed) < 4:
            if not any(seed):
                self._log("Security access: ECU already unlocked (empty seed).")
                self._unlocked = True
                return
            raise MED9Error(f"SecurityAccess: unexpected seed length {len(seed)}")
        key = med9_read_key(seed[:4], self.read_key_offset)
        self._log(f"Sending PROVISIONAL read key (seed + 0x{self.read_key_offset:X}).")
        resp = await self._send(kwp.req_security_access_key(READ_SECURITY_LEVEL, key))
        if not resp.ok:
            raise MED9Error(
                f"SecurityAccess key refused: NRC {resp.nrc_name()}. The MED9.1 read key is a "
                "PROVISIONAL community claim; a tuned ECU may use another offset "
                "(sa2.med9_read_key_offset_from_rom on its image)."
            )
        if len(resp.data) >= 2 and resp.data[1] not in (kwp.SECURITY_ACCESS_GRANTED,):
            self._log(f"SecurityAccess status byte 0x{resp.data[1]:02X} (ME7 reports 0x34); continuing.")
        self._unlocked = True
        self._log("Security access granted (read level).")

    # ── Read ───────────────────────────────────────────────────────────────

    async def read_ecu(self, address: int = FLASH_BASE, size: int = FLASH_SIZE, *,
                       dry_run: bool = False) -> bytes:
        """ReadMemoryByAddress loop.  ``dry_run`` prints the plan and sends
        nothing; a live read needs ``allow_provisional_read=True``."""
        plan = read_plan(address, size)
        self._log(f"MED9.1 read plan: 0x{address:06X}..0x{address + size - 1:06X} "
                  f"({size // 1024} KB) in {len(plan)} x ReadMemoryByAddress(0x23) of up to "
                  f"{READ_CHUNK} bytes, after SecurityAccess level 0x{READ_SECURITY_LEVEL:02X} "
                  f"with key seed+0x{self.read_key_offset:X}  [ALL PROVISIONAL]")
        if dry_run:
            self._log("Dry run — nothing sent.")
            return b""
        if not self.allow_provisional_read:
            raise MED9Error(READ_SERVICE_PROVISIONAL)
        if self.identity is None:
            await self.identify()
        await self.security_access_read()
        out = bytearray()
        for i, ch in enumerate(plan, 1):
            resp = await self._send(req_read_memory_by_address(ch.address, ch.size), timeout_ms=5000)
            if not resp.ok:
                hint = ""
                if resp.nrc in (NRC.SERVICE_NOT_SUPPORTED, NRC.SUB_FUNCTION_NOT_SUPPORTED):
                    hint = " (the ECU does not serve 0x23 this way; the read service must come from a trace)"
                raise MED9Error(f"ReadMemoryByAddress 0x{ch.address:06X} failed: NRC {resp.nrc_name()}{hint}")
            if len(resp.data) != ch.size:
                raise MED9Error(f"ReadMemoryByAddress 0x{ch.address:06X}: asked {ch.size} bytes, "
                                f"got {len(resp.data)}")
            out += resp.data
            if i % 256 == 0 or i == len(plan):
                self._log(f"  read {len(out) // 1024} KB / {size // 1024} KB")
        return bytes(out)

    # ── Write: refused ─────────────────────────────────────────────────────

    async def flash(self, *_args, **_kwargs) -> None:
        raise MED9Error(FLASH_REFUSED)
