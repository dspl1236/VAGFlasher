"""
SA2 (Security Access level 2) seed/key algorithms for VAG ECU families.

Status per algorithm (2026-11-30):
  - ME7:         SOURCED — NefMoto ME7 ECU Flasher, SecurityAccessAction
                 (Communication/KWP2000Actions.cs). Bench confirmation pending.
  - BiWbBuD101:  PROVISIONAL — no source. "BiWbBuD101" is the RLE text-mask
                 of the Bosch BCB Type1 container ([FORMAT] "BCB Type1 (C)
                 R. Bosch GmbH 2000"), not a seed/key algorithm (LamboTool RE
                 of MED17/EDC17 .frf/.odx containers). The real VAG UDS
                 SecurityAccess is an SA2 bytecode program carried in the
                 container's SECURITY section; see ``sa2_vm.py``. The rounds
                 below are a placeholder and will not unlock a real ECU.
  - CodeRobert:  PROVISIONAL — same situation, placeholder constant.
  - MED91:       claimed from MED9Tool corpus RE; not re-verified here.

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
    MED9.1 SA2 — 5-round rotate-XOR with 0x5FBD5DBD.
    Confirmed against all 35 Cayenne 03H906032 variants (MED9Tool v0.1.12).
    Prefix 6805814a0587 is universal across the 58-variant flashdaten corpus.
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


# ── ME7.x — C167CR / KWP2000 era ─────────────────────────────────────────────

# 64-entry key table of the ME7 external-RAM (flash kernel) security routine.
# Source: NefMoto ME7 ECU Flasher (GPLv3), Communication/KWP2000Actions.cs,
# SecurityAccessAction.mExternalRAMKeyTable, read 2026-11-30 from
# github.com/NefMoto/NefMotoOpenSource.  NefMoto: "I verified this algorithm
# in the assembly code, many times".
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
ME7_KEY_INDEX = 0x3F   # NefMoto DEFAULT_KEY_INDEX: "appears to work for 2000 to 2003 VW/Audi"
ME7_NUM_LOOPS = 5      # NefMoto DEFAULT_NUM_LOOPS / EXTERNAL_RAM_NUM_LOOPS


def sa2_me7(seed: bytes, key_index: int = ME7_KEY_INDEX, loops: int = ME7_NUM_LOOPS) -> bytes:
    """
    ME7.x KWP2000 SecurityAccess key (requestSeed 0x01 / sendKey 0x02).

    Port of NefMoto's ``SecurityAccessAction.GenerateVAGExternalRAMSendKey``
    (Communication/KWP2000Actions.cs): a 32-bit big-endian seed is shifted
    left ``loops`` times; whenever the top bit was set before the shift the
    result is OR-ed with 1 and XOR-ed with ``ME7_KEY_TABLE[key_index]``.
    Returns the 4-byte big-endian key.  The ECU may hand out an all-zero
    seed when it is already unlocked; NefMoto still sends the key then.

    Status: SOURCED (NefMoto, verified against ECU assembly by its author),
    not yet confirmed on this project's own bench ECU.
    """
    if len(seed) < 4:
        raise SA2Error(f"ME7: seed must be 4 bytes, got {len(seed)}")
    k = ME7_KEY_TABLE[min(key_index, len(ME7_KEY_TABLE) - 1)]
    key = int.from_bytes(seed[:4], "big")
    for _ in range(loops):
        if key & 0x80000000:
            key = ((key << 1) | 1) ^ k
        else:
            key = key << 1
        key &= 0xFFFFFFFF
    return key.to_bytes(4, "big")


PROVISIONAL_SA2: frozenset[str] = frozenset({"BiWbBuD101", "CodeRobert"})
"""Algorithm names whose implementation is an unsourced placeholder."""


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
