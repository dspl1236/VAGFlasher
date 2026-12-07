"""
VAGFlasher desktop GUI: identify, read / backup, flash, clear the programming
flag, over a KKL cable or J2534, plus C167 boot mode.

Every operation runs on a worker thread (``worker.JobRunner``) and calls the
library through ``jobs.ME7Jobs``; this module only draws widgets and routes
signals.  Run it with ``vagflasher-gui`` (``pip install vagflasher[gui]``).
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QColor, QFont, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..platforms import me7
from ..platforms.me7 import ProgressEvent
from . import jobs
from .worker import JobRunner

BSL_BAUDS = (9600, 125000)          # the CLI's defaults for bsl read / bsl write
BOOT_TARGETS = {"flash": "Flash (1 MB at 0x800000)", "maskrom": "Mask ROM (32 KB internal)",
                "eeprom": "EEPROM (512 B 95040, ME7.5)"}
CHECKSUM_MODES = {"check": "Check: refuse a file whose checksums are wrong",
                  "fix": "Fix: correct them (a .csfixed copy is saved and written)",
                  "ignore": "Ignore: write as is (only if you know the file is right)"}
SECTOR_COLOURS = {"checking": "#fff4c2", "matched": "#dde8f5", "erasing": "#ffd9b3",
                  "writing": "#ffe8a3", "verified": "#c9f0c9", "written": "#e2f5d0"}
SECTOR_TEXT = {"checking": "comparing", "matched": "matched (unchanged)", "erasing": "erasing",
               "writing": "writing", "verified": "written + verified", "written": "written"}

# Pastel boxes carry their own dark text so they read the same in light and dark themes.
HINT_STYLE = "QLabel { background: #fff0e0; color: #4a2a00; border: 1px solid #e0a060; padding: 6px; }"
TOLERATED_STYLE = "QLabel { background: #fff7d6; color: #4a3a00; border: 1px solid #d9b84a; padding: 4px; }"
OK_STYLE = "QLabel { color: #2e9d40; font-weight: bold; }"
ERROR_STYLE = "QLabel { color: #e53935; }"
WARN_STYLE = "QLabel { color: #d08000; }"

JobsFactory = Callable[[jobs.Connection], jobs.ME7Jobs]


def _path_row(edit: QWidget, button: QPushButton) -> QWidget:
    """A stretching widget with a button after it."""
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.addWidget(edit, 1)
    h.addWidget(button)
    return w


class MainWindow(QMainWindow):
    def __init__(self, jobs_factory: JobsFactory | None = None):
        super().__init__()
        self.setWindowTitle(f"VAGFlasher {__version__}")
        self._jobs_factory: JobsFactory = jobs_factory or (lambda conn: jobs.ME7Jobs(conn))
        self.runner = JobRunner(self)
        self.plan: jobs.FlashPlan | None = None
        self._op = ""                   # the running operation, for its result
        self.last_result: object = None
        self.last_error: str = ""

        central = QWidget()
        root = QVBoxLayout(central)
        root.addWidget(self._build_connection())
        split = QSplitter(Qt.Orientation.Vertical)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_identify(), "Identify")
        self.tabs.addTab(self._build_read(), "Read / backup")
        self.tabs.addTab(self._build_flash(), "Flash")
        self.tabs.addTab(self._build_flag(), "Programming flag")
        split.addWidget(self.tabs)
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setFont(QFont("Consolas", 9))
        self.log_view.setMaximumBlockCount(20000)
        split.addWidget(self.log_view)
        split.setSizes([600, 160])
        root.addWidget(split, 1)
        root.addLayout(self._build_status())
        self.setCentralWidget(central)
        self.resize(980, 820)

        self.runner.log.connect(self.append_log)
        self.runner.event.connect(self._on_event)
        self.runner.cancellable.connect(self._on_cancellable)
        self.runner.busy_changed.connect(self._on_busy)
        self.runner.finished.connect(self._on_finished)
        self.runner.failed.connect(self._on_failed)
        self._on_busy(False)
        self.refresh_ports()

    # ── dialogs (replaced in tests) ─────────────────────────────────────────

    def ask(self, title: str, text: str) -> bool:
        r = QMessageBox.question(self, title, text, QMessageBox.StandardButton.Yes
                                 | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return r == QMessageBox.StandardButton.Yes

    def inform(self, title: str, text: str, error: bool = False) -> None:
        (QMessageBox.critical if error else QMessageBox.information)(self, title, text)

    def pick_open(self, title: str) -> str:
        return QFileDialog.getOpenFileName(self, title, "", "ECU images (*.bin *.ori);;All files (*)")[0]

    def pick_save(self, title: str, default: str) -> str:
        return QFileDialog.getSaveFileName(self, title, default, "ECU images (*.bin);;All files (*)")[0]

    # ── layout ─────────────────────────────────────────────────────────────

    def _build_connection(self) -> QGroupBox:
        box = QGroupBox("Connection")
        g = QGridLayout(box)
        self.variant = QComboBox()
        for key, label in jobs.VARIANTS.items():
            self.variant.addItem(label, key)
        self.layout_combo = QComboBox()
        for name in me7.SECTOR_LAYOUTS:
            self.layout_combo.addItem(name, name)
        self.interface = QComboBox()
        for key, label in jobs.INTERFACES.items():
            self.interface.addItem(label, key)
        self.interface.currentIndexChanged.connect(self.refresh_ports)
        self.port = QComboBox()
        self.port.setMinimumWidth(320)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_ports)
        self.init = QComboBox()
        self.init.addItem("Fast init", "fast")
        self.init.addItem("5-baud init", "slow")
        self.bsl_baud = QComboBox()
        for b in BSL_BAUDS:
            self.bsl_baud.addItem(f"{b} baud", b)
        g.addWidget(QLabel("ECU"), 0, 0)
        g.addWidget(self.variant, 0, 1)
        g.addWidget(QLabel("Flash layout"), 0, 2)
        g.addWidget(self.layout_combo, 0, 3)
        g.addWidget(QLabel("Interface"), 1, 0)
        g.addWidget(self.interface, 1, 1)
        g.addWidget(QLabel("Port / device"), 1, 2)
        g.addWidget(_path_row(self.port, refresh), 1, 3)
        g.addWidget(QLabel("K-line init"), 2, 0)
        g.addWidget(self.init, 2, 1)
        g.addWidget(QLabel("Boot-mode link"), 2, 2)
        g.addWidget(self.bsl_baud, 2, 3)
        g.setColumnStretch(3, 1)
        return box

    def _build_identify(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        self.btn_identify = QPushButton("Identify ECU")
        self.btn_identify.setToolTip("Connect read-only and read the identification")
        self.btn_identify.clicked.connect(self.start_identify)
        v.addWidget(self.btn_identify, 0, Qt.AlignmentFlag.AlignLeft)
        form = QFormLayout()
        self.ident_fields: dict[str, QLabel] = {}
        for key, label in (("part_number", "Part number"), ("software_number", "Software number"),
                           ("software_version", "Software version"),
                           ("supplier_software_number", "Supplier SW number (HW)"),
                           ("calibration_id", "Calibration id"), ("vin", "VIN"),
                           ("coding", "Coding / WSC"), ("program_id", "Ident 0x87"),
                           ("link", "K-line")):
            lab = QLabel("-")
            lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.ident_fields[key] = lab
            form.addRow(label, lab)
        v.addLayout(form)
        box = QGroupBox("Flash status / programming preconditions (ident 0x9C)")
        bl = QVBoxLayout(box)
        self.ident_status = QLabel("-")
        self.ident_status.setFont(QFont("Consolas", 9))
        bl.addWidget(self.ident_status)
        v.addWidget(box)
        self.ident_hints = QLabel()
        self.ident_hints.setWordWrap(True)
        self.ident_hints.setStyleSheet(HINT_STYLE)
        self.ident_hints.hide()
        v.addWidget(self.ident_hints)
        v.addStretch(1)
        return w

    def _method_row(self, boot_extra: QWidget | None = None) -> tuple[QWidget, QRadioButton, QRadioButton]:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        kline = QRadioButton("K-line (KWP2000, ECU running)")
        boot = QRadioButton("Boot mode (C167 BSL, boot pin grounded, KKL cable)")
        kline.setChecked(True)
        grp = QButtonGroup(w)
        grp.addButton(kline)
        grp.addButton(boot)
        h.addWidget(kline)
        h.addWidget(boot)
        if boot_extra is not None:
            h.addWidget(boot_extra)
        h.addStretch(1)
        return w, kline, boot

    def _build_read(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        self.read_target = QComboBox()
        for key, label in BOOT_TARGETS.items():
            self.read_target.addItem(label, key)
        row, self.read_kline, self.read_boot = self._method_row(self.read_target)
        self.read_boot.toggled.connect(self.read_target.setEnabled)
        self.read_target.setEnabled(False)
        v.addWidget(row)
        self.read_out = QLineEdit()
        self.read_out.setPlaceholderText("Where to save the read (.bin)")
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: self._browse_save(self.read_out, "backup.bin"))
        form = QFormLayout()
        form.addRow("Save to", _path_row(self.read_out, browse))
        v.addLayout(form)
        self.btn_read = QPushButton("Read")
        self.btn_read.clicked.connect(self.start_read)
        v.addWidget(self.btn_read, 0, Qt.AlignmentFlag.AlignLeft)
        self.read_result = QLabel()
        self.read_result.setWordWrap(True)
        v.addWidget(self.read_result)
        v.addStretch(1)
        return w

    def _build_flash(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        self.flash_file = QLineEdit()
        self.flash_file.setPlaceholderText("1 MB ME7 image to write")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_flash)
        self.cs_mode = QComboBox()
        for key, label in CHECKSUM_MODES.items():
            self.cs_mode.addItem(label, key)
        self.btn_check = QPushButton("Check file")
        self.btn_check.clicked.connect(self.start_check)
        form = QFormLayout()
        form.addRow("File", _path_row(self.flash_file, browse))
        form.addRow("Checksums", _path_row(self.cs_mode, self.btn_check))
        v.addLayout(form)
        self.flash_report = QPlainTextEdit(readOnly=True)
        self.flash_report.setFont(QFont("Consolas", 9))
        self.flash_report.setMaximumHeight(80)
        self.flash_report.setPlaceholderText("Checksum report appears here after the file check")
        v.addWidget(self.flash_report)
        self.flash_tolerated = QLabel()
        self.flash_tolerated.setWordWrap(True)
        self.flash_tolerated.setStyleSheet(TOLERATED_STYLE)
        self.flash_tolerated.hide()
        v.addWidget(self.flash_tolerated)
        row, self.flash_kline, self.flash_boot = self._method_row()
        v.addWidget(row)
        opts = QHBoxLayout()
        self.opt_force = QCheckBox("Write even if the part number differs")
        self.opt_all = QCheckBox("Write every sector (K-line)")
        self.opt_all.setToolTip("Erase and write sectors the ECU's checksum says already match")
        self.opt_full_read = QCheckBox("Full read before writing (boot mode)")
        self.opt_full_read.setToolTip("Read the whole flash for the backup and the comparison instead of "
                                      "comparing per-sector sums computed on the ECU")
        for c in (self.opt_force, self.opt_all, self.opt_full_read):
            opts.addWidget(c)
        opts.addStretch(1)
        v.addLayout(opts)
        self.btn_flash = QPushButton("Flash…")
        self.btn_flash.setEnabled(False)
        self.btn_flash.clicked.connect(self.start_flash)
        v.addWidget(self.btn_flash, 0, Qt.AlignmentFlag.AlignLeft)
        self.sectors = QTableWidget(0, 4)
        self.sectors.setHorizontalHeaderLabels(["#", "Address", "Size", "State"])
        self.sectors.verticalHeader().hide()
        self.sectors.verticalHeader().setDefaultSectionSize(20)
        self.sectors.setMinimumHeight(200)
        self.sectors.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sectors.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        v.addWidget(self.sectors, 1)
        self.flash_result = QLabel()
        self.flash_result.setWordWrap(True)
        v.addWidget(self.flash_result)
        return w

    def _build_flag(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        note = QLabel("Clears the programming flag (P0602 / 16986) without writing: programming "
                      "session, login, then the three closing checksums over 0x804000-0x80FFFF. "
                      "Pick the file that is on the ECU; the checksums only clear the flag when "
                      "they match it.")
        note.setWordWrap(True)
        v.addWidget(note)
        self.flag_file = QLineEdit()
        self.flag_file.setPlaceholderText("The 1 MB image the ECU holds")
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: self._browse_open(self.flag_file))
        form = QFormLayout()
        form.addRow("File on the ECU", _path_row(self.flag_file, browse))
        v.addLayout(form)
        self.btn_flag = QPushButton("Clear programming flag")
        self.btn_flag.clicked.connect(self.start_clear_flag)
        v.addWidget(self.btn_flag, 0, Qt.AlignmentFlag.AlignLeft)
        self.flag_result = QLabel()
        self.flag_result.setWordWrap(True)
        v.addWidget(self.flag_result)
        v.addStretch(1)
        return w

    def _build_status(self) -> QHBoxLayout:
        h = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.status = QLabel("Idle")
        self.status.setMinimumWidth(320)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.cancel)
        h.addWidget(self.status)
        h.addWidget(self.progress, 1)
        h.addWidget(self.btn_cancel)
        clear = QAction("Clear log", self)
        clear.triggered.connect(lambda: self.log_view.clear())
        self.addAction(clear)
        return h

    # ── helpers ─────────────────────────────────────────────────────────────

    def connection(self) -> jobs.Connection:
        iface = self.interface.currentData()
        dev = self.port.currentData()
        return jobs.Connection(
            interface=iface,
            port=(dev or "auto") if iface == "kkl" else "auto",
            dll=dev if iface == "j2534" and dev else None,
            init=self.init.currentData(),
            variant=self.variant.currentData(),
            layout=self.layout_combo.currentData(),
        )

    def make_jobs(self) -> jobs.ME7Jobs:
        return self._jobs_factory(self.connection())

    def refresh_ports(self) -> None:
        self.port.clear()
        if self.interface.currentData() == "j2534":
            devs = jobs.list_j2534_devices()
            self.port.addItem("auto (first installed PassThru DLL)", "")
            for d in devs:
                self.port.addItem(d.label, d.device)
        else:
            self.port.addItem("auto (the one FTDI/CH340 port)", "auto")
            for p in jobs.list_kkl_ports():
                self.port.addItem(p.label, p.device)

    def append_log(self, msg: str) -> None:
        self.log_view.appendPlainText(msg)
        self.log_view.moveCursor(QTextCursor.MoveOperation.End)

    def _browse_open(self, edit: QLineEdit) -> None:
        path = self.pick_open("Open ECU image")
        if path:
            edit.setText(path)

    def _browse_save(self, edit: QLineEdit, default: str) -> None:
        path = self.pick_save("Save read as", edit.text() or default)
        if path:
            edit.setText(path)

    def _browse_flash(self) -> None:
        path = self.pick_open("Open the file to flash")
        if path:
            self.flash_file.setText(path)
            self.start_check()

    def _start(self, op: str, fn, *args, **kwargs) -> bool:
        if self.runner.busy:
            return False
        self._op = op
        self.last_result, self.last_error = None, ""
        self.progress.setRange(0, 0)            # busy until the first byte count arrives
        self.status.setText(f"{op}…")
        self.status.setStyleSheet("")
        self.append_log(f"── {op} ──")
        return self.runner.start(fn, *args, **kwargs)

    def _need_boot_cable(self) -> bool:
        if self.interface.currentData() != "kkl":
            self.inform("Boot mode", "Boot mode talks to the C167 bootstrap loader over a KKL "
                        "cable; pick the KKL interface and its port.", error=True)
            return False
        return True

    # ── actions ─────────────────────────────────────────────────────────────

    def start_identify(self) -> bool:
        for lab in self.ident_fields.values():
            lab.setText("-")
        self.ident_status.setText("-")
        self.ident_hints.hide()
        return self._start("Identify", self.make_jobs().identify)

    def start_read(self) -> bool:
        out = self.read_out.text().strip()
        if not out:
            self._browse_save(self.read_out, "backup.bin")
            out = self.read_out.text().strip()
            if not out:
                return False
        self.read_result.setText("")
        if self.read_boot.isChecked():
            if not self._need_boot_cable():
                return False
            return self._start("Boot-mode read", self.make_jobs().bsl_read, Path(out),
                               self.read_target.currentData(), self.bsl_baud.currentData())
        return self._start("Read", self.make_jobs().read, Path(out))

    def start_check(self) -> bool:
        path = self.flash_file.text().strip()
        self.plan = None
        self.btn_flash.setEnabled(False)
        self.flash_report.clear()
        self.flash_tolerated.hide()
        self.flash_result.setText("")
        if not path:
            return False
        return self._start("File check", self.make_jobs().prepare_flash, Path(path), self.cs_mode.currentData())

    def start_flash(self) -> bool:
        plan = self.plan
        if plan is None:
            return False
        boot = self.flash_boot.isChecked()
        if boot and not self._need_boot_cable():
            return False
        if plan.layout != self.layout_combo.currentData():
            self.inform("Flash", "The flash layout changed since the file check; check the file again.",
                        error=True)
            return False
        lines = [f"File: {plan.source.name}" + (f" (corrected copy {plan.corrected.name})" if plan.corrected else ""),
                 f"Part number(s) in the file: {', '.join(plan.part_numbers) or 'none found'}",
                 f"Method: {'boot mode (C167 BSL)' if boot else 'K-line (KWP2000)'}, layout {plan.layout}",
                 "Checksums: " + (plan.report[0] if plan.report else "-")]
        if plan.tolerated:
            lines.append(f"{len(plan.tolerated)} tolerated multipoint mismatch(es), see the report.")
        if self.opt_force.isChecked():
            lines.append("Part-number check is OFF.")
        lines += ["", "Keep the ignition on and the battery charged until it finishes. "
                  "Cancel works only until the first sector is erased.", "", "Write this file to the ECU?"]
        if not self.ask("Confirm flash", "\n".join(lines)):
            self.append_log("Flash not confirmed.")
            return False
        self.sectors.setRowCount(0)
        self._fill_sectors(plan.blocks)
        self.flash_result.setText("")
        j = self.make_jobs()
        if boot:
            return self._start("Boot-mode flash", j.bsl_write, plan, baud=self.bsl_baud.currentData(),
                               force=self.opt_force.isChecked(), full_read=self.opt_full_read.isChecked())
        return self._start("Flash", j.flash, plan, force=self.opt_force.isChecked(),
                           write_all=self.opt_all.isChecked())

    def start_clear_flag(self) -> bool:
        path = self.flag_file.text().strip()
        if not path:
            self._browse_open(self.flag_file)
            path = self.flag_file.text().strip()
            if not path:
                return False
        if not self.ask("Clear programming flag", "Enter the programming session, log in and run the "
                        "closing checksums against\n" + path + "?\n\nNothing is erased or written."):
            return False
        self.flag_result.setText("")
        return self._start("Clear programming flag", self.make_jobs().clear_flag, Path(path))

    def cancel(self) -> None:
        if not self.runner.busy:
            return
        if self.runner.cancel():
            self.status.setText(f"{self._op}: cancelling at the next safe point…")
        else:
            self.inform("Cannot cancel now", "The flash has started erasing. Stopping now would leave "
                        "the ECU without a complete program, so the write runs to the end.")

    # ── worker signals ──────────────────────────────────────────────────────

    def _fill_sectors(self, blocks) -> None:
        self.sectors.setRowCount(len(blocks))
        for i, b in enumerate(blocks):
            for col, text in enumerate((str(i + 1), f"0x{b.address:06X}", f"{b.size // 1024} KB", "")):
                self.sectors.setItem(i, col, QTableWidgetItem(text))

    def _on_event(self, ev: ProgressEvent) -> None:
        if ev.op in ("read", "write") and ev.total:
            self.progress.setRange(0, ev.total)
            self.progress.setValue(ev.done)
            verb = "Reading" if ev.op == "read" else "Writing"
            self.status.setText(f"{self._op}: {verb} {ev.done // 1024} / {ev.total // 1024} KB")
        elif ev.op == "sector":
            row = ev.index - 1
            if self.sectors.rowCount() < ev.count:
                self.sectors.setRowCount(ev.count)
            for col, text in enumerate((str(ev.index), f"0x{ev.address:06X}", f"{ev.size // 1024} KB",
                                        SECTOR_TEXT.get(ev.state, ev.state))):
                item = self.sectors.item(row, col)
                if item is None:
                    item = QTableWidgetItem()
                    self.sectors.setItem(row, col, item)
                if col < 3 and item.text():
                    continue
                item.setText(text)
            colour = QColor(SECTOR_COLOURS.get(ev.state, "#ffffff"))
            for col in range(4):
                self.sectors.item(row, col).setBackground(colour)
                self.sectors.item(row, col).setForeground(QColor("#202020"))
            self.sectors.scrollToItem(self.sectors.item(row, 0))
        elif ev.op == "committed":
            self.append_log("First erase started: cancel is disabled until the write completes.")

    def _on_cancellable(self, ok: bool) -> None:
        self.btn_cancel.setEnabled(ok and self.runner.busy)
        if not ok:
            self.btn_cancel.setToolTip("The flash is being written; it cannot be stopped safely now.")

    def _on_busy(self, busy: bool) -> None:
        for b in (self.btn_identify, self.btn_read, self.btn_check, self.btn_flag):
            b.setEnabled(not busy)
        self.btn_flash.setEnabled(not busy and self.plan is not None)
        for w in (self.variant, self.layout_combo, self.interface, self.port, self.init, self.bsl_baud):
            w.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy)
        self.btn_cancel.setToolTip("")
        self.progress.setTextVisible(busy)
        if not busy:
            self.progress.setRange(0, 1)
            self.progress.setValue(0)

    def _done_status(self, text: str, ok: bool) -> None:
        self.status.setText(text)
        self.status.setStyleSheet("" if ok else ERROR_STYLE)

    def _on_finished(self, result) -> None:
        self.last_result = result
        op = self._op
        if isinstance(result, jobs.IdentifyResult):
            self._show_identity(result)
            self._done_status("Identified", True)
        elif isinstance(result, jobs.FlashPlan):
            self._show_plan(result)
        elif isinstance(result, jobs.ReadResult):
            text = f"Saved {result.path} ({result.size:,} bytes)."
            if result.gaps:
                text += ("\nThe ECU refused " + ", ".join(f"0x{a:06X}-0x{a + n - 1:06X}" for a, n in result.gaps)
                         + "; those bytes are 0xFF in the file.")
            if result.extra:
                text += "\n" + "\n".join(result.extra)
            self.read_result.setText(text)
            self.read_result.setStyleSheet("" if not result.gaps else WARN_STYLE)
            self._done_status(f"{op} complete" + (" with refused ranges" if result.gaps else ""), True)
        elif isinstance(result, jobs.FlashResult):
            text = (f"Flash complete: {result.written} of {result.sectors} sector(s) written and "
                    f"verified, {result.matched} unchanged.")
            if result.backup:
                text += f"\nBackup of the flash as it was: {result.backup}"
            text += ("\nRemove the boot-pin ground and power-cycle the ECU." if op.startswith("Boot")
                     else "\nPower-cycle the ECU (ignition off, wait, on) before starting the engine.")
            self.flash_result.setText(text)
            self.flash_result.setStyleSheet(OK_STYLE)
            self._done_status("Flash complete", True)
        elif isinstance(result, bool) and op.startswith("Clear"):
            if result:
                self.flag_result.setText("Closing checksums matched: the flag is cleared. Power-cycle the ECU.")
                self.flag_result.setStyleSheet(OK_STYLE)
            else:
                self.flag_result.setText("The closing checksums did not match: is this the file the ECU holds?")
                self.flag_result.setStyleSheet(ERROR_STYLE)
            self._done_status("Programming flag " + ("cleared" if result else "NOT cleared"), result)

    def _on_failed(self, msg: str, cancelled: bool) -> None:
        self.last_error = msg
        op = self._op
        target = {"Read": self.read_result, "Boot-mode read": self.read_result,
                  "Flash": self.flash_result, "Boot-mode flash": self.flash_result,
                  "File check": self.flash_result, "Clear programming flag": self.flag_result,
                  "Identify": self.ident_hints}.get(op)
        if target is not None:
            target.setText(("Cancelled. " if cancelled else f"{op} failed: ") + msg)
            target.setStyleSheet("" if cancelled else ERROR_STYLE)
            target.show()
        if op == "File check":
            self.flash_report.setPlainText(msg)
        self._done_status(f"{op} cancelled" if cancelled else f"{op} failed", cancelled)
        self.append_log(("Cancelled: " if cancelled else "FAILED: ") + msg)
        if not cancelled and op in ("Flash", "Boot-mode flash"):
            ctx = self.runner.ctx
            if ctx is not None and not ctx.cancellable:      # the first erase had started
                after = ("The flash was being written when this happened, so the ECU may not start. "
                         "Keep it powered and flash again; the log shows each sector's state.")
            else:
                after = "Nothing was erased or written."
            self.inform("Flash failed", f"{msg}\n\n{after}", error=True)

    def _show_identity(self, r: jobs.IdentifyResult) -> None:
        i = r.identity
        values = {"part_number": i.part_number, "software_number": i.software_number,
                  "software_version": i.software_version,
                  "supplier_software_number": i.supplier_software_number,
                  "calibration_id": i.calibration_id, "vin": i.vin,
                  "coding": f"{i.coding} / {i.wsc} (PROVISIONAL split)" if (i.coding or i.wsc) else "",
                  "program_id": i.program_id, "link": r.link}
        for key, value in values.items():
            self.ident_fields[key].setText(value or "-")
        self.ident_status.setText("\n".join(r.status_lines) or "(ident 0x9C not answered)")
        if r.hints:
            self.ident_hints.setText("\n\n".join(r.hints))
            self.ident_hints.setStyleSheet(HINT_STYLE)
            self.ident_hints.show()

    def _show_plan(self, plan: jobs.FlashPlan) -> None:
        self.plan = plan
        self.flash_report.setPlainText("\n".join(plan.report))
        if plan.tolerated:
            self.flash_tolerated.setText("Tolerated checksum mismatches (the gate lets these through):\n"
                                         + "\n".join(plan.tolerated))
            self.flash_tolerated.show()
        self._fill_sectors(plan.blocks)
        self.flash_result.setText(f"File OK: {len(plan.blocks)} sectors, part number(s) "
                                  f"{', '.join(plan.part_numbers) or 'none found'}. Ready to flash.")
        self.flash_result.setStyleSheet("")
        self.btn_flash.setEnabled(True)
        self._done_status("File checked", True)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if self.runner.busy:
            self.inform("Operation running", "Wait for the operation to finish (or cancel it) "
                        "before closing VAGFlasher.", error=True)
            event.ignore()
            return
        event.accept()


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is None or sys.stderr is None:     # pythonw / gui-scripts launcher: no console
        import os
        sink = open(os.devnull, "w")                 # noqa: SIM115 (lives as long as the app)
        sys.stdout = sys.stdout or sink
        sys.stderr = sys.stderr or sink
    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv)
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
