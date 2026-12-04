"""
SA2 (Security Access level 2) seed/key algorithms for VAG ECU families.

Status per algorithm (2026-11-30):
  - ME7:         key table CONFIRMED from this project's own ME7 firmware
                 dumps (``ME7_KEY_TABLE``, tools/me7_key_table.py); the key
                 routine is written from a functional description of the ECU's
                 behaviour and its index/round count are PROVISIONAL until a
                 bench ECU accepts a key. No third-party code.
  - BiWbBuD101:  PROVISIONAL — no source. "BiWbBuD101" is the RLE text-mask
                 of the Bosch BCB Type1 container ([FORMAT] "BCB Type1 (C)
                 R. Bosch GmbH 2000"), not a seed/key algorithm (LamboTool RE
                 of MED17/EDC17 .frf/.odx containers). The real VAG UDS
                 SecurityAccess is an SA2 bytecode program carried in the
                 container's SECURITY section; see ``sa2_vm.py``. The rounds
                 below are a placeholder and will not unlock a real ECU.
  - CodeRobert:  PROVISIONAL — same situation, placeholder constant.
  - MED91:       PROVISIONAL.  The constant 0x5FBD5DBD is present in this
                 project's own MED9.1 firmware (3C0907115F, see
                 ``sa2_med91``), which is all the "confirmed against 35
                 Cayenne variants" claim ever meant.  The rotate-XOR
                 schedule around it has never been exercised against an ECU.
  - MED91 read:  PROVISIONAL.  ``med9_read_key`` (key = seed + 0x11170) is a
                 community claim (KWPBridge README); the constant 0x11170
                 does sit in the same firmware next to 0x5FBD5DBD, the
                 routine using it has not been disassembled.

All algorithms take a seed (bytes) and return a key (bytes).
The caller handles the UDS/KWP SecurityAccess framing.
"""
from __future__ import annotations


class SA2Error(Exception):
    pass


# ── BiWbBuD101 — ME17.5 CB.02.03.00 (EA888 Gen1/1.5, 06J/07K/8P/8J) ─────────

def _biw_ror32(val: int, n: int) -> int:
    n &= 31
    return ((val >> n) | (val << (32 - n))) & 0xFFFFFFFF


def sa2_biwb_ud101(seed: bytes) -> bytes:
    """
    PROVISIONAL placeholder for the ME17.5 "BiWbBuD101" container class.

    Not a sourced algorithm: BiWbBuD101 is the BCB Type1 RLE text-mask, and
    the ECU's seed/key is an SA2 bytecode program from the .frf SECURITY
    section (see ``sa2_vm.run_sa2``).  Kept so the ME17 code path runs; the
    platform warns before sending this key.
    """
    if len(seed) < 4:
        raise SA2Error(f"BiWbBuD101: seed must be 4 bytes, got {len(seed)}")
    s = int.from_bytes(seed[:4], 'big')

    # 5-round Feistel-style with constant 0x1A76B3C4
    K = 0x1A76B3C4
    for _ in range(5):
        s = _biw_ror32(s ^ K, 3)
        s = (s + K) & 0xFFFFFFFF

    return s.to_bytes(4, 'big')


# ── CodeRobert — ME17.5 EA113 (2006-2007 Audi A3/TT 2.0T) ───────────────────

def sa2_code_robert(seed: bytes) -> bytes:
    """
    PROVISIONAL placeholder for the ME17.5 EA113 "CodeRobert" container class.
    Same caveat as ``sa2_biwb_ud101``: unsourced constant, will not unlock a
    real ECU; the real key is an SA2 bytecode program (``sa2_vm.run_sa2``).
    """
    if len(seed) < 4:
        raise SA2Error(f"CodeRobert: seed must be 4 bytes, got {len(seed)}")
    s = int.from_bytes(seed[:4], 'big')

    # Rotate-XOR with constant 0x2F4B1A6E (placeholder — needs confirmation)
    # TODO: confirm against live ECU or further RE of CodeRobert DLL
    K = 0x2F4B1A6E
    for _ in range(5):
        s = _biw_ror32(s, 7)
        s = (s ^ K) & 0xFFFFFFFF

    return s.to_bytes(4, 'big')


# ── MED9.1 — MPC5xx PowerPC (Cayenne / Golf V) ───────────────────────────────

def _med9_rol8(val: int, n: int) -> int:
    n &= 7
    return ((val << n) | (val >> (8 - n))) & 0xFF


def sa2_med91(seed: bytes) -> bytes:
    """
    MED9.1 SA2 (programming level) — 5-round rotate-XOR with 0x5FBD5DBD.
    PROVISIONAL.

    Provenance, honestly stated:
      * The constant 0x5FBD5DBD is in this project's own MED9.1 firmware.
        In the 2 MB 3C0907115F image (``115G-org.FLS``, Golf V / Passat B6
        2.0 TFSI, Bosch "57/1/MED91/5/4420.01//D9158_N41WE24") it appears
        big-endian at file offsets 0x5F94, 0x880BC and 0xA4A18; the same
        three offsets hold it in the Robeh-tuned image of the same ECU.  The
        earlier docstring's "confirmed against all 35 Cayenne 03H906032
        variants" meant only this: the constant was found in those files.
      * 0x5FBD5DBD is also the last word (index 0x3F) of the ME7 key table
        (``ME7_KEY_TABLE``), and the 0x5F94 occurrence is the end of a
        six-word run of that table (indices 25, 59, 60, 61, 62, 63 at
        0x5F80..0x5F97).  The Bosch SecurityAccess family is clearly shared;
        which words and which schedule MED9.1 uses is not established.
      * The round structure below (5 rounds, XOR then rotate by i*7) is a
        reconstruction, not read from the firmware, and no ECU has accepted
        a key from it.  Treat a refusal (NRC 0x35) as the expected outcome
        until a bench run says otherwise.
    """
    if len(seed) < 4:
        raise SA2Error(f"MED91: seed must be 4 bytes, got {len(seed)}")
    s = int.from_bytes(seed[:4], 'big')

    K = 0x5FBD5DBD
    # 5-round rotate-XOR (big-endian MPC5xx architecture)
    for i in range(5):
        shift = (i * 7) & 31
        s = (s ^ K) & 0xFFFFFFFF
        s = _biw_ror32(s, 32 - shift)  # left rotate = right rotate (32-n)

    return s.to_bytes(4, 'big')


# MED9.1 read-level SecurityAccess (KWP2000 0x27 over TP 2.0).
# PROVISIONAL.  Source of the formula: community claim, KWPBridge README
# ("Security access READ: key = (seed + 0x11170) & 0xFFFFFFFF"), itself
# unsourced.  Firmware check done here (not a confirmation of the routine):
# in 3C0907115F the big-endian word 0x00011170 sits at 0xA4A1C, immediately
# after the 0x5FBD5DBD at 0xA4A18, in a literal pool between two PowerPC
# functions (``... 4E800020 | 5FBD5DBD 00011170 | 9421FFF8 ...``).  The
# Robeh-tuned image of the same ECU carries 0x00012008 there instead, so the
# constant is per-image and a tuned ECU may need a different offset; the
# code that reads the pool has not been disassembled.  Fixture:
# tests/data/med9_3C0907115F_sa2_pool.bin (file offsets 0xA49F0..0xA4A2F).
MED9_READ_KEY_OFFSET = 0x11170
_MED9_SA2_CONSTANT = 0x5FBD5DBD
_MED9_POOL_FOLLOWER = 0x9421FFF8   # stwu r1,-8(r1): first opcode of the next function


def med9_read_key(seed: bytes, offset: int = MED9_READ_KEY_OFFSET) -> bytes:
    """PROVISIONAL MED9.1 read-level key: ``(seed + offset) & 0xFFFFFFFF``,
    4-byte big-endian in and out.  See the comment above for provenance."""
    if len(seed) < 4:
        raise SA2Error(f"MED9 read: seed must be 4 bytes, got {len(seed)}")
    s = int.from_bytes(seed[:4], "big")
    return ((s + offset) & 0xFFFFFFFF).to_bytes(4, "big")


def med9_read_key_offset_from_rom(rom: bytes) -> int | None:
    """Find the read-key offset in a MED9.1 image: the big-endian word that
    follows 0x5FBD5DBD when the word after that is ``stwu r1,-8(r1)``
    (0x9421FFF8), i.e. the literal pool seen at 0xA4A18 in 3C0907115F.
    Returns None when the pattern is absent.  PROVISIONAL: a pattern match on
    one ECU's firmware, not a disassembly of the key routine."""
    k = _MED9_SA2_CONSTANT.to_bytes(4, "big")
    follower = _MED9_POOL_FOLLOWER.to_bytes(4, "big")
    i = 0
    while True:
        i = rom.find(k, i)
        if i < 0:
            return None
        if rom[i + 8:i + 12] == follower:
            return int.from_bytes(rom[i + 4:i + 8], "big")
        i += 1


# ── ME7.x — C167CR / KWP2000 era ─────────────────────────────────────────────

# 64 little-endian 32-bit words that every ME7 firmware carries verbatim: the
# constants of the KWP2000 SecurityAccess key routine.  Read from this
# project's own ECU dumps with tools/me7_key_table.py; the regression fixture
# tests/data/me7_key_table.bin is the 256 bytes at file offset 0x091DE of
# 06A906032DL (40/1/ME7.5/3/4019.20//24b/Dst03o/280800).  The same bytes sit in
# 230 of 233 one-megabyte images surveyed on 2026-11-30, e.g. 8D0907551M at
# 0x092F2, 8D0907551F 0x092F8, 4B0906018CM 0x09262, 4Z7907551R 0x094FA,
# 8H0910560H 0x0957E, 4D0907558 0x092F4, 4D0907560AF 0x095E8, 06A906032RK
# 0x09640, 022906032CD (ME7.1.1 VR6) 0x0E5028.  The table ends with two zero
# bytes and a run of ASCII spaces.
ME7_KEY_TABLE: tuple[int, ...] = (
    0x0A221289, 0x144890A1, 0x24212491, 0x290A0285, 0x42145091, 0x504822C1, 0x0A24C4C1, 0x14252229,
    0x24250525, 0x2510A491, 0x28488863, 0x29148885, 0x422184A5, 0x49128521, 0x50844A85, 0x620CC211,
    0x124452A9, 0x18932251, 0x2424A459, 0x29149521, 0x42352621, 0x4A512289, 0x52A48911, 0x11891475,
    0x22346523, 0x4A3118D1, 0x64497111, 0x0AE34529, 0x15398989, 0x22324A67, 0x2D12B489, 0x132A4A75,
    0x19B13469, 0x25D2C453, 0x4949349B, 0x524E9259, 0x1964CA6B, 0x24F5249B, 0x28979175, 0x352A5959,
    0x3A391749, 0x51D44EA9, 0x564A4F25, 0x6AD52649, 0x76493925, 0x25DE52C9, 0x332E9333, 0x68D64997,
    0x494947FB, 0x33749ACF, 0x5AD55B5D, 0x7F272A4F, 0x35BD5B75, 0x3F5AD55D, 0x5B5B6DAD, 0x6B5DAD6B,
    0x75B57AD5, 0x5DBAD56F, 0x6DBF6AAD, 0x75775EB5, 0x5AEDFED5, 0x6B5F7DD5, 0x6F757B6B, 0x5FBD5DBD,
)
# Which table entry the 2000-2003 ME7 firmware uses, and how many rounds.
# PROVISIONAL: these two numbers describe the ECU's observed behaviour as
# reported by the community; this project has not yet confirmed them on its
# own bench ECU, and the firmware routine that reads the table has not been
# located in our disassembly.  A refused key (NRC 0x35) is the symptom of a
# different index, and the platform stops before any erase in that case.
ME7_KEY_INDEX = 0x3F
ME7_NUM_LOOPS = 5

_MSB = 0x8000_0000
_MASK32 = 0xFFFF_FFFF


def _me7_round(state: int, constant: int) -> int:
    """One round of the ME7 key schedule: a 32-bit left shift; when the bit
    shifted out was set, the vacated bit 0 is set and the result is XOR-ed
    with the table constant (a Galois-style shift register step)."""
    carry = bool(state & _MSB)
    state = (state << 1) & _MASK32
    if carry:
        state = (state | 1) ^ constant
    return state


def sa2_me7(seed: bytes, key_index: int = ME7_KEY_INDEX, loops: int = ME7_NUM_LOOPS) -> bytes:
    """
    ME7.x KWP2000 SecurityAccess key (requestSeed 0x01 / sendKey 0x02).

    The ECU hands out a 4-byte big-endian seed; the tester answers with the
    seed run through ``loops`` rounds of ``_me7_round`` using
    ``ME7_KEY_TABLE[key_index]`` as the round constant, big-endian.  An ECU
    that is already unlocked may hand out an all-zero seed; the key is sent
    regardless and the ECU accepts it.

    Implementation written from that functional description; no third-party
    code.  Table: CONFIRMED from our firmware dumps.  Index 0x3F and five
    rounds: CONFIRMED on the bench 2026-12-02 — a stock ME7.5 8E0909518AK
    accepted the key in the standard session (67 02 34) on every one of
    eight seed/key exchanges, e.g. seed D0 CC 3C 1A -> key 61 4D C3 90.
    Also CONFIRMED on ME7.1.1, 2026-12-04: a 07K906032S (fast init, default
    session, fresh power-up) accepted it, seed 2B AF 56 75 -> key
    0B 1F B8 50, reply 67 02 34.
    """
    if len(seed) < 4:
        raise SA2Error(f"ME7: seed must be 4 bytes, got {len(seed)}")
    if not 0 <= key_index < len(ME7_KEY_TABLE):
        raise SA2Error(f"ME7: key index {key_index:#x} outside the 64-entry table")
    constant = ME7_KEY_TABLE[key_index]
    state = int.from_bytes(seed[:4], "big")
    for _ in range(loops):
        state = _me7_round(state, constant)
    return state.to_bytes(4, "big")


PROVISIONAL_SA2: frozenset[str] = frozenset({"BiWbBuD101", "CodeRobert", "MED91"})
"""Algorithm names whose implementation has not been accepted by an ECU.
BiWbBuD101 / CodeRobert are unsourced placeholders; MED91 has its constant in
our firmware but an untested schedule (see ``sa2_med91``)."""


def is_provisional(bcb_key: str) -> bool:
    return bcb_key in PROVISIONAL_SA2


# ── Dispatcher ────────────────────────────────────────────────────────────────

_ALGORITHMS: dict[str, callable] = {
    "BiWbBuD101":  sa2_biwb_ud101,
    "CodeRobert":  sa2_code_robert,
    "MED91":       sa2_med91,
    "ME7":         sa2_me7,
}


def resolve_sa2(bcb_key: str, seed: bytes) -> bytes:
    """
    Resolve SA2 key from seed given a BCB key identifier.

    Args:
        bcb_key: BCB key string from SGO header (e.g. "BiWbBuD101")
        seed: Raw seed bytes from ECU SecurityAccess response

    Returns:
        Key bytes to send back in SecurityAccess key request
    """
    algo = _ALGORITHMS.get(bcb_key)
    if algo is None:
        raise SA2Error(
            f"Unknown BCB key {bcb_key!r}. "
            f"Known keys: {list(_ALGORITHMS)}"
        )
    return algo(seed)
