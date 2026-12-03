"""
Bosch ME7 download encoding: RequestDownload dataFormatIdentifier 0x11.

The ME7 programming loader refuses a plain download (``34 aaaaaa 00 ssssss``
-> ``7F 34 40`` downloadNotAccepted) and accepts ``34 aaaaaa 11 ssssss``
(bench, 4B0906018CM in its loader, 2026-12-02: ``74 FB``).  Format 0x11 is
"Bosch compression" (high nibble 1) plus "Bosch encryption" (low nibble 1),
facts taken from the NefMoto documentation/source (read for protocol facts
only; this is an independent implementation):

* The TransferData stream of one download is a run of blocks, each with a
  2-byte big-endian header: bits 15..14 the block mode (0 = literal bytes
  follow, 1 = one byte follows and repeats), bits 13..0 the number of
  uncompressed bytes the block produces.  Counts are even (the flash is
  written in 16-bit words); literal blocks carry that many bytes, repeat
  blocks carry the single repeated byte.
* A block never straddles two TransferData messages.
* The first TransferData of each download starts with the plain bytes
  ``1A 01``; everything after them is XORed with the key ``GEHEIM``
  (47 45 48 45 49 4D), the key position running on across the messages of
  one download and restarting with the next RequestDownload.
* NefMoto caps a repeat block at 0x1000 bytes ("0x2000 doesn't work").
"""

from __future__ import annotations

DATA_FORMAT_BOSCH = 0x11
START_MARKER = b"\x1a\x01"
XOR_KEY = b"GEHEIM"
MODE_LITERAL = 0x0
MODE_REPEAT = 0x1
MAX_REPEAT = 0x1000
MIN_REPEAT = 4          # shorter runs are cheaper as literals
HEADER_LEN = 2


def _run_length(data: bytes, start: int, limit: int) -> int:
    """Even number of bytes from ``start`` equal to ``data[start]``, capped."""
    end = min(len(data), start + limit)
    v = data[start]
    j = start
    while j < end and data[j] == v:
        j += 1
    return (j - start) & ~1


def _next_block(data: bytes, pos: int, space: int) -> tuple[bytes, int]:
    """Encode one block starting at even ``pos`` in at most ``space`` bytes."""
    run = _run_length(data, pos, MAX_REPEAT)
    if run >= MIN_REPEAT:
        hdr = (MODE_REPEAT << 14) | run
        return bytes([hdr >> 8, hdr & 0xFF, data[pos]]), pos + run
    limit = min(space - HEADER_LEN, len(data) - pos) & ~1
    end = pos + 2
    while end < pos + limit and _run_length(data, end, MIN_REPEAT) < MIN_REPEAT:
        end += 2
    n = end - pos
    hdr = (MODE_LITERAL << 14) | n
    return bytes([hdr >> 8, hdr & 0xFF]) + data[pos:end], end


def _xor(buf: bytes, key_pos: int) -> bytes:
    return bytes(b ^ XOR_KEY[(key_pos + i) % len(XOR_KEY)] for i, b in enumerate(buf))


def encode_download(data: bytes, max_data_len: int) -> list[tuple[bytes, int]]:
    """Split ``data`` into TransferData parameter blocks (without the 0x36 SID).

    ``max_data_len`` is the room after the SID (maxNumberOfBlockLength - 1).
    Returns ``(message_data, uncompressed_bytes)`` pairs.
    """
    if len(data) % 2:
        raise ValueError("Bosch download data must be an even number of bytes")
    if max_data_len < HEADER_LEN + 2 + len(START_MARKER) + 1:
        raise ValueError(f"block length {max_data_len} too small for format 0x11")
    out: list[tuple[bytes, int]] = []
    pos, key_pos = 0, 0
    while pos < len(data):
        first = not out
        room = max_data_len - (len(START_MARKER) if first else 0)
        body = bytearray()
        start = pos
        while pos < len(data) and room - len(body) > MIN_REPEAT:
            blk, pos = _next_block(data, pos, room - len(body))
            body += blk
        msg = (START_MARKER if first else b"") + _xor(bytes(body), key_pos)
        key_pos = (key_pos + len(body)) % len(XOR_KEY)
        out.append((msg, pos - start))
    return out


def decode_download(messages: list[bytes]) -> bytes:
    """Inverse of :func:`encode_download` (tests and bench logs)."""
    stream = bytearray()
    key_pos = 0
    for i, msg in enumerate(messages):
        if i == 0:
            if msg[:2] != START_MARKER:
                raise ValueError("first message lacks the 1A 01 start marker")
            msg = msg[2:]
        stream += _xor(msg, key_pos)
        key_pos = (key_pos + len(msg)) % len(XOR_KEY)
    out = bytearray()
    j = 0
    while j < len(stream):
        hdr = (stream[j] << 8) | stream[j + 1]
        mode, n = hdr >> 14, hdr & 0x3FFF
        j += HEADER_LEN
        if mode == MODE_REPEAT:
            out += bytes([stream[j]]) * n
            j += 1
        elif mode == MODE_LITERAL:
            out += stream[j:j + n]
            j += n
        else:
            raise ValueError(f"unknown block mode {mode}")
    return bytes(out)
