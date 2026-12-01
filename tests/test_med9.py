"""MED9.1 platform through the fake TP 2.0 bus, ROM parsing against dump fixtures, CLI wiring."""
from pathlib import Path

import pytest
from click.testing import CliRunner

from tests.fake_can import FakeTP20ECU, negative, positive
from tests.test_tp20 import make_channel
from vagflasher import cli
from vagflasher.interfaces.tp20 import TP20Interface
from vagflasher.platforms import med9
from vagflasher.platforms.med9 import MED9Error, MED9Platform
from vagflasher.protocols import sa2

DATA = Path(__file__).parent / "data"
PN = b"3C0907115F  "
SEED = bytes([0x12, 0x34, 0x56, 0x78])


def quiet(msgs):
    return lambda m: msgs.append(m)


def script_ecu(fake: FakeTP20ECU, *, key_ok: bool = True, read_nrc: int | None = None) -> FakeTP20ECU:
    fake.on(bytes([0x1A, 0x87]), positive(0x1A, 0x87, *PN))
    fake.on(bytes([0x1A, 0x88]), negative(0x1A, 0x12))
    fake.on(bytes([0x1A, 0x89]), positive(0x1A, 0x89, *b"0030"))
    fake.on(bytes([0x1A, 0x91]), negative(0x1A, 0x12))
    fake.on(bytes([0x1A, 0x92]), negative(0x1A, 0x12))
    fake.on(bytes([0x1A, 0x94]), positive(0x1A, 0x94, *b"0261S02111"))
    fake.on(bytes([0x1A, 0x97]), positive(0x1A, 0x97, *b"2.0l R4/4V TFSI     "))
    fake.on(bytes([0x1A, 0x9B]), negative(0x1A, 0x12))
    fake.on(bytes([0x1A, 0x9C]), positive(0x1A, 0x9C, 0x00, 0x02, 0x02, 0x00))
    fake.on(bytes([0x3E, 0x01]), positive(0x3E))
    fake.on(bytes([0x27, 0x01]), positive(0x27, 0x01, *SEED))
    key = sa2.med9_read_key(SEED)
    if key_ok:
        fake.on(bytes([0x27, 0x02, *key]), positive(0x27, 0x02, 0x34))
    else:
        fake.on(bytes([0x27, 0x02]), negative(0x27, 0x35), prefix=True)

    def read(req: bytes) -> bytes:
        addr = int.from_bytes(req[1:4], "big")
        n = req[4]
        if read_nrc is not None:
            return negative(0x23, read_nrc)
        return positive(0x23, *((addr + i) & 0xFF for i in range(n)))
    fake.on(bytes([0x23]), read, prefix=True)
    return fake


def platform(fake: FakeTP20ECU, msgs: list | None = None, **kw) -> tuple[TP20Interface, MED9Platform]:
    iface = TP20Interface(fake, channel=make_channel(fake))
    return iface, MED9Platform(iface, on_progress=quiet(msgs if msgs is not None else []), **kw)


class TestROMParsing:
    def test_ident_block_fixture(self):
        """tests/data/med9_3C0907115F_ident.bin = 115G-org.FLS[0x1D1400:0x1D1600]; the
        block starts at file offset 0x1D14CE, i.e. 0xCE into the fixture."""
        data = (DATA / "med9_3C0907115F_ident.bin").read_bytes()
        assert len(data) == 512
        ident = med9.rom_identity(data)
        assert ident.part_number == "3C0907115F"
        assert ident.offset == 0xCE
        assert ident.system_name == "2.0l R4/4V TFSI"
        assert ident.software_version == "0030"
        assert ident.bosch_software_number == "0261S02111"
        assert ident.bosch_number == "1037391668"
        assert ident.fields[4:6] == ["A4.8.6", "P000"]

    def test_bosch_version_fixture(self):
        """tests/data/med9_3C0907115F_version.bin = 115G-org.FLS[0x1C21C0:0x1C2240]."""
        data = (DATA / "med9_3C0907115F_version.bin").read_bytes()
        ident = med9.rom_identity(data)
        assert ident.bosch_version == "57/1/MED91/5/4420.01//D9158_N41WE24/D9158_N41WE24/120707/"
        assert ident.part_number == ""      # no ident block in this slice

    def test_no_1k0907115g_in_the_dump_is_documented(self):
        data = (DATA / "med9_3C0907115F_ident.bin").read_bytes()
        assert b"1K0907115G" not in data

    def test_read_key_offset_fixture(self):
        """tests/data/med9_3C0907115F_sa2_pool.bin = 115G-org.FLS[0xA49F0:0xA4A30]:
        ... 4E800020 | 5FBD5DBD 00011170 | 9421FFF8 ..."""
        data = (DATA / "med9_3C0907115F_sa2_pool.bin").read_bytes()
        assert data[0x28:0x30] == bytes.fromhex("5FBD5DBD00011170")
        assert sa2.med9_read_key_offset_from_rom(data) == 0x11170
        assert sa2.med9_read_key_offset_from_rom(b"\xFF" * 64) is None

    def test_read_plan(self):
        plan = med9.read_plan(med9.FLASH_BASE, med9.FLASH_SIZE)
        assert plan[0].address == 0x400000 and plan[-1].address + plan[-1].size == 0x600000
        assert len(plan) == med9.FLASH_SIZE // med9.READ_CHUNK
        assert med9.read_plan(0x400000, 0x81, 0x80)[1].size == 1
        with pytest.raises(MED9Error, match="24-bit"):
            med9.read_plan(0xFFFFF0, 0x20)
        assert med9.req_read_memory_by_address(0x400000, 0x80) == bytes.fromhex("2340000080")


class TestSA2MED9:
    def test_med91_is_provisional(self):
        assert sa2.is_provisional("MED91")
        assert "PROVISIONAL" in sa2.sa2_med91.__doc__

    def test_read_key_vectors(self):
        assert sa2.med9_read_key(bytes(4)) == bytes.fromhex("00011170")
        assert sa2.med9_read_key(bytes.fromhex("FFFFFFFF")) == bytes.fromhex("0001116F")
        assert sa2.med9_read_key(bytes.fromhex("00000001"), offset=0x12008) == bytes.fromhex("00012009")
        with pytest.raises(sa2.SA2Error):
            sa2.med9_read_key(b"\x00")


class TestIdentify:
    async def test_identify_over_tp20(self):
        fake = script_ecu(FakeTP20ECU())
        msgs = []
        iface, p = platform(fake, msgs)
        async with iface:
            ident = await p.identify()
        assert ident.part_number == "3C0907115F"
        assert ident.software_version == "0030"
        assert ident.system_name == "2.0l R4/4V TFSI"
        assert ident.supplier_software_number == "0261S02111"
        assert ident.hardware_number == ""           # NRC tolerated
        assert ident.flash_status.attempts == 2
        assert [r[1] for r in fake.kwp_requests if r[0] == 0x1A] == list(med9.IDENT_OPTIONS)
        assert any("PROVISIONAL" in m for m in msgs)
        assert fake.disconnects == 1


class TestRead:
    async def test_dry_run_sends_nothing(self):
        fake = script_ecu(FakeTP20ECU())
        msgs = []
        _, p = platform(fake, msgs)
        out = await p.read_ecu(dry_run=True)
        assert out == b""
        assert fake.frames_from_tester == []
        assert any("0x400000..0x5FFFFF" in m and "0x23" in m for m in msgs)

    async def test_live_read_refused_without_override(self):
        fake = script_ecu(FakeTP20ECU())
        iface, p = platform(fake)
        async with iface:
            with pytest.raises(MED9Error, match="PROVISIONAL"):
                await p.read_ecu(0x400000, 0x100)
        assert fake.kwp_requests == []

    async def test_read_path_with_override(self):
        fake = script_ecu(FakeTP20ECU())
        iface, p = platform(fake, allow_provisional_read=True)
        async with iface:
            data = await p.read_ecu(0x400000, 0x100)
        assert data == bytes((0x400000 + i) & 0xFF for i in range(0x100))
        reads = [r for r in fake.kwp_requests if r[0] == 0x23]
        assert reads == [bytes.fromhex("2340000080"), bytes.fromhex("2340008080")]
        sids = [r[0] for r in fake.kwp_requests]
        assert sids.index(0x27) < sids.index(0x23)       # security before read
        assert bytes([0x27, 0x02, *sa2.med9_read_key(SEED)]) in fake.kwp_requests

    async def test_key_refused_stops_before_read(self):
        fake = script_ecu(FakeTP20ECU(), key_ok=False)
        iface, p = platform(fake, allow_provisional_read=True)
        async with iface:
            with pytest.raises(MED9Error, match="key refused"):
                await p.read_ecu(0x400000, 0x100)
        assert not [r for r in fake.kwp_requests if r[0] == 0x23]

    async def test_read_service_unsupported_is_explained(self):
        fake = script_ecu(FakeTP20ECU(), read_nrc=0x11)
        iface, p = platform(fake, allow_provisional_read=True)
        async with iface:
            with pytest.raises(MED9Error, match="trace"):
                await p.read_ecu(0x400000, 0x80)

    async def test_flash_refused(self):
        _, p = platform(FakeTP20ECU())
        with pytest.raises(MED9Error, match="bench run"):
            await p.flash([])


class TestCLI:
    def test_flash_refused_even_dry_run(self, tmp_path):
        f = tmp_path / "x.bin"
        f.write_bytes(b"\xFF" * 16)
        r = CliRunner().invoke(cli.main, ["flash", "--ecu", "med9", "--interface", "j2534", "--dry-run", str(f)])
        assert r.exit_code != 0
        assert "bench run" in r.output and "captured known-good flash" in r.output

    def test_read_requires_dry_run(self, tmp_path):
        r = CliRunner().invoke(cli.main, ["read", "--ecu", "med9", "--interface", "j2534",
                                          "--output", str(tmp_path / "o.bin")])
        assert r.exit_code != 0
        assert "PROVISIONAL" in r.output and "--dry-run" in r.output

    def test_read_dry_run_prints_plan(self, tmp_path):
        r = CliRunner().invoke(cli.main, ["read", "--ecu", "med9", "--interface", "j2534", "--dry-run",
                                          "--output", str(tmp_path / "o.bin")])
        assert r.exit_code == 0, r.output
        assert "0x400000" in r.output and "0x23" in r.output and "PROVISIONAL" in r.output
        assert not (tmp_path / "o.bin").exists()

    def test_funkbridge_refused_for_med9(self):
        r = CliRunner().invoke(cli.main, ["identify", "--ecu", "med9", "--interface", "funkbridge"])
        assert r.exit_code != 0
        assert "raw CAN" in r.output and "TP 2.0" in r.output

    def test_identify_uses_platform(self, monkeypatch):
        fake = script_ecu(FakeTP20ECU())
        iface = TP20Interface(fake, channel=make_channel(fake))
        monkeypatch.setattr(cli, "_make_interface", lambda *a, **k: iface)
        r = CliRunner().invoke(cli.main, ["identify", "--ecu", "med9", "--interface", "j2534"])
        assert r.exit_code == 0, r.output
        assert "3C0907115F" in r.output and "0x740" in r.output and "PROVISIONAL" in r.output
        assert not fake.opened

    def test_platform_and_protocol_selection(self):
        assert cli._protocol_for("med9") == "can"
        p = cli._make_platform("med9.1", None)
        assert isinstance(p, MED9Platform)

    def test_j2534_raw_can_mode(self):
        from vagflasher.interfaces import j2534 as j
        c = j.J2534Interface(dll_path="x.dll", protocol="can")
        assert c.is_raw_can and c.protocol_id == 5 and c.baud == 500000 and not c.is_kline
        assert j.J2534Interface(dll_path="x.dll", protocol="iso15765").protocol_id == 6
        assert c._can_frame(0x200, bytes.fromhex("01C00010000301")) == bytes.fromhex("0000020001C00010000301")
        assert c._can_unframe(bytes.fromhex("0000020100D000034007 01".replace(" ", ""))) == (
            0x201, bytes.fromhex("00D000034007 01".replace(" ", "")))
