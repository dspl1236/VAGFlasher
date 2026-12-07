"""GUI window, offscreen: buttons start jobs on the worker thread, results reach the widgets."""
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.fake_kline import FakeKLineInterface, Rule, positive  # noqa: E402
from tests.test_gui_jobs import BOOT, good_rom  # noqa: E402
from tests.test_me7 import PN, script_ecu  # noqa: E402
from vagflasher.gui import app as gui  # noqa: E402
from vagflasher.gui import jobs  # noqa: E402
from vagflasher.gui.worker import JobRunner  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp, monkeypatch):
    monkeypatch.setattr(jobs, "list_kkl_ports", lambda: [jobs.PortInfo("COM7", "COM7 [FTDI] USB Serial")])
    monkeypatch.setattr(jobs, "list_j2534_devices", lambda: [jobs.PortInfo("C:/op20pt32.dll", "OpenPort 2.0")])
    made = {}

    def factory(conn):
        made["conn"] = conn
        return jobs.ME7Jobs(conn, iface_factory=lambda c: made["fake"])
    win = gui.MainWindow(jobs_factory=factory)
    win.dialogs = []
    win.ask = lambda title, text: win.dialogs.append(("ask", title, text)) or win.answer
    win.inform = lambda title, text, error=False: win.dialogs.append(("inform", title, text))
    win.answer = True
    win.made = made
    yield win
    win.runner.wait(10)
    win.close()


def wait(qapp, win, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if not win.runner.busy and win.runner.wait(0) and (win.last_result is not None or win.last_error):
            qapp.processEvents()
            return
        time.sleep(0.005)
    raise AssertionError("job did not finish")


def test_ports_and_connection(window):
    assert window.port.count() == 2 and window.port.itemData(1) == "COM7"
    window.port.setCurrentIndex(1)
    window.variant.setCurrentIndex(window.variant.findData("me711"))
    c = window.connection()
    assert (c.interface, c.port, c.dll, c.variant) == ("kkl", "COM7", None, "me711")
    window.interface.setCurrentIndex(window.interface.findData("j2534"))
    assert window.port.itemData(1) == "C:/op20pt32.dll"
    window.port.setCurrentIndex(1)
    assert window.connection().dll == "C:/op20pt32.dll"


def test_identify_fills_fields_and_hints(qapp, window):
    fake = script_ecu(FakeKLineInterface())
    fake.rules.insert(0, Rule(bytes([0x1A, 0x9C]), [positive(0x1A, 0x9C, 0x00, 0x01, 0x01, 0x02)]))
    window.made["fake"] = fake
    assert window.start_identify()
    assert not window.btn_identify.isEnabled()          # busy while the worker runs
    wait(qapp, window)
    assert window.ident_fields["part_number"].text() == PN.decode()
    assert "immobilizer not authenticated" in window.ident_status.text()
    assert not window.ident_hints.isHidden() and "Immobilizer" in window.ident_hints.text()
    assert "Part number" in window.log_view.toPlainText()
    assert window.btn_identify.isEnabled() and not window.btn_cancel.isEnabled()


def test_flash_flow(qapp, window, tmp_path):
    f = tmp_path / "tune.bin"
    f.write_bytes(good_rom())
    window.flash_file.setText(str(f))
    assert window.start_check()
    wait(qapp, window)
    assert window.plan is not None and window.btn_flash.isEnabled()
    assert window.sectors.rowCount() == 19
    window.made["fake"] = script_ecu(FakeKLineInterface(), matching=BOOT)
    window.answer = False
    assert not window.start_flash()                     # declined: nothing starts
    assert not window.made["fake"].log
    window.answer = True
    assert window.start_flash()
    wait(qapp, window)
    assert isinstance(window.last_result, jobs.FlashResult)
    assert "15 of 19 sector(s) written and verified, 4 unchanged" in window.flash_result.text()
    assert window.sectors.item(0, 3).text() == "matched (unchanged)"
    assert window.sectors.item(4, 3).text() == "written + verified"
    assert window.dialogs[-1][1] == "Confirm flash"


def test_refused_flash_says_nothing_was_written(qapp, window, tmp_path):
    f = tmp_path / "tune.bin"
    f.write_bytes(good_rom())
    window.flash_file.setText(str(f))
    window.start_check()
    wait(qapp, window)
    window.made["fake"] = script_ecu(FakeKLineInterface(), pn=b"4B0906018CM")
    window.start_flash()
    wait(qapp, window)
    assert "part number mismatch" in window.flash_result.text()
    title, text = window.dialogs[-1][1:]
    assert title == "Flash failed" and "Nothing was erased or written." in text


def test_bad_file_disables_flash(qapp, window, tmp_path):
    f = tmp_path / "cal.bin"
    f.write_bytes(b"\xff" * 0x80000)
    window.flash_file.setText(str(f))
    window.start_check()
    wait(qapp, window)
    assert window.plan is None and not window.btn_flash.isEnabled()
    assert "calibration extract" in window.flash_result.text()


def test_cancel_refused_after_commit_shows_why(qapp, window):
    class Ctx:
        def request_cancel(self):
            return False
    window.runner._running = True
    window.runner.ctx = Ctx()
    window.cancel()
    window.runner._running = False
    assert window.dialogs[-1][1] == "Cannot cancel now"


def test_boot_mode_needs_kkl(window, tmp_path):
    window.interface.setCurrentIndex(window.interface.findData("j2534"))
    window.read_boot.setChecked(True)
    window.read_out.setText(str(tmp_path / "x.bin"))
    assert not window.start_read()
    assert window.dialogs[-1][1] == "Boot mode"


def test_runner_reports_failure_and_cancel(qapp):
    r = JobRunner()
    got = []
    r.failed.connect(lambda m, c: got.append((m, c)))
    r.finished.connect(lambda v: got.append(v))

    def boom(ctx):
        raise RuntimeError("nope")
    for fn in (boom, lambda ctx: 42):
        assert r.start(fn)
        r.wait(5)
        for _ in range(50):
            qapp.processEvents()
    assert got == [("nope", False), 42]
