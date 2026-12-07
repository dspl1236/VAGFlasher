"""ME7 platform against the scripted FakeKLineInterface."""
import pytest

from tests.fake_kline import DROP, PENDING, FakeKLineInterface, Rule, negative, positive
from vagflasher.interfaces.base import InterfaceError
from vagflasher.platforms import me7
from vagflasher.platforms.me7 import ME7FlashError, ME7Platform
from vagflasher.protocols.bosch_transfer import decode_download
from vagflasher.protocols.sa2 import sa2_me7

PN = b"8D0907551M"
SEED = bytes([0x12, 0x34, 0x56, 0x78])
KEY = sa2_me7(SEED)


def make_rom(pn: bytes = PN) -> bytes:
    rom = bytearray(b"\xFF" * me7.FLASH_SIZE)
    rom[0x10000:0x10000 + len(pn)] = pn
    return bytes(rom)


def script_ecu(fake: FakeKLineInterface, *, pn: bytes = PN, session_nrc: int | None = None,
               key_nrc: int | None = None, drop_after_session: bool = False,
               pending_erase: bool = True, checksum_supported: bool = True,
               matching: tuple[int, ...] = ()) -> FakeKLineInterface:
    """``matching``: sector addresses whose flash already equals the file, so
    the 0x31 C5 look-ahead reports a match before anything is written."""
    # identification
    fake.on(bytes([0x1A, 0x87]), positive(0x1A, 0x87, *pn))
    fake.on(bytes([0x1A, 0x88]), positive(0x1A, 0x88, *b"0261207931"))
    fake.on(bytes([0x1A, 0x89]), negative(0x1A, 0x12))
    fake.on(bytes([0x1A, 0x94]), positive(0x1A, 0x94, *b"4D0907551M  0001"))
    fake.on(bytes([0x1A, 0x9B]), positive(0x1A, 0x9B, *b"1.8L R4/5VT     "))
    fake.on(bytes([0x1A, 0x9C]), positive(0x1A, 0x9C, 0x00, 0x01, 0x01, 0x00))
    # security: standard-session login gives a seed, kernel login gives zeros
    fake.on(bytes([0x27, 0x01]), positive(0x27, 0x01, *SEED), positive(0x27, 0x01, 0, 0, 0, 0))
    if key_nrc is not None:
        fake.on(bytes([0x27, 0x02]), negative(0x27, key_nrc), prefix=True)
    else:
        fake.on(bytes([0x27, 0x02, *KEY]), positive(0x27, 0x02, 0x34))
        fake.on(bytes([0x27, 0x02, *sa2_me7(bytes(4))]), positive(0x27, 0x02, 0x34))
    # programming session
    if session_nrc is not None:
        fake.on(bytes([0x10, 0x85]), negative(0x10, session_nrc), prefix=True)
    else:
        fake.on(bytes([0x10, 0x85]), positive(0x10, 0x85), prefix=True)
    if drop_after_session:
        fake.on(bytes([0x3E, 0x01]), DROP, positive(0x3E))
    else:
        fake.on(bytes([0x3E, 0x01]), positive(0x3E))
    # erase: first poll pending, second ok
    fake.on(bytes([0x31, 0xC4]), positive(0x31, 0xC4), prefix=True)
    if pending_erase:
        fake.on(bytes([0x33, 0xC4]), [PENDING, positive(0x33, 0xC4, 0x00)])
    else:
        fake.on(bytes([0x33, 0xC4]), positive(0x33, 0xC4, 0x00))
    state = {"written": set(matching), "last": None}

    def download(req):
        state["written"].add(int.from_bytes(req[1:4], "big"))
        return positive(0x34, 0xFE)

    def checksum_start(req):
        state["last"] = int.from_bytes(req[2:5], "big")
        return positive(0x31, 0xC5)

    def checksum_result(req):
        return positive(0x33, 0xC5, 0x00 if state["last"] in state["written"] else 0x01)

    fake.on(bytes([0x34]), download, prefix=True)
    fake.on(bytes([0x36]), positive(0x36), prefix=True)
    fake.on(bytes([0x37]), positive(0x37))
    if checksum_supported:
        fake.on(bytes([0x31, 0xC5]), checksum_start, prefix=True)
        fake.on(bytes([0x33, 0xC5]), checksum_result)
    else:
        fake.on(bytes([0x31, 0xC5]), negative(0x31, 0x12), prefix=True)
    fake.on(bytes([0x11, 0x01]), positive(0x11, 0x01))
    return fake


def quiet(msgs):
    return lambda m: msgs.append(m)


class TestValidation:
    def test_refuses_512k(self):
        with pytest.raises(ME7FlashError, match="calibration extract"):
            me7.validate_rom(b"\xFF" * 0x80000)

    def test_refuses_wrong_size(self):
        with pytest.raises(ME7FlashError, match="1024 KB"):
            me7.validate_rom(b"\xFF" * 0x100001)

    def test_sector_table_sums_to_1mb(self):
        for name, sizes in me7.SECTOR_LAYOUTS.items():
            assert sum(sizes) == me7.FLASH_SIZE, name
        assert len(me7.SECTOR_LAYOUTS["29F800BB"]) == 19
        assert me7.SECTOR_LAYOUTS["29F800BB"][:4] == (0x4000, 0x2000, 0x2000, 0x8000)

    def test_split_into_sectors_bb(self):
        blocks = me7.split_into_sectors(make_rom())
        assert blocks[0].address == 0x800000 and blocks[0].size == 0x4000
        assert blocks[1].address == 0x804000
        assert blocks[-1].end == 0x8FFFFF
        assert b"".join(b.data for b in blocks) == make_rom()

    def test_unknown_layout(self):
        with pytest.raises(ME7FlashError, match="Unknown flash layout"):
            me7.split_into_sectors(make_rom(), "29F999")

    def test_rom_part_numbers(self):
        assert me7.rom_part_numbers(make_rom()) == ["8D0907551M"]
        assert me7.rom_part_numbers(make_rom(b"06A906032HN")) == ["06A906032HN"]


class TestIdentify:
    async def test_identify_reads_options(self):
        fake = script_ecu(FakeKLineInterface())
        msgs = []
        p = ME7Platform(fake, on_progress=quiet(msgs))
        ident = await p.identify()
        assert ident.part_number == "8D0907551M"
        assert ident.software_number == "0261207931"
        assert ident.software_version == ""          # NRC 0x12 tolerated
        assert ident.calibration_id.startswith("1.8L")
        assert ident.flash_status.attempts == 1
        assert not ident.ram_kernel
        assert [r[1] for r in fake.requests(0x1A)] == [0x87, 0x88, 0x89, 0x94, 0x9B, 0x9C]

    async def test_ram_kernel_detected(self):
        fake = script_ecu(FakeKLineInterface(), pn=b"THIS-IS-THE-RAM-PROGRAM")
        p = ME7Platform(fake, on_progress=quiet([]))
        ident = await p.identify()
        assert ident.ram_kernel
        with pytest.raises(ME7FlashError, match="RAM programming kernel"):
            await p.flash(me7.split_into_sectors(make_rom()), rom=make_rom())


class TestFlashSequence:
    async def test_full_sequence_order(self):
        fake = script_ecu(FakeKLineInterface())
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        await p.flash(me7.split_into_sectors(rom), rom=rom)

        sids = [r[0] for r in fake.log]
        # ident → login → 0x85 → probe → login → (erase, poll, download, transfer..., exit, csum)*19 → reset
        first_session = sids.index(0x10)
        assert set(sids[:first_session]) == {0x1A, 0x27}
        assert fake.log[first_session][:2] == bytes([0x10, 0x85])
        assert fake.log[first_session + 1] == bytes([0x3E, 0x01])
        assert fake.log[first_session + 2] == bytes([0x27, 0x01])
        assert fake.log[first_session + 3][:2] == bytes([0x27, 0x02])
        assert sids[-1] == 0x11
        assert len(fake.requests(0x34)) == 19
        assert len(fake.requests(0x37)) == 19
        assert len([r for r in fake.log if r[:2] == bytes([0x31, 0xC4])]) == 19
        # erase precedes download for the first sector
        erase0 = next(r for r in fake.log if r[:2] == bytes([0x31, 0xC4]))
        assert erase0[2:8] == bytes([0x80, 0x00, 0x00, 0x80, 0x3F, 0xFF])
        assert fake.log.index(erase0) < fake.log.index(fake.requests(0x34)[0])
        # download for sector 1: addr 0x800000 size 0x4000
        # data format 0x11 (Bosch compression + encryption); 0x00 is refused by the loader
        assert fake.requests(0x34)[0] == bytes([0x34, 0x80, 0, 0, 0x11, 0x00, 0x40, 0x00])
        # transfer messages: max block 0xFE → at most 253 data bytes each; each
        # download's messages decode back to exactly that sector
        assert all(len(t) - 1 <= 253 for t in fake.requests(0x36))
        sectors, cur = [], None
        for r in fake.log:
            if r[0] == 0x34:
                cur = []
                sectors.append(cur)
            elif r[0] == 0x36:
                cur.append(r[1:])
        assert b"".join(decode_download(m) for m in sectors) == rom
        # second login got the all-zero seed and still sent a key
        assert fake.log[first_session + 3] == bytes([0x27, 0x02, *sa2_me7(bytes(4))])

    async def test_pending_erase_uses_receive_not_resend(self):
        fake = script_ecu(FakeKLineInterface())
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        # one 33 C4 request per sector; the pending answer was consumed via receive()
        assert len([r for r in fake.log if r == bytes([0x33, 0xC4])]) == 19

    async def test_me711_link_drop_reinit(self):
        fake = script_ecu(FakeKLineInterface(), drop_after_session=True)
        rom = make_rom()
        p = ME7Platform(fake, variant="me711", on_progress=quiet([]))
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert fake.reconnects == 1
        assert len(fake.requests(0x34)) == 19

    async def test_engine_running_nrc22(self):
        fake = script_ecu(FakeKLineInterface(), session_nrc=0x22)
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        with pytest.raises(ME7FlashError, match="engine speed"):
            await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert not fake.requests(0x31) and not fake.requests(0x34)

    async def test_key_refused_aborts_before_any_write(self):
        fake = script_ecu(FakeKLineInterface(), key_nrc=0x35)
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        with pytest.raises(ME7FlashError, match="key refused"):
            await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert not fake.requests(0x10) and not fake.requests(0x31) and not fake.requests(0x36)

    async def test_part_number_mismatch_refused_and_forced(self):
        fake = script_ecu(FakeKLineInterface())
        rom = make_rom(b"06A906032HN")
        p = ME7Platform(fake, on_progress=quiet([]))
        with pytest.raises(ME7FlashError, match="part number mismatch"):
            await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert not fake.requests(0x10)
        fake2 = script_ecu(FakeKLineInterface())
        msgs = []
        p2 = ME7Platform(fake2, force=True, on_progress=quiet(msgs))
        await p2.flash(me7.split_into_sectors(rom), rom=rom)
        assert any("--force" in m for m in msgs)

    async def test_part_number_family_match_allowed(self):
        fake = script_ecu(FakeKLineInterface(), pn=b"8D0907551A")
        rom = make_rom(b"8D0907551M")
        p = ME7Platform(fake, on_progress=quiet([]))
        await p.flash(me7.split_into_sectors(rom), rom=rom)

    async def test_no_checksum_routine_is_tolerated(self):
        fake = script_ecu(FakeKLineInterface(), checksum_supported=False)
        rom = make_rom()
        msgs = []
        p = ME7Platform(fake, on_progress=quiet(msgs))
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert any("no checksum routine" in m for m in msgs)

    async def test_flash_refuses_512k_before_connecting(self):
        fake = FakeKLineInterface()
        p = ME7Platform(fake, on_progress=quiet([]))
        with pytest.raises(ME7FlashError):
            await p.flash([], rom=b"\xFF" * 0x80000)
        assert fake.log == []

    async def test_wrong_layout_hint_on_erase_reject(self):
        fake = script_ecu(FakeKLineInterface())
        fake.rules = [r for r in fake.rules if r.request[:2] != bytes([0x31, 0xC4])]
        fake.on(bytes([0x31, 0xC4]), negative(0x31, 0x10), prefix=True)
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        with pytest.raises(ME7FlashError, match="29F800BT"):
            await p.flash(me7.split_into_sectors(rom), rom=rom)


class TestRead:
    async def test_read_ecu(self):
        fake = script_ecu(FakeKLineInterface())
        payload = bytes(range(256)) * 16          # 4 KB
        chunks = [payload[i:i + 253] for i in range(0, len(payload), 253)]
        fake.on(bytes([0x35]), positive(0x35, 0xFE), prefix=True)
        fake.rules = [r for r in fake.rules if r.request != bytes([0x36])]
        fake.on(bytes([0x36]), *[positive(0x36, *c) for c in chunks])
        p = ME7Platform(fake, on_progress=quiet([]))
        data = await p.read_ecu(0x810000, len(payload))
        assert data == payload
        assert fake.requests(0x35)[0] == bytes([0x35, 0x81, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00])


class TestSA2ME7:
    def test_key_schedule_vectors(self):
        # Hand-worked from the round description in sa2.py: constant = table[0x3F] = 0x5FBD5DBD, 5 rounds
        assert sa2_me7(bytes([0x00, 0x00, 0x00, 0x00])) == bytes(4)
        assert sa2_me7(bytes([0x00, 0x00, 0x00, 0x01])) == bytes([0x00, 0x00, 0x00, 0x20])
        # 0x80000000: round1 shift out the MSB -> 0, set bit0, XOR -> 0x5FBD5DBC; round2 0xBF7ABB78;
        # round3 (0x7EF576F0|1) ^ K = 0x21482B4C; round4 0x42905698; round5 0x8520AD30
        assert sa2_me7(bytes([0x80, 0x00, 0x00, 0x00])) == bytes.fromhex("8520AD30")

    def test_key_table_matches_firmware_dump(self):
        """The table literal equals the 256 bytes read from our own ME7 dump
        (06A906032DL, file offset 0x091DE; tools/me7_key_table.py)."""
        import struct
        from pathlib import Path

        from vagflasher.protocols.sa2 import ME7_KEY_TABLE
        raw = (Path(__file__).parent / "data" / "me7_key_table.bin").read_bytes()
        assert len(raw) == 256
        assert struct.unpack("<64I", raw) == ME7_KEY_TABLE
        assert len(set(ME7_KEY_TABLE)) == 64

    def test_bad_index_refused(self):
        from vagflasher.protocols.sa2 import SA2Error
        with pytest.raises(SA2Error):
            sa2_me7(bytes(4), key_index=64)

    def test_short_seed(self):
        from vagflasher.protocols.sa2 import SA2Error
        with pytest.raises(SA2Error):
            sa2_me7(b"\x12\x34")


BENCH_87 = bytes.fromhex("06 50 30 30 30 30 08 41 34 2e 30 2e 32 00 ff")
BENCH_9B = bytes.fromhex(
    "30 36 41 55 4e 49 30 33 32 42 54 20 30 30 30 31 00 00 1d 56 00 00 00 01"
    "30 35 31 2e 38 4c 20 52 34 2f 38 37 30 20 20 20 20 20 47 30 39 20")


class TestBenchME75:
    """Bench ME7.5 06AUNI032BT over an FT232R KKL cable, 2026-12-02."""

    @pytest.mark.asyncio
    async def test_identify_bench_records(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x1A, 0x87]), positive(0x1A, 0x87, *BENCH_87))
        fake.on(bytes([0x1A, 0x88]), negative(0x1A, 0x12))
        fake.on(bytes([0x1A, 0x89]), negative(0x1A, 0x12))
        fake.on(bytes([0x1A, 0x94]), positive(0x1A, 0x94, *b"1000011111"))
        fake.on(bytes([0x1A, 0x9B]), positive(0x1A, 0x9B, *BENCH_9B))
        fake.on(bytes([0x1A, 0x9C]), positive(0x1A, 0x9C, 0x00, 0x01, 0x01, 0x00))
        ident = await ME7Platform(fake).identify()
        assert ident.part_number == "06AUNI032BT"          # from the 0x9B record
        assert ident.program_id == "P0000 A4.0.2"          # 0x87 is a version record here
        assert ident.software_version == "0001"
        assert ident.coding == "07510" and ident.wsc == "00001"
        assert ident.component == "1.8L R4/870     G09"
        assert ident.calibration_id == ident.component
        assert ident.supplier_software_number == "1000011111"
        assert any("not a part number" in line for line in ident.lines())

    def test_stock_9b_record(self):
        rec = bytes.fromhex(
            "38 45 30 39 30 39 35 31 38 41 4b 20 30 30 30 36 03 00 41 47 00 00 13 00"
            "00 d2 31 2e 38 4c 20 52 34 2f 35 56 54 20 20 20 20 20 47 30 31 20")
        ident = me7.ECUIdentity()
        ident.apply_0x9b(rec)
        assert ident.part_number == "8E0909518AK"
        assert ident.software_version == "0006"
        assert ident.coding == "16711" and ident.wsc == "04864"
        assert ident.component == "1.8L R4/5VT     G01"

    @pytest.mark.asyncio
    async def test_many_pendings_within_budget_are_fine(self):
        """~100 pendings in 4 s before the answer must not trip the count."""
        fake = script_ecu(FakeKLineInterface())
        fake.rules = [r for r in fake.rules if r.request != bytes([0x10, 0x85])]
        fake.on(bytes([0x10, 0x85]), [PENDING] * 120 + [positive(0x10, 0x85)], prefix=True)
        plat = ME7Platform(fake)
        await plat.identify()
        await plat.start_programming_session()
        assert plat._unlocked

    def test_sa2_me7_bench_vector(self):
        """Seed/key pair accepted by the stock ME7.5 8E0909518AK (67 02 34)."""
        assert sa2_me7(bytes.fromhex("d0cc3c1a")) == bytes.fromhex("614dc390")
        assert sa2_me7(bytes.fromhex("49 03 51 3e")) == bytes.fromhex("3d 47 2c e4")
        assert sa2_me7(bytes.fromhex("bf 2f b9 7e")) == bytes.fromhex("a1 58 4f 78")

    def test_sa2_me7_bench_vector_me711(self):
        """Seed/key pair accepted by the ME7.1.1 07K906032S (67 02 34), 2026-12-04."""
        assert sa2_me7(bytes.fromhex("2b af 56 75")) == bytes.fromhex("0b 1f b8 50")

    @pytest.mark.asyncio
    async def test_security_refused_in_standard_session_continues_to_0x85(self):
        fake = script_ecu(FakeKLineInterface())
        # replace the seed rule: refused once (standard session), then a seed in the kernel
        fake.rules = [r for r in fake.rules if r.request != bytes([0x27, 0x01])]
        fake.on(bytes([0x27, 0x01]), negative(0x27, 0x10), positive(0x27, 0x01, *SEED))
        plat = ME7Platform(fake)
        await plat.identify()
        await plat.start_programming_session()
        sids = [r[0] for r in fake.log]
        i85 = next(i for i, r in enumerate(fake.log) if r[:2] == bytes([0x10, 0x85]))
        assert sids[i85 - 1] == 0x27                        # one refused seed request before 0x85
        assert fake.log[i85 + 2] == bytes([0x27, 0x01])     # seed again in the kernel
        assert fake.log[i85 + 3][:2] == bytes([0x27, 0x02])
        assert plat._unlocked

    @pytest.mark.asyncio
    async def test_programming_session_pending_then_silence(self):
        fake = script_ecu(FakeKLineInterface())
        fake.rules = [r for r in fake.rules if r.request != bytes([0x10, 0x85])]
        fake.on(bytes([0x10, 0x85]), [PENDING, PENDING], prefix=True)   # then receive() has nothing
        plat = ME7Platform(fake)
        await plat.identify()
        with pytest.raises(ME7FlashError) as ei:
            await plat.start_programming_session()
        assert "no final answer" in str(ei.value) and "Nothing was written" in str(ei.value)
        assert not any(r[0] in (0x31, 0x34, 0x36) for r in fake.log)


class TestIdentifySilentOption:
    async def test_first_request_after_init_unanswered(self):
        """ME7 loader after a 5-baud init at 0x01: the first request gets no reply."""
        fake = script_ecu(FakeKLineInterface())
        calls = {"n": 0}

        def silent_once(req):
            calls["n"] += 1
            if calls["n"] == 1:
                raise InterfaceError("fake: timeout")
            return positive(0x1A, req[1], *b"4B0906018CM ")

        fake.rules.insert(0, Rule(bytes([0x1A, 0x87]), [silent_once]))
        p = ME7Platform(fake, on_progress=quiet([]))
        ident = await p.identify()
        assert calls["n"] == 1
        assert 0x87 not in ident.raw
        assert 0x9B in ident.raw and ident.flash_status is not None

    async def test_no_option_answers_raises(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x1A]), prefix=True)          # empty responses → timeout
        p = ME7Platform(fake, on_progress=quiet([]))
        with pytest.raises(InterfaceError):
            await p.identify()


class TestLookAhead:
    async def test_matching_sectors_are_skipped(self):
        boot = (0x800000, 0x804000, 0x806000, 0x808000)
        fake = script_ecu(FakeKLineInterface(), matching=boot)
        rom = make_rom()
        msgs = []
        p = ME7Platform(fake, on_progress=quiet(msgs))
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        downloads = [int.from_bytes(r[1:4], "big") for r in fake.requests(0x34)]
        erases = [int.from_bytes(r[2:5], "big") for r in fake.log if r[:2] == bytes([0x31, 0xC4])]
        assert len(downloads) == 15 and not set(boot) & set(downloads)
        assert erases == downloads
        assert sum("unchanged, skipped" in m for m in msgs) == 4
        assert any("15 sector(s) written, 4 unchanged" in m for m in msgs)

    async def test_all_sectors_writes_matching_ones_too(self):
        fake = script_ecu(FakeKLineInterface(), matching=(0x800000,))
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]), write_all=True)
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert len(fake.requests(0x34)) == 19

    async def test_look_ahead_refusal_means_write(self):
        fake = script_ecu(FakeKLineInterface())
        rule = next(r for r in fake.rules if r.request == bytes([0x31, 0xC5]))
        start, refused = rule.responses[0], []

        def refuse_first_look_ahead(req):
            if not refused:
                refused.append(req)
                return negative(0x31, 0x22)
            return start(req)

        rule.responses = [refuse_first_look_ahead]
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert int.from_bytes(fake.requests(0x34)[0][1:4], "big") == 0x800000


def _c5_ranges(fake):
    return [(int.from_bytes(r[2:5], "big"), int.from_bytes(r[5:8], "big"))
            for r in fake.log if r[:2] == bytes([0x31, 0xC5])]


class TestProgrammingFlag:
    """Closing checksums: NefMoto/NefMotoOpenSource issue #5 (nyetwurk)."""

    async def test_flash_ends_with_three_closing_checksums(self):
        fake = script_ecu(FakeKLineInterface())
        rom = make_rom()
        msgs = []
        p = ME7Platform(fake, on_progress=quiet(msgs))
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert _c5_ranges(fake)[-3:] == list(me7.CLOSE_CHECKSUM_RANGES)
        reset = next(i for i, r in enumerate(fake.log) if r[:2] == bytes([0x11, 0x01]))
        last_c5 = max(i for i, r in enumerate(fake.log) if r[:2] == bytes([0x31, 0xC5]))
        assert last_c5 < reset
        assert any("Closing checksums matched" in m for m in msgs)

    async def test_alternating_look_ahead_still_closes(self):
        # every sector differs: look-ahead mismatch, then verify match, so no
        # three matches in a row during the writes; the closing three fix that
        fake = script_ecu(FakeKLineInterface())
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        await p.flash(me7.split_into_sectors(rom), rom=rom)
        tail = [r for r in fake.log if r[:2] == bytes([0x33, 0xC5])][-3:]
        assert len(tail) == 3

    async def test_failed_flash_still_tries_closing(self):
        fake = script_ecu(FakeKLineInterface(), matching=(0x800000, 0x804000, 0x806000, 0x808000))
        rule = next(r for r in fake.rules if r.request == bytes([0x36]))
        rule.responses = [negative(0x36, 0x72)]                       # write fails
        rom = make_rom()
        msgs = []
        p = ME7Platform(fake, on_progress=quiet(msgs))
        with pytest.raises(me7.ME7FlashError):
            await p.flash(me7.split_into_sectors(rom), rom=rom)
        assert _c5_ranges(fake)[-3:] == list(me7.CLOSE_CHECKSUM_RANGES)
        assert any("trying the closing checksums anyway" in m for m in msgs)

    async def test_mismatch_reported_not_raised(self):
        fake = script_ecu(FakeKLineInterface())          # nothing written: no match
        rom = make_rom()
        msgs = []
        p = ME7Platform(fake, on_progress=quiet(msgs))
        await p.start_programming_session()
        assert await p.close_programming(me7.split_into_sectors(rom)) is False
        assert any("P0602" in m for m in msgs)

    async def test_clear_flag_without_writing(self):
        fake = script_ecu(FakeKLineInterface(), matching=(0x804000, 0x806000, 0x808000))
        rom = make_rom()
        p = ME7Platform(fake, on_progress=quiet([]))
        assert await p.clear_programming_flag(me7.split_into_sectors(rom)) is True
        assert not fake.requests(0x34) and not any(r[:2] == bytes([0x31, 0xC4]) for r in fake.log)
        assert _c5_ranges(fake) == list(me7.CLOSE_CHECKSUM_RANGES)

    async def test_ranges_inside_one_top_boot_sector(self):
        rom = make_rom()
        blocks = me7.split_into_sectors(rom, "29F800BT")       # 64 KB sector at 0x800000
        fake = script_ecu(FakeKLineInterface(), matching=(0x804000, 0x806000, 0x808000))
        p = ME7Platform(fake, on_progress=quiet([]))
        await p.start_programming_session()
        assert await p.close_programming(blocks) is True


# Bench ME7.1.1 07K906032S over an FT232R KKL cable, 2026-12-04 (fast init,
# keys EF 8F).  The VIN here is a made-up stand-in for the bench car's.
BENCH_711_87 = bytes.fromhex("06 50 30 30 30 30 08 41 30 30 2e 30 30 30 ff")
BENCH_711_9B = bytes.fromhex(
    "30 37 4b 39 30 36 30 33 32 53 20 20 39 36 35 32 03 00 00 03 00 00 00 00"
    "00 42 32 2e 35 6c 20 52 35 2f 34 56 20 20 20 20 20 20 47 20 20 20")
FAKE_VIN = b"1VWAA0000AA000000"


class TestBenchME711:
    @pytest.mark.asyncio
    async def test_identify_0x88_vin(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x1A, 0x87]), positive(0x1A, 0x87, *BENCH_711_87))
        fake.on(bytes([0x1A, 0x88]), positive(0x1A, 0x88, *FAKE_VIN))
        fake.on(bytes([0x1A, 0x89]), negative(0x1A, 0x12))
        fake.on(bytes([0x1A, 0x94]), positive(0x1A, 0x94, *b"1037383589"))
        fake.on(bytes([0x1A, 0x9B]), positive(0x1A, 0x9B, *BENCH_711_9B))
        fake.on(bytes([0x1A, 0x9C]), positive(0x1A, 0x9C, 0x00, 0x01, 0x01, 0x02))
        ident = await ME7Platform(fake, variant="me711").identify()
        assert ident.vin == FAKE_VIN.decode()
        assert ident.software_number == ""
        assert ident.part_number == "07K906032S"
        assert ident.software_version == "9652"
        assert ident.supplier_software_number == "1037383589"
        lines = ident.lines()
        assert f"VIN                : {FAKE_VIN.decode()}" in lines
        assert "Software number    : -" in lines

    def test_non_vin_0x88_stays_software_number(self):
        assert not me7.VIN_RE.fullmatch("0261207931")
        assert not me7.VIN_RE.fullmatch("1VWAA0000AA00000O")   # O is not a VIN character


class TestSeedLockout:
    """A seed left unanswered locks requestSeed (7F 27 10) until a power cycle."""

    @pytest.mark.asyncio
    async def test_general_reject_in_standard_session_hints_power_cycle(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x27, 0x01]), negative(0x27, 0x10))
        with pytest.raises(me7.ME7SecurityNotAvailable, match="power-cycle"):
            await ME7Platform(fake).security_access()

    @pytest.mark.asyncio
    async def test_other_nrc_has_no_hint(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x27, 0x01]), negative(0x27, 0x11))
        with pytest.raises(me7.ME7SecurityNotAvailable) as e:
            await ME7Platform(fake).security_access()
        assert "power-cycle" not in str(e.value)

    @pytest.mark.asyncio
    async def test_key_sent_right_after_seed(self):
        fake = script_ecu(FakeKLineInterface())
        await ME7Platform(fake).security_access()
        reqs = [r[:2] for r in fake.requests(0x27)]
        assert reqs == [bytes([0x27, 0x01]), bytes([0x27, 0x02])]

    @pytest.mark.asyncio
    async def test_key_refused_says_power_cycle(self):
        fake = script_ecu(FakeKLineInterface(), key_nrc=0x35)
        with pytest.raises(ME7FlashError, match="power-cycled"):
            await ME7Platform(fake).security_access()


class TestME711Read:
    """ME7.1.1 reads in the development session (bench 07K906032S, 2026-12-04)."""

    @pytest.mark.asyncio
    async def test_read_uses_session_0x86(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x27, 0x01]), positive(0x27, 0x01, *SEED))
        fake.on(bytes([0x27, 0x02, *KEY]), positive(0x27, 0x02, 0x34))
        fake.on(bytes([0x10, 0x86]), positive(0x10, 0x86))
        fake.on(bytes([0x35]), positive(0x35, 0x3F), prefix=True)
        chunk = bytes(range(64))[:0x20]
        fake.on(bytes([0x36]), positive(0x36, *chunk))
        fake.on(bytes([0x37]), positive(0x37))
        p = ME7Platform(fake, variant="me711", on_progress=quiet([]))
        p.identity = me7.ECUIdentity(part_number="07K906032S")
        data = await p.read_ecu(0x800000, 0x40)
        assert data == chunk * 2
        assert fake.requests(0x10) == [bytes([0x10, 0x86])]
        assert [r[:2] for r in fake.requests(0x27)] == [bytes([0x27, 0x01]), bytes([0x27, 0x02])]


class TestME711Piecewise:
    """Uploads above a size limit get 0x53, a forbidden range gets 0x52 (as the
    bench 07K did around 0x0F7C00)."""

    def ecu(self, *, max_size: int, forbidden_from: int):
        fake = FakeKLineInterface()
        fake.on(bytes([0x27, 0x01]), positive(0x27, 0x01, *SEED))
        fake.on(bytes([0x27, 0x02, *KEY]), positive(0x27, 0x02, 0x34))
        fake.on(bytes([0x10, 0x86]), positive(0x10, 0x86))
        st = {"addr": 0, "left": 0}

        def upload(req):
            a = int.from_bytes(req[1:4], "big")
            n = int.from_bytes(req[5:8], "big")
            if a + n > forbidden_from and a >= forbidden_from:
                return negative(0x35, 0x52)
            if n > max_size or a + n > forbidden_from:
                return negative(0x35, 0x53)
            st.update(addr=a, left=n)
            return positive(0x35, 0x3F)

        def transfer(req):
            n = min(0x3E, st["left"])
            data = bytes((st["addr"] + i) & 0xFF for i in range(n))
            st["addr"] += n
            st["left"] -= n
            return positive(0x36, *data)

        fake.on(bytes([0x35]), upload, prefix=True)
        fake.on(bytes([0x36]), transfer)
        fake.on(bytes([0x37]), positive(0x37))
        p = ME7Platform(fake, variant="me711", on_progress=quiet([]))
        p.identity = me7.ECUIdentity(part_number="07K906032S")
        return fake, p

    @pytest.mark.asyncio
    async def test_halves_and_records_gaps(self):
        fake, p = self.ecu(max_size=0x1000, forbidden_from=0x3C00)
        data = await p.read_ecu(0x0000, 0x4000)
        assert data[:0x3C00] == bytes(i & 0xFF for i in range(0x3C00))
        assert data[0x3C00:] == b"\xFF" * 0x400
        assert me7.merge_gaps(p.read_gaps) == [(0x3C00, 0x400)]

    @pytest.mark.asyncio
    async def test_whole_range_refused_raises(self):
        fake, p = self.ecu(max_size=0x1000, forbidden_from=0)
        with pytest.raises(ME7FlashError, match="whole range"):
            await p.read_ecu(0x0000, 0x800)

    @pytest.mark.asyncio
    async def test_me75_single_upload_unchanged(self):
        fake = script_ecu(FakeKLineInterface())
        fake.on(bytes([0x35]), positive(0x35, 0x3F), prefix=True)
        p = ME7Platform(fake, on_progress=quiet([]))
        p.identity = me7.ECUIdentity(part_number="8D0907551M")
        with pytest.raises(ME7FlashError):     # script_ecu's 0x36 returns no data
            await p.read_ecu(0x800000, 0x100)
        assert len(fake.requests(0x35)) == 1


def test_merge_gaps():
    assert me7.merge_gaps([(0x10, 0x10, 0x52), (0x0, 0x10, 0x53), (0x40, 0x8, 0x52)]) == [(0x0, 0x20), (0x40, 0x8)]


class TestME75Hints:
    """06A906032DL bench 2026-12-05: SecurityAccess stub outside the kernel;
    10 85 refused with 0x22 while preconditions bit 0x02 (immobilizer) is set."""

    @pytest.mark.asyncio
    async def test_stub_login_hint(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x27, 0x01]), negative(0x27, 0x11))
        with pytest.raises(me7.ME7SecurityNotAvailable, match="programming kernel"):
            await ME7Platform(fake).security_access()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pre, want", [(0x02, "immobilizer not authenticated"), (0x00, "engine speed")])
    async def test_programming_refusal_reason_from_identity(self, pre, want):
        fake = FakeKLineInterface()
        fake.on(bytes([0x27, 0x01]), negative(0x27, 0x11))
        fake.on(bytes([0x10, 0x85]), negative(0x10, 0x22), prefix=True)
        p = ME7Platform(fake, on_progress=quiet([]))
        p.identity = me7.ECUIdentity(part_number="06A906032DL",
                                     flash_status=me7.FlashStatus(0, 2, 2, pre))
        with pytest.raises(ME7FlashError, match=want):
            await p.start_programming_session()

    @pytest.mark.asyncio
    async def test_programming_refusal_reads_0x9c_when_unknown(self):
        fake = FakeKLineInterface()
        fake.on(bytes([0x27, 0x01]), negative(0x27, 0x11))
        fake.on(bytes([0x10, 0x85]), negative(0x10, 0x22), prefix=True)
        fake.on(bytes([0x1A, 0x9C]), positive(0x1A, 0x9C, 0x00, 0x02, 0x02, 0x02))
        p = ME7Platform(fake, on_progress=quiet([]))
        with pytest.raises(ME7FlashError, match="immobilizer not authenticated"):
            await p.start_programming_session()


class TestTunedFileHints:
    """06A906032RN with a Unitronic Uni2+ file, bench 2026-12-07."""

    @staticmethod
    def _result(blocks, main_ok=True, crc_ok=True):
        from types import SimpleNamespace as NS
        multi = NS(found=True, blocks=[NS(index=i, start=s, end=e, crc_ok=ok, neg_ok=ok, stored_crc=0x10,
                                          calc_crc=0x11 if not ok else 0x10)
                                       for i, (s, e, ok) in enumerate(blocks, 1)],
                   all_ok=all(ok for _, _, ok in blocks))
        return NS(main=NS(all_ok=main_ok), crc=NS(all_ok=crc_ok), multi=multi,
                  all_ok=main_ok and crc_ok and multi.all_ok)

    def test_failing_block_with_passing_twin_is_tolerated(self):
        r = self._result([(0, 0x3FFF, False), (0x4000, 0x7FFF, True), (0, 0x3FFF, True)])
        lines = me7.tolerated_multipoint_mismatches(r)
        assert len(lines) == 1 and "block 1" in lines[0] and "0x800000-0x803FFF" in lines[0]

    def test_no_twin_or_other_layer_bad_is_not_tolerated(self):
        assert me7.tolerated_multipoint_mismatches(self._result([(0, 0x3FFF, False), (0x4000, 0x7FFF, True)])) == []
        assert me7.tolerated_multipoint_mismatches(
            self._result([(0, 0x3FFF, False), (0, 0x3FFF, True)], main_ok=False)) == []
        assert me7.tolerated_multipoint_mismatches(           # both copies of an edited range fail
            self._result([(0, 0x3FFF, False), (0, 0x3FFF, False)])) == []

    def test_gate_passes_tolerated_file_unchanged(self, monkeypatch):
        from vagflasher.platforms import me7_checksum
        r = self._result([(0, 0x3FFF, False), (0, 0x3FFF, True)])
        monkeypatch.setattr(me7_checksum, "check_image", lambda data: r)
        monkeypatch.setattr(me7, "checksum_report", lambda res: ["report"])
        data = b"\x01" * 16
        out, lines = me7.checksum_gate(data, "check")
        assert out is data and any("tolerated" in ln for ln in lines)

    @pytest.mark.asyncio
    async def test_kernel_refusing_upload_points_to_boot_mode(self):
        fake = script_ecu(FakeKLineInterface())
        fake.on(bytes([0x35]), negative(0x35, 0x11), prefix=True)
        p = ME7Platform(fake, on_progress=quiet([]))
        p.identity = me7.ECUIdentity(part_number="06A906032RN")
        with pytest.raises(ME7FlashError, match="bsl read"):
            await p.read_ecu(0x800000, 0x100)
