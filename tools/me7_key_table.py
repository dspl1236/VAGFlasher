"""
Read the ME7 SecurityAccess key table out of an ECU firmware dump.

    python tools/me7_key_table.py <rom.bin> [--offset 0x91DE] [--check]

Every Bosch ME7 firmware carries the same 64 little-endian 32-bit words; only
the file offset differs per software family (0x091DE on 06A906032DL, 0x092F2
on 8D0907551M, 0x094FA on 4Z7907551R, 0x0E5028 on the ME7.1.1 VR6, ...).
Without --offset the script locates the table by its shape: 256 bytes
followed by two zero bytes and at least eight ASCII spaces, whose first and
last words have the top byte in 0x0A..0x7F, and whose bytes match
tests/data/me7_key_table.bin when that fixture exists.

--check compares the words found with vagflasher.protocols.sa2.ME7_KEY_TABLE
and exits non-zero on a difference.  Otherwise the table is printed as a
Python tuple literal, ready to paste into sa2.py, with the file offset and
the dump's file name as its provenance line.
"""
from __future__ import annotations

import argparse
import os
import re
import struct
import sys

TABLE_BYTES = 256
_TAIL = re.compile(rb"\x00\x00 {8}")


def locate(data: bytes, fixture: bytes | None) -> int | None:
    """File offset of the key table, or None."""
    if fixture and len(fixture) == TABLE_BYTES:
        i = data.find(fixture)
        return i if i >= 0 else None
    for m in _TAIL.finditer(data):
        start = m.start() - TABLE_BYTES
        if start < 0 or start % 2:
            continue
        words = struct.unpack_from("<64I", data, start)
        if all(0x0A <= (w >> 24) <= 0x7F for w in (words[0], words[-1])) and len(set(words)) == 64:
            return start
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("rom")
    ap.add_argument("--offset", type=lambda s: int(s, 0), default=None)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)

    data = open(args.rom, "rb").read()
    fixture_path = os.path.join(os.path.dirname(__file__), "..", "tests", "data", "me7_key_table.bin")
    fixture = open(fixture_path, "rb").read() if os.path.exists(fixture_path) else None
    off = args.offset if args.offset is not None else locate(data, fixture)
    if off is None:
        print("key table not found", file=sys.stderr)
        return 2
    words = struct.unpack_from("<64I", data, off)

    if args.check:
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
        from vagflasher.protocols.sa2 import ME7_KEY_TABLE
        same = tuple(words) == tuple(ME7_KEY_TABLE)
        print(f"{os.path.basename(args.rom)}: table at {off:#07x}, {'matches' if same else 'DIFFERS from'} sa2.ME7_KEY_TABLE")
        return 0 if same else 1

    print(f"# ME7 key table read from {os.path.basename(args.rom)} at file offset {off:#07x}")
    print("ME7_KEY_TABLE: tuple[int, ...] = (")
    for row in range(0, 64, 8):
        print("    " + ", ".join(f"{w:#010X}".replace("0X", "0x") for w in words[row:row + 8]) + ",")
    print(")")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
