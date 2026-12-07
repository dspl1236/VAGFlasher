"""
GUI jobs: the operations behind the buttons, without any Qt.

Each job is a plain function that runs on the worker thread and calls the same
library functions as the CLI (``cli._make_interface``, ``ME7Platform``,
``me7.checksum_gate``, ``me7_bsl``).  Nothing here speaks a protocol: progress
arrives as ``me7.ProgressEvent`` and cancel is the platform's own safe-point
check, refused from the first erase on.

A platform plugs in by providing the same set of jobs (see ``PLATFORMS``).
"""
from __future__ import annotations

import asyncio
import datetime
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..platforms import me7
from ..platforms.me7 import ProgressEvent

LogFn = Callable[[str], None]
EventFn = Callable[[ProgressEvent], None]


class JobContext:
    """What a running job can see of the front end: log, progress, cancel.

    ``request_cancel`` is honoured only while ``cancellable``; the platform
    sends a ``committed`` event just before its first erase and from then on
    the request is refused (``request_cancel`` returns False)."""

    def __init__(self, log: LogFn | None = None, on_event: EventFn | None = None,
                 on_cancellable: Callable[[bool], None] | None = None):
        self._log = log or (lambda m: None)
        self._on_event = on_event or (lambda e: None)
        self._on_cancellable = on_cancellable or (lambda c: None)
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self.cancellable = True
        self.sector_states: dict[int, str] = {}     # sector index -> last state

    def log(self, msg: str) -> None:
        self._log(msg)

    def event(self, ev: ProgressEvent) -> None:
        if ev.op == "committed":
            with self._lock:
                self.cancellable = False
            self._on_cancellable(False)
        elif ev.op == "sector":
            self.sector_states[ev.index] = ev.state
        self._on_event(ev)

    def count(self, *states: str) -> int:
        return sum(s in states for s in self.sector_states.values())

    def request_cancel(self) -> bool:
        with self._lock:
            if not self.cancellable:
                return False
            self._cancel.set()
            return True

    def cancel_requested(self) -> bool:
        return self._cancel.is_set()


# ── connection ────────────────────────────────────────────────────────────────

INTERFACES = {"kkl": "KKL cable (K-line, USB serial)", "j2534": "J2534 PassThru"}
VARIANTS = {"me7": "ME7.1 / ME7.5", "me711": "ME7.1.1"}


@dataclass
class Connection:
    interface: str = "kkl"
    port: str = "auto"                  # KKL serial port
    dll: str | None = None              # J2534 DLL (None: auto-detect)
    init: str = "fast"
    slow_address: int | None = None
    variant: str = "me7"
    layout: str = me7.DEFAULT_LAYOUT


def make_interface(conn: Connection):
    """The CLI's interface factory, with its click errors turned into plain ones."""
    import click

    from .. import cli
    try:
        return cli._make_interface(conn.interface, "me7", dll=conn.dll, init=conn.init,
                                   port=conn.port, slow_address=conn.slow_address)
    except click.ClickException as e:
        raise me7.ME7FlashError(e.format_message()) from e


@dataclass
class PortInfo:
    device: str
    label: str


def list_kkl_ports() -> list[PortInfo]:
    from ..interfaces.kkl import list_ports
    out = []
    for p in list_ports():
        tag = f" [{p.kind}]" if p.kind else ""
        out.append(PortInfo(p.device, f"{p.device}{tag} {p.description}".strip()))
    return out


def list_j2534_devices() -> list[PortInfo]:
    """Installed PassThru devices (Windows registry); empty elsewhere."""
    try:
        from ..interfaces.j2534 import J2534Interface
        return [PortInfo(d["dll"], f"{d['name']} ({d['dll']})") for d in J2534Interface.list_installed()]
    except Exception:
        return []


# ── ME7 jobs ──────────────────────────────────────────────────────────────────

@dataclass
class IdentifyResult:
    identity: me7.ECUIdentity
    status_lines: list[str]
    hints: list[str]
    link: str = ""


@dataclass
class ReadResult:
    path: Path
    size: int
    gaps: list[tuple[int, int]] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)


@dataclass
class FlashPlan:
    source: Path
    image: bytes                        # what will be written (corrected copy if fixed)
    report: list[str]                   # checksum gate report
    tolerated: list[str]                # tolerated multipoint mismatches in that report
    part_numbers: list[str]
    blocks: list[me7.FlashBlock]
    layout: str
    corrected: Path | None = None


@dataclass
class FlashResult:
    sectors: int
    written: int
    matched: int
    backup: Path | None = None


IfaceFactory = Callable[[Connection], object]


class ME7Jobs:
    """ME7 over K-line (KKL or J2534), plus C167 boot mode on the KKL cable."""

    name = "ME7 (K-line)"
    can_boot_mode = True

    def __init__(self, conn: Connection, iface_factory: IfaceFactory | None = None):
        self.conn = conn
        self._factory = iface_factory or make_interface

    def _platform(self, iface, ctx: JobContext, *, force: bool = False,
                  write_all: bool = False) -> me7.ME7Platform:
        return me7.ME7Platform(iface, variant=self.conn.variant, layout=self.conn.layout,
                               force=force, write_all=write_all, on_progress=ctx.log,
                               on_event=ctx.event, cancel_check=ctx.cancel_requested)

    def _run(self, ctx: JobContext, body):
        iface = self._factory(self.conn)

        async def go():
            async with iface:
                kb = getattr(iface, "key_bytes", b"")
                if kb:
                    ctx.log(f"K-line up: ECU 0x{iface.ecu_address:02X}, key bytes {kb.hex()}")
                if getattr(iface, "woke_kernel", False):
                    ctx.log("No fast-init reply; the ECU answered a 5-baud init at 0x01: it is "
                            "still in its programming kernel from an earlier attempt.")
                return await body(iface)
        return asyncio.run(go())

    # identify
    def identify(self, ctx: JobContext) -> IdentifyResult:
        async def body(iface):
            ident = await self._platform(iface, ctx).identify()
            hints = me7.identity_hints(ident)
            if getattr(iface, "woke_kernel", False):
                hints.insert(0, "The ECU answered only the programming-kernel wake (5-baud at 0x01): "
                                "power-cycle it before flashing.")
            status = me7.flash_status_lines(ident.flash_status) if ident.flash_status else []
            kb = getattr(iface, "key_bytes", b"")
            link = f"ECU 0x{iface.ecu_address:02X}, key bytes {kb.hex()}" if kb else ""
            return IdentifyResult(ident, status, hints, link)
        return self._run(ctx, body)

    # read
    def read(self, ctx: JobContext, output: Path,
             address: int = me7.FLASH_BASE, size: int = me7.FLASH_SIZE) -> ReadResult:
        async def body(iface):
            p = self._platform(iface, ctx)
            data = await p.read_ecu(address, size)
            return data, list(p.read_gaps)
        data, gaps = self._run(ctx, body)
        output = Path(output)
        output.write_bytes(data)
        runs = me7.merge_gaps(gaps)
        ctx.log(f"Read complete: {output} ({len(data):,} bytes)")
        if runs:
            ctx.log("The ECU refused " + ", ".join(f"0x{a:06X}-0x{a + n - 1:06X}" for a, n in runs)
                    + "; those bytes are 0xFF in the file.")
        return ReadResult(output, len(data), runs)

    # flash
    def prepare_flash(self, ctx: JobContext, path: Path, mode: str = "check") -> FlashPlan:
        """File checks before connecting: size, checksum gate, sector split.
        ``mode`` fix saves a corrected copy next to the file, as the CLI does."""
        path = Path(path)
        data = path.read_bytes()
        me7.validate_rom(data)
        image, report = me7.checksum_gate(data, mode)
        corrected = None
        if image != data:
            corrected = path.with_name(path.stem + ".csfixed" + path.suffix)
            corrected.write_bytes(image)
            report = report + [f"Corrected copy saved: {corrected} (this is what will be written)"]
        for line in report:
            ctx.log(line)
        blocks = me7.split_into_sectors(image, self.conn.layout)
        return FlashPlan(path, image, report, [line for line in report if "tolerated" in line],
                         me7.rom_part_numbers(image), blocks, self.conn.layout, corrected)

    def flash(self, ctx: JobContext, plan: FlashPlan, *, force: bool = False,
              write_all: bool = False) -> FlashResult:
        async def body(iface):
            p = self._platform(iface, ctx, force=force, write_all=write_all)
            await p.flash(plan.blocks, rom=plan.image)
        self._run(ctx, body)
        return FlashResult(len(plan.blocks), ctx.count("verified", "written"), ctx.count("matched"))

    def clear_flag(self, ctx: JobContext, path: Path) -> bool:
        data = Path(path).read_bytes()
        blocks = me7.split_into_sectors(data, self.conn.layout)

        async def body(iface):
            return await self._platform(iface, ctx).clear_programming_flag(blocks)
        return self._run(ctx, body)

    # boot mode (C167 bootstrap loader on the KKL cable)
    def bsl_read(self, ctx: JobContext, output: Path, what: str = "flash",
                 baud: int = 9600) -> ReadResult:
        from ..platforms import c167_bsl as B
        from ..platforms import me7_bsl

        def progress(done: int, total: int) -> None:
            if ctx.cancel_requested():
                raise me7.ME7Cancelled("Cancelled; nothing was written to the file.")
            ctx.event(ProgressEvent("read", done=done, total=total))
        with me7_bsl.loader(self.conn.port, baud, log=ctx.log) as ldr:
            data = me7_bsl.read_target(ldr, what, progress=progress)
        output = Path(output)
        output.write_bytes(data)
        ctx.log(f"Wrote {output} ({len(data):,} bytes)")
        extra = []
        if what == "eeprom":
            for page, code, flag in B.programming_record(data):
                extra.append(f"page {page}: flash tool code {code!r}, programming flag "
                             + ("SET (P0602 programming error)" if flag else "clear"))
            for line in extra:
                ctx.log(line)
        return ReadResult(output, len(data), [], extra)

    def bsl_write(self, ctx: JobContext, plan: FlashPlan, *, baud: int = 125000,
                  force: bool = False, full_read: bool = False,
                  backup: Path | None = None) -> FlashResult:
        from ..platforms import me7_bsl

        if backup is None:
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = plan.source.with_name(f"{plan.source.stem}.backup-{stamp}.bin")
        with me7_bsl.loader(self.conn.port, baud, flash=True, log=ctx.log) as ldr:
            r = me7_bsl.write_image(ldr, plan.image, plan.layout, backup, force=force,
                                    full_read=full_read, on_event=ctx.event,
                                    cancel_check=ctx.cancel_requested)
        return FlashResult(r.total, r.written, r.total - r.written, r.backup)


PLATFORMS: dict[str, type[ME7Jobs]] = {"me7": ME7Jobs}
