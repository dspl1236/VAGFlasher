"""
SA2 bytecode interpreter — interface stub.

VAG UDS ECUs (MED17 / EDC17 / Simos and later) do not use a fixed seed/key
formula.  The flash container (.frf = XOR-wrapped ZIP of one .odx; the ODX-F
SECURITY section) carries a small stack-VM program, the "SA2 instruction
tape", that the tester runs against the 4-byte big-endian seed to produce
the 4-byte key.  Source: LamboTool reverse engineering of MED17.1.1
(4G0906014) and EDC17 (03L906018AB) containers, 2026-11-30; the public
NefMoto forum describes the same mechanism ("solve the seed with an SA2
instruction tape from .sgo files").

This module deliberately contains no opcode table: none has been taken from
a documented source yet, and a guessed one would be worse than none.
Extracting the SECURITY blob belongs to the ROM editor that already parses
the .frf/.odx (TriCoreTool); this flasher only needs ``run_sa2``.
"""
from __future__ import annotations


class SA2VMError(Exception):
    pass


def run_sa2(bytecode: bytes, seed: bytes) -> bytes:
    """
    Run an SA2 instruction tape against ``seed`` and return the 4-byte key.

    Not implemented.  ``bytecode`` is the SECURITY blob extracted from the
    ECU's .frf/.odx container (TriCoreTool is expected to export it); until
    the opcode set is sourced this raises SA2VMError so a caller cannot
    mistake a placeholder key for a real one.
    """
    if len(seed) != 4:
        raise SA2VMError(f"SA2 seed must be 4 bytes, got {len(seed)}")
    raise SA2VMError(
        "SA2 bytecode interpreter not implemented. The seed/key program lives in the "
        "ODX SECURITY section of the ECU's .frf container; export it with TriCoreTool "
        "and implement the opcode set here from a documented source before flashing a UDS ECU."
    )
