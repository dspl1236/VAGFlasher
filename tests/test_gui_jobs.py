"""GUI jobs (no Qt): progress events, cancel safe points, results, against the fake ECUs."""
import pytest

from tests.fake_kline import FakeKLineInterface, Rule, negative, positive
from tests.synthetic_rom import make_rom_with_checksum
from tests.test_c167_bsl import FakeBSL, _image
from tests.test_me7 import PN, script_ecu
from vagflasher.gui import jobs
from vagflasher.platforms import c167_bsl as B
from vagflasher.platforms import me7, me7_bsl

BOOT = (0x800000, 0x804000, 0x806000, 0x808000)


def good_rom(pn: bytes = PN) -> bytes:
    d = bytearray(b"\xff" * me7.FLASH_SIZE)
    d[0x1000:0x1000 + len(pn)] = pn
    return bytes(make_rom_with_checksum(data=d).data)


def ctx_recording():
    logs, events = [], []
    ctx = jobs.JobContext(log=logs.append, on_event=events.append)
    return ctx, logs, events


def me7_jobs(fake, **conn):
    return jobs.ME7Jobs(jobs.Connection(**conn), iface_factory=lambda c: fake)


# ── identify ──────────────────────────────────────────────────────────────────

def test_identify_reports_fields_status_and_hints():
    fake = script_ecu(FakeKLineInterface())
    fake.rules.insert(0, Rule(bytes([0x1A, 0x9C]), [positive(0x1A, 0x9C, 0x00, 0x03, 0x02, 0x02)]))
    ctx, logs, _ = ctx_recording()
    r = me7_jobs(fake).identify(ctx)
    assert r.identity.part_number == PN.decode()
    assert r.link.startswith("ECU 0x01")
    assert "Flash attempts     : 3 (2 successful)" in r.status_lines
    assert any("bit 0x02" in s and "immobilizer not authenticated" in s for s in r.status_lines)
    assert len(r.hints) == 1 and "Immobilizer not authenticated" in r.hints[0]
    assert any("Part number" in m for m in logs)         # raw library lines reach the log


def test_flash_status_lines_never_guess_other_bits():
    lines = me7.flash_status_lines(me7.kwp.FlashStatus(0, 1, 1, 0x05))
    assert "  bit 0x01          : set (meaning not documented)" in lines
    assert "  bit 0x04          : set (meaning not documented)" in lines
    assert not any("immobilizer" in s for s in lines)
    assert me7.flash_status_lines(me7.kwp.FlashStatus(0, 0, 0, 0))[2].endswith("(none set)")


def test_identify_hint_for_ram_kernel():
    ident = me7.ECUIdentity(raw={0x87: b"THIS-IS-THE-RAM-PROGRAM"})
    assert "RAM programming kernel" in me7.identity_hints(ident)[0]


# ── file check ────────────────────────────────────────────────────────────────

def test_prepare_flash_ok(tmp_path):
    f = tmp_path / "tune.bin"
    f.write_bytes(good_rom())
    ctx, logs, _ = ctx_recording()
    plan = me7_jobs(None).prepare_flash(ctx, f)
    assert plan.image == f.read_bytes() and plan.corrected is None
    assert plan.part_numbers == [PN.decode()]
    assert len(plan.blocks) == 19 and plan.layout == me7.DEFAULT_LAYOUT
    assert plan.report and logs == plan.report


def test_prepare_flash_refuses_bad_checksum_and_fix_saves_copy(tmp_path):
    bad = bytearray(good_rom())
    bad[0x30000] ^= 0xFF
    f = tmp_path / "tune.bin"
    f.write_bytes(bytes(bad))
    ctx, _, _ = ctx_recording()
    with pytest.raises(me7.ME7FlashError, match="checksums do not verify"):
        me7_jobs(None).prepare_flash(ctx, f, "check")
    plan = me7_jobs(None).prepare_flash(ctx, f, "fix")
    assert plan.corrected == tmp_path / "tune.csfixed.bin"
    assert plan.corrected.read_bytes() == plan.image != bytes(bad)


def test_prepare_flash_refuses_512k(tmp_path):
    f = tmp_path / "cal.bin"
    f.write_bytes(b"\xff" * 0x80000)
    with pytest.raises(me7.ME7FlashError, match="calibration extract"):
        me7_jobs(None).prepare_flash(ctx_recording()[0], f)


def test_tolerated_lines_are_picked_out_of_the_report(tmp_path, monkeypatch):
    f = tmp_path / "tune.bin"
    f.write_bytes(good_rom())
    line = "multipoint block 1 (0x800000-0x803FFF) stored 0x1, calc 0x2: tolerated, another block ..."
    monkeypatch.setattr(me7, "checksum_gate", lambda d, m: (d, ["Main checksum OK", line]))
    plan = me7_jobs(None).prepare_flash(ctx_recording()[0], f)
    assert plan.tolerated == [line]


# ── flash: sector progress and cancel ─────────────────────────────────────────

def plan_for(tmp_path, rom=None):
    f = tmp_path / "tune.bin"
    f.write_bytes(rom or good_rom())
    return me7_jobs(None).prepare_flash(ctx_recording()[0], f)


def test_flash_reports_every_sector(tmp_path):
    plan = plan_for(tmp_path)
    fake = script_ecu(FakeKLineInterface(), matching=BOOT)
    ctx, logs, events = ctx_recording()
    r = me7_jobs(fake).flash(ctx, plan)
    assert (r.sectors, r.written, r.matched) == (19, 15, 4)
    states = {}
    for e in events:
        if e.op == "sector":
            states.setdefault(e.index, []).append(e.state)
    assert states[1] == ["checking", "matched"]
    assert states[5] == ["checking", "erasing", "writing", "verified"]
    assert [e.op for e in events].count("committed") == 1
    writes = [e for e in events if e.op == "write"]
    assert writes[-1].done == writes[-1].total == me7.FLASH_SIZE
    assert not ctx.cancellable


def test_cancel_during_look_ahead_erases_nothing(tmp_path):
    plan = plan_for(tmp_path)
    fake = script_ecu(FakeKLineInterface(), matching=BOOT)
    holder = {}

    def on_event(e):
        if e.op == "sector" and e.index == 3:
            assert holder["ctx"].request_cancel()
    ctx = jobs.JobContext(on_event=on_event)
    holder["ctx"] = ctx
    with pytest.raises(me7.ME7Cancelled):
        me7_jobs(fake).flash(ctx, plan)
    assert not any(r[:2] == bytes([0x31, 0xC4]) for r in fake.log) and not fake.requests(0x34)
    # the closing checksums still ran, so the programming flag is not left set
    c5 = [int.from_bytes(r[2:5], "big") for r in fake.log if r[:2] == bytes([0x31, 0xC5])]
    assert c5[-3:] == [s for s, _ in me7.CLOSE_CHECKSUM_RANGES]


def test_cancel_refused_once_committed(tmp_path):
    plan = plan_for(tmp_path)
    fake = script_ecu(FakeKLineInterface(), matching=BOOT)
    answers = []
    holder = {}

    def on_event(e):
        if e.op == "committed" or (e.op == "sector" and e.state == "writing"):
            answers.append(holder["ctx"].request_cancel())
    ctx = jobs.JobContext(on_event=on_event)
    holder["ctx"] = ctx
    r = me7_jobs(fake).flash(ctx, plan)
    assert answers and not any(answers)
    assert r.written == 15 and not ctx.cancel_requested()


def test_cancel_before_connecting_does_not_touch_ecu(tmp_path):
    plan = plan_for(tmp_path)
    fake = script_ecu(FakeKLineInterface())
    ctx = jobs.JobContext()
    assert ctx.request_cancel()
    with pytest.raises(me7.ME7Cancelled):
        me7_jobs(fake).flash(ctx, plan)
    assert not fake.requests(0x10) and not fake.requests(0x27)


def test_cli_progress_untouched_without_events():
    p = me7.ME7Platform(FakeKLineInterface(), on_progress=lambda m: None)
    with p._byte_progress("read", 10) as advance:      # rich bar, no events, no error
        advance(10)


# ── read ──────────────────────────────────────────────────────────────────────

def test_read_job_saves_file_and_reports_refused_range(tmp_path):
    fake = script_ecu(FakeKLineInterface())
    fake.on(bytes([0x10, 0x86]), positive(0x10, 0x86))
    fake.rules = [r for r in fake.rules if r.request != bytes([0x36])]

    def upload(req):
        a = int.from_bytes(req[1:4], "big")
        return negative(0x35, 0x53) if a >= 0x810000 else positive(0x35, 0xFE)
    fake.on(bytes([0x35]), upload, prefix=True)
    fake.on(bytes([0x36]), positive(0x36, *([0xAB] * 253)))
    ctx, logs, events = ctx_recording()
    out = tmp_path / "read.bin"
    r = me7_jobs(fake, variant="me711").read(ctx, out, 0x800000, 0x20000)
    data = out.read_bytes()
    assert r.size == len(data) == 0x20000
    assert data[:0x10000] == b"\xab" * 0x10000 and data[0x10000:] == b"\xff" * 0x10000
    assert r.gaps == [(0x810000, 0x10000)]
    reads = [e for e in events if e.op == "read"]
    assert reads[-1].done == reads[-1].total == 0x20000
    assert any("refused 0x810000-0x81FFFF" in m for m in logs)


def test_read_cancel_writes_no_file(tmp_path):
    fake = script_ecu(FakeKLineInterface())
    fake.rules = [r for r in fake.rules if r.request != bytes([0x36])]
    fake.on(bytes([0x35]), positive(0x35, 0xFE), prefix=True)
    fake.on(bytes([0x36]), positive(0x36, *([0xAB] * 253)))
    holder = {}

    def on_event(e):
        if e.op == "read" and e.done > 0x1000:
            holder["ctx"].request_cancel()
    ctx = jobs.JobContext(on_event=on_event)
    holder["ctx"] = ctx
    out = tmp_path / "read.bin"
    with pytest.raises(me7.ME7Cancelled):
        me7_jobs(fake).read(ctx, out, 0x800000, 0x10000)
    assert not out.exists()


def test_interface_errors_become_plain_errors():
    conn = jobs.Connection(interface="funkbridge")
    with pytest.raises(me7.ME7FlashError, match="K-line"):
        jobs.make_interface(conn)


# ── boot mode ─────────────────────────────────────────────────────────────────

def bsl_with(ecu_image):
    fake = FakeBSL()
    fake.mem.update({0x800000 + i: v for i, v in enumerate(ecu_image) if v != 0xFF})
    fake.close = lambda: None
    return fake


def changed(old, new):
    return {a: len(d) for a, d in B.changed_sectors(old, new, me7.SECTOR_LAYOUTS[me7.DEFAULT_LAYOUT])}


def test_bsl_write_image_events(tmp_path):
    old, new = _image(b"4B0906018CM", 0x11), _image(b"4B0906018CM", 0x22)
    fake = bsl_with(old)
    ldr = B.C167BootLoader(fake)
    ldr.connect(flash=True)
    events = []
    r = me7_bsl.write_image(ldr, new, me7.DEFAULT_LAYOUT, tmp_path / "bak.bin", on_event=events.append)
    differ = changed(old, new)
    assert (r.written, r.total) == (len(differ), 19) and 0x820000 in differ
    assert (tmp_path / "bak.bin").read_bytes() == old
    sector = [(e.index, e.state) for e in events if e.op == "sector"]
    assert sum(s == "matched" for _, s in sector) == 19 - len(differ)
    assert [s for i, s in sector if i == 6] == ["checking", "erasing", "writing", "verified"]
    assert [e.op for e in events].count("committed") == 1
    writes = [e for e in events if e.op == "write"]
    assert writes[-1].done == writes[-1].total == sum(differ.values())


def test_bsl_write_cancel_before_erase(tmp_path):
    old, new = _image(b"4B0906018CM", 0x11), _image(b"4B0906018CM", 0x22)
    fake = bsl_with(old)
    ldr = B.C167BootLoader(fake)
    ldr.connect(flash=True)
    with pytest.raises(me7.ME7Cancelled):
        me7_bsl.write_image(ldr, new, me7.DEFAULT_LAYOUT, tmp_path / "bak.bin", cancel_check=lambda: True)
    assert not getattr(fake, "erased", [])


def test_bsl_jobs_write_and_read(tmp_path, monkeypatch):
    import serial
    old, new = _image(b"4B0906018CM", 0x11), _image(b"4B0906018CM", 0x22)
    fake = bsl_with(old)
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: fake)
    j = me7_jobs(None, port="X")
    plan = plan_for(tmp_path, new)
    ctx, logs, _ = ctx_recording()
    r = j.bsl_write(ctx, plan, baud=9600, backup=tmp_path / "bak.bin")
    differ = changed(old, new)
    assert (r.written, r.matched, r.backup) == (len(differ), 19 - len(differ), tmp_path / "bak.bin")
    assert bytes(fake.mem.get(0x800000 + i, 0xFF) for i in range(0x100000)) == new

    fake2 = bsl_with(new)
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: fake2)
    out = tmp_path / "boot.bin"
    rr = j.bsl_read(ctx_recording()[0], out, "maskrom", baud=9600)
    assert rr.size == B.MASK_ROM[1] == len(out.read_bytes())
