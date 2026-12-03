"""
Minimal C166-family assembler: just the instructions the bootstrap-loader
stages in ``platforms/c167_bsl.py`` use.

Every encoding is from the ST10 Family Programming Manual (ST PM0004, the
per-instruction "Format" tables; the C166 instruction set is shared by the
Infineon C167 and the ST10) and was also seen in Bosch ME7 code, e.g.
``7E B7`` = BCLR S0RIC.7, ``F2 F4 B2 FE`` = MOV R4,S0RBUF,
``9A B7 FE 70`` = JNB S0RIC.7 back to itself.  The stages built from them
ran on a bench C167 (4B0906018CM, 2026-12-03).

Relative jumps count words from the end of the jump instruction.
"""
from __future__ import annotations

CC = {"UC": 0x0, "Z": 0x2, "EQ": 0x2, "NZ": 0x3, "NE": 0x3, "C": 0x8, "NC": 0x9}


def _w(v: int) -> bytes:
    return bytes([v & 0xFF, (v >> 8) & 0xFF])


def _gpr(n: int) -> int:
    if not 0 <= n <= 15:
        raise ValueError(f"R{n}: GPRs are R0..R15")
    return n


# ── fixed-size encodings ──────────────────────────────────────────────────
def mov_imm(n: int, v: int) -> bytes:      # MOV Rn,#data16   E6 Fn ## ##
    return bytes([0xE6, 0xF0 | _gpr(n)]) + _w(v)


def mov_d4(n: int, v: int) -> bytes:       # MOV Rn,#data4    E0 #n
    if not 0 <= v <= 15:
        raise ValueError("data4 is 0..15")
    return bytes([0xE0, (v << 4) | _gpr(n)])


def mov_rd(n: int, mem: int) -> bytes:     # MOV Rn,mem       F2 Fn MM MM
    return bytes([0xF2, 0xF0 | _gpr(n)]) + _w(mem)


def mov_wr(mem: int, n: int) -> bytes:     # MOV mem,Rn       F6 Fn MM MM
    return bytes([0xF6, 0xF0 | _gpr(n)]) + _w(mem)


def mov_st(m: int, n: int) -> bytes:       # MOV [Rm],Rn      B8 nm
    return bytes([0xB8, (_gpr(n) << 4) | _gpr(m)])


def mov_ld(n: int, m: int) -> bytes:       # MOV Rn,[Rm]      A8 nm
    return bytes([0xA8, (_gpr(n) << 4) | _gpr(m)])


def mov_rr(n: int, m: int) -> bytes:       # MOV Rn,Rm        F0 nm
    return bytes([0xF0, (_gpr(n) << 4) | _gpr(m)])


def movb_ld(b: int, m: int) -> bytes:      # MOVB Rb,[Rm]     A9 bm
    return bytes([0xA9, (_gpr(b) << 4) | _gpr(m)])


def movb_st(m: int, b: int) -> bytes:      # MOVB [Rm],Rb     B9 bm
    return bytes([0xB9, (_gpr(b) << 4) | _gpr(m)])


def add3(n: int, v: int) -> bytes:         # ADD Rn,#data3    08 n:0###
    if not 0 <= v <= 7:
        raise ValueError("data3 is 0..7")
    return bytes([0x08, (_gpr(n) << 4) | v])


def sub3(n: int, v: int) -> bytes:         # SUB Rn,#data3    28 n:0###
    if not 0 <= v <= 7:
        raise ValueError("data3 is 0..7")
    return bytes([0x28, (_gpr(n) << 4) | v])


def add_rr(n: int, m: int) -> bytes:       # ADD Rn,Rm        00 nm
    return bytes([0x00, (_gpr(n) << 4) | _gpr(m)])


def shr(n: int, v: int) -> bytes:          # SHR Rn,#data4    7C #n
    if not 0 <= v <= 15:
        raise ValueError("data4 is 0..15")
    return bytes([0x7C, (v << 4) | _gpr(n)])


def and_imm(n: int, v: int) -> bytes:      # AND Rn,#data16   66 Fn ## ##
    return bytes([0x66, 0xF0 | _gpr(n)]) + _w(v)


def or_rr(n: int, m: int) -> bytes:        # OR Rn,Rm         70 nm
    return bytes([0x70, (_gpr(n) << 4) | _gpr(m)])


def cmp_rr(n: int, m: int) -> bytes:       # CMP Rn,Rm        40 nm
    return bytes([0x40, (_gpr(n) << 4) | _gpr(m)])


def cmp_imm(n: int, v: int) -> bytes:      # CMP Rn,#data16   46 Fn ## ##
    return bytes([0x46, 0xF0 | _gpr(n)]) + _w(v)


def shl(n: int, v: int) -> bytes:          # SHL Rn,#data4    5C #n
    if not 0 <= v <= 15:
        raise ValueError("data4 is 0..15")
    return bytes([0x5C, (v << 4) | _gpr(n)])


def bclr(bitoff: int, q: int) -> bytes:    # BCLR bitoff.q    qE QQ
    return bytes([((q & 0xF) << 4) | 0x0E, bitoff & 0xFF])


def bset(bitoff: int, q: int) -> bytes:    # BSET bitoff.q    qF QQ
    return bytes([((q & 0xF) << 4) | 0x0F, bitoff & 0xFF])


def exts_r(m: int) -> bytes:               # EXTS Rm,#1       DC 0m
    return bytes([0xDC, _gpr(m)])


# ── assembler with labels ─────────────────────────────────────────────────
class Asm:
    """Two-pass builder: raw bytes plus JNB / JMPR / JMPA to labels."""

    _SIZES = {"JNB": 4, "JMPR": 2, "JMPA": 4}

    def __init__(self, org: int):
        self.org = org
        self._items: list[tuple] = []

    def label(self, name: str) -> None:
        self._items.append(("L", name))

    def emit(self, *chunks: bytes) -> None:
        for c in chunks:
            self._items.append(("B", bytes(c)))

    def jnb(self, bitoff: int, q: int, target: str) -> None:    # 9A QQ rr q0
        self._items.append(("JNB", (bitoff, q, target)))

    def jmpr(self, cc: str, target: str) -> None:               # cD rr
        self._items.append(("JMPR", (cc, target)))

    def jmpa(self, cc: str, target: str | int) -> None:         # EA c0 MM MM
        self._items.append(("JMPA", (cc, target)))

    def _size(self, it: tuple) -> int:
        if it[0] == "L":
            return 0
        if it[0] == "B":
            return len(it[1])
        return self._SIZES[it[0]]

    def build(self) -> bytes:
        labels: dict[str, int] = {}
        pc = self.org
        for it in self._items:
            if it[0] == "L":
                if it[1] in labels:
                    raise ValueError(f"label {it[1]!r} defined twice")
                labels[it[1]] = pc
            pc += self._size(it)

        def rel(target: str, after: int) -> int:
            r = (labels[target] - after) // 2
            if not -128 <= r < 128:
                raise ValueError(f"jump to {target!r} out of range ({r} words)")
            return r & 0xFF

        out = bytearray()
        pc = self.org
        for it in self._items:
            kind, arg = it
            if kind == "B":
                out += arg
            elif kind == "JNB":
                bitoff, q, t = arg
                out += bytes([0x9A, bitoff & 0xFF, rel(t, pc + 4), (q & 0xF) << 4])
            elif kind == "JMPR":
                cc, t = arg
                out += bytes([(CC[cc] << 4) | 0x0D, rel(t, pc + 2)])
            elif kind == "JMPA":
                cc, t = arg
                a = labels[t] if isinstance(t, str) else t
                out += bytes([0xEA, CC[cc] << 4]) + _w(a)
            pc += self._size(it)
        return bytes(out)
