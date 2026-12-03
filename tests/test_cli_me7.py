"""CLI: ME7 wiring, dry run, file-size refusal, interface/platform selection."""
from click.testing import CliRunner

from tests.synthetic_rom import make_rom_with_checksum
from vagflasher import cli


def write_rom(tmp_path, size, pn=b"8D0907551M"):
    rom = bytearray(b"\xFF" * size)
    rom[0x1000:0x1000 + len(pn)] = pn
    if size >= 0x40000:
        make_rom_with_checksum(data=rom)          # valid ME7 checksums: passes the gate
    p = tmp_path / "rom.bin"
    p.write_bytes(rom)
    return str(p)


def test_dry_run_1mb(tmp_path):
    r = CliRunner().invoke(cli.main, ["flash", "--ecu", "me7", "--interface", "j2534", "--dry-run",
                                      write_rom(tmp_path, 0x100000)])
    assert r.exit_code == 0, r.output
    assert "8D0907551M" in r.output
    assert "19 sectors" in r.output
    assert "0x800000" in r.output
    assert "Validation OK" in r.output


def test_dry_run_me711_alias(tmp_path):
    r = CliRunner().invoke(cli.main, ["flash", "--ecu", "me711", "--interface", "j2534", "--dry-run",
                                      "--layout", "29F800BT", write_rom(tmp_path, 0x100000)])
    assert r.exit_code == 0, r.output
    assert "29F800BT" in r.output


def test_refuses_512k_even_dry_run(tmp_path):
    r = CliRunner().invoke(cli.main, ["flash", "--ecu", "me7", "--interface", "j2534", "--dry-run",
                                      write_rom(tmp_path, 0x80000)])
    assert r.exit_code != 0
    assert "calibration extract" in r.output


def test_me7_default_command_reaches_interface_not_notimplemented(tmp_path, monkeypatch):
    """MESevenTool's default: vagflasher flash --ecu me7 --interface j2534 file.bin.
    With no DLL installed it must fail at the interface, not with NotImplementedError."""
    from vagflasher.interfaces import j2534
    monkeypatch.setattr(j2534.J2534Interface, "list_installed", staticmethod(lambda: []))
    monkeypatch.setattr(j2534.sys, "platform", "win32")
    r = CliRunner().invoke(cli.main, ["flash", "--ecu", "me7", "--interface", "j2534",
                                      write_rom(tmp_path, 0x100000)])
    assert r.exit_code != 0
    assert "NotImplementedError" not in r.output and "milestone" not in r.output
    assert "PassThru" in r.output or "J2534" in r.output


def test_funkbridge_refused_for_me7(tmp_path):
    r = CliRunner().invoke(cli.main, ["flash", "--ecu", "me7", "--interface", "funkbridge",
                                      write_rom(tmp_path, 0x100000)])
    assert r.exit_code != 0
    assert "K-line" in r.output


def test_identify_requires_me7():
    r = CliRunner().invoke(cli.main, ["identify", "--ecu", "me17", "--interface", "j2534"])
    assert r.exit_code != 0
    assert "me7" in r.output


def test_identify_uses_platform(monkeypatch):
    """identify opens the interface, then calls ME7Platform.identify()."""
    from tests.fake_kline import FakeKLineInterface, positive
    fake = FakeKLineInterface()
    for opt in (0x87, 0x88, 0x89, 0x94, 0x9B):
        fake.on(bytes([0x1A, opt]), positive(0x1A, opt, *b"8D0907551M"))
    fake.on(bytes([0x1A, 0x9C]), positive(0x1A, 0x9C, 0, 0, 0, 0))
    monkeypatch.setattr(cli, "_make_interface", lambda *a, **k: fake)
    r = CliRunner().invoke(cli.main, ["identify", "--ecu", "me7", "--interface", "j2534"])
    assert r.exit_code == 0, r.output
    assert "8D0907551M" in r.output
    assert fake.opened is False  # closed again


def test_platform_factory_me7_variants():
    from tests.fake_kline import FakeKLineInterface
    from vagflasher.platforms.me7 import ME7Platform
    p = cli._make_platform("me711", FakeKLineInterface())
    assert isinstance(p, ME7Platform) and p.variant == "me711"
    p = cli._make_platform("ME7", FakeKLineInterface(), layout="29F800", force=True)
    assert p.variant == "me7" and p.layout == "29F800" and p.force


def test_protocol_choice():
    assert cli._protocol_for("me7") == "iso14230"
    assert cli._protocol_for("me17") == "iso15765"
