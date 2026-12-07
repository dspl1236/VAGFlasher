"""
Bosch ME7.x (C167, KWP2000 over K-line) flash platform.

Covers ME7.1 / ME7.1.1 / ME7.5 engine ECUs with a 1 MB 29F800 flash mapped
at 0x800000 (file offset 0 = 0x800000).  512 KB files are calibration
extracts and are refused.

Sequence (the VAG KWP2000 flash procedure for ME7 as publicly documented and
as implemented by the ECU; each service is ISO 14230-3, the 0xC4/0xC5
routines and the 0x85 baud byte are VAG extensions, see protocols/kwp2000.py):
  1. Fast init (StartCommunication) — done by the interface.
  2. ReadEcuIdentification 0x87 / 0x88 / 0x89 / 0x94 / 0x9B / 0x9C.
  3. SecurityAccess in the standard session ("PreNegotiateSecurity": some
     images answer StartDiagnosticSession 0x85 with 7F 10 33 until logged in).
  4. StartDiagnosticSession 0x85 (programming) with the baud-rate byte.
     NRC 0x22 = engine speed not zero.  The ECU then runs its flash kernel
     from external RAM.
  5. SecurityAccess again inside the programming session (the kernel may hand
     out an all-zero seed; the key is still sent).
  6. Per flash sector:  EraseFlash 0x31 C4 → poll 0x33 C4 → RequestDownload
     0x34 (data format 0x11: Bosch RLE + XOR, see protocols/bosch_transfer)
     → TransferData 0x36 … → RequestTransferExit 0x37 →
     ValidateFlashChecksum 0x31 C5 / 0x33 C5.
  7. ECUReset 0x11 0x01; the ECU runs the RAM kernel until a full power cycle.

ME7.1.1 note (PROVISIONAL): the user's bench notes say the ECU drops the
K-line after the 0x85 response and must be re-initialised before the
programming-session login.  Other flashers have no such step.  This platform
probes the link after 0x85 and re-runs fast init only if the probe times out,
for both variants, so the behaviour is harmless where the link stays up.

Sector tables: AMD Am29F800B datasheet (publication 21505), sector
architecture tables for the bottom-boot (BB, device ID 0x2258) and top-boot
(BT, device ID 0x22D6) parts; the uniform 16 x 64 KB table is for the
non-boot-block replacements.  KWP cannot read the flash ID, so the layout is
a user choice; a wrong boot-cluster layout fails at the erase of the small
sectors, before anything is written.

Provenance: this module and protocols/kwp2000.py are this project's own
code written against ISO 14230 and the publicly documented behaviour of the
ECU.  No third-party flasher source code is included.
"""
from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn

from ..interfaces.base import BaseInterface, InterfaceError
from ..protocols import kwp2000 as kwp
from ..protocols.bosch_transfer import DATA_FORMAT_BOSCH, encode_download
from ..protocols.kwp2000 import NRC, FlashStatus, IdentOption, KWPResponse, Session
from ..protocols.sa2 import sa2_me7

console = Console()

FLASH_BASE = 0x800000           # C167 external flash window; file offset 0 = 0x800000
FLASH_SIZE = 0x100000           # 29F800: 1 MB
PROGRAMMING_BAUD = 10400        # stay at the connect rate; see README (PROVISIONAL for faster)
PENDING_MAX = 60                # max 0x78 replies per request
ERASE_POLL_INTERVAL = 0.5       # s between 0x33 C4 polls
ERASE_POLL_MAX = 240            # 2 minutes
LINK_PROBE_TIMEOUT_MS = 1500

# Sector sizes in bytes, lowest address first (Am29F800B datasheet, sector address tables).
SECTOR_LAYOUTS: dict[str, tuple[int, ...]] = {
    "29F800BB": (0x4000, 0x2000, 0x2000, 0x8000) + (0x10000,) * 15,   # bottom boot, ID 0x2258
    "29F800BT": (0x10000,) * 15 + (0x8000, 0x2000, 0x2000, 0x4000),   # top boot, ID 0x22D6
    "29F800":   (0x10000,) * 16,                                        # uniform
}
DEFAULT_LAYOUT = "29F800BB"
assert all(sum(v) == FLASH_SIZE for v in SECTOR_LAYOUTS.values())

# VAG part-number pattern as used by MESevenTool (meseventool/ecu_id.py _PN_RE).
PART_NUMBER_RE = re.compile(
    rb"(?:[0-9][A-Z][0-9]{6,7}[A-Z]{0,4}"      # 8D0907551M, 4Z7907551AA, 4D1907558
    rb"|0[0-9][A-Z][0-9]{6}[A-Z]{0,4}"          # 06A906032DL, 06B906018
    rb"|022906032[A-Z]{0,4}|021906018[A-Z]{0,4})"
)
IDENT_OPTIONS: tuple[IdentOption, ...] = (
    IdentOption.VAG_SPARE_PART_NUMBER,
    IdentOption.VAG_ECU_SOFTWARE_NUMBER,
    IdentOption.VAG_ECU_SOFTWARE_VERSION,
    IdentOption.SUPPLIER_ECU_SOFTWARE_NUMBER,
    IdentOption.CALIBRATION_IDENTIFIER,
    IdentOption.FLASH_STATUS,
)


class ME7FlashError(Exception):
    pass


class ME7Cancelled(ME7FlashError):
    """The caller's cancel check asked to stop at a safe point (nothing erased)."""


@dataclass(frozen=True)
class ProgressEvent:
    """Structured progress for a front end (the GUI); the CLI uses rich instead.

    ``op`` is ``"read"`` or ``"write"`` (byte progress: ``done`` of ``total``)
    or ``"sector"`` (one flash sector changed ``state``: checking, matched,
    erasing, writing, verified, written; ``index`` of ``count``, 1-based).
    ``"committed"`` is sent once, just before the first erase: from then on
    the flash is no longer intact and cancel is refused."""
    op: str
    done: int = 0
    total: int = 0
    index: int = 0
    count: int = 0
    address: int = 0
    size: int = 0
    state: str = ""


# ISO 3779 VIN: 17 characters, no I, O or Q.  ME7.1.1 answers ident 0x88 with
# the VIN (bench 07K906032S, 2026-12-04: 0x88 and 0x90 both return it); the
# ME7.5 benches refuse 0x88 with NRC 0x12.
VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")

# SecurityAccess lockout (bench 07K906032S, 2026-12-04): after one seed is left
# unanswered, every requestSeed in every session gets 7F 27 10 until the ECU is
# power-cycled; 92 s of waiting did not clear it.  A fresh power-up gave a seed
# in the default session and in 0x89.  So a seed must be answered at once, and a
# general reject on requestSeed usually means "power-cycle first".
# 06A906032 (06A906032DL 1037368009, ME7.5): the running firmware's service
# map (0x81A858) points SecurityAccess at a stub (0x83A474) that answers only
# 7F 27 10; outside a session the reply is 7F 27 11.  The real seed/key is in
# the programming kernel: 10 85 first, then 27 (bench 2026-12-05).  Other
# images (4B0906018CM) want the login before 10 85 instead, so the flow tries
# the standard-session login and continues when it is refused.
STUB_LOGIN_HINT = (
    "some ME7.5 images (06A906032) have no SecurityAccess outside the programming kernel; "
    "the login then happens after 10 85")

# Ident 0x9C byte 3 (programming preconditions), bit 0x02: immobilizer not
# authenticated (NefMoto's label).  With it set, 06A906032DL answers 10 85
# with 7F 10 78 a few times and then 7F 10 22; with the EEPROM immobilizer
# status at 0x012/0x022 changed 01 -> 02 the bit cleared and 10 85 opened
# (bench 2026-12-05).  Boot mode does not check it.
PRECONDITION_IMMO_NOT_AUTHENTICATED = 0x02

SEED_LOCKOUT_HINT = (
    "an ME7 rejects every seed request with general reject (7F 27 10) after a seed "
    "was left unanswered or a key was refused, until it is power-cycled; power-cycle "
    "the ECU and retry")


class UploadRefused(ME7FlashError):
    """RequestUpload answered NRC 0x52 / 0x53 (address or length not served)."""

    def __init__(self, nrc: int, msg: str):
        super().__init__(msg)
        self.nrc = nrc


UPLOAD_REFUSED_NRCS = (NRC.CANNOT_UPLOAD_FROM_SPECIFIED_ADDRESS, NRC.CANNOT_UPLOAD_NUMBER_OF_BYTES)
ME711_UPLOAD_CHUNK = 0x10000    # largest piece the bench 07K served below 0x0F0000
MIN_UPLOAD_CHUNK = 0x400


def merge_gaps(gaps) -> list[tuple[int, int]]:
    """Merge adjacent (address, size, ...) pieces into (address, size) runs."""
    runs: list[list[int]] = []
    for a, n, *_ in sorted(gaps):
        if runs and runs[-1][0] + runs[-1][1] == a:
            runs[-1][1] += n
        else:
            runs.append([a, n])
    return [(a, n) for a, n in runs]


class ME7SecurityNotAvailable(ME7FlashError):
    """requestSeed was refused in the standard session.  Some ECUs only
    serve SecurityAccess inside the programming kernel: the bench ME7.5
    06AUNI032BT answers 7F 27 10 in sessions 0x81 and 0x86.  Those probes left
    seeds unanswered, so that 7F 27 10 may be the seed lockout rather than a
    refusal (see SEED_LOCKOUT_HINT); not retested on a fresh power-up."""


# [VAG] ident 0x9B on ME7.5 is a 46-byte record, not a bare string (bench
# 2026-12-02, two ECUs, also what KWPBridge parses): part number [0:12],
# software version [12:16], a flag byte [16] (00 / 03), coding [17:20] and
# workshop code [20:24] big-endian (06AUNI032BT: 00 1D 56 / 00 00 00 01 ->
# 07510 / 00001; 8E0909518AK: 00 41 47 / 00 00 13 00 -> 16711 / 04864;
# PROVISIONAL split), two bytes [24:26], component name [26:46].
IDENT_9B_RECORD_LEN = 46

# How long a StartDiagnosticSession(programming) may keep answering
# 7F 10 78 before the tool gives up.  NefMoto waits 2 x P3max (10 s) for
# the final answer; both bench ME7.5 send ~100 pendings in 4 s and then
# nothing, which is covered by the interface timeout, not by a count.
PROGRAMMING_SESSION_PENDING_S = 15.0


# Programming ("death") flag: bit 7 of byte 8 of 95040 pages 30 and 31, the
# byte after the 6-character flash tool code; set by the kernel's 0x27 login,
# stored as P0602 / VAG 16986 if it stays set.  The kernel clears it after
# three matching 0x33 C5 results in a row with no RequestUpload open; on the
# bench these three ranges, as separate checks, were enough (and a pair was
# not).  Source: nyetwurk, NefMoto/NefMotoOpenSource issue #5 (ME7.5
# 4B0906018CH / 06A906032NL, RAM-kernel disassembly and bench).
CLOSE_CHECKSUM_RANGES = ((0x804000, 0x805FFF), (0x806000, 0x807FFF), (0x808000, 0x80FFFF))


@dataclass
class FlashBlock:
    """One flash sector: absolute ECU address and its data."""
    address: int
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def end(self) -> int:
        return self.address + self.size - 1


@dataclass
class ECUIdentity:
    part_number: str = ""
    software_number: str = ""
    vin: str = ""                 # ident 0x88 on ME7.1.1 (07K906032S) is the VIN
    software_version: str = ""
    supplier_software_number: str = ""
    calibration_id: str = ""
    component: str = ""
    coding: str = ""
    wsc: str = ""
    program_id: str = ""          # ident 0x87 when it is not a part number (bench ME7.5: "P0000 A4.0.2")
    flash_status: FlashStatus | None = None
    raw: dict[int, bytes] = field(default_factory=dict)

    def apply_0x87(self, value: bytes) -> None:
        """VAG_SPARE_PART_NUMBER — only when it looks like one.  The bench
        ME7.5 answers ``06 'P0000' 08 'A4.0.2' 00 FF``, a version record."""
        text = kwp.ident_ascii(value)
        if PART_NUMBER_RE.fullmatch(text.encode("ascii", "ignore")):
            self.part_number = text
        else:
            # printable runs separated by tag bytes: 06 "P0000" 08 "A4.0.2" 00 FF
            parts = [m.decode("ascii").strip() for m in re.findall(rb"[ -~]+", value)]
            self.program_id = " ".join(p for p in parts if p) or text

    def apply_0x9b(self, value: bytes) -> None:
        """CALIBRATION_IDENTIFIER slot: a bare string on some images, the
        46-byte record on the ME7.5 (see IDENT_9B_RECORD_LEN)."""
        if len(value) < IDENT_9B_RECORD_LEN:
            self.calibration_id = kwp.ident_ascii(value)
            return
        pn = kwp.ident_ascii(value[0:12])
        if not self.part_number and len(pn) >= 9:
            self.part_number = pn
        self.software_version = self.software_version or kwp.ident_ascii(value[12:16])
        self.coding = f"{int.from_bytes(value[17:20], 'big'):05d}"
        self.wsc = f"{int.from_bytes(value[20:24], 'big'):05d}"
        self.component = kwp.ident_ascii(value[26:46])
        self.calibration_id = self.component

    @property
    def ram_kernel(self) -> bool:
        """The flash kernel identifies itself with the text THIS-IS-THE-RAM-PROGRAM
        (hyphens vary) in the ident strings: the ECU is still on the programming
        kernel from an earlier write and needs a power cycle."""
        text = " ".join(kwp.ident_ascii(v) for v in self.raw.values()).upper()
        return "RAM" in text and "PROGRAM" in text and "THIS" in text

    def lines(self) -> list[str]:
        out = [
            f"Part number        : {self.part_number or '-'}",
            f"Software number    : {self.software_number or '-'}",
            f"Software version   : {self.software_version or '-'}",
            f"Supplier SW number : {self.supplier_software_number or '-'}",
            f"Calibration id     : {self.calibration_id or '-'}",
        ]
        if self.vin:
            out.insert(1, f"VIN                : {self.vin}")
        if self.program_id:
            out.append(f"Ident 0x87         : {self.program_id} (not a part number)")
        if self.coding or self.wsc:
            out.append(f"Coding / WSC       : {self.coding or '-'} / {self.wsc or '-'} (0x9B record, PROVISIONAL split)")
        if self.flash_status:
            fs = self.flash_status
            out.append(f"Flash status       : consistency=0x{fs.consistency:02X} attempts={fs.attempts} "
                       f"ok={fs.successful} preconditions=0x{fs.preconditions:02X}")
        if self.ram_kernel:
            out.append("WARNING            : ECU is running its RAM programming kernel "
                       "(power-cycle before flashing)")
        return out


def flash_status_lines(fs: FlashStatus) -> list[str]:
    """Ident 0x9C, field by field.  Only precondition bit 0x02 has a sourced
    meaning (PRECONDITION_IMMO_NOT_AUTHENTICATED); other set bits are shown
    as bits, not guessed at."""
    out = [f"Flash consistency  : 0x{fs.consistency:02X}",
           f"Flash attempts     : {fs.attempts} ({fs.successful} successful)",
           f"Preconditions      : 0x{fs.preconditions:02X}"
           + (" (none set)" if fs.preconditions == 0 else "")]
    for bit in range(8):
        mask = 1 << bit
        if not fs.preconditions & mask:
            continue
        if mask == PRECONDITION_IMMO_NOT_AUTHENTICATED:
            out.append(f"  bit 0x{mask:02X}          : immobilizer not authenticated")
        else:
            out.append(f"  bit 0x{mask:02X}          : set (meaning not documented)")
    return out


def identity_hints(ident: ECUIdentity) -> list[str]:
    """What the ident alone says about the next flash or read attempt."""
    hints = []
    if ident.ram_kernel:
        hints.append("The ECU is running its RAM programming kernel from an earlier attempt: "
                     "power-cycle it before flashing.")
    fs = ident.flash_status
    if fs is not None and fs.preconditions & PRECONDITION_IMMO_NOT_AUTHENTICATED:
        hints.append("Immobilizer not authenticated (0x9C preconditions bit 0x02): the programming "
                     "session (10 85) will be refused. Flash in the car with the cluster present, "
                     "turn the immobilizer off in the EEPROM on the bench, or use boot mode.")
    return hints


def normalize_part_number(pn: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", pn.upper())


def rom_part_numbers(data: bytes) -> list[str]:
    """Distinct VAG part numbers found in the ROM string table (MESevenTool rule)."""
    seen: list[str] = []
    for m in PART_NUMBER_RE.finditer(data):
        pn = m.group(0).decode("ascii")
        if pn not in seen:
            seen.append(pn)
    return seen


def validate_rom(data: bytes) -> None:
    """Refuse anything but a full 1 MB image (512 KB = calibration extract)."""
    if len(data) != FLASH_SIZE:
        kb = len(data) // 1024
        hint = " (a 512 KB file is a calibration extract, not a flashable image)" if kb == 512 else ""
        raise ME7FlashError(f"ME7 image must be exactly {FLASH_SIZE // 1024} KB, got {kb} KB{hint}")


CHECKSUM_MODES = ("check", "fix", "ignore")


def checksum_report(result) -> list[str]:
    """ASCII lines for a ChecksumResult (its own summary uses check marks)."""
    return [line.replace("✓", "OK").replace("✗", "BAD").strip()
            for line in result.summary().splitlines()]


def tolerated_multipoint_mismatches(result) -> list[str]:
    """Multipoint blocks that fail while another block over the same range
    passes, with the main checksum and CRC layers all correct.

    06A906032RN carrying a Unitronic Uni2+ file (bench 2026-12-07): block 1
    (0x800000-0x803FFF) stored one below its calculated value while block 3,
    same range, matched; the ECU runs that exact file.  The twin shows the data
    is intact, so the gate passes such a file and says so.  Returns one line per
    tolerated block, or [] when anything else fails (then the gate refuses)."""
    if not (result.main.all_ok and result.crc.all_ok and result.multi.found):
        return []
    blocks = result.multi.blocks
    good = {(b.start, b.end) for b in blocks if b.crc_ok and b.neg_ok}
    lines = []
    for b in blocks:
        if b.crc_ok and b.neg_ok:
            continue
        if (b.start, b.end) not in good:
            return []
        lines.append(f"multipoint block {b.index} (0x{FLASH_BASE + b.start:06X}-0x{FLASH_BASE + b.end:06X}) "
                     f"stored 0x{b.stored_crc:08X}, calc 0x{b.calc_crc:08X}: tolerated, another block over "
                     "the same range matches (seen in tuner files the ECU runs)")
    return lines


def checksum_gate(data: bytes, mode: str = "check") -> tuple[bytes, list[str]]:
    """The ME7 checksum gate in front of a flash.

    ``check``: refuse an image whose checksums do not verify (main checksum
    missing or wrong, or a multipoint / CRC32 layer found but wrong).
    ``fix``: correct them and return the corrected image.  ``ignore``: no
    check.  Returns the image to flash and a report.
    """
    from . import me7_checksum

    if mode not in CHECKSUM_MODES:
        raise ValueError(f"checksum mode {mode!r}")
    if mode == "ignore":
        return data, ["Checksums: not checked (--ignore-checksums)"]
    result = me7_checksum.check_image(data)
    lines = checksum_report(result)
    if result.all_ok:
        return data, lines
    tolerated = tolerated_multipoint_mismatches(result)
    if mode == "check" and tolerated:
        return data, lines + tolerated
    if mode == "check":
        raise ME7FlashError(
            "ME7 checksums do not verify; flashing this file could leave the ECU unable to "
            "start. " + "; ".join(lines) + ". Use --fix-checksums to correct them (a corrected "
            "copy is saved), or --ignore-checksums if you know the file is right.")
    fixed, after = me7_checksum.fix_image(data)
    if not after.all_ok:
        raise ME7FlashError("ME7 checksums could not be corrected: "
                            + "; ".join(checksum_report(after)))
    return fixed, ["Checksums corrected:"] + checksum_report(after)


def split_into_sectors(data: bytes, layout: str = DEFAULT_LAYOUT,
                       base: int = FLASH_BASE) -> list[FlashBlock]:
    """Cut a 1 MB image into FlashBlocks following the sector table."""
    validate_rom(data)
    try:
        sizes = SECTOR_LAYOUTS[layout]
    except KeyError:
        raise ME7FlashError(f"Unknown flash layout {layout!r}; choose from {list(SECTOR_LAYOUTS)}")
    blocks, off = [], 0
    for sz in sizes:
        blocks.append(FlashBlock(base + off, data[off:off + sz]))
        off += sz
    return blocks


class ME7Platform:
    """
    ME7.x KWP2000 flash sequence.

    Usage:
        async with J2534Interface(protocol="iso14230") as iface:
            platform = ME7Platform(iface, variant="me711")
            ident = await platform.identify()
            await platform.flash(split_into_sectors(data), rom=data)
    """

    def __init__(
        self,
        interface: BaseInterface,
        variant: str = "me7",
        layout: str = DEFAULT_LAYOUT,
        force: bool = False,
        on_progress: Callable[[str], None] | None = None,
        write_all: bool = False,
        on_event: Callable[[ProgressEvent], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ):
        self.iface = interface
        self.variant = variant.lower()
        self.layout = layout
        self.force = force
        self.write_all = write_all
        self._on_progress = on_progress or (lambda msg: console.print(f"  {msg}"))
        self._on_event = on_event
        self._cancel_check = cancel_check
        self.committed = False          # True from the first erase on: cancel is refused
        self.identity: ECUIdentity | None = None
        self.max_block_size = kwp.DEFAULT_MAX_BLOCK_SIZE
        self.read_gaps: list[tuple[int, int, int]] = []
        self.security_level = 0x01
        self._unlocked = False
        self._session = Session.STANDARD

    def _log(self, msg: str) -> None:
        self._on_progress(msg)

    def _event(self, op: str, **kw) -> None:
        if self._on_event is not None:
            self._on_event(ProgressEvent(op, **kw))

    def _check_cancel(self) -> None:
        """Raise ME7Cancelled if the caller asked to stop.  Only called at points
        where stopping leaves the flash as it was; never once an erase started."""
        if self._cancel_check is not None and not self.committed and self._cancel_check():
            raise ME7Cancelled("Cancelled; nothing was erased or written.")

    @contextlib.contextmanager
    def _byte_progress(self, op: str, total: int) -> Iterator[Callable[[int], None]]:
        """An ``advance(n)`` for byte progress: ProgressEvents when the caller
        gave ``on_event``, else a rich progress bar on the console."""
        if self._on_event is not None:
            done = [0]

            def advance(n: int) -> None:
                done[0] += n
                self._event(op, done=min(done[0], total), total=total)
            self._event(op, done=0, total=total)
            yield advance
            return
        with Progress(SpinnerColumn(), TextColumn(f"  {'Reading' if op == 'read' else 'Writing'}"),
                      BarColumn(), TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
                      console=console, transient=True) as progress:
            task = progress.add_task("", total=total)
            yield lambda n: progress.advance(task, n)

    # ── Transport helpers ───────────────────────────────────────────────────

    async def _send(self, request: bytes, timeout_ms: int = 2000,
                    pending_budget_s: float | None = None) -> KWPResponse:
        """Send a request; on 7F xx 78 keep reading (K-line: the ECU sends
        the final answer later, the request is not repeated).  Pendings are
        limited by count (PENDING_MAX) or, when ``pending_budget_s`` is
        given, by time: the bench ME7.5 answers 0x85 with ~100 pendings in
        4 s, far more than the count allows."""
        raw = await self.iface.transact(request, timeout_ms)
        resp = kwp.parse_response(raw)
        pending = 0
        deadline = (asyncio.get_running_loop().time() + pending_budget_s) if pending_budget_s else None
        while resp.pending:
            pending += 1
            if deadline is not None:
                if asyncio.get_running_loop().time() > deadline:
                    raise ME7FlashError(f"Still 0x78 responsePending after {pending_budget_s:.0f} s "
                                        f"({pending} replies)")
            elif pending > PENDING_MAX:
                raise ME7FlashError("Too many 0x78 responsePending replies")
            receive = getattr(self.iface, "receive", None)
            if receive is not None:
                raw = await receive(max(timeout_ms, 5000))
            else:
                await asyncio.sleep(0.5)
                raw = await self.iface.transact(request, timeout_ms)
            resp = kwp.parse_response(raw)
        return resp

    def _assert_ok(self, resp: KWPResponse, context: str) -> None:
        if not resp.ok:
            raise ME7FlashError(f"{context} failed: NRC {resp.nrc_name()}")

    async def tester_present(self) -> None:
        resp = await self._send(kwp.req_tester_present(response_required=True))
        self._assert_ok(resp, "TesterPresent")

    # ── Identification ──────────────────────────────────────────────────────

    async def identify(self) -> ECUIdentity:
        """Read the identification options; tolerant of options the ECU rejects
        or leaves unanswered.  The ME7 loader, woken by a 5-baud init at 0x01
        after an unfinished flash, drops the first request after the init
        without a reply (bench, 4B0906018CM, 2026-12-02); only if no option
        answers at all is the link treated as dead."""
        ident = ECUIdentity()
        answered = 0
        last_err: InterfaceError | None = None
        for opt in IDENT_OPTIONS:
            self._check_cancel()
            try:
                resp = await self._send(kwp.req_read_ecu_identification(opt))
            except InterfaceError as e:
                self._log(f"ident 0x{int(opt):02X}: no reply ({e})")
                last_err = e
                continue
            answered += 1
            if not resp.ok:
                self._log(f"ident 0x{int(opt):02X}: NRC {resp.nrc_name()}")
                continue
            if not resp.data or resp.data[0] != opt:
                self._log(f"ident 0x{int(opt):02X}: unexpected echo {resp.data.hex()}")
                continue
            value = resp.data[1:]
            ident.raw[int(opt)] = value
            if opt == IdentOption.VAG_SPARE_PART_NUMBER:
                ident.apply_0x87(value)
            elif opt == IdentOption.VAG_ECU_SOFTWARE_NUMBER:
                text = kwp.ident_ascii(value)
                if VIN_RE.fullmatch(text):
                    ident.vin = text
                else:
                    ident.software_number = text
            elif opt == IdentOption.VAG_ECU_SOFTWARE_VERSION:
                ident.software_version = kwp.ident_ascii(value)
            elif opt == IdentOption.SUPPLIER_ECU_SOFTWARE_NUMBER:
                ident.supplier_software_number = kwp.ident_ascii(value)
            elif opt == IdentOption.CALIBRATION_IDENTIFIER:
                ident.apply_0x9b(value)
            elif opt == IdentOption.FLASH_STATUS and len(value) >= 4:
                ident.flash_status = FlashStatus.parse(value)
        if not answered and last_err is not None:
            raise last_err
        self.identity = ident
        for line in ident.lines():
            self._log(line)
        return ident

    def check_part_number(self, rom: bytes, ident: ECUIdentity) -> None:
        """Refuse a file whose part number does not match the ECU unless --force."""
        ecu_pn = normalize_part_number(ident.part_number)
        file_pns = [normalize_part_number(p) for p in rom_part_numbers(rom)]
        if not ecu_pn:
            msg = "ECU did not report a part number (ident 0x87)"
        elif not file_pns:
            msg = "no VAG part number found in the file"
        elif ecu_pn not in file_pns and ecu_pn[:9] not in {p[:9] for p in file_pns}:
            msg = f"part number mismatch: ECU {ident.part_number} vs file {', '.join(rom_part_numbers(rom))}"
        else:
            if ecu_pn not in file_pns:
                self._log(f"Part number family match only: ECU {ident.part_number}, "
                          f"file {', '.join(rom_part_numbers(rom))}")
            return
        if self.force:
            self._log(f"WARNING: {msg} — continuing because --force was given")
            return
        raise ME7FlashError(f"{msg} (use --force to override)")

    # ── Session / security ──────────────────────────────────────────────────

    async def security_access(self) -> None:
        """SecurityAccess 0x27 with the ME7 key schedule (sa2_me7).
        Aborts before any write when the key is refused.  The key goes out
        right after the seed: an unanswered seed locks requestSeed until a
        power cycle (SEED_LOCKOUT_HINT)."""
        resp = await self._send(kwp.req_security_access_seed(self.security_level))
        hint = f" ({SEED_LOCKOUT_HINT})" if resp.nrc == NRC.GENERAL_REJECT else ""
        if not resp.ok and not self._unlocked and self._session == Session.STANDARD:
            why = f"; or {STUB_LOGIN_HINT}" if resp.nrc in (NRC.GENERAL_REJECT, NRC.SERVICE_NOT_SUPPORTED) else ""
            raise ME7SecurityNotAvailable(
                f"SecurityAccess requestSeed refused in the standard session: NRC {resp.nrc_name()}{hint}{why}")
        if not resp.ok:
            raise ME7FlashError(f"SecurityAccess requestSeed failed: NRC {resp.nrc_name()}{hint}")
        if not resp.data or resp.data[0] != self.security_level:
            raise ME7FlashError(f"SecurityAccess: unexpected seed reply {resp.data.hex()}")
        seed = resp.data[1:]
        if len(seed) < 4:
            # an ECU that is already unlocked answers requestSeed with no seed bytes
            if not any(seed):
                self._log("Security access: ECU already unlocked (empty seed).")
                self._unlocked = True
                return
            raise ME7FlashError(f"SecurityAccess: unexpected seed length {len(seed)}")
        key = sa2_me7(seed[:4])
        resp = await self._send(kwp.req_security_access_key(self.security_level, key))
        if not resp.ok:
            raise ME7FlashError(
                f"SecurityAccess key refused: NRC {resp.nrc_name()}. "
                "Nothing has been written. The ME7 key schedule uses table index 0x3F "
                "(PROVISIONAL); if this ECU uses another index the flash cannot proceed. "
                "The ECU now refuses seed requests until it is power-cycled."
            )
        if len(resp.data) < 2 or resp.data[1] != kwp.SECURITY_ACCESS_GRANTED:
            raise ME7FlashError(f"SecurityAccess: key not accepted, reply {resp.data.hex()}")
        self._unlocked = True
        self._log("Security access granted.")

    async def _programming_conditions_reason(self) -> str:
        """Explain a 10 85 refusal with NRC 0x22 from ident 0x9C."""
        fs = self.identity.flash_status if self.identity else None
        if fs is None:
            try:
                r = await self._send(kwp.req_read_ecu_identification(IdentOption.FLASH_STATUS))
                if r.ok and len(r.data) >= 5:
                    fs = FlashStatus.parse(r.data[1:5])
            except (InterfaceError, ValueError):
                fs = None
        if fs is not None and fs.preconditions & PRECONDITION_IMMO_NOT_AUTHENTICATED:
            return (f"programming preconditions 0x{fs.preconditions:02X}: immobilizer not authenticated. "
                    "Flash in the car (cluster present), or on the bench with the immobilizer off in the "
                    "EEPROM (bsl read --what eeprom, then bsl write-eeprom; keep the backup), or use boot "
                    "mode, which does not check it. Nothing was written.")
        pre = f" (preconditions 0x{fs.preconditions:02X})" if fs is not None else ""
        return f"engine speed is not zero (engine must be off, ignition on){pre}. Nothing was written."

    async def start_development_session(self) -> None:
        """Default-session login, then StartDiagnosticSession 0x86 (ME7.1.1
        read path; 0x86 answers 7F 10 33 before the login)."""
        self._log("Security access (standard session)...")
        await self.security_access()
        self._log("Starting development session (0x86)...")
        resp = await self._send(kwp.req_start_diagnostic_session(Session.DEVELOPMENT), timeout_ms=5000)
        self._assert_ok(resp, "StartDiagnosticSession(development)")
        self._session = Session.DEVELOPMENT

    async def start_programming_session(self) -> None:
        """Standard-session login → 0x10 0x85 <baud> → link check → login again."""
        self._log("Security access (standard session)...")
        try:
            await self.security_access()
        except ME7SecurityNotAvailable as e:
            # not every image does the "PreNegotiateSecurity" step; the
            # bench ME7.5 refuses 0x27 outside the programming kernel
            self._log(f"{e}; continuing to the programming session")

        self._log("Starting programming session (0x85)...")
        try:
            resp = await self._send(kwp.req_start_diagnostic_session(Session.PROGRAMMING, PROGRAMMING_BAUD),
                                    timeout_ms=5000, pending_budget_s=PROGRAMMING_SESSION_PENDING_S)
        except InterfaceError as e:
            raise ME7FlashError(
                f"StartDiagnosticSession(programming) got no final answer: {e}. "
                "The ECU answered 7F 10 78 (responsePending) for a few seconds and then went quiet. Both bench "
                "ME7.5 (a Unitronic 06AUNI032BT and a stock 8E0909518AK, logged in, any baud byte, any "
                "header/address) do this. NefMoto's notes say ME7.5 bench programming needs pin 121 at +12 V "
                "besides the usual power pins, and that after an abort you retry on the same power-on. Nothing "
                "was written; the ECU answers a new fast init after about 1.5 s."
            ) from e
        if not resp.ok:
            if resp.nrc == NRC.CONDITIONS_NOT_CORRECT:
                raise ME7FlashError("StartDiagnosticSession(programming) refused with NRC 0x22: "
                                    + await self._programming_conditions_reason())
            self._assert_ok(resp, "StartDiagnosticSession(programming)")
        self._session = Session.PROGRAMMING

        # ME7.1.1 (PROVISIONAL): the ECU may drop the link while it moves to its RAM kernel.
        await asyncio.sleep(0.5 if self.variant != "me711" else 1.5)
        try:
            await self._send(kwp.req_tester_present(), timeout_ms=LINK_PROBE_TIMEOUT_MS)
        except (InterfaceError, ME7FlashError):
            reconnect = getattr(self.iface, "reconnect", None)
            if reconnect is None:
                raise ME7FlashError("Link dropped after programming session and interface cannot re-init")
            self._log("Link dropped after 0x85 — re-initialising K-line...")
            await reconnect()
            await self._send(kwp.req_tester_present(), timeout_ms=LINK_PROBE_TIMEOUT_MS)

        self._log("Security access (programming session)...")
        await self.security_access()

    # ── Flash primitives ────────────────────────────────────────────────────

    async def erase(self, block: FlashBlock) -> None:
        resp = await self._send(kwp.req_erase_flash(block.address, block.end), timeout_ms=10000)
        if not resp.ok and resp.nrc != NRC.ROUTINE_NOT_COMPLETE:
            raise ME7FlashError(
                f"EraseFlash 0x{block.address:06X}-0x{block.end:06X} failed: NRC {resp.nrc_name()}"
                + (" (wrong flash layout? try --layout 29F800BT)" if resp.nrc == NRC.GENERAL_REJECT else "")
            )
        for _ in range(ERASE_POLL_MAX):
            resp = await self._send(kwp.req_erase_flash_result(), timeout_ms=10000)
            if resp.ok:
                if len(resp.data) >= 2 and resp.data[0] == kwp.VAGRoutine.ERASE_FLASH:
                    if resp.data[1] == 0:
                        return
                    raise ME7FlashError(f"EraseFlash result status 0x{resp.data[1]:02X}")
                raise ME7FlashError(f"EraseFlash: unexpected result {resp.data.hex()}")
            if resp.nrc in (NRC.ROUTINE_NOT_COMPLETE, NRC.BUSY_REPEAT_REQUEST):
                await asyncio.sleep(ERASE_POLL_INTERVAL)
                continue
            raise ME7FlashError(f"EraseFlash result failed: NRC {resp.nrc_name()}")
        raise ME7FlashError("EraseFlash did not complete in time")

    async def request_download(self, block: FlashBlock) -> None:
        # The ME7 loader refuses data format 0x00 (NRC 0x40) and takes 0x11,
        # Bosch compression + encryption (bench, 4B0906018CM, 2026-12-02).
        resp = await self._send(kwp.req_request_download(block.address, block.size, DATA_FORMAT_BOSCH),
                                timeout_ms=5000)
        self._assert_ok(resp, f"RequestDownload 0x{block.address:06X}")
        if resp.data:
            self.max_block_size = resp.data[0] or kwp.DEFAULT_MAX_BLOCK_SIZE

    async def transfer(self, block: FlashBlock, label: str,
                       advance: Callable[[int], None] | None = None) -> None:
        max_data = max(1, min(self.max_block_size, kwp.MAX_PAYLOAD) - 1)
        off = 0
        for msg, n in encode_download(block.data, max_data):
            resp = await self._send(kwp.req_transfer_data(msg), timeout_ms=5000)
            self._assert_ok(resp, f"TransferData {label} @ +0x{off:05X}")
            off += n
            if advance is not None:
                advance(n)
        resp = await self._send(kwp.req_request_transfer_exit(), timeout_ms=5000)
        self._assert_ok(resp, f"RequestTransferExit {label}")

    async def sector_checksum(self, block: FlashBlock, *, strict: bool = True) -> bool | None:
        """Run the ECU's 0x31 C5 range checksum against ``block.data``.

        True: the flash holds exactly this data.  False: it differs.  None:
        the ECU has no checksum routine.  With ``strict=False`` (the look-ahead
        before erasing) an unexpected refusal counts as "differs", so the
        sector is simply written."""
        crc16 = kwp.range_crc32(block.data) & 0xFFFF
        resp = await self._send(kwp.req_validate_flash_checksum(block.address, block.end, crc16),
                                timeout_ms=10000)
        if not resp.ok:
            if resp.nrc in (NRC.SUB_FUNCTION_NOT_SUPPORTED, NRC.SERVICE_NOT_SUPPORTED):
                return None
            if resp.nrc != NRC.ROUTINE_NOT_COMPLETE:
                if not strict:
                    return False
                raise ME7FlashError(f"ValidateFlashChecksum failed: NRC {resp.nrc_name()}")
        for _ in range(ERASE_POLL_MAX):
            resp = await self._send(kwp.req_validate_flash_checksum_result(), timeout_ms=10000)
            if resp.ok:
                return len(resp.data) >= 2 and resp.data[1] == 0
            if resp.nrc in (NRC.ROUTINE_NOT_COMPLETE, NRC.BUSY_REPEAT_REQUEST):
                await asyncio.sleep(ERASE_POLL_INTERVAL)
                continue
            if not strict:
                return False
            raise ME7FlashError(f"ValidateFlashChecksum result failed: NRC {resp.nrc_name()}")
        raise ME7FlashError("ValidateFlashChecksum did not complete in time")

    async def verify_checksum(self, block: FlashBlock) -> bool:
        """0x31 C5 range checksum after writing; False if the ECU has no checksum routine."""
        result = await self.sector_checksum(block)
        if result is None:
            self._log("  ECU has no checksum routine (0xC5); skipping verify.")
            return False
        if not result:
            raise ME7FlashError(f"Checksum verify of 0x{block.address:06X} failed")
        return True

    async def ecu_reset(self) -> None:
        try:
            resp = await self._send(kwp.req_ecu_reset(0x01), timeout_ms=3000)
            if not resp.ok:
                self._log(f"ECUReset refused: NRC {resp.nrc_name()} (power-cycle the ECU)")
        except InterfaceError:
            self._log("No reply to ECUReset (normal if the ECU restarted). Power-cycle the ECU.")

    async def close_programming(self, blocks: list[FlashBlock]) -> bool:
        """Three matching 0x31/0x33 C5 checksums over ``CLOSE_CHECKSUM_RANGES``,
        which clear the programming flag the kernel login set.  ``blocks`` must
        hold the data now in the flash for those ranges.  Never raises on a
        mismatch: returns False and says so."""
        image = {b.address: b for b in blocks}
        for start, end in CLOSE_CHECKSUM_RANGES:
            data = bytearray()
            addr = start
            while addr <= end and addr in image:
                data += image[addr].data
                addr = image[addr].end + 1
            if len(data) < end - start + 1:
                data = bytearray()
                for b in blocks:                      # ranges inside one larger sector
                    if b.address <= start and b.end >= end:
                        data = bytearray(b.data[start - b.address:end - b.address + 1])
            if len(data) < end - start + 1:
                self._log(f"  closing checksum 0x{start:06X}-0x{end:06X}: not covered by the file")
                return False
            ok = await self.sector_checksum(FlashBlock(start, bytes(data[:end - start + 1])),
                                            strict=False)
            if not ok:
                self._log(f"  closing checksum 0x{start:06X}-0x{end:06X} did not match: the "
                          "programming flag may stay set (P0602); flash the full file again")
                return False
        self._log("  Closing checksums matched (clears the programming flag).")
        return True

    async def clear_programming_flag(self, blocks: list[FlashBlock]) -> bool:
        """Programming session + login, then only the closing checksums."""
        if self.identity is None:
            await self.identify()
        self._check_cancel()
        await self.start_programming_session()
        ok = await self.close_programming(blocks)
        await self.ecu_reset()
        return ok

    # ── Top-level operations ───────────────────────────────────────────────

    async def flash(self, blocks: list[FlashBlock], rom: bytes | None = None) -> None:
        """Identify, check, session, security, then erase/write/verify each block."""
        if rom is not None:
            validate_rom(rom)
        ident = self.identity or await self.identify()
        if ident.ram_kernel and not self.force:
            raise ME7FlashError("ECU is running its RAM programming kernel from an earlier attempt; "
                                "power-cycle it first (or --force)")
        if rom is not None:
            self.check_part_number(rom, ident)

        self._log(f"ME7 flash: {len(blocks)} sectors, {sum(b.size for b in blocks) // 1024} KB, "
                  f"variant {self.variant}, layout {self.layout}")
        self._check_cancel()
        await self.start_programming_session()
        if not self._unlocked:
            raise ME7FlashError("Not unlocked; refusing to erase")

        try:
            skipped = await self._write_blocks(blocks)
        except Exception as e:
            self._log("Cancelled before any erase; running the closing checksums."
                      if isinstance(e, ME7Cancelled) else
                      "Flash failed; trying the closing checksums anyway.")
            try:
                await self.close_programming(blocks)
            except Exception as e:                  # the link may be gone
                self._log(f"  closing checksums not possible: {e}")
            raise
        written = len(blocks) - skipped
        self._log(f"{written} sector(s) written, {skipped} unchanged.")
        await self.close_programming(blocks)
        self._log("Resetting ECU.")
        await self.ecu_reset()

    async def _write_blocks(self, blocks: list[FlashBlock]) -> int:
        """Look-ahead, erase, write, verify each block; returns the skip count."""
        total = sum(b.size for b in blocks)
        n = len(blocks)
        with self._byte_progress("write", total) as advance:
            skipped = 0
            for i, block in enumerate(blocks, 1):
                label = f"sector {i}/{n} 0x{block.address:06X} ({block.size // 1024}KB)"

                def sector(state: str, i=i, block=block) -> None:
                    self._event("sector", index=i, count=n, address=block.address,
                                size=block.size, state=state)
                # Look ahead: a sector the ECU's checksum routine already
                # matches against the file is left alone (no erase, no write).
                if not self.write_all:
                    self._check_cancel()
                    sector("checking")
                    if await self.sector_checksum(block, strict=False):
                        self._log(f"  {label}: unchanged, skipped.")
                        sector("matched")
                        skipped += 1
                        advance(block.size)
                        continue
                self._check_cancel()
                if not self.committed:
                    self.committed = True
                    self._event("committed")
                self._log(f"Erasing {label}...")
                sector("erasing")
                await self.erase(block)
                await self.request_download(block)
                sector("writing")
                await self.transfer(block, label, advance)
                if await self.verify_checksum(block):
                    self._log(f"  {label}: written and verified.")
                    sector("verified")
                else:
                    self._log(f"  {label}: written.")
                    sector("written")
        return skipped

    async def read_ecu(self, address: int = FLASH_BASE, size: int = FLASH_SIZE) -> bytes:
        """RequestUpload 0x35 → TransferData 0x36 (bare) … → 0x37.
        ME7.5: the programming session (PROVISIONAL; the A4's kernel refused
        uploads), one upload.  ME7.1.1: login in the default session, then the
        development session 0x86 — bench 07K906032S 2026-12-04 refused 10 85
        <baud> with NRC 0x12 and served RequestUpload in 0x86 (75 3F, 63-byte
        blocks) — read in ME711_UPLOAD_CHUNK pieces, see _read_piecewise."""
        if self.identity is None:
            await self.identify()
        self.read_gaps = []
        self._check_cancel()
        if self.variant == "me711":
            await self.start_development_session()
        else:
            await self.start_programming_session()
        with self._byte_progress("read", size) as advance:
            if self.variant != "me711":
                return await self._upload(address, size, advance)
            return await self._read_piecewise(address, size, advance)

    async def _read_piecewise(self, address: int, size: int, advance) -> bytes:
        """Uploads of at most ME711_UPLOAD_CHUNK; a piece refused with NRC 0x52
        or 0x53 is halved down to MIN_UPLOAD_CHUNK, then left as 0xFF and
        recorded in ``read_gaps``.  Bench 07K906032S: one 0x010000+0xF0000
        upload got 0x53; 64 KB pieces worked up to 0x0F0000, then smaller ones
        to 0x0F7BFF; 0x0F7C00-0x0FFFFF and 0x000000-0x00FFFF were refused."""
        out = bytearray([0xFF]) * size
        end = address + size
        pending = [(a, min(ME711_UPLOAD_CHUNK, end - a)) for a in range(address, end, ME711_UPLOAD_CHUNK)]
        while pending:
            self._check_cancel()
            a, n = pending.pop(0)
            try:
                out[a - address:a - address + n] = await self._upload(a, n, advance)
            except UploadRefused as e:
                if n > MIN_UPLOAD_CHUNK:
                    h = n // 2
                    pending[0:0] = [(a, h), (a + h, n - h)]
                    continue
                self.read_gaps.append((a, n, e.nrc))
                advance(n)
        if sum(n for _, n, _ in self.read_gaps) == size:
            raise ME7FlashError(f"RequestUpload refused for the whole range 0x{address:06X}+0x{size:X}")
        if self.read_gaps:
            self._log(f"WARNING: {len(self.read_gaps)} piece(s) refused by the ECU, filled with 0xFF: "
                      + ", ".join(f"0x{a:06X}-0x{a + n - 1:06X}" for a, n in merge_gaps(self.read_gaps)))
        return bytes(out)

    async def _upload(self, address: int, size: int, advance) -> bytes:
        """One RequestUpload / TransferData… / RequestTransferExit."""
        resp = await self._send(kwp.req_request_upload(address, size), timeout_ms=5000)
        if not resp.ok and resp.nrc == NRC.SERVICE_NOT_SUPPORTED and self._session == Session.PROGRAMMING:
            raise ME7FlashError(
                "RequestUpload refused (NRC 0x11): this ECU's programming kernel does not serve reads. "
                "Seen on a 06A906032RN carrying a Unitronic file (tuner read protection, bench 2026-12-07), "
                "while a stock 06A906032DL kernel served the full 1 MB. Erase/write still work over K-line; "
                "for a backup use boot mode (vagflasher bsl read --what flash).")
        if not resp.ok and resp.nrc in UPLOAD_REFUSED_NRCS:
            raise UploadRefused(resp.nrc, f"RequestUpload 0x{address:06X}+0x{size:X}: NRC {resp.nrc_name()}")
        self._assert_ok(resp, "RequestUpload")
        if resp.data:
            self.max_block_size = resp.data[0] or kwp.DEFAULT_MAX_BLOCK_SIZE
        out = bytearray()
        while len(out) < size:
            self._check_cancel()
            resp = await self._send(kwp.req_transfer_data(), timeout_ms=5000)
            self._assert_ok(resp, f"TransferData(read) @ 0x{address + len(out):06X}")
            if not resp.data:
                raise ME7FlashError("TransferData(read) returned no data")
            out += resp.data
            advance(len(resp.data))
        resp = await self._send(kwp.req_request_transfer_exit(), timeout_ms=5000)
        self._assert_ok(resp, "RequestTransferExit(read)")
        return bytes(out[:size])
