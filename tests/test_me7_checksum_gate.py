"""ME7 checksum gate in front of flash (me7.checksum_gate and the CLI)."""
from pathlib import Path

import pytest
from click.testing import CliRunner

from tests.synthetic_rom import main_sum_offset, make_rom_with_checksum
from vagflasher import cli
from vagflasher.platforms import me7, me7_checksum

STOCK_018CM = Path("D:/ME7_corpus/4B0906018CM 0006.Bin")      # local only, never committed


def good_rom() -> bytes:
    return bytes(make_rom_with_checksum(size=0x100000).data)


def bad_rom() -> bytes:
    d = bytearray(good_rom())
    d[0x30000] ^= 0x55                                         # a calibration byte changes
    return bytes(d)


def test_good_image_passes_unchanged():
    data = good_rom()
    out, report = me7.checksum_gate(data)
    assert out == data and any("Main checksum: OK" in line for line in report)


def test_bad_image_refused():
    with pytest.raises(me7.ME7FlashError, match="--fix-checksums"):
        me7.checksum_gate(bad_rom())


def test_fix_corrects_only_checksum_storage():
    data = bad_rom()
    fixed, report = me7.checksum_gate(data, "fix")
    assert me7_checksum.check_image(fixed).all_ok
    assert report[0] == "Checksums corrected:"
    diff = [i for i in range(len(data)) if data[i] != fixed[i]]
    assert diff and all(i >= 0x100000 - 0x1000 for i in diff)        # tables / main pair only
    assert main_sum_offset(0x100000) in range(min(diff), max(diff) + 8)


def test_ignore_skips_the_check():
    data = bad_rom()
    assert me7.checksum_gate(data, "ignore")[0] == data


def test_image_without_checksum_layout_refused():
    with pytest.raises(me7.ME7FlashError, match="do not verify"):
        me7.checksum_gate(bytes(0x100000))


def test_report_is_ascii():
    _, report = me7.checksum_gate(good_rom())
    assert all(line.isascii() for line in report)


@pytest.mark.skipif(not STOCK_018CM.exists(), reason="local 4B0906018CM dump not present")
def test_real_018cm_passes():
    out, report = me7.checksum_gate(STOCK_018CM.read_bytes())
    assert out == STOCK_018CM.read_bytes()
    assert "Multipoint sums: OK  66/66 OK  table @0x1FBDE" in report


def _flash_dry(tmp_path, data, *extra):
    p = tmp_path / "tune.bin"
    p.write_bytes(data)
    return p, CliRunner().invoke(cli.main, ["flash", "--ecu", "me7", "--interface", "kkl",
                                            "--dry-run", *extra, str(p)])


def test_cli_refuses_bad_checksums(tmp_path):
    _, r = _flash_dry(tmp_path, bad_rom())
    assert r.exit_code != 0 and "do not verify" in r.output


def test_cli_fix_saves_corrected_copy(tmp_path):
    p, r = _flash_dry(tmp_path, bad_rom(), "--fix-checksums")
    assert r.exit_code == 0, r.output
    fixed = tmp_path / "tune.csfixed.bin"
    assert fixed.exists() and me7_checksum.check_image(fixed.read_bytes()).all_ok
    assert p.read_bytes() == bad_rom()                         # the input is never touched


def test_cli_flags_exclusive(tmp_path):
    _, r = _flash_dry(tmp_path, bad_rom(), "--fix-checksums", "--ignore-checksums")
    assert r.exit_code != 0 and "exclude each other" in r.output
