"""
VAGFlasher CLI.

Usage:
    vagflasher identify --ecu me7  --interface j2534
    vagflasher flash    --ecu me7  --interface j2534      tuned.bin
    vagflasher flash    --ecu me17 --interface funkbridge tuned.bin
    vagflasher read     --ecu me7  --interface j2534      --output stock.bin
    vagflasher identify --ecu med9 --interface j2534                 (TP 2.0, PROVISIONAL)
    vagflasher read     --ecu med9 --interface j2534 --dry-run --output stock.bin
    vagflasher devices  --interface j2534
    vagflasher flash    --ecu me17 --interface cerberus tuned.bin        (CerberusCAN board, UDS on-device)
    vagflasher identify --ecu med9 --interface cerberus                  (CerberusCAN TP 2.0 on-device)
    vagflasher identify --ecu me7  --interface cerberus --port COM7      (CerberusCAN K-line, PROVISIONAL)
    vagflasher identify --ecu me7  --interface kkl --port /dev/ttyUSB0   (dumb FTDI/CH340 KKL cable)
    vagflasher devices  --interface kkl
    vagflasher devices  --interface cerberus
    vagflasher bsl read --port /dev/ttyUSB0 --what flash --output full.bin  (C167 boot mode, KKL)
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

console = Console()

ME7_NAMES  = ("me7", "me7.1", "me7.5", "me711", "me7.1.1")
ME17_NAMES = ("me17", "me17.5", "med17", "med17.5")
MED9_NAMES = ("med9", "med9.1")


def _ecu_family(ecu_name: str) -> str:
    name = ecu_name.lower()
    if name in ME17_NAMES:
        return "me17"
    if name in ME7_NAMES:
        return "me7"
    if name in MED9_NAMES:
        return "med9"
    raise click.BadParameter(f"Unknown ECU platform {ecu_name!r}. Available: me17, me7, me711, med9")


def _protocol_for(family: str) -> str:
    if family == "me7":
        return "iso14230"
    if family == "med9":
        return "can"          # raw CAN; VW TP 2.0 is done in software (interfaces/tp20.py)
    return "iso15765"


# ── Interface factory ─────────────────────────────────────────────────────────

def _cerberus_mode_for(family: str) -> str:
    """CerberusCAN head per platform: ME17 UDS over ISO-TP on the board,
    MED9.1 KWP2000 over TP 2.0 on the board, ME7 KWP2000 on the K-line head."""
    return {"me17": "uds", "med9": "tp20", "me7": "kline"}[family]


def _make_interface(iface_name: str, family: str, host: str | None = None,
                    dll: str | None = None, init: str = "fast",
                    port: str = "auto", cerberus_bus: int = 1, slow_address: int | None = None):
    name = iface_name.lower()
    protocol = _protocol_for(family)
    if name in ("cerberus", "cerberuscan", "orthrus"):
        from vagflasher.interfaces.base import InterfaceError
        from vagflasher.interfaces.cerberus import CerberusInterface
        mode = _cerberus_mode_for(family)
        if mode == "kline":
            console.print("  [yellow]CerberusCAN K-line head is PROVISIONAL / bench-untested[/yellow] "
                          "(the firmware says so itself; TJA1021 not fitted yet). Bench ECU, never a car.")
        try:
            return CerberusInterface(port=port, mode=mode, bus=cerberus_bus, kline_init=init)
        except InterfaceError as e:
            raise click.ClickException(str(e)) from e
    if name in ("kkl", "kline", "ftdi", "ch340", "serial"):
        if protocol != "iso14230":
            raise click.ClickException(
                "A KKL cable is a K-line (ISO 14230) adapter; it carries ME7 only. "
                "ME17 needs CAN (FunkBridge, J2534 or CerberusCAN), MED9.1 needs raw CAN (J2534 or CerberusCAN)."
            )
        from vagflasher.interfaces.base import InterfaceError
        from vagflasher.interfaces.kkl import KKLInterface
        try:
            kw = {} if slow_address is None else {"slow_address": slow_address}
            return KKLInterface(port=port, init=init, **kw)
        except InterfaceError as e:
            raise click.ClickException(str(e)) from e
    if name in ("funkbridge", "funk", "esp32"):
        if protocol == "iso14230":
            raise click.ClickException(
                "FunkBridge is a CAN/ISO-TP bridge; ME7 needs K-line (KWP2000). "
                "Use --interface j2534 with a PassThru cable (e.g. Tactrix OpenPort 2.0)."
            )
        if protocol == "can":
            raise click.ClickException(
                "FunkBridge carries whole ISO-TP payloads and has no raw CAN frame mode; "
                "MED9.1 needs VW TP 2.0 on raw CAN. Use --interface j2534 with a PassThru cable."
            )
        from vagflasher.interfaces.funkbridge import FunkBridgeInterface
        return FunkBridgeInterface(host=host or "funkbridge.local")
    if name in ("j2534", "passthru"):
        from vagflasher.interfaces.base import InterfaceError
        from vagflasher.interfaces.j2534 import J2534Interface
        try:
            bus = J2534Interface(dll_path=dll, protocol=protocol, init=init)
        except InterfaceError as e:
            raise click.ClickException(str(e)) from e
        if protocol == "can":
            from vagflasher.interfaces.tp20 import TP20Interface
            return TP20Interface(bus)
        return bus
    raise click.BadParameter(f"Unknown interface {iface_name!r}. Choose: funkbridge, j2534, cerberus, kkl")


# ── Platform factory ──────────────────────────────────────────────────────────

def _make_platform(ecu_name: str, iface, bcb_key: str | None = None,
                   layout: str | None = None, force: bool = False, write_all: bool = False):
    family = _ecu_family(ecu_name)
    if family == "me17":
        from vagflasher.platforms.me17 import ME17Platform
        return ME17Platform(iface, bcb_key=bcb_key or "BiWbBuD101")
    if family == "me7":
        from vagflasher.platforms.me7 import DEFAULT_LAYOUT, ME7Platform
        variant = "me711" if ecu_name.lower() in ("me711", "me7.1.1") else "me7"
        return ME7Platform(iface, variant=variant, layout=layout or DEFAULT_LAYOUT, force=force,
                           write_all=write_all)
    from vagflasher.platforms.med9 import MED9Platform
    return MED9Platform(iface)


def _run(coro) -> None:
    try:
        asyncio.run(coro)
    except NotImplementedError as e:
        raise click.ClickException(str(e)) from e
    except Exception as e:  # InterfaceError, ME7FlashError, ME17FlashError, SA2Error
        from vagflasher.interfaces.base import InterfaceError
        if isinstance(e, InterfaceError) or type(e).__name__ in (
                "ME7FlashError", "ME17FlashError", "SA2Error", "MED9Error", "TP20Error"):
            raise click.ClickException(str(e)) from e
        raise


# ── CLI definition ────────────────────────────────────────────────────────────

@click.group()
@click.version_option()
def main():
    """VAGFlasher — open-source VAG ECU flash tool. No cloud. No subscriptions."""


common = [
    click.option("--ecu",       required=True, help="ECU platform: me17, me7, me711, med9 (read-only)"),
    click.option("--interface", required=True, help="Interface: funkbridge, j2534, cerberus, kkl"),
    click.option("--host",      default=None,  help="FunkBridge host (default: funkbridge.local)"),
    click.option("--dll",       default=None,  help="J2534 DLL path (auto-detected if omitted)"),
    click.option("--init",      default="fast", type=click.Choice(["fast", "slow"]),
                 help="K-line init (ME7): fast init (default) or 5-baud init (address: --slow-address)"),
    click.option("--slow-address", default="auto",
                 callback=lambda c, p, v: None if v == "auto" else int(v, 0), show_default=True,
                 help="KKL 5-baud init address; auto tries 0x01 then 0x11 (ME7 images answer "
                      "KWP2000 at one or the other). An ME7 loader left waiting by an unfinished "
                      "flash answers only at 0x01 (bench, 4B0906018CM)"),
    click.option("--port",      default="auto",
                 help="Serial port for --interface cerberus (default: auto-detect by USB VID/PID + INFO "
                      "probe) or --interface kkl (default: the one FTDI/CH340 port)"),
    click.option("--cerberus-bus", default=1, type=click.IntRange(1, 2), show_default=True,
                 help="CerberusCAN CAN head for ME17 / MED9 (1 or 2)"),
]


def _common(f):
    for opt in reversed(common):
        f = opt(f)
    return f


@main.command()
@_common
def identify(ecu, interface, host, dll, init, slow_address, port, cerberus_bus):
    """Connect read-only and print the ECU identification (part number, software, flash status)."""
    family = _ecu_family(ecu)
    if family not in ("me7", "med9"):
        raise click.ClickException("identify is implemented for --ecu me7 / me711 / med9 only.")
    console.print(f"\n[bold]VAGFlasher[/bold] — identify {ecu.upper()} via {interface}")
    if family == "med9":
        console.print("  [yellow]MED9.1 support is read-only and PROVISIONAL[/yellow] "
                      "(KWP2000 over VW TP 2.0, no bench run yet). Bench ECU, never a car.")
    iface = _make_interface(interface, family, host=host, dll=dll, init=init,
                            port=port, cerberus_bus=cerberus_bus, slow_address=slow_address)

    async def _go():
        async with iface:
            info = getattr(iface, "info", None)
            if info is not None:
                console.print(f"  CerberusCAN {info.version} ({info.board} {info.product}) on {iface.device}")
            kb = getattr(iface, "key_bytes", b"")
            if kb:
                console.print(f"  K-line up: ECU 0x{iface.ecu_address:02X}, key bytes {kb.hex()}")
            ids = getattr(iface, "ids", None)
            if ids:
                console.print(f"  TP 2.0 channel up: tester TX 0x{ids.tester_tx:03X}, "
                              f"RX 0x{ids.tester_rx:03X}")
            platform = _make_platform(ecu, iface)
            await platform.identify()

    _run(_go())


@main.command()
@click.argument("bin_file", type=click.Path(exists=True))
@_common
@click.option("--bcb-key",  default=None,  help="ME17: override BCB SA2 key")
@click.option("--layout",   default=None,  help="ME7: flash sector layout 29F800BB (default), 29F800BT, 29F800")
@click.option("--force",    is_flag=True,  help="ME7: flash even if the file's part number differs from the ECU's")
@click.option("--all-sectors", is_flag=True,
              help="ME7: erase and write every sector, even those the ECU's checksum says already match")
@click.option("--fix-checksums", is_flag=True,
              help="ME7: correct the file's checksums before flashing (a corrected copy is saved)")
@click.option("--ignore-checksums", is_flag=True,
              help="ME7: flash even if the file's checksums do not verify")
@click.option("--dry-run",  is_flag=True,  help="Validate the file and show the plan without connecting")
def flash(bin_file, ecu, interface, host, dll, init, slow_address, port, cerberus_bus, bcb_key, layout, force,
          all_sectors, fix_checksums, ignore_checksums, dry_run):
    """Flash a .bin file to the ECU."""
    family = _ecu_family(ecu)
    if family == "med9":
        from vagflasher.platforms.med9 import FLASH_REFUSED
        raise click.ClickException(FLASH_REFUSED)
    data = Path(bin_file).read_bytes()
    console.print(f"\n[bold]VAGFlasher[/bold] — flash {Path(bin_file).name} "
                  f"({len(data):,} bytes) → {ecu.upper()} via {interface}")

    if family == "me7":
        from vagflasher.platforms import me7
        if fix_checksums and ignore_checksums:
            raise click.UsageError("--fix-checksums and --ignore-checksums exclude each other")
        mode = "fix" if fix_checksums else "ignore" if ignore_checksums else "check"
        try:
            me7.validate_rom(data)
            fixed, report = me7.checksum_gate(data, mode)
        except me7.ME7FlashError as e:
            raise click.ClickException(str(e)) from e
        for line in report:
            console.print(f"  {line}")
        if fixed != data:
            src = Path(bin_file)
            out = src.with_name(src.stem + ".csfixed" + src.suffix)
            out.write_bytes(fixed)
            console.print(f"  Corrected copy saved: {out} (this is what will be flashed)")
            data = fixed
        try:
            blocks = me7.split_into_sectors(data, layout or me7.DEFAULT_LAYOUT)
        except me7.ME7FlashError as e:
            raise click.ClickException(str(e)) from e
        pns = me7.rom_part_numbers(data)
        console.print(f"  File part number(s): {', '.join(pns) if pns else 'none found'}")
        console.print(f"  Layout {layout or me7.DEFAULT_LAYOUT}: {len(blocks)} sectors, "
                      f"mapped at 0x{me7.FLASH_BASE:06X}")
        console.print("  [yellow]Note:[/yellow] ME7 support is new. Bench ECU first: identify → "
                      "--dry-run → read → flash. Never a car first.")
    else:
        from vagflasher.platforms.me17 import FlashBlock
        blocks = [FlashBlock(address=0x080000, data=data)]

    if dry_run:
        console.print("[yellow]Dry run — not connecting to ECU.[/yellow]")
        for b in blocks:
            console.print(f"    0x{b.address:06X}  {b.size:>7,} bytes")
        console.print("  Validation OK.")
        return

    iface = _make_interface(interface, family, host=host, dll=dll, init=init,
                            port=port, cerberus_bus=cerberus_bus, slow_address=slow_address)

    async def _go():
        async with iface:
            platform = _make_platform(ecu, iface, bcb_key, layout=layout, force=force,
                                      write_all=all_sectors)
            if family == "me7":
                await platform.flash(blocks, rom=data)
            else:
                await platform.flash(blocks)

    _run(_go())
    console.print("\n[green]✓ Flash complete.[/green] Power-cycle the ECU before starting the engine.")


@main.command("clear-flag")
@click.argument("bin_file", type=click.Path(exists=True))
@_common
@click.option("--layout", default=None, help="ME7: flash sector layout (default 29F800BB)")
def clear_flag(bin_file, ecu, interface, host, dll, init, slow_address, port, cerberus_bus, layout):
    """ME7: clear the programming flag (P0602 / 16986) without writing.

    Enters the programming session, logs in, and runs the three closing
    checksums (0x804000-0x805FFF, 0x806000-0x807FFF, 0x808000-0x80FFFF).
    BIN_FILE must be the file that is on the ECU: the checksums only clear the
    flag when they match.
    """
    if _ecu_family(ecu) != "me7":
        raise click.ClickException("clear-flag is for ME7 only")
    from vagflasher.platforms import me7
    data = Path(bin_file).read_bytes()
    try:
        blocks = me7.split_into_sectors(data, layout or me7.DEFAULT_LAYOUT)
    except me7.ME7FlashError as e:
        raise click.ClickException(str(e)) from e
    iface = _make_interface(interface, "me7", host=host, dll=dll, init=init,
                            port=port, cerberus_bus=cerberus_bus, slow_address=slow_address)
    result = {}

    async def _go():
        async with iface:
            platform = _make_platform(ecu, iface, None, layout=layout)
            result["ok"] = await platform.clear_programming_flag(blocks)

    _run(_go())
    if not result.get("ok"):
        raise click.ClickException("closing checksums did not match: is BIN_FILE what the ECU holds?")
    console.print("[green]Closing checksums matched.[/green] Power-cycle the ECU.")


@main.command()
@_common
@click.option("--output",  required=True, help="Output .bin path")
@click.option("--address", default=None,  help="Start address (hex); default per platform")
@click.option("--size",    default=None,  help="Read size (hex); default per platform")
@click.option("--dry-run", is_flag=True,  help="Show the read plan without connecting (MED9: the only mode)")
def read(ecu, interface, host, dll, init, slow_address, port, cerberus_bus, output, address, size, dry_run):
    """Read ECU flash to a .bin file."""
    family = _ecu_family(ecu)
    if family == "me7":
        from vagflasher.platforms.me7 import FLASH_BASE, FLASH_SIZE
        addr = int(address, 16) if address else FLASH_BASE
        sz = int(size, 16) if size else FLASH_SIZE
    elif family == "med9":
        from vagflasher.platforms.med9 import FLASH_BASE, FLASH_SIZE
        addr = int(address, 16) if address else FLASH_BASE
        sz = int(size, 16) if size else FLASH_SIZE
    else:
        addr = int(address, 16) if address else 0x080000
        sz = int(size, 16) if size else 0x180000
    console.print(f"\n[bold]VAGFlasher[/bold] — read {ecu.upper()} "
                  f"0x{addr:06X}+{sz // 1024}KB → {output}")

    if family == "med9":
        from vagflasher.platforms.med9 import READ_SERVICE_PROVISIONAL, MED9Error, MED9Platform
        if not dry_run:
            raise click.ClickException(READ_SERVICE_PROVISIONAL)
        console.print("[yellow]Dry run — not connecting to ECU.[/yellow]")

        async def _plan():
            await MED9Platform(None).read_ecu(addr, sz, dry_run=True)
        try:
            asyncio.run(_plan())
        except MED9Error as e:
            raise click.ClickException(str(e)) from e
        return
    if dry_run:
        console.print("[yellow]Dry run — not connecting to ECU.[/yellow]")
        return

    iface = _make_interface(interface, family, host=host, dll=dll, init=init,
                            port=port, cerberus_bus=cerberus_bus, slow_address=slow_address)

    async def _go():
        async with iface:
            platform = _make_platform(ecu, iface)
            data = await platform.read_ecu(addr, sz)
            gaps = getattr(platform, "read_gaps", [])
        Path(output).write_bytes(data)
        console.print(f"\n[green]✓ Read complete: {output} ({len(data):,} bytes)[/green]")
        if gaps:
            from vagflasher.platforms.me7 import merge_gaps
            runs = ", ".join(f"0x{a:06X}-0x{a + n - 1:06X}" for a, n in merge_gaps(gaps))
            console.print(f"[yellow]The ECU refused {runs}; those bytes are 0xFF in the file.[/yellow]")

    _run(_go())


@main.command()
@click.option("--interface", required=True)
@click.option("--host",      default=None)
@click.option("--dll",       default=None)
def devices(interface, host, dll):
    """List available interfaces / installed J2534 devices."""
    if interface.lower() in ("j2534", "passthru"):
        from vagflasher.interfaces.j2534 import J2534Interface, dll_machine, python_is_32bit
        bits = 32 if python_is_32bit() else 64
        console.print(f"Python: {bits}-bit ({sys.version.split()[0]})")
        devs = J2534Interface.list_installed()
        if not devs:
            console.print("No J2534 devices found in registry (HKLM\\SOFTWARE\\PassThruSupport.04.04).")
            return
        t = Table(title="Installed J2534 Devices")
        t.add_column("Name")
        t.add_column("DLL")
        t.add_column("Arch")
        for d in devs:
            arch = dll_machine(d["dll"]) or "?"
            warn = "  [red](needs 32-bit Python)[/red]" if arch == "x86" and bits == 64 else ""
            t.add_row(d["name"], d["dll"], arch + warn)
        console.print(t)
    elif interface.lower() in ("kkl", "kline", "ftdi", "ch340", "serial"):
        from vagflasher.interfaces.kkl import list_ports
        t = Table(title="Serial ports (KKL-looking USB serial first)")
        t.add_column("Port")
        t.add_column("VID:PID")
        t.add_column("Description")
        t.add_column("")
        for k in list_ports():
            vidpid = f"{k.vid:04X}:{k.pid:04X}" if k.vid is not None else "-"
            t.add_row(k.device, vidpid, k.description or "-", f"[green]{k.kind}[/green]" if k.kind else "")
        console.print(t)
    elif interface.lower() in ("cerberus", "cerberuscan", "orthrus"):
        from vagflasher.interfaces.cerberus import candidate_ports, looks_like_cerberus
        try:
            from serial.tools import list_ports
        except ImportError:
            raise click.ClickException("pyserial is not installed (pip install pyserial)")
        ports = list(list_ports.comports())
        t = Table(title="Serial ports (CerberusCAN candidates marked)")
        t.add_column("Port")
        t.add_column("VID:PID")
        t.add_column("Product / description")
        t.add_column("USB serial")
        t.add_column("")
        for p in sorted(ports, key=lambda p: p.device):
            vidpid = f"{p.vid:04X}:{p.pid:04X}" if p.vid is not None else "-"
            mark = "[green]Cerberus/Orthrus[/green]" if looks_like_cerberus(p) else ""
            t.add_row(p.device, vidpid, p.product or p.description or "-", p.serial_number or "-", mark)
        console.print(t)
        groups = candidate_ports(ports)
        if not groups:
            console.print("No CerberusCAN board found (PJRC VID 16C0 / PID 048B or product Cerberus/Orthrus).")
            return
        for g in groups:
            console.print(f"Board ports {', '.join(g)}: the command port is the one that answers INFO "
                          "(--port auto probes them; the other is the transparent K-line CDC).")
    else:
        console.print(f"Device discovery not available for interface: {interface}")


# ── C167 bootstrap loader (boot mode) ─────────────────────────────────────────

@main.group()
def bsl():
    """C167 boot mode over a KKL cable (ME7.5): read without KWP2000 login.

    Power the ECU up with the boot pin (P0L.4) grounded, then run a command.
    Read-only: nothing here erases or programs the flash.
    """


@bsl.command("read")
@click.option("--port",   default="auto", help="KKL serial port (auto: first KKL-looking USB serial)")
@click.option("--what",   default="flash", show_default=True,
              type=click.Choice(["flash", "maskrom", "eeprom", "range"]),
              help="flash: 1 MB external flash at 0x800000; maskrom: 32 KB internal ROM; "
                   "eeprom: 512 B 95040 on the SSC (ME7.5)")
@click.option("--address", default=None, help="--what range: start address (hex)")
@click.option("--size",    default=None, help="--what range: size (hex)")
@click.option("--baud",   default=9600, show_default=True, type=int,
              help="Link speed after loading, from f_CPU 24 MHz (ME7.5); 125000 measured on an FT232R KKL")
@click.option("--output", required=True, help="Output .bin path")
def bsl_read(port, what, address, size, baud, output):
    """Read the flash or mask ROM through the bootstrap loader."""
    import serial

    from vagflasher.interfaces.kkl import find_port
    from vagflasher.platforms import c167_bsl as B

    if what == "flash":
        addr, length = B.EXT_FLASH
    elif what == "maskrom":
        addr, length = B.MASK_ROM
    elif what == "eeprom":
        addr, length = None, B.EEPROM_95040_SIZE
    else:
        if address is None or size is None:
            raise click.UsageError("--what range needs --address and --size")
        addr, length = int(address, 16), int(size, 16)
    if port == "auto":
        port = find_port()
    try:
        ser = serial.Serial(port, B.BSL_BAUD, timeout=0.05)
    except (serial.SerialException, OSError) as e:
        raise click.ClickException(f"cannot open {port}: {e}") from e
    try:
        ldr = B.C167BootLoader(ser, log=lambda m: console.print(f"  {m}"))
        ldr.connect()
        if baud != B.BSL_BAUD:
            try:
                B.baud_plan(baud)
            except ValueError as e:
                raise click.UsageError(str(e)) from e
            ldr.set_baud(baud)
        last = [-1]

        def progress(done, total):
            pct = done * 100 // total
            if pct != last[0] and pct % 5 == 0:
                last[0] = pct
                console.print(f"  {pct:3d}%  {done:#x}/{total:#x}")
        if what == "eeprom":
            console.print(f"Reading the {length} B EEPROM over the SSC at {ser.baudrate} baud")
            ldr.eeprom_init()
            data = ldr.read_eeprom(length, progress=progress)
        else:
            if addr >= 0x10000:               # outside internal ROM/RAM/SFRs: external bus
                ldr.configure_bus()
            console.print(f"Reading {length:#x} bytes from {addr:#08x} at {ser.baudrate} baud")
            data = ldr.read(addr, length, progress=progress)
    except B.BSLError as e:
        raise click.ClickException(str(e)) from e
    finally:
        ser.close()
    Path(output).write_bytes(data)
    console.print(f"[green]Wrote {output} ({len(data):,} bytes)[/green]")
    if what == "eeprom":
        for page, code, flag in B.programming_record(data):
            state = "[red]SET (P0602 programming error)[/red]" if flag else "clear"
            console.print(f"  page {page}: flash tool code {code!r}, programming flag {state}")


@bsl.command("write")
@click.argument("bin_file", type=click.Path(exists=True))
@click.option("--port",   default="auto", help="KKL serial port (auto: first KKL-looking USB serial)")
@click.option("--baud",   default=125000, show_default=True, type=int,
              help="Link speed after loading (from f_CPU 24 MHz; 125000 measured on an FT232R KKL)")
@click.option("--layout", default=None, help="Flash sector layout (default 29F800BB)")
@click.option("--backup", default=None,
              help="Where to save the flash as read before writing (default: next to BIN_FILE)")
@click.option("--force",  is_flag=True, help="Write even if the file's part number differs from the ECU's")
@click.option("--fix-checksums", is_flag=True, help="Correct the file's ME7 checksums first")
@click.option("--ignore-checksums", is_flag=True, help="Write even if the checksums do not verify")
@click.option("--full-read", is_flag=True,
              help="Read the whole flash for the backup and the comparison instead of "
                   "comparing per-sector sums computed on the ECU")
def bsl_write(bin_file, port, baud, layout, backup, force, fix_checksums, ignore_checksums,
              full_read):
    """Write a 1 MB ME7.5 image in boot mode (no KWP2000 login).

    Finds the sectors that differ (sums computed on the ECU, or --full-read),
    reads those before erasing them and saves a complete backup of the flash
    as it was (unchanged sectors equal the file), checks the part number,
    then erases, programs and read-back verifies only the changed sectors.
    Power the ECU up with the boot pin grounded first.
    """
    import datetime

    import serial

    from vagflasher.interfaces.kkl import find_port
    from vagflasher.platforms import c167_bsl as B
    from vagflasher.platforms import me7

    data = Path(bin_file).read_bytes()
    if fix_checksums and ignore_checksums:
        raise click.UsageError("--fix-checksums and --ignore-checksums exclude each other")
    mode = "fix" if fix_checksums else "ignore" if ignore_checksums else "check"
    layout = layout or me7.DEFAULT_LAYOUT
    try:
        me7.validate_rom(data)
        image, report = me7.checksum_gate(data, mode)
        sizes = me7.SECTOR_LAYOUTS[layout]
    except me7.ME7FlashError as e:
        raise click.ClickException(str(e)) from e
    except KeyError:
        raise click.ClickException(f"unknown layout {layout!r}") from None
    for line in report:
        console.print(f"  {line}")
    src = Path(bin_file)
    if image != data:
        out = src.with_name(src.stem + ".csfixed" + src.suffix)
        out.write_bytes(image)
        console.print(f"  Corrected copy saved: {out} (this is what will be written)")
    try:
        B.baud_plan(baud)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    if port == "auto":
        port = find_port()
    try:
        ser = serial.Serial(port, B.BSL_BAUD, timeout=0.05)
    except (serial.SerialException, OSError) as e:
        raise click.ClickException(f"cannot open {port}: {e}") from e
    try:
        ldr = B.C167BootLoader(ser, log=lambda m: console.print(f"  {m}"))
        ldr.connect(flash=True)
        if baud != B.BSL_BAUD:
            ldr.set_baud(baud)
        ldr.configure_bus()
        addr, size = B.EXT_FLASH
        if full_read:
            console.print("Reading the current flash (backup)...")
            current = ldr.read(addr, size)
        else:
            console.print("Comparing sector sums on the ECU...")
            old, off = bytearray(image), 0
            for sz in sizes:
                a = addr + off
                if ldr.sum_range(a, sz) != B.range_sum(image[off:off + sz]):
                    old[off:off + sz] = ldr.read(a, sz)       # the sector as it is now
                off += sz
            current = bytes(old)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        bpath = Path(backup) if backup else src.with_name(f"{src.stem}.backup-{stamp}.bin")
        bpath.write_bytes(current)
        console.print(f"  Backup saved: {bpath}")
        on_ecu, in_file = me7.rom_part_numbers(current), me7.rom_part_numbers(image)
        console.print(f"  ECU part number(s): {', '.join(on_ecu) or 'none found'}; "
                      f"file: {', '.join(in_file) or 'none found'}")
        if not force and on_ecu and in_file and not set(on_ecu) & set(in_file):
            raise click.ClickException("part numbers differ; nothing written (--force to override)")
        todo = B.changed_sectors(current, image, sizes)
        console.print(f"{len(todo)} of {len(sizes)} sector(s) differ")
        for i, (a, chunk) in enumerate(todo, 1):
            console.print(f"  [{i}/{len(todo)}] 0x{a:06X} ({len(chunk) // 1024} KB): erase, program, verify")
            ldr.write_sector(a, chunk)
    except B.BSLError as e:
        raise click.ClickException(f"{e}. The backup (if saved) holds the flash as it was; "
                                   "boot mode still works, so retry or write the backup back.") from e
    finally:
        ser.close()
    console.print("[green]Boot-mode write complete and verified.[/green] Remove the boot-pin "
                  "ground and power-cycle the ECU.")


@bsl.command("write-eeprom")
@click.argument("epr_file", type=click.Path(exists=True))
@click.option("--port",   default="auto", help="KKL serial port (auto: first KKL-looking USB serial)")
@click.option("--baud",   default=125000, show_default=True, type=int,
              help="Link speed after loading (from f_CPU 24 MHz; 125000 measured on an FT232R KKL)")
@click.option("--backup", default=None,
              help="Where to save the EEPROM as read before writing (default: next to EPR_FILE)")
@click.option("--force",  is_flag=True,
              help="Write even if a page checksum fails in the file where it passes on the ECU")
def bsl_write_eeprom(epr_file, port, baud, backup, force):
    """Write a 512 B 95040 EEPROM image in boot mode (ME7.5, CS P4.7).

    Reads the EEPROM first and saves it as a backup, refuses a file whose page
    checksum fails on a page where the ECU's current copy passes (a broken
    edit), then writes only the 16-byte pages that differ and reads back.
    The EEPROM holds immobilizer and adaptation data: keep the backup.
    """
    import datetime

    import serial

    from vagflasher.interfaces.kkl import find_port
    from vagflasher.platforms import c167_bsl as B

    data = Path(epr_file).read_bytes()
    if len(data) != B.EEPROM_95040_SIZE:
        raise click.ClickException(f"EEPROM image must be {B.EEPROM_95040_SIZE} bytes, got {len(data)}")
    try:
        B.baud_plan(baud)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    if port == "auto":
        port = find_port()
    try:
        ser = serial.Serial(port, B.BSL_BAUD, timeout=0.05)
    except (serial.SerialException, OSError) as e:
        raise click.ClickException(f"cannot open {port}: {e}") from e
    src = Path(epr_file)
    try:
        ldr = B.C167BootLoader(ser, log=lambda m: console.print(f"  {m}"))
        ldr.connect()
        if baud != B.BSL_BAUD:
            ldr.set_baud(baud)
        ldr.eeprom_init()
        current = ldr.read_eeprom()
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        bpath = Path(backup) if backup else src.with_name(f"{src.stem}.backup-{stamp}.bin")
        bpath.write_bytes(current)
        console.print(f"  Backup saved: {bpath}")
        broken = [p for p in range(32)
                  if B.eeprom_page_checksum_ok(current, p) and not B.eeprom_page_checksum_ok(data, p)]
        if broken and not force:
            raise click.ClickException(
                f"page checksum fails in the file on page(s) {broken} where the ECU's copy passes; "
                "nothing written (fix the checksums, or --force)")
        n = ldr.write_eeprom(data, current)
    except B.BSLError as e:
        raise click.ClickException(f"{e}. The backup (if saved) holds the EEPROM as it was.") from e
    finally:
        ser.close()
    console.print(f"[green]{n} page(s) written and verified.[/green] Remove the boot-pin ground and "
                  "power-cycle the ECU.")
