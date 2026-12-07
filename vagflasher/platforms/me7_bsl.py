"""
ME7.5 boot-mode (C167 bootstrap loader) operations shared by the CLI and the GUI.

The loader itself and every protocol constant live in ``c167_bsl``; this module
only strings its calls together the way ``vagflasher bsl read`` / ``bsl write``
do, so a front end calls the same sequence instead of copying it.
"""
from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from . import c167_bsl as B
from . import me7

READ_TARGETS = ("flash", "maskrom", "eeprom", "range")


class PartNumberMismatch(B.BSLError):
    """The file's part numbers share none with the ECU's; nothing was written."""


@contextlib.contextmanager
def loader(port: str = "auto", baud: int = B.BSL_BAUD, *, flash: bool = False,
           log: Callable[[str], None] | None = None) -> Iterator[B.C167BootLoader]:
    """Open the KKL port, enter the bootstrap loader, load the stages and
    switch to ``baud``; the port is closed on exit."""
    import serial

    from ..interfaces.kkl import find_port

    if baud != B.BSL_BAUD:
        B.baud_plan(baud)                       # ValueError for a rate the ECU cannot make
    if port == "auto":
        port = find_port()
    try:
        ser = serial.Serial(port, B.BSL_BAUD, timeout=0.05)
    except (serial.SerialException, OSError) as e:
        raise B.BSLError(f"cannot open {port}: {e}") from e
    try:
        ldr = B.C167BootLoader(ser, log=log)
        ldr.connect(flash=flash)
        if baud != B.BSL_BAUD:
            ldr.set_baud(baud)
        yield ldr
    finally:
        ser.close()


def read_target(ldr: B.C167BootLoader, what: str, address: int | None = None,
                size: int | None = None,
                progress: Callable[[int, int], None] | None = None) -> bytes:
    """Read ``flash`` (1 MB at 0x800000), ``maskrom`` (32 KB internal ROM),
    ``eeprom`` (512 B 95040 on the SSC) or a ``range``."""
    if what == "flash":
        addr, length = B.EXT_FLASH
    elif what == "maskrom":
        addr, length = B.MASK_ROM
    elif what == "eeprom":
        ldr.log(f"Reading the {B.EEPROM_95040_SIZE} B EEPROM over the SSC at {ldr.port.baudrate} baud")
        ldr.eeprom_init()
        return ldr.read_eeprom(B.EEPROM_95040_SIZE, progress=progress)
    elif what == "range":
        if address is None or size is None:
            raise ValueError("a range read needs an address and a size")
        addr, length = address, size
    else:
        raise ValueError(f"unknown boot-mode read target {what!r}; choose from {READ_TARGETS}")
    if addr >= 0x10000:                       # outside internal ROM/RAM/SFRs: external bus
        ldr.configure_bus()
    ldr.log(f"Reading {length:#x} bytes from {addr:#08x} at {ldr.port.baudrate} baud")
    return ldr.read(addr, length, progress=progress)


@dataclass
class WriteResult:
    backup: Path
    written: int        # sectors erased, programmed and verified
    total: int          # sectors in the layout


def write_image(ldr: B.C167BootLoader, image: bytes, layout: str, backup: Path, *,
                force: bool = False, full_read: bool = False,
                on_event: Callable[[me7.ProgressEvent], None] | None = None,
                cancel_check: Callable[[], bool] | None = None) -> WriteResult:
    """Write a 1 MB ME7 image with a loader connected with ``flash=True``.

    Finds the sectors that differ (sums computed on the ECU, or a full read),
    reads those before erasing and saves a complete backup of the flash as it
    was, checks the part number, then erases, programs and read-back verifies
    only the changed sectors.  ``cancel_check`` is honoured until the first
    erase (ME7Cancelled); after that the write runs to the end."""
    me7.validate_rom(image)
    try:
        sizes = me7.SECTOR_LAYOUTS[layout]
    except KeyError:
        raise me7.ME7FlashError(f"unknown layout {layout!r}") from None
    log = ldr.log

    def event(op: str, **kw) -> None:
        if on_event is not None:
            on_event(me7.ProgressEvent(op, **kw))

    def check_cancel() -> None:
        if cancel_check is not None and cancel_check():
            raise me7.ME7Cancelled("Cancelled; nothing was erased or written.")

    ldr.configure_bus()
    addr, size = B.EXT_FLASH
    n = len(sizes)
    if full_read:
        log("Reading the current flash (backup)...")
        current = ldr.read(addr, size, progress=lambda d, t: (check_cancel(), event("read", done=d, total=t)))
    else:
        log("Comparing sector sums on the ECU...")
        old, off = bytearray(image), 0
        for i, sz in enumerate(sizes, 1):
            check_cancel()
            a = addr + off
            event("sector", index=i, count=n, address=a, size=sz, state="checking")
            if ldr.sum_range(a, sz) != B.range_sum(image[off:off + sz]):
                old[off:off + sz] = ldr.read(a, sz)       # the sector as it is now
            else:
                event("sector", index=i, count=n, address=a, size=sz, state="matched")
            off += sz
        current = bytes(old)
    backup = Path(backup)
    backup.write_bytes(current)
    log(f"Backup saved: {backup}")
    on_ecu, in_file = me7.rom_part_numbers(current), me7.rom_part_numbers(image)
    log(f"ECU part number(s): {', '.join(on_ecu) or 'none found'}; "
        f"file: {', '.join(in_file) or 'none found'}")
    if not force and on_ecu and in_file and not set(on_ecu) & set(in_file):
        raise PartNumberMismatch("part numbers differ; nothing written (--force to override)")
    todo = B.changed_sectors(current, image, sizes)
    log(f"{len(todo)} of {n} sector(s) differ")
    index = {}
    off = 0
    for i, sz in enumerate(sizes, 1):
        index[addr + off] = i
        off += sz
    if full_read:                              # no sums: mark the unchanged ones now
        changed = {a for a, _ in todo}
        for a, i in index.items():
            if a not in changed:
                event("sector", index=i, count=n, address=a, size=sizes[i - 1], state="matched")
    check_cancel()
    total = sum(len(c) for _, c in todo)
    done = 0
    if todo:
        event("committed")
    event("write", done=0, total=total)
    for k, (a, chunk) in enumerate(todo, 1):
        i = index[a]
        log(f"[{k}/{len(todo)}] 0x{a:06X} ({len(chunk) // 1024} KB): erase, program, verify")
        event("sector", index=i, count=n, address=a, size=len(chunk), state="erasing")

        started = [False]

        def prog(d: int, t: int, base=done, i=i, a=a, chunk=chunk, started=started) -> None:
            if not started[0]:              # the erase is done once programming reports
                started[0] = True
                event("sector", index=i, count=n, address=a, size=len(chunk), state="writing")
            event("write", done=base + d, total=total)
        ldr.write_sector(a, chunk, progress=prog)
        done += len(chunk)
        event("sector", index=i, count=n, address=a, size=len(chunk), state="verified")
    return WriteResult(backup, len(todo), n)
