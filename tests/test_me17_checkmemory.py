"""ME17: RoutineControl/CheckMemory builders, CRC mask, PROVISIONAL SA2 flag,
and the flash loop issuing CheckMemory after every TransferExit."""
import zlib

import pytest

from tests.fake_kline import FakeKLineInterface, negative, positive
from vagflasher.platforms.me17 import FlashBlock, ME17FlashError, ME17Platform
from vagflasher.protocols import uds
from vagflasher.protocols.sa2 import is_provisional, resolve_sa2
from vagflasher.protocols.sa2_vm import SA2VMError, run_sa2


class TestBuilders:
    def test_routine_control_layout(self):
        assert uds.req_routine_control(0x0202) == bytes([0x31, 0x01, 0x02, 0x02])
        assert uds.req_routine_control(0xFF00, uds.ROUTINE_RESULTS, b"\xAA") == bytes([0x31, 0x03, 0xFF, 0x00, 0xAA])

    def test_check_memory_layout(self):
        r = uds.req_check_memory(0x80004000, 0xBF00, 0x40EB)
        assert r == bytes([0x31, 0x01, 0x02, 0x02,
                           0x80, 0x00, 0x40, 0x00,
                           0x00, 0x00, 0xBF, 0x00,
                           0x40, 0xEB])

    def test_crc16_is_low_half_of_crc32(self):
        data = b"VAGFlasher" * 100
        assert uds.check_memory_crc16(data) == zlib.crc32(data) & 0xFFFF
        # LamboTool vector: a block whose crc32 is 0x6DE040EB has FW-CHECKSUM 0x40EB
        assert 0x6DE040EB & 0xFFFF == 0x40EB

    def test_service_ids(self):
        assert uds.Service.ROUTINE_CONTROL == 0x31


class TestProvisional:
    def test_me17_keys_flagged(self):
        assert is_provisional("BiWbBuD101") and is_provisional("CodeRobert")
        assert not is_provisional("ME7")

    def test_placeholders_still_run(self):
        assert len(resolve_sa2("BiWbBuD101", bytes(4))) == 4

    def test_sa2_vm_not_implemented(self):
        with pytest.raises(SA2VMError, match="not implemented"):
            run_sa2(b"\x00", bytes(4))
        with pytest.raises(SA2VMError, match="4 bytes"):
            run_sa2(b"\x00", b"\x01")


def script_me17(fake: FakeKLineInterface, *, check_nrc: int | None = None) -> FakeKLineInterface:
    fake.on(bytes([0x10, 0x02]), positive(0x10, 0x02))
    fake.on(bytes([0x27, 0x01]), positive(0x27, 0x01, 1, 2, 3, 4))
    fake.on(bytes([0x27, 0x02]), positive(0x27, 0x02), prefix=True)
    fake.on(bytes([0x34]), positive(0x34, 0x20, 0x0F, 0xF8), prefix=True)
    fake.on(bytes([0x36]), positive(0x36), prefix=True)
    fake.on(bytes([0x37]), positive(0x37))
    fake.on(bytes([0x3E]), positive(0x3E), prefix=True)
    if check_nrc is None:
        fake.on(bytes([0x31, 0x01, 0x02, 0x02]), positive(0x31, 0x01, 0x02, 0x02, 0x00), prefix=True)
    else:
        fake.on(bytes([0x31, 0x01, 0x02, 0x02]), negative(0x31, check_nrc), prefix=True)
    return fake


class TestFlashLoop:
    async def test_check_memory_after_each_transfer_exit(self):
        fake = script_me17(FakeKLineInterface())
        msgs = []
        p = ME17Platform(fake, on_progress=msgs.append)
        blocks = [FlashBlock(0x080000, b"\x11" * 5000), FlashBlock(0x0A0000, b"\x22" * 100)]
        await p.flash(blocks)
        log = [r for r in fake.log if r[0] != 0x3E]
        exits = [i for i, r in enumerate(log) if r == bytes([0x37])]
        checks = [i for i, r in enumerate(log) if r[:4] == bytes([0x31, 0x01, 0x02, 0x02])]
        assert len(exits) == 2 and len(checks) == 2
        assert all(c == e + 1 for e, c in zip(exits, checks))
        first = log[checks[0]]
        assert first[4:8] == (0x080000).to_bytes(4, "big")
        assert first[8:12] == (5000).to_bytes(4, "big")
        assert first[12:14] == (zlib.crc32(b"\x11" * 5000) & 0xFFFF).to_bytes(2, "big")
        assert any("PROVISIONAL" in m for m in msgs)

    async def test_check_memory_unsupported_is_skipped(self):
        fake = script_me17(FakeKLineInterface(), check_nrc=0x12)
        msgs = []
        p = ME17Platform(fake, on_progress=msgs.append)
        await p.flash([FlashBlock(0x080000, b"\x00" * 10)])
        assert any("not supported" in m for m in msgs)

    async def test_check_memory_failure_is_fatal(self):
        fake = script_me17(FakeKLineInterface(), check_nrc=0x72)
        p = ME17Platform(fake, on_progress=lambda m: None)
        with pytest.raises(ME17FlashError, match="CheckMemory"):
            await p.flash([FlashBlock(0x080000, b"\x00" * 10)])
