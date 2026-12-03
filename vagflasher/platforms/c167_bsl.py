"""
C167 bootstrap-loader ("boot mode") reader over a KKL cable.

How it works (Infineon C167CR User's Manual, ch. 14 "Bootstrap Loader"):

  * The chip enters the bootstrap loader (BSL) when P0L.4 is low at the end
    of a hardware reset.  On the ME7.5 4B0906018CM that is the "boot pad": a
    via between the Bosch 30380 ASIC and the flash, grounded at power-on.
  * The host sends one zero byte.  The chip measures it, sets its own baud
    rate (S0BG), and answers with an identification byte: ``C5`` for "C167
    derivatives".
  * The BSL then takes exactly 32 bytes into internal RAM at 00'FA40h and
    jumps there, with the watchdog off.

What this module loads:

  * ``stage1`` (32 bytes): receives ``stage2`` into FA60h.. and jumps to it.
  * ``stage2``: a command loop.  ``R seg hi lo nhi nlo`` sends ``n`` bytes
    from ``seg:hilo``; ``W seg hi lo vlo vhi`` writes one word and answers
    ``W``.  The ECU sends each byte and waits for its own K-line echo before
    the next, so the KKL cable's loopback is consumed on the ECU side.

Reading the external flash needs the bus registers set first: in BSL mode the
external bus is off.  ``ME75_BUS_CONFIG`` is the Bosch startup sequence from
the mask ROM (offset 0x6474 of the 4B0906018CM / 06A906032 mask ROM).

Bench, 2026-12-03, FT232R KKL on a 4B0906018CM (Infineon B59233 C167):
ID ``C5`` at 9600 baud; S0BG=0038h after autobaud; the 32 KB mask ROM read
matched the KTAG ``.MPC`` and the full 1 MB flash read matched the file
flashed over the K-line byte for byte (about 71 s per 64 KB at 9600).

Nothing here erases or programs the flash.  The only writes are to on-chip
SFRs (bus configuration, S0BG) and internal RAM.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from ..protocols import c166_asm as A

# SFRs (C167CR UM, register tables)
S0TBUF = 0xFEB0
S0RBUF = 0xFEB2
S0BG = 0xFEB4
S0TIC_BIT = 0xB6        # bit-addressable offset of S0TIC (FF6Ch); IR flag = bit 7
S0RIC_BIT = 0xB7        # bit-addressable offset of S0RIC (FF6Eh); IR flag = bit 7

STAGE1_ORG = 0xFA40     # BSL load address (UM ch. 14)
STAGE2_ORG = 0xFA60

BSL_BAUD = 9600
BSL_IDS = {0xC5: "C167 derivative"}          # UM ch. 14; C5 measured on the bench

CMD_READ = 0x52         # 'R'
CMD_WRITE = 0x57        # 'W'
READ_CHUNK = 0x800

# Bosch ME7.5 startup bus configuration (mask ROM 0x6474), in the order the
# bench read applied it.  SYSCON is left at its BSL value.
ME75_BUS_CONFIG: tuple[tuple[str, int, int], ...] = (
    ("BUSCON0", 0xFF0C, 0x04AD),
    ("ADDRSEL1", 0xFE18, 0x3801),
    ("BUSCON1", 0xFF14, 0x040D),
    ("ADDRSEL2", 0xFE1A, 0x1007),
    ("BUSCON2", 0xFF16, 0x04AD),
)

MASK_ROM = (0x000000, 0x8000)     # 32 KB internal ROM, readable in BSL mode
EXT_FLASH = (0x800000, 0x100000)  # AM29F800BB on the ME7.5 boards


class BSLError(Exception):
    pass


# ── the two stages ────────────────────────────────────────────────────────
def build_stage2() -> bytes:
    a = A.Asm(STAGE2_ORG)
    n = [0]

    def rx(reg: int) -> None:          # Rreg <- next received byte
        n[0] += 1
        lab = f"rx{n[0]}"
        a.label(lab)
        a.jnb(S0RIC_BIT, 7, lab)
        a.emit(A.bclr(S0RIC_BIT, 7), A.mov_rd(reg, S0RBUF), A.and_imm(reg, 0x00FF))

    def tx(reg: int) -> None:          # send low byte of Rreg, swallow its K-line echo
        n[0] += 1
        t, e = f"tx{n[0]}", f"ec{n[0]}"
        a.emit(A.bclr(S0TIC_BIT, 7), A.mov_wr(S0TBUF, reg))
        a.label(t)
        a.jnb(S0TIC_BIT, 7, t)
        a.label(e)
        a.jnb(S0RIC_BIT, 7, e)
        a.emit(A.bclr(S0RIC_BIT, 7))

    def addr() -> None:                # R3 = segment, R4 = offset (hi, lo)
        rx(3)
        rx(4)
        a.emit(A.shl(4, 8))
        rx(6)
        a.emit(A.or_rr(4, 6))

    a.label("main")
    rx(1)
    a.emit(A.cmp_imm(1, CMD_READ))
    a.jmpr("EQ", "read")
    a.emit(A.cmp_imm(1, CMD_WRITE))
    a.jmpr("EQ", "write")
    a.jmpr("UC", "main")

    a.label("read")
    addr()
    rx(5)
    a.emit(A.shl(5, 8))
    rx(6)
    a.emit(A.or_rr(5, 6))                                  # R5 = count
    a.label("rloop")
    a.emit(A.exts_r(3), A.movb_ld(4, 4), A.add3(4, 1))     # RL2 <- [R3:R4], R4++
    tx(2)
    a.emit(A.sub3(5, 1))
    a.jmpr("NZ", "rloop")
    a.jmpa("UC", "main")

    a.label("write")
    addr()
    rx(5)                                                  # value low byte
    rx(6)
    a.emit(A.shl(6, 8), A.or_rr(5, 6))                     # | high byte << 8
    a.emit(A.exts_r(3), A.mov_st(4, 5))                    # [R3:R4] <- R5
    tx(1)                                                  # ack = 'W'
    a.jmpa("UC", "main")

    b = a.build()
    return b + (b"\x00" if len(b) % 2 else b"")


def build_stage1(stage2_len: int) -> bytes:
    """32 bytes: receive ``stage2_len`` bytes to FA60h.., then jump there."""
    a = A.Asm(STAGE1_ORG)
    a.emit(A.mov_imm(0, STAGE2_ORG), A.mov_imm(1, STAGE2_ORG + stage2_len),
           A.bclr(S0RIC_BIT, 7))
    a.label("w")
    a.jnb(S0RIC_BIT, 7, "w")
    a.emit(A.bclr(S0RIC_BIT, 7), A.mov_rd(2, S0RBUF), A.movb_st(0, 4),   # [R0] <- RL2
           A.add3(0, 1), A.cmp_rr(0, 1))
    a.jmpr("NE", "w")
    a.jmpa("UC", STAGE2_ORG)
    b = a.build()
    if len(b) != 32:
        raise AssertionError(f"stage1 is {len(b)} bytes, the BSL takes exactly 32")
    return b


def baud_plan(bsl_s0bg: int, target: int, bsl_baud: int = BSL_BAUD) -> tuple[int, int]:
    """New S0BG and the host baud it gives, scaled from the BSL's own setting.

    Async mode baud is f_CPU / (32 * (S0BG + 1)) (C167CR UM ch. 11, S0BRS=0),
    so the ratio to the rate the BSL autobauded to is exact without knowing
    the clock: host = bsl_baud * (bsl_s0bg + 1) / (new + 1).
    """
    new = max(0, round((bsl_s0bg + 1) * bsl_baud / target) - 1)
    return new, round(bsl_baud * (bsl_s0bg + 1) / (new + 1))


# ── host side ─────────────────────────────────────────────────────────────
@dataclass
class BSLInfo:
    chip_id: int
    s0bg: int


class C167BootLoader:
    """Drives the BSL and the loaded stage 2 over a pyserial-like port.

    ``port`` needs ``write``, ``read(n)`` (returns within its own timeout),
    ``reset_input_buffer`` and a settable ``baudrate``.  The K-line echoes
    what the host sends; every host byte is checked against its echo.
    """

    def __init__(self, port, log: Callable[[str], None] | None = None):
        self.port = port
        self.log = log or (lambda m: None)
        self.stage2 = build_stage2()
        self.stage1 = build_stage1(len(self.stage2))
        self.info: BSLInfo | None = None

    # byte level
    def _recv(self, n: int, timeout: float) -> bytes:
        buf, end = b"", time.monotonic() + timeout
        while len(buf) < n and time.monotonic() < end:
            buf += self.port.read(n - len(buf))
        return buf

    def _send(self, data: bytes) -> None:
        for b in data:
            self.port.write(bytes([b]))
            e = self._recv(1, 1.0)
            if e != bytes([b]):
                raise BSLError(f"K-line echo: sent {b:02X}, got {e.hex() or 'nothing'}")

    # BSL entry
    def connect(self) -> BSLInfo:
        self.port.baudrate = BSL_BAUD
        self.port.reset_input_buffer()
        self.port.write(b"\x00")
        r = self._recv(2, 1.0)
        if len(r) < 2:
            raise BSLError(
                f"no bootstrap-loader answer to 0x00 (got {r.hex() or 'nothing'}): "
                "power the ECU up with the boot pin (P0L.4) grounded, then retry")
        if r[1] not in BSL_IDS:
            raise BSLError(f"unexpected BSL identification byte {r[1]:02X} (known: "
                           + ", ".join(f"{k:02X} {v}" for k, v in BSL_IDS.items()) + ")")
        self.log(f"BSL answered {r[1]:02X} ({BSL_IDS[r[1]]})")
        self._send(self.stage1)
        self._send(self.stage2)
        time.sleep(0.05)
        back = self.read(STAGE1_ORG, 32)
        if back != self.stage1:
            raise BSLError(f"stage 1 read back wrong: {back.hex(' ')}")
        bg = self.read_word(S0BG)
        self.info = BSLInfo(r[1], bg)
        self.log(f"loader running, S0BG={bg:04X}")
        return self.info

    # stage-2 commands
    def _read_seg(self, seg: int, off: int, n: int) -> bytes:
        if not 0 < n <= 0xFFFF or off + n > 0x10000:
            raise ValueError(f"read {seg:02X}:{off:04X}+{n:#x} must stay inside one segment")
        self._send(bytes([CMD_READ, seg, off >> 8, off & 0xFF, n >> 8, n & 0xFF]))
        bpsec = max(self.port.baudrate / 10.5, 1)
        d = self._recv(n, 2.0 + 1.5 * n / bpsec)
        if len(d) != n:
            raise BSLError(f"read {seg:02X}:{off:04X}+{n:#x}: got {len(d)} bytes")
        return d

    def read(self, addr: int, size: int, chunk: int = READ_CHUNK,
             progress: Callable[[int, int], None] | None = None) -> bytes:
        out = bytearray()
        while len(out) < size:
            a = addr + len(out)
            n = min(chunk, size - len(out), 0x10000 - (a & 0xFFFF))
            out += self._read_seg(a >> 16, a & 0xFFFF, n)
            if progress:
                progress(len(out), size)
        return bytes(out)

    def read_word(self, addr: int) -> int:
        b = self.read(addr, 2)
        return b[0] | b[1] << 8

    def write_word(self, addr: int, value: int) -> None:
        seg, off = addr >> 16, addr & 0xFFFF
        self._send(bytes([CMD_WRITE, seg, off >> 8, off & 0xFF, value & 0xFF, value >> 8]))
        a = self._recv(1, 2.0)
        if a != bytes([CMD_WRITE]):
            raise BSLError(f"write {addr:06X}={value:04X}: ack {a.hex() or 'nothing'}")

    # higher level
    def configure_bus(self, config=ME75_BUS_CONFIG) -> None:
        for name, reg, val in config:
            self.write_word(reg, val)
            got = self.read_word(reg)
            if got != val:
                raise BSLError(f"{name} ({reg:04X}) <- {val:04X} reads back {got:04X}")
            self.log(f"{name} = {val:04X}")

    def set_baud(self, target: int) -> int:
        """Raise the link speed; returns the host baud now in use.

        Writes S0BG through stage 2 (its ``W`` ack goes out at the new rate
        and is discarded), switches the host, and checks the link by reading
        stage 1 back.  If that fails the ECU is at a rate the host cannot
        reach: power-cycle into boot mode again.
        """
        if self.info is None:
            raise BSLError("connect() first")
        new_bg, host = baud_plan(self.info.s0bg, target)
        if new_bg == self.info.s0bg:
            return self.port.baudrate
        self._send(bytes([CMD_WRITE, S0BG >> 16, (S0BG >> 8) & 0xFF, S0BG & 0xFF,
                          new_bg & 0xFF, new_bg >> 8]))
        time.sleep(0.05)
        self.port.baudrate = host
        time.sleep(0.05)
        self.port.reset_input_buffer()
        try:
            back = self.read(STAGE1_ORG, 32)
        except BSLError as e:
            raise BSLError(f"no link after S0BG={new_bg:04X} at {host} baud ({e}); "
                           "power-cycle into boot mode and use a lower --baud") from e
        if back != self.stage1:
            raise BSLError(f"link at {host} baud reads garbage; power-cycle into boot mode")
        self.info = BSLInfo(self.info.chip_id, new_bg)
        self.log(f"S0BG={new_bg:04X}, host at {host} baud")
        return host
