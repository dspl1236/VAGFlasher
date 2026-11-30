"""
VAGFlasher CLI.

Usage:
    vagflasher identify --ecu me7  --interface j2534
    vagflasher flash    --ecu me7  --interface j2534      tuned.bin
    vagflasher flash    --ecu me17 --interface funkbridge tuned.bin
    vagflasher read     --ecu me7  --interface j2534      --output stock.bin
    vagflasher devices  --interface j2534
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
    return "iso14230" if family == "me7" else "iso15765"


# ── Interface factory ─────────────────────────────────────────────────────────

def _make_interface(iface_name: str, family: str, host: str | None = None,
                    dll: str | None = None, init: str = "fast"):
    name = iface_name.lower()
    protocol = _protocol_for(family)
    if name in ("funkbridge", "funk", "esp32"):
        if protocol == "iso14230":
            raise click.ClickException(
                "FunkBridge is a CAN/ISO-TP bridge; ME7 needs K-line (KWP2000). "
                "Use --interface j2534 with a PassThru cable (e.g. Tactrix OpenPort 2.0)."
            )
        from vagflasher.interfaces.funkbridge import FunkBridgeInterface
        return FunkBridgeInterface(host=host or "funkbridge.local")
    if name in ("j2534", "passthru"):
        from vagflasher.interfaces.base import InterfaceError
        from vagflasher.interfaces.j2534 import J2534Interface
        try:
            return J2534Interface(dll_path=dll, protocol=protocol, init=init)
        except InterfaceError as e:
            raise click.ClickException(str(e)) from e
    raise click.BadParameter(f"Unknown interface {iface_name!r}. Choose: funkbridge, j2534")


# ── Platform factory ──────────────────────────────────────────────────────────

def _make_platform(ecu_name: str, iface, bcb_key: str | None = None,
                   layout: str | None = None, force: bool = False):
    family = _ecu_family(ecu_name)
    if family == "me17":
        from vagflasher.platforms.me17 import ME17Platform
        return ME17Platform(iface, bcb_key=bcb_key or "BiWbBuD101")
    if family == "me7":
        from vagflasher.platforms.me7 import DEFAULT_LAYOUT, ME7Platform
        variant = "me711" if ecu_name.lower() in ("me711", "me7.1.1") else "me7"
        return ME7Platform(iface, variant=variant, layout=layout or DEFAULT_LAYOUT, force=force)
    raise NotImplementedError("MED9.1 platform is not implemented (see issue #4).")


def _run(coro) -> None:
    try:
        asyncio.run(coro)
    except NotImplementedError as e:
        raise click.ClickException(str(e)) from e
    except Exception as e:  # InterfaceError, ME7FlashError, ME17FlashError, SA2Error
        if type(e).__name__ in ("InterfaceError", "ME7FlashError", "ME17FlashError", "SA2Error"):
            raise click.ClickException(str(e)) from e
        raise


# ── CLI definition ────────────────────────────────────────────────────────────

@click.group()
@click.version_option()
def main():
    """VAGFlasher — open-source VAG ECU flash tool. No cloud. No subscriptions."""


common = [
    click.option("--ecu",       required=True, help="ECU platform: me17, me7, me711"),
    click.option("--interface", required=True, help="Interface: funkbridge, j2534"),
    click.option("--host",      default=None,  help="FunkBridge host (default: funkbridge.local)"),
    click.option("--dll",       default=None,  help="J2534 DLL path (auto-detected if omitted)"),
    click.option("--init",      default="fast", type=click.Choice(["fast", "slow"]),
                 help="K-line init (ME7): fast init (default) or 5-baud init at 0x11"),
]


def _common(f):
    for opt in reversed(common):
        f = opt(f)
    return f


@main.command()
@_common
def identify(ecu, interface, host, dll, init):
    """Connect read-only and print the ECU identification (part number, software, flash status)."""
    family = _ecu_family(ecu)
    if family != "me7":
        raise click.ClickException("identify is implemented for --ecu me7 / me711 only.")
    console.print(f"\n[bold]VAGFlasher[/bold] — identify {ecu.upper()} via {interface}")
    iface = _make_interface(interface, family, host=host, dll=dll, init=init)

    async def _go():
        async with iface:
            kb = getattr(iface, "key_bytes", b"")
            if kb:
                console.print(f"  K-line up: ECU 0x{iface.ecu_address:02X}, key bytes {kb.hex()}")
            platform = _make_platform(ecu, iface)
            await platform.identify()

    _run(_go())


@main.command()
@click.argument("bin_file", type=click.Path(exists=True))
@_common
@click.option("--bcb-key",  default=None,  help="ME17: override BCB SA2 key")
@click.option("--layout",   default=None,  help="ME7: flash sector layout 29F800BB (default), 29F800BT, 29F800")
@click.option("--force",    is_flag=True,  help="ME7: flash even if the file's part number differs from the ECU's")
@click.option("--dry-run",  is_flag=True,  help="Validate the file and show the plan without connecting")
def flash(bin_file, ecu, interface, host, dll, init, bcb_key, layout, force, dry_run):
    """Flash a .bin file to the ECU."""
    data = Path(bin_file).read_bytes()
    family = _ecu_family(ecu)
    console.print(f"\n[bold]VAGFlasher[/bold] — flash {Path(bin_file).name} "
                  f"({len(data):,} bytes) → {ecu.upper()} via {interface}")

    if family == "me7":
        from vagflasher.platforms import me7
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

    iface = _make_interface(interface, family, host=host, dll=dll, init=init)

    async def _go():
        async with iface:
            platform = _make_platform(ecu, iface, bcb_key, layout=layout, force=force)
            if family == "me7":
                await platform.flash(blocks, rom=data)
            else:
                await platform.flash(blocks)

    _run(_go())
    console.print("\n[green]✓ Flash complete.[/green] Power-cycle the ECU before starting the engine.")


@main.command()
@_common
@click.option("--output",  required=True, help="Output .bin path")
@click.option("--address", default=None,  help="Start address (hex); default per platform")
@click.option("--size",    default=None,  help="Read size (hex); default per platform")
def read(ecu, interface, host, dll, init, output, address, size):
    """Read ECU flash to a .bin file."""
    family = _ecu_family(ecu)
    if family == "me7":
        from vagflasher.platforms.me7 import FLASH_BASE, FLASH_SIZE
        addr = int(address, 16) if address else FLASH_BASE
        sz = int(size, 16) if size else FLASH_SIZE
    else:
        addr = int(address, 16) if address else 0x080000
        sz = int(size, 16) if size else 0x180000
    console.print(f"\n[bold]VAGFlasher[/bold] — read {ecu.upper()} "
                  f"0x{addr:06X}+{sz // 1024}KB → {output}")

    iface = _make_interface(interface, family, host=host, dll=dll, init=init)

    async def _go():
        async with iface:
            platform = _make_platform(ecu, iface)
            data = await platform.read_ecu(addr, sz)
        Path(output).write_bytes(data)
        console.print(f"\n[green]✓ Read complete: {output} ({len(data):,} bytes)[/green]")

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
    else:
        console.print(f"Device discovery not available for interface: {interface}")
