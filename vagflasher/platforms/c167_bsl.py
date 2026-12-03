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

Link speed: async baud = f_CPU / (32 * (S0BG + 1)) (C167CR UM ch. 11,
S0BRS=0).  Reading S0BG returns the running baud timer, not the reload value,
so the rate the BSL chose cannot be read back; ``set_baud`` computes S0BG from
the CPU clock instead.

Bench, 2026-12-03/04, FT232R KKL on a 4B0906018CM (Infineon B59233 C167):

  * ID ``C5`` at 9600 baud; the 32 KB mask ROM read matched the KTAG ``.MPC``
    and the full 1 MB flash read matched the file flashed over the K-line byte
    for byte (about 71 s per 64 KB at 9600).
  * f_CPU = 24 MHz, measured: S0BG=0012h answered at 38400 (24 MHz / 32 / 19
    = 39474), S0BG=12 at 57600, S0BG=5 at 125000 (exact).  The mask ROM read
    right at each: 41 s at 9600, 7.2 s at 57600, 4.2 s at 125000.
  * At 250000 the cable's own echo is already corrupt: this cable's limit is
    between 125000 and 250000.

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
ME75_FCPU = 24_000_000  # measured on the 4B0906018CM bench (see above)
BAUD_TOLERANCE = 0.01   # max ECU-vs-host rate error accepted by set_baud
BSL_IDS = {0xC5: "C167 derivative"}          # UM ch. 14; C5 measured on the bench

CMD_READ = 0x52         # 'R'
CMD_WRITE = 0x57        # 'W'
CMD_ERASE = 0x45        # 'E'  (flash stage only)
CMD_PROGRAM = 0x50      # 'P'  (flash stage only)
CMD_SUM = 0x43          # 'C'  (flash stage only): range sum, see range_sum()
ACK_FAIL = 0x58         # 'X'

# AM29F800 in word mode, as the Bosch programming kernel drives it (flash
# 0x8050D0 ID read, 0x8051D4 program, 0x8052BE reset): unlock AA -> 0x80AAAA,
# 55 -> 0x805554 (word addresses 5555h/2AAAh; A18-A11 are don't-care for
# unlock cycles, Am29F800B datasheet command table note 5).  Program: A0 then
# the data word; sector erase: 80, AA, 55, then 30 to the sector.  Status:
# reads return the data (program) or FFFF (erase) when done, DQ5 = timed out.
FLASH_SEG = 0x80
FLASH_UNLOCK1 = 0xAAAA
FLASH_UNLOCK2 = 0x5554
PROG_BUF = 0xF600       # internal RAM below the stage (C167CR IRAM F600h-FDFFh)
PROG_CHUNK = 256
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

# 95040 EEPROM on the SSC (synchronous serial port), as the 4B0906018CM
# firmware drives it: port setup at flash 0x823134 (CS P4.7 high and output;
# P3.8 MRST input, P3.9 MTSR and P3.13 SCLK push-pull outputs), SSC setup at
# 0x823154 with SSCCON=4637h (master, 8 bit, MSB first, PH=1, PO=0) and
# SSCBR=000Bh (24 MHz / (2 * 12) = 1 MHz) passed in from 0x894EF4, and
# BCLR/BSET P4.7 around each transfer.  Instructions: ST M95040 datasheet,
# READ = 03h with address bit 8 in bit 3 (0Bh for the upper half).
P3, DP3, ODP3 = 0xFFC4, 0xFFC6, 0xF1C6
P4, DP4 = 0xFFC8, 0xFFCA
SSCCON, SSCTB, SSCRB, SSCBR = 0xFFB2, 0xF0B0, 0xF0B2, 0xF0B4
SSCCON_EN = 0x8000
ME75_SSCCON = 0x4637
ME75_SSCBR = 0x000B
EEPROM_CS_BIT = 7               # P4.7, active low
EE_READ = 0x03
EE_WRITE = 0x02         # A8 in bit 3, as READ (ST M95040 datasheet, instruction table)
EE_WREN = 0x06
EE_RDSR = 0x05
EE_WIP, EE_WEL, EE_BP = 0x01, 0x02, 0x0C       # status register bits
EE_PAGE = 16
EEPROM_95040_SIZE = 512

# 95040 pages 30 and 31 (16 bytes each): flash tool code at bytes 2..7, the
# programming ("death") flag in bit 7 of byte 8 (P0602 / VAG 16986 while set).
# Source: nyetwurk, NefMoto/NefMotoOpenSource issue #5.  Bench 4B0906018CM:
# "VAGFLA" and 00 after a K-line flash with VAGFlasher.
PROGRAMMING_RECORD_PAGES = (30, 31)


def programming_record(eeprom: bytes) -> list[tuple[int, str, bool]]:
    """(page, tool code, flag set) for pages 30 and 31 of a 95040 image."""
    out = []
    for page in PROGRAMMING_RECORD_PAGES:
        rec = eeprom[page * 16:page * 16 + 16]
        if len(rec) < 9:
            continue
        code = "".join(chr(c) if 32 <= c < 127 else "." for c in rec[2:8])
        out.append((page, code, bool(rec[8] & 0x80)))
    return out


MASK_ROM = (0x000000, 0x8000)     # 32 KB internal ROM, readable in BSL mode
EXT_FLASH = (0x800000, 0x100000)  # AM29F800BB on the ME7.5 boards


class BSLError(Exception):
    pass


# ── the two stages ────────────────────────────────────────────────────────
def build_stage2(flash: bool = False) -> bytes:
    """The command loop.  ``flash=False`` is byte for byte the stage that read
    the bench ECU; ``flash=True`` adds 'E' (sector erase) and 'P' (program)."""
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
    if flash:
        a.emit(A.cmp_imm(1, CMD_ERASE))
        a.jmpr("EQ", "erase_j")
        a.emit(A.cmp_imm(1, CMD_PROGRAM))
        a.jmpr("EQ", "prog_j")
        a.emit(A.cmp_imm(1, CMD_SUM))
        a.jmpr("EQ", "sum_j")
    a.jmpr("UC", "main")
    if flash:
        a.label("erase_j")
        a.jmpa("UC", "erase")
        a.label("prog_j")
        a.jmpa("UC", "program")
        a.label("sum_j")
        a.jmpa("UC", "rsum")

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

    if flash:
        _flash_commands(a, rx, tx, addr)
    b = a.build()
    return b + (b"\x00" if len(b) % 2 else b"")


def _flash_commands(a, rx, tx, addr) -> None:
    """'E seg hi lo' and 'P seg hi lo nhi nlo <n bytes>'.  Registers: R3:R4
    target, R5 data, R6 scratch, R7 buffer pointer, R8 bytes left, R9
    scratch, R12 = flash segment, R10/R11 = unlock offsets, R13 = command."""
    def setup() -> None:
        a.emit(A.mov_imm(12, FLASH_SEG), A.mov_imm(10, FLASH_UNLOCK1),
               A.mov_imm(11, FLASH_UNLOCK2))

    def cycle(off_reg: int, value: int) -> None:
        a.emit(A.mov_imm(13, value), A.exts_r(12), A.mov_st(off_reg, 13))

    def poll(want_reg: int, ok: str, n: int) -> None:
        """Read [R3:R4] until it equals R<want_reg>; on DQ5 read once more."""
        a.label(f"poll{n}")
        a.emit(A.exts_r(3), A.mov_ld(6, 4), A.cmp_rr(6, want_reg))
        a.jmpr("EQ", ok)
        a.emit(A.mov_rr(9, 6), A.and_imm(9, 0x0020))
        a.jmpr("Z", f"poll{n}")
        a.emit(A.exts_r(3), A.mov_ld(6, 4), A.cmp_rr(6, want_reg))
        a.jmpr("EQ", ok)
        a.jmpa("UC", "fail")

    # E: sector erase
    a.label("erase")
    addr()
    setup()
    cycle(10, 0x00AA)
    cycle(11, 0x0055)
    cycle(10, 0x0080)
    cycle(10, 0x00AA)
    cycle(11, 0x0055)
    a.emit(A.mov_imm(13, 0x0030), A.exts_r(3), A.mov_st(4, 13))    # 30 to the sector
    a.emit(A.mov_imm(5, 0xFFFF))
    poll(5, "erase_ok", 1)
    a.label("erase_ok")
    tx(1)                                                          # ack 'E'
    a.jmpa("UC", STAGE2_ORG)

    # P: receive n bytes into PROG_BUF, then program them word by word
    a.label("program")
    addr()
    rx(8)
    a.emit(A.shl(8, 8))
    rx(6)
    a.emit(A.or_rr(8, 6))                                          # R8 = byte count
    a.emit(A.mov_imm(7, PROG_BUF), A.mov_rr(5, 8))
    a.label("pbuf")
    rx(6)
    a.emit(A.movb_st(7, 12), A.add3(7, 1), A.sub3(5, 1))           # [R7] <- RL6
    a.jmpr("NZ", "pbuf")
    setup()
    a.emit(A.mov_imm(7, PROG_BUF))
    a.label("pword")
    a.emit(A.mov_ld(5, 7), A.add3(7, 2), A.cmp_imm(5, 0xFFFF))     # R5 = next word
    a.jmpr("EQ", "pnext")                                          # erased value: skip
    cycle(10, 0x00AA)
    cycle(11, 0x0055)
    cycle(10, 0x00A0)
    a.emit(A.exts_r(3), A.mov_st(4, 5))
    poll(5, "pnext", 2)
    a.label("pnext")
    a.emit(A.add3(4, 2), A.sub3(8, 2))
    a.jmpr("NZ", "pword")
    tx(1)                                                          # ack 'P'
    a.jmpa("UC", STAGE2_ORG)

    # C: range sum over n words -> A lo, A hi, B lo, B hi
    a.label("rsum")
    addr()
    rx(8)
    a.emit(A.shl(8, 8))
    rx(6)
    a.emit(A.or_rr(8, 6))                                          # R8 = word count
    a.emit(A.mov_imm(5, 0), A.mov_imm(9, 0))
    a.label("sloop")
    a.emit(A.exts_r(3), A.mov_ld(6, 4), A.add_rr(5, 6), A.add_rr(9, 5),
           A.add3(4, 2), A.sub3(8, 1))
    a.jmpr("NZ", "sloop")
    for reg in (5, 9):
        a.emit(A.mov_rr(2, reg))
        tx(2)
        a.emit(A.mov_rr(2, reg), A.shr(2, 8))
        tx(2)
    a.jmpa("UC", STAGE2_ORG)

    # failure: chip back to read mode (F0), answer 'X'
    a.label("fail")
    setup()
    cycle(10, 0x00AA)
    cycle(11, 0x0055)
    cycle(10, 0x00F0)
    a.emit(A.mov_imm(1, ACK_FAIL))
    tx(1)
    a.jmpa("UC", STAGE2_ORG)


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


def baud_plan(target: int, fcpu: int = ME75_FCPU) -> tuple[int, int]:
    """S0BG for ``target`` baud and the rate the ECU will actually run at.

    Async mode: baud = f_CPU / (32 * (S0BG + 1)) (C167CR UM ch. 11, S0BRS=0).
    Raises ValueError when the nearest S0BG is more than 1 % off ``target``.
    """
    bg = max(0, min(0x1FFF, round(fcpu / (32 * target)) - 1))
    actual = fcpu / (32 * (bg + 1))
    if abs(actual - target) / target > BAUD_TOLERANCE:
        raise ValueError(f"{target} baud: nearest S0BG={bg} gives {actual:.0f} "
                         f"at f_CPU {fcpu / 1e6:g} MHz (more than 1 % off)")
    return bg, round(actual)


# ── host side ─────────────────────────────────────────────────────────────
@dataclass
class BSLInfo:
    chip_id: int


class C167BootLoader:
    """Drives the BSL and the loaded stage 2 over a pyserial-like port.

    ``port`` needs ``write``, ``read(n)`` (returns within its own timeout),
    ``reset_input_buffer`` and a settable ``baudrate``.  The K-line echoes
    what the host sends; every host byte is checked against its echo.
    """

    def __init__(self, port, log: Callable[[str], None] | None = None):
        self.port = port
        self.log = log or (lambda m: None)
        self.flash_stage = False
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
        self.port.write(data)
        e = self._recv(len(data), 1.0 + len(data) * 11 / self.port.baudrate)
        if e != data:
            raise BSLError(f"K-line echo: sent {data.hex(' ')}, got {e.hex(' ') or 'nothing'}")

    # BSL entry
    def connect(self, flash: bool = False) -> BSLInfo:
        """Enter the BSL and load the stages; ``flash=True`` loads the stage
        with sector erase and program commands."""
        if flash:
            self.flash_stage = True
            self.stage2 = build_stage2(flash=True)
            self.stage1 = build_stage1(len(self.stage2))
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
        self.info = BSLInfo(r[1])
        self.log("loader running")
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

    def set_baud(self, target: int, fcpu: int = ME75_FCPU) -> int:
        """Raise the link speed; returns the host baud now in use.

        Writes S0BG through stage 2 (its ``W`` ack goes out at the new rate
        and is discarded), switches the host, and checks the link by reading
        stage 1 back.  If that fails the ECU is at a rate the host cannot
        reach: power-cycle into boot mode again.
        """
        if self.info is None:
            raise BSLError("connect() first")
        bg, _actual = baud_plan(target, fcpu)
        self._send(bytes([CMD_WRITE, S0BG >> 16, (S0BG >> 8) & 0xFF, S0BG & 0xFF,
                          bg & 0xFF, bg >> 8]))
        time.sleep(0.05)
        self.port.baudrate = target
        time.sleep(0.05)
        self.port.reset_input_buffer()
        try:
            back = self.read(STAGE1_ORG, 32)
        except BSLError as e:
            raise BSLError(f"no link after S0BG={bg} at {target} baud ({e}); "
                           "power-cycle into boot mode and use a lower --baud") from e
        if back != self.stage1:
            raise BSLError(f"link at {target} baud reads garbage; power-cycle into boot mode")
        self.log(f"S0BG={bg}, link at {target} baud")
        return target

    # 95040 EEPROM over the SSC
    def modify_word(self, addr: int, set_bits: int = 0, clear_bits: int = 0) -> int:
        v = (self.read_word(addr) & ~clear_bits | set_bits) & 0xFFFF
        self.write_word(addr, v)
        return v

    def eeprom_init(self) -> None:
        """Port and SSC setup copied from the firmware's own EEPROM driver."""
        cs = 1 << EEPROM_CS_BIT
        self.modify_word(P4, set_bits=cs)                       # CS high (deselected) ...
        self.modify_word(DP4, set_bits=cs)                      # ... and driven
        self.modify_word(P3, set_bits=(1 << 8) | (1 << 9) | (1 << 13))
        self.modify_word(DP3, set_bits=(1 << 9) | (1 << 13), clear_bits=1 << 8)
        self.modify_word(ODP3, set_bits=1 << 8, clear_bits=(1 << 9) | (1 << 13))
        self.write_word(SSCCON, ME75_SSCCON)                    # SSCEN=0: programming mode
        self.write_word(SSCBR, ME75_SSCBR)
        self.write_word(SSCCON, ME75_SSCCON | SSCCON_EN)
        self.log(f"SSC: SSCCON={ME75_SSCCON | SSCCON_EN:04X} SSCBR={ME75_SSCBR:04X}, CS P4.7")

    def _cs(self, low: bool) -> None:
        cs = 1 << EEPROM_CS_BIT
        self.modify_word(P4, clear_bits=cs) if low else self.modify_word(P4, set_bits=cs)

    def spi_xfer(self, out: int) -> int:
        """One byte out and in.  The host round trip (milliseconds) is far
        longer than the 8 us transfer at 1 MHz, so SSCRB is ready."""
        self.write_word(SSCTB, out)
        return self.read_word(SSCRB) & 0xFF

    def eeprom_status(self) -> int:
        self._cs(True)
        try:
            self.spi_xfer(EE_RDSR)
            return self.spi_xfer(0xFF)
        finally:
            self._cs(False)

    def write_eeprom(self, data: bytes, current: bytes | None = None,
                     progress: Callable[[int, int], None] | None = None) -> int:
        """Write the 16-byte pages of ``data`` that differ from ``current``
        (read first when not given), poll WIP after each, then read back.
        Returns the number of pages written."""
        size = len(data)
        if size % EE_PAGE or size > EEPROM_95040_SIZE:
            raise ValueError(f"EEPROM image must be whole 16-byte pages, at most {EEPROM_95040_SIZE} B")
        status = self.eeprom_status()
        if status & EE_BP:
            raise BSLError(f"EEPROM block protection set (status {status:02X}); nothing written")
        if current is None:
            current = self.read_eeprom(size)
        pages = [p for p in range(size // EE_PAGE)
                 if data[p * EE_PAGE:(p + 1) * EE_PAGE] != current[p * EE_PAGE:(p + 1) * EE_PAGE]]
        for i, page in enumerate(pages, 1):
            addr = page * EE_PAGE
            self._cs(True)
            self.spi_xfer(EE_WREN)
            self._cs(False)
            if not self.eeprom_status() & EE_WEL:
                raise BSLError(f"EEPROM page {page}: write enable did not latch")
            self._cs(True)
            try:
                self.spi_xfer(EE_WRITE | ((addr >> 8) & 1) << 3)
                self.spi_xfer(addr & 0xFF)
                for b in data[addr:addr + EE_PAGE]:
                    self.spi_xfer(b)
            finally:
                self._cs(False)                         # rising CS starts the write cycle
            for _ in range(100):                        # each poll is a host round trip (ms)
                if not self.eeprom_status() & EE_WIP:
                    break
            else:
                raise BSLError(f"EEPROM page {page}: write cycle did not finish")
            if progress:
                progress(i, len(pages))
        back = self.read_eeprom(size)
        if back != data:
            bad = next(i for i in range(size) if back[i] != data[i])
            raise BSLError(f"EEPROM verify: first difference at 0x{bad:03X}")
        self.log(f"EEPROM: {len(pages)} page(s) written and verified")
        return len(pages)

    def read_eeprom(self, size: int = EEPROM_95040_SIZE,
                    progress: Callable[[int, int], None] | None = None) -> bytes:
        """Read a 95040 (512 B) in 256-byte halves (READ 03h / 0Bh)."""
        out = bytearray()
        for half in range(0, size, 256):
            self._cs(True)
            try:
                self.spi_xfer(EE_READ | ((half >> 8) & 1) << 3)
                self.spi_xfer(half & 0xFF)
                for _ in range(min(256, size - half)):
                    out.append(self.spi_xfer(0xFF))
                    if progress:
                        progress(len(out), size)
            finally:
                self._cs(False)
        return bytes(out)

    # flash erase / program (needs connect(flash=True))
    def erase_sector(self, addr: int, timeout: float = 30.0) -> None:
        """Sector erase at ``addr`` (any address inside the sector)."""
        self._require_flash()
        seg, off = addr >> 16, addr & 0xFFFF
        self._send(bytes([CMD_ERASE, seg, off >> 8, off & 0xFF]))
        a = self._recv(1, timeout)
        if a != bytes([CMD_ERASE]):
            raise BSLError(f"erase {addr:06X}: {'failed (DQ5)' if a == bytes([ACK_FAIL]) else 'no ack'}"
                           f" ({a.hex() or 'nothing'})")

    def program(self, addr: int, data: bytes,
                progress: Callable[[int, int], None] | None = None) -> None:
        """Program ``data`` at ``addr`` (word aligned, erased flash); FFFF words are skipped."""
        self._require_flash()
        if addr & 1 or len(data) & 1:
            raise ValueError("program: address and length must be even")
        done = 0
        while done < len(data):
            a = addr + done
            n = min(PROG_CHUNK, len(data) - done, 0x10000 - (a & 0xFFFF))
            chunk = data[done:done + n]
            if chunk != b"\xff" * n:
                seg, off = a >> 16, a & 0xFFFF
                self._send(bytes([CMD_PROGRAM, seg, off >> 8, off & 0xFF, n >> 8, n & 0xFF]) + chunk)
                ack = self._recv(1, 2.0)
                if ack != bytes([CMD_PROGRAM]):
                    raise BSLError(f"program {a:06X}+{n:#x}: "
                                   f"{'failed (DQ5)' if ack == bytes([ACK_FAIL]) else 'no ack'}"
                                   f" ({ack.hex() or 'nothing'})")
            done += n
            if progress:
                progress(done, len(data))

    def sum_range(self, addr: int, size: int) -> int:
        """The ECU's range_sum() over ``size`` bytes (even, inside one segment)."""
        self._require_flash()
        if addr & 1 or size & 1 or not 0 < size <= 0x10000 or (addr & 0xFFFF) + size > 0x10000:
            raise ValueError(f"sum {addr:06X}+{size:#x}: even, non-empty, inside one segment")
        seg, off, n = addr >> 16, addr & 0xFFFF, size // 2
        self._send(bytes([CMD_SUM, seg, off >> 8, off & 0xFF, n >> 8, n & 0xFF]))
        r = self._recv(4, 5.0)
        if len(r) != 4:
            raise BSLError(f"sum {addr:06X}+{size:#x}: got {r.hex() or 'nothing'}")
        return (r[2] | r[3] << 8) << 16 | (r[0] | r[1] << 8)

    def write_sector(self, addr: int, data: bytes,
                     progress: Callable[[int, int], None] | None = None) -> None:
        """Erase, program and read back one sector."""
        self.erase_sector(addr)
        self.program(addr, data, progress)
        back = self.read(addr, len(data))
        if back != data:
            bad = next(i for i in range(len(data)) if back[i] != data[i])
            raise BSLError(f"verify {addr:06X}: first difference at +{bad:#x}")

    def _require_flash(self) -> None:
        if not self.flash_stage:
            raise BSLError("connect(flash=True) first: the read-only stage has no erase/program")


def changed_sectors(current: bytes, image: bytes, sizes, base: int = EXT_FLASH[0]):
    """(address, data) for each sector of ``image`` that differs from ``current``."""
    out, off = [], 0
    for size in sizes:
        if image[off:off + size] != current[off:off + size]:
            out.append((base + off, image[off:off + size]))
        off += size
    return out


def eeprom_page_checksum_ok(eeprom: bytes, page: int) -> bool:
    """Bytes 14-15 (LE) = -(sum of bytes 0-13 + page index), or that plus 1
    on pages whose descriptor has bit 6 set (the sum is taken minus 1)
    (NefMoto docs/ME7-eeprom-checksum.md).  Bench 4B0906018CM: page 30 uses
    the plain form, page 31 the +1 form.  Without the descriptor table either
    form counts as valid."""
    p = eeprom[page * EE_PAGE:page * EE_PAGE + EE_PAGE]
    plain = (-(sum(p[:14]) + page)) & 0xFFFF
    return (p[14] | p[15] << 8) in (plain, (plain + 1) & 0xFFFF)


def range_sum(data: bytes) -> int:
    """What the loader's 'C' command computes: over the little-endian words,
    A += word, B += A (both mod 2**16); returns B << 16 | A.  Order-sensitive
    (a Fletcher-style pair), used to find sectors that differ, never as the
    only check of written data (that is a full read-back)."""
    a = b = 0
    for i in range(0, len(data) - 1, 2):
        a = (a + (data[i] | data[i + 1] << 8)) & 0xFFFF
        b = (b + a) & 0xFFFF
    return b << 16 | a
