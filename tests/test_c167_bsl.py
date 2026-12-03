"""C167 bootstrap-loader reader: stage bytes and the host protocol.

STAGE1/STAGE2 are the bytes that ran on the bench 4B0906018CM (2026-12-03)
and read its mask ROM and full flash correctly.  The fake ECU below speaks
the BSL and stage-2 protocol at the byte level (K-line echo included).
"""
from __future__ import annotations

import pytest

from vagflasher.platforms import c167_bsl as bsl
from vagflasher.protocols import c166_asm as A

STAGE1 = bytes.fromhex(
    "e6 f0 60 fa e6 f1 4e fb 7e b7 9a b7 fe 70 7e b7 f2 f2 b2 fe b9 40 08 01 40 01 3d f7 ea 00 60 fa")
STAGE2 = bytes.fromhex(
    "9a b7 fe 70 7e b7 f2 f1 b2 fe 66 f1 ff 00 46 f1 52 00 2d 04 46 f1 57 00 2d 37 0d f2 9a b7 fe 70"
    "7e b7 f2 f3 b2 fe 66 f3 ff 00 9a b7 fe 70 7e b7 f2 f4 b2 fe 66 f4 ff 00 5c 84 9a b7 fe 70 7e b7"
    "f2 f6 b2 fe 66 f6 ff 00 70 46 9a b7 fe 70 7e b7 f2 f5 b2 fe 66 f5 ff 00 5c 85 9a b7 fe 70 7e b7"
    "f2 f6 b2 fe 66 f6 ff 00 70 56 dc 03 a9 44 08 41 7e b6 f6 f2 b0 fe 9a b6 fe 70 9a b7 fe 70 7e b7"
    "28 51 3d f3 ea 00 60 fa 9a b7 fe 70 7e b7 f2 f3 b2 fe 66 f3 ff 00 9a b7 fe 70 7e b7 f2 f4 b2 fe"
    "66 f4 ff 00 5c 84 9a b7 fe 70 7e b7 f2 f6 b2 fe 66 f6 ff 00 70 46 9a b7 fe 70 7e b7 f2 f5 b2 fe"
    "66 f5 ff 00 9a b7 fe 70 7e b7 f2 f6 b2 fe 66 f6 ff 00 5c 86 70 56 dc 03 b8 54 7e b6 f6 f1 b0 fe"
    "9a b6 fe 70 9a b7 fe 70 7e b7 ea 00 60 fa")


# ── assembler / stages ────────────────────────────────────────────────────
def test_stages_match_bench_bytes():
    assert bsl.build_stage2() == STAGE2
    assert bsl.build_stage1(len(STAGE2)) == STAGE1


@pytest.mark.parametrize("enc, want", [
    (A.mov_imm(0, 0xFA60), "e6 f0 60 fa"),
    (A.mov_rd(4, 0xFEB2), "f2 f4 b2 fe"),
    (A.mov_wr(0xFEB0, 2), "f6 f2 b0 fe"),
    (A.bclr(0xB7, 7), "7e b7"),
    (A.bset(0xB7, 7), "7f b7"),
    (A.mov_d4(3, 5), "e0 53"),
    (A.exts_r(3), "dc 03"),
])
def test_encodings(enc, want):
    assert enc == bytes.fromhex(want)


def test_relative_jumps():
    a = A.Asm(0x1000)
    a.label("top")
    a.jnb(0xB7, 7, "top")          # to itself: -2 words
    a.jmpr("NZ", "top")            # from 0x1006: -3 words
    a.jmpa("UC", "top")
    assert a.build() == bytes.fromhex("9a b7 fe 70 3d fd ea 00 00 10")


def test_range_and_operand_checks():
    a = A.Asm(0)
    a.label("x")
    a.emit(b"\x00" * 300)
    a.jmpr("UC", "x")
    with pytest.raises(ValueError):
        a.build()
    with pytest.raises(ValueError):
        A.add3(1, 8)
    with pytest.raises(ValueError):
        A.mov_imm(16, 0)


def test_baud_plan_from_measured_clock():
    # bench 4B0906018CM, f_CPU 24 MHz: these S0BG values were used on the wire
    assert bsl.baud_plan(57600) == (12, 57692)
    assert bsl.baud_plan(125000) == (5, 125000)
    assert bsl.baud_plan(250000) == (2, 250000)
    assert bsl.baud_plan(9600) == (77, 9615)


def test_baud_plan_refuses_inexact_rates():
    with pytest.raises(ValueError, match="1 %"):
        bsl.baud_plan(115200)          # nearest S0BG=6 gives 107143


# ── fake ECU ──────────────────────────────────────────────────────────────
class FakeBSL:
    """BSL + stage 2 behind a K-line: echoes host bytes, answers at its baud."""

    def __init__(self, chip_id=0xC5, s0bg=77, mem=None, deaf=False):
        self.baudrate = 9600
        self.chip_id, self.s0bg, self.deaf = chip_id, s0bg, deaf
        self.mem = mem if mem is not None else {}
        self.out = bytearray()
        self.state, self.buf, self.loaded = "reset", bytearray(), bytearray()
        self.stage2_len = None

    def _ecu_baud(self):
        return 24_000_000 / (32 * (self.s0bg + 1))

    def _in_step(self):
        return abs(self.baudrate - self._ecu_baud()) / self.baudrate < 0.03

    def _answer(self, data: bytes):
        if not self._in_step():
            data = bytes(len(data))     # wrong rate: framing garbage
        self.out += data

    def reset_input_buffer(self):
        self.out.clear()

    def read(self, n):
        d = bytes(self.out[:n])
        del self.out[:n]
        return d

    def write(self, data: bytes):
        for b in data:
            if self._in_step():
                self.out.append(b)                    # K-line echo of host TX
            self._byte(b)

    def _byte(self, b):
        if self.deaf:
            return
        if self.state == "reset":
            if b == 0:
                self._answer(bytes([self.chip_id]))
                self.state = "stage1"
            return
        if self.state == "stage1":
            self.loaded.append(b)
            if len(self.loaded) == 32:
                for i, v in enumerate(self.loaded):
                    self.mem[0xFA40 + i] = v
                self.stage2_len = (self.loaded[6] | self.loaded[7] << 8) - 0xFA60
                self.loaded.clear()
                self.state = "stage2"
            return
        if self.state == "stage2":
            self.mem[0xFA60 + len(self.loaded)] = b
            self.loaded.append(b)
            if len(self.loaded) == self.stage2_len:
                self.state = "cmd"
            return
        self.buf.append(b)
        if self.buf[0] == bsl.CMD_ERASE and len(self.buf) == 4:
            _, seg, hi, lo = self.buf
            self.buf.clear()
            return self._erase(seg << 16 | hi << 8 | lo)
        if self.buf[0] == bsl.CMD_PROGRAM and len(self.buf) >= 6:
            n = self.buf[4] << 8 | self.buf[5]
            if len(self.buf) < 6 + n:
                return
            _, seg, hi, lo = self.buf[:4]
            data = bytes(self.buf[6:6 + n])
            self.buf.clear()
            return self._program(seg << 16 | hi << 8 | lo, data)
        if self.buf[0] in (bsl.CMD_ERASE, bsl.CMD_PROGRAM) or len(self.buf) < 6:
            return
        cmd, seg, hi, lo, x, y = self.buf
        self.buf.clear()
        addr = seg << 16 | hi << 8 | lo
        if cmd == 0x52:
            n = x << 8 | y
            self._answer(bytes(self.mem.get(seg << 16 | ((addr + i) & 0xFFFF), 0xFF)
                               for i in range(n)))
        elif cmd == bsl.CMD_SUM:
            n = x << 8 | y
            data = bytes(self.mem.get(seg << 16 | ((addr + i) & 0xFFFF), 0xFF) for i in range(2 * n))
            v = bsl.range_sum(data)
            self.sums = getattr(self, "sums", 0) + 1
            self._answer(bytes([v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF, v >> 24]))
        elif cmd == 0x57:
            if addr == bsl.S0BG:
                self.s0bg = x | y << 8
            else:
                self.mem[addr], self.mem[addr + 1] = x, y
            if addr == bsl.P4:
                self._ee_cs()
            if addr == bsl.SSCTB:
                self._ssc(x)
            self._answer(b"W")

    # AM29F800BB: erase sets a whole sector to FF, program can only clear bits
    flash_fail = False

    def _sector(self, addr):
        off = addr - 0x800000
        for start, size in ((0, 0x4000), (0x4000, 0x2000), (0x6000, 0x2000), (0x8000, 0x8000)):
            if start <= off < start + size:
                return 0x800000 + start, size
        return 0x800000 + (off & ~0xFFFF), 0x10000

    def _erase(self, addr):
        if self.flash_fail:
            return self._answer(bytes([bsl.ACK_FAIL]))
        start, size = self._sector(addr)
        for a in range(start, start + size):
            self.mem.pop(a, None)                         # unset = FF
        self.erased = getattr(self, "erased", []) + [start]
        self._answer(bytes([bsl.CMD_ERASE]))

    def _program(self, addr, data):
        if self.flash_fail:
            return self._answer(bytes([bsl.ACK_FAIL]))
        for i, v in enumerate(data):
            a = addr + i
            self.mem[a] = self.mem.get(a, 0xFF) & v
        self.programmed = getattr(self, "programmed", []) + [(addr, len(data))]
        self._answer(bytes([bsl.CMD_PROGRAM]))

    # SSC + 95040: a READ (03h / 0Bh) streams from the address sent
    eeprom = bytes((i * 7 + 3) & 0xFF for i in range(512))

    ee_status = 0x00                  # BP bits for tests

    def _ee_cs(self):
        selected = (self.word(bsl.P4) >> 7) & 1 == 0 and (self.word(bsl.DP4) >> 7) & 1
        was = getattr(self, "_ee_sel", False)
        if selected and not was:
            self._ee_seq = []
        if was and not selected:                       # rising CS: complete the instruction
            seq = self._ee_seq
            if seq[:1] == [bsl.EE_WREN]:
                self._wel = True
            elif seq and seq[0] & 0xF7 == bsl.EE_WRITE and getattr(self, "_wel", False):
                if not isinstance(self.eeprom, bytearray):
                    self.eeprom = bytearray(self.eeprom)
                a = ((seq[0] >> 3) & 1) << 8 | seq[1]
                for i, v in enumerate(seq[2:]):
                    self.eeprom[(a & ~0xF) | ((a + i) & 0xF)] = v     # wraps inside the page
                self.ee_pages = getattr(self, "ee_pages", []) + [a // 16]
                self._wel = False
        self._ee_sel = bool(selected)

    def _ssc(self, out):
        enabled = self.word(bsl.SSCCON) == bsl.ME75_SSCCON | bsl.SSCCON_EN
        resp = 0xFF
        if enabled and getattr(self, "_ee_sel", False):
            seq = self._ee_seq
            if seq[:1] == [bsl.EE_RDSR]:
                resp = self.ee_status | (bsl.EE_WEL if getattr(self, "_wel", False) else 0)
            elif len(seq) >= 2 and seq[0] & 0xF7 == bsl.EE_READ:
                a = (((seq[0] >> 3) & 1) << 8 | seq[1]) + len(seq) - 2
                resp = self.eeprom[a & 0x1FF]
            seq.append(out)
        self.mem[bsl.SSCRB], self.mem[bsl.SSCRB + 1] = resp, 0

    def word(self, addr):
        return self.mem.get(addr, 0xFF) | self.mem.get(addr + 1, 0xFF) << 8


def connected(fake):
    ldr = bsl.C167BootLoader(fake)
    ldr.connect()
    return ldr


def test_connect_loads_both_stages():
    fake = FakeBSL()
    ldr = connected(fake)
    assert ldr.info == bsl.BSLInfo(0xC5)
    assert bytes(fake.mem[0xFA40 + i] for i in range(32)) == STAGE1
    assert bytes(fake.mem[0xFA60 + i] for i in range(len(STAGE2))) == STAGE2


def test_connect_without_boot_mode():
    with pytest.raises(bsl.BSLError, match="boot pin"):
        bsl.C167BootLoader(FakeBSL(deaf=True)).connect()


def test_connect_unknown_id():
    with pytest.raises(bsl.BSLError, match="identification byte 55"):
        bsl.C167BootLoader(FakeBSL(chip_id=0x55)).connect()


def test_read_splits_at_segment_boundary():
    fake = FakeBSL()
    for i in range(0x20):
        fake.mem[0x80FFF0 + i] = i                    # 0x80FFF0..0x81000F
    ldr = connected(fake)
    assert ldr.read(0x80FFF0, 0x20, chunk=0x800) == bytes(range(0x20))


def test_configure_bus_writes_and_checks():
    fake = FakeBSL()
    ldr = connected(fake)
    ldr.configure_bus()
    for _name, reg, val in bsl.ME75_BUS_CONFIG:
        assert fake.word(reg) == val


def test_set_baud_switches_both_ends():
    fake = FakeBSL()
    ldr = connected(fake)
    assert ldr.set_baud(125000) == 125000
    assert fake.s0bg == 5 and fake.baudrate == 125000
    fake.mem[0x800000] = 0xFA
    assert ldr.read(0x800000, 1) == b"\xfa"


def test_set_baud_reports_lost_link(monkeypatch):
    fake = FakeBSL()
    ldr = connected(fake)
    monkeypatch.setattr(bsl, "baud_plan", lambda t, f=0: (18, t))   # ECU lands at ~39 k
    with pytest.raises(bsl.BSLError, match="power-cycle"):
        ldr.set_baud(125000)


def test_cli_reads_maskrom_range(monkeypatch, tmp_path):
    import serial
    from click.testing import CliRunner

    from vagflasher.cli import main

    fake = FakeBSL()
    for i in range(16):
        fake.mem[i] = 0xA0 + i
    fake.close = lambda: None
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: fake)
    out = tmp_path / "rom.bin"
    r = CliRunner().invoke(main, ["bsl", "read", "--port", "X", "--what", "range",
                                  "--address", "0", "--size", "10", "--output", str(out)])
    assert r.exit_code == 0, r.output
    assert out.read_bytes() == bytes(range(0xA0, 0xB0))
    assert fake.word(0xFF0C) == 0xFFFF            # internal range: bus left alone


def test_eeprom_read_uses_firmware_setup():
    fake = FakeBSL()
    ldr = connected(fake)
    ldr.eeprom_init()
    assert fake.word(bsl.SSCCON) == 0xC637 and fake.word(bsl.SSCBR) == 0x000B
    assert fake.word(bsl.DP4) & 0x80 and fake.word(bsl.P4) & 0x80      # CS output, high
    assert ldr.read_eeprom() == FakeBSL.eeprom
    assert fake.word(bsl.P4) & 0x80                                    # deselected after


def test_eeprom_without_ssc_setup_reads_ff():
    fake = FakeBSL()
    ldr = connected(fake)
    assert ldr.read_eeprom(16) == bytes([0xFF]) * 16


def test_programming_record_decode():
    ee = bytearray(512)
    page = bytes.fromhex("01 02 56 41 47 46 4c 41 00 63 47 01 00 00 83 fd")   # bench 4B0906018CM
    ee[0x1E0:0x1F0] = page
    ee[0x1F0:0x200] = page[:8] + b"\x80" + page[9:]
    assert bsl.programming_record(bytes(ee)) == [(30, "VAGFLA", False), (31, "VAGFLA", True)]


# ── flash stage: erase / program ──────────────────────────────────────────
def test_flash_stage_built_only_on_request():
    fake = FakeBSL()
    ldr = bsl.C167BootLoader(fake)
    ldr.connect()
    assert ldr.stage2 == STAGE2 and not ldr.flash_stage
    with pytest.raises(bsl.BSLError, match="flash=True"):
        ldr.erase_sector(0x8F0000)


def test_flash_stage_fits_internal_ram():
    st = bsl.build_stage2(flash=True)
    assert st[:4] == STAGE2[:4]                          # same entry code
    assert bsl.STAGE2_ORG + len(st) <= 0xFE00            # C167CR IRAM ends at FDFFh
    assert bsl.PROG_BUF + bsl.PROG_CHUNK <= bsl.STAGE1_ORG


def test_flash_stage_uses_bosch_unlock_cycles():
    st = bsl.build_stage2(flash=True)
    for imm in (0xAAAA, 0x5554, 0x0080):                  # MOV Rn,#imm in the stage
        assert any(st[i] == 0xE6 and st[i + 2:i + 4] == imm.to_bytes(2, "little")
                   for i in range(0, len(st) - 3, 2)), hex(imm)


def test_write_sector_round_trip():
    fake = FakeBSL()
    fake.mem.update({0x8F0000 + i: 0x00 for i in range(16)})     # old content
    ldr = bsl.C167BootLoader(fake)
    ldr.connect(flash=True)
    data = bytes((i * 13) & 0xFF for i in range(0x10000))
    ldr.write_sector(0x8F0000, data)
    assert fake.erased == [0x8F0000]
    assert ldr.read(0x8F0000, 0x10000) == data
    assert all(n <= bsl.PROG_CHUNK for _a, n in fake.programmed)


def test_program_skips_erased_chunks():
    fake = FakeBSL()
    ldr = bsl.C167BootLoader(fake)
    ldr.connect(flash=True)
    ldr.program(0x8F0000, bytes([0xFF]) * 0x400 + bytes([0x12, 0x34]) + bytes([0xFF]) * 0x3FE)
    assert fake.programmed == [(0x8F0400, bsl.PROG_CHUNK)]


def test_flash_failure_reported():
    fake = FakeBSL()
    ldr = bsl.C167BootLoader(fake)
    ldr.connect(flash=True)
    fake.flash_fail = True
    with pytest.raises(bsl.BSLError, match="DQ5"):
        ldr.erase_sector(0x8F0000)
    with pytest.raises(bsl.BSLError, match="DQ5"):
        ldr.program(0x8F0000, bytes(2))


def test_program_alignment():
    fake = FakeBSL()
    ldr = bsl.C167BootLoader(fake)
    ldr.connect(flash=True)
    with pytest.raises(ValueError):
        ldr.program(0x8F0001, bytes(2))


def _image(pn: bytes, marker: int) -> bytes:
    from tests.synthetic_rom import make_rom_with_checksum
    d = bytearray(b"\xff" * 0x100000)
    d[0x1000:0x1000 + len(pn)] = pn
    d[0x20000:0x20010] = bytes([marker]) * 16           # one 64 KB sector differs per marker
    return bytes(make_rom_with_checksum(data=d).data)


def _bsl_write(monkeypatch, tmp_path, ecu_image, file_image, *extra, reads=None):
    import serial
    from click.testing import CliRunner

    from vagflasher.cli import main

    fake = FakeBSL()
    fake.mem.update({0x800000 + i: v for i, v in enumerate(ecu_image) if v != 0xFF})
    fake.close = lambda: None
    if reads is not None:
        orig = fake._answer

        def counting(data):
            reads.append(len(data))
            orig(data)
        fake._answer = counting
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: fake)
    f = tmp_path / "new.bin"
    f.write_bytes(file_image)
    r = CliRunner().invoke(main, ["bsl", "write", "--port", "X", "--baud", "9600",
                                  "--backup", str(tmp_path / "bak.bin"), *extra, str(f)])
    return fake, r


def test_cli_bsl_write_only_changed_sectors(monkeypatch, tmp_path):
    old, new = _image(b"4B0906018CM", 0x11), _image(b"4B0906018CM", 0x22)
    fake, r = _bsl_write(monkeypatch, tmp_path, old, new)
    assert r.exit_code == 0, r.output
    assert (tmp_path / "bak.bin").read_bytes() == old
    assert 0x820000 in fake.erased and 0x800000 not in fake.erased
    assert bytes(fake.mem.get(0x800000 + i, 0xFF) for i in range(0x100000)) == new


def test_cli_bsl_write_part_number_mismatch(monkeypatch, tmp_path):
    fake, r = _bsl_write(monkeypatch, tmp_path, _image(b"4B0906018CM", 1), _image(b"8D0907551M", 2))
    assert r.exit_code != 0 and "part numbers differ" in r.output
    assert not getattr(fake, "erased", [])
    assert (tmp_path / "bak.bin").exists()


# ── EEPROM write ──────────────────────────────────────────────────────────
def _with_checksums(img: bytearray) -> bytes:
    for p in range(32):
        v = (-(sum(img[p * 16:p * 16 + 14]) + p)) & 0xFFFF
        img[p * 16 + 14], img[p * 16 + 15] = v & 0xFF, v >> 8
    return bytes(img)


def test_write_eeprom_only_changed_pages():
    fake = FakeBSL()
    fake.eeprom = bytearray(_with_checksums(bytearray(512)))
    ldr = connected(fake)
    ldr.eeprom_init()
    new = bytearray(fake.eeprom)
    new[0x12] = 0x02
    new[0x1E5] = 0x41
    new = _with_checksums(new)
    assert ldr.write_eeprom(new) == 2
    assert fake.ee_pages == [1, 30] and bytes(fake.eeprom) == new


def test_write_eeprom_refuses_block_protection():
    fake = FakeBSL()
    fake.ee_status = 0x04
    ldr = connected(fake)
    ldr.eeprom_init()
    with pytest.raises(bsl.BSLError, match="block protection"):
        ldr.write_eeprom(bytes(512))


def test_page_checksum_rule_on_bench_page():
    page30 = bytes.fromhex("01 02 56 41 47 46 4c 41 00 63 47 01 00 00 83 fd")   # 4B0906018CM
    img = bytearray(512)
    img[0x1E0:0x1F0] = page30
    assert bsl.eeprom_page_checksum_ok(bytes(img), 30)
    # page 31 on the same ECU (byte 11 = 00) is stored with the descriptor-bit-6 form (+1)
    img[0x1F0:0x200] = bytes.fromhex("01 02 56 41 47 46 4c 41 00 63 47 00 00 00 84 fd")
    assert bsl.eeprom_page_checksum_ok(bytes(img), 31)
    img[0x1FE] = 0x85
    assert not bsl.eeprom_page_checksum_ok(bytes(img), 31)


def _write_eeprom_cli(monkeypatch, tmp_path, ecu, new, *extra):
    import serial
    from click.testing import CliRunner

    from vagflasher.cli import main

    fake = FakeBSL()
    fake.eeprom = bytearray(ecu)
    fake.close = lambda: None
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: fake)
    f = tmp_path / "new.epr"
    f.write_bytes(new)
    r = CliRunner().invoke(main, ["bsl", "write-eeprom", "--port", "X", "--baud", "9600",
                                  "--backup", str(tmp_path / "bak.epr"), *extra, str(f)])
    return fake, r


def test_cli_write_eeprom(monkeypatch, tmp_path):
    ecu = _with_checksums(bytearray(512))
    new = bytearray(ecu)
    new[0x22] = 0x02
    new = _with_checksums(new)
    fake, r = _write_eeprom_cli(monkeypatch, tmp_path, ecu, new)
    assert r.exit_code == 0, r.output
    assert (tmp_path / "bak.epr").read_bytes() == ecu and bytes(fake.eeprom) == new


def test_cli_write_eeprom_refuses_broken_page_checksum(monkeypatch, tmp_path):
    ecu = _with_checksums(bytearray(512))
    new = bytearray(ecu)
    new[0x22] = 0x02                                       # edited without fixing the checksum
    fake, r = _write_eeprom_cli(monkeypatch, tmp_path, ecu, bytes(new))
    assert r.exit_code != 0 and "page(s) [2]" in r.output
    assert bytes(fake.eeprom) == ecu


# ── fast write: sector sums on the ECU ────────────────────────────────────
def test_range_sum_is_order_sensitive():
    assert bsl.range_sum(bytes([1, 0, 2, 0])) == (1 + 3) << 16 | 3
    assert bsl.range_sum(bytes([1, 0, 2, 0])) != bsl.range_sum(bytes([2, 0, 1, 0]))
    assert bsl.range_sum(bytes(0x10000)) == 0


def test_flash_stage_with_sum_fits():
    st = bsl.build_stage2(flash=True)
    assert bsl.STAGE2_ORG + len(st) <= 0xFE00


def test_sum_range_matches_host():
    fake = FakeBSL()
    data = bytes((i * 31 + 7) & 0xFF for i in range(0x10000))
    fake.mem.update({0x8A0000 + i: v for i, v in enumerate(data)})
    ldr = bsl.C167BootLoader(fake)
    ldr.connect(flash=True)
    assert ldr.sum_range(0x8A0000, 0x10000) == bsl.range_sum(data)
    with pytest.raises(ValueError):
        ldr.sum_range(0x8AFFF0, 0x20)                         # crosses a segment


def test_cli_bsl_write_fast_reads_only_changed(monkeypatch, tmp_path):
    old, new = _image(b"4B0906018CM", 0x11), _image(b"4B0906018CM", 0x22)
    reads = []
    fake, r = _bsl_write(monkeypatch, tmp_path, old, new, reads=reads)
    assert r.exit_code == 0, r.output
    assert (tmp_path / "bak.bin").read_bytes() == old         # complete backup all the same
    assert bytes(fake.mem.get(0x800000 + i, 0xFF) for i in range(0x100000)) == new
    assert fake.sums == 19
    assert sum(n for n in reads if n > 4) < 0x60000           # far less than 1 MB read


def test_cli_bsl_write_full_read_option(monkeypatch, tmp_path):
    old, new = _image(b"4B0906018CM", 0x11), _image(b"4B0906018CM", 0x22)
    fake, r = _bsl_write(monkeypatch, tmp_path, old, new, "--full-read")
    assert r.exit_code == 0, r.output
    assert not getattr(fake, "sums", 0)
    assert (tmp_path / "bak.bin").read_bytes() == old
