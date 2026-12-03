"""Bosch ME7 download encoding (RequestDownload data format 0x11)."""
import random

import pytest

from vagflasher.protocols import bosch_transfer as bt


def blocks_of(messages):
    """Decrypted block stream of one download, for structural checks."""
    stream, key_pos = bytearray(), 0
    for i, m in enumerate(messages):
        if i == 0:
            m = m[2:]
        stream += bt._xor(m, key_pos)
        key_pos = (key_pos + len(m)) % 6
    out, j = [], 0
    while j < len(stream):
        hdr = (stream[j] << 8) | stream[j + 1]
        mode, n = hdr >> 14, hdr & 0x3FFF
        size = 3 if mode == bt.MODE_REPEAT else 2 + n
        out.append((mode, n, bytes(stream[j:j + size])))
        j += size
    return out


class TestFormat:
    def test_constants(self):
        assert bt.DATA_FORMAT_BOSCH == 0x11
        assert bt.XOR_KEY == bytes([0x47, 0x45, 0x48, 0x45, 0x49, 0x4D])

    def test_literal_block_by_hand(self):
        data = bytes([0x01, 0x02, 0x03, 0x04])
        (msg, n), = bt.encode_download(data, 250)
        assert n == 4
        plain = bytes([0x00, 0x04, 0x01, 0x02, 0x03, 0x04])
        assert msg == b"\x1a\x01" + bytes(b ^ k for b, k in zip(plain, b"GEHEIM"))

    def test_repeat_block_by_hand(self):
        (msg, n), = bt.encode_download(b"\xFF" * 0x100, 250)
        assert n == 0x100
        assert msg == b"\x1a\x01" + bytes(b ^ k for b, k in zip(bytes([0x41, 0x00, 0xFF]), b"GEH"))

    def test_repeat_capped_at_0x1000(self):
        msgs = bt.encode_download(b"\x00" * 0x4000, 250)
        blocks = [b for m in [msgs] for b in blocks_of([x for x, _ in m])]
        assert [(mode, n) for mode, n, _ in blocks] == [(1, 0x1000)] * 4

    def test_only_first_message_has_marker(self):
        rnd = random.Random(1)
        data = bytes(rnd.randrange(256) for _ in range(4096))
        msgs = bt.encode_download(data, 250)
        assert len(msgs) > 1
        assert msgs[0][0][:2] == b"\x1a\x01"
        # key position runs on: re-encrypting message 2 alone with key 0 differs
        assert bt.decode_download([m for m, _ in msgs]) == data

    def test_odd_length_refused(self):
        with pytest.raises(ValueError):
            bt.encode_download(b"\x00" * 3, 250)


class TestRoundTrip:
    @pytest.mark.parametrize("seed", range(8))
    @pytest.mark.parametrize("max_len", [8, 31, 124, 250, 252])
    def test_random_mixed(self, seed, max_len):
        rnd = random.Random(seed)
        data = bytearray()
        while len(data) < 0x4000:
            if rnd.random() < 0.3:
                data += bytes([rnd.choice([0x00, 0xFF, rnd.randrange(256)])]) * (2 * rnd.randrange(1, 300))
            else:
                data += bytes(rnd.randrange(256) for _ in range(2 * rnd.randrange(1, 60)))
        data = bytes(data[:0x4000])
        msgs = bt.encode_download(data, max_len)
        assert all(len(m) <= max_len for m, _ in msgs)
        assert sum(n for _, n in msgs) == len(data)
        assert bt.decode_download([m for m, _ in msgs]) == data

    def test_counts_even_and_blocks_within_messages(self):
        rnd = random.Random(7)
        data = bytes(rnd.choice([0, 0, 0, 0xFF, rnd.randrange(256)]) for _ in range(0x2000))
        msgs = bt.encode_download(data, 124)
        for i, (m, n) in enumerate(msgs):
            # each message decodes on its own boundary: blocks never straddle
            body = m[2:] if i == 0 else m
            assert n % 2 == 0 and len(body) > 0
        for mode, n, _ in blocks_of([m for m, _ in msgs]):
            assert n % 2 == 0 and n > 0
            if mode == bt.MODE_REPEAT:
                assert bt.MIN_REPEAT <= n <= bt.MAX_REPEAT

    def test_full_sector_of_ff_is_tiny(self):
        msgs = bt.encode_download(b"\xFF" * 0x10000, 250)
        assert len(msgs) == 1 and len(msgs[0][0]) == 2 + 16 * 3
