"""Scan-tape dialog: fill in the records of old backups from the inserted tape (core/tape_scan.py).

The scanner runs in a worker thread; its log lines reach the UI through a signal. The dialog is not
modal: the rest of the program stays usable while a tape is scanned.
"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core import db
from ..core.config import Config
from ..core.media import read_tape_marker
from ..core.tape_scan import TapeScanner, clear_winner, guess_tape_ids
from .search import filter_box
from .style import label, page_margins, set_prop


def identify(cfg: Config) -> tuple[str, list[str], str]:
    """(tape id to fill in, tape ids for the list with the likely ones first, what the choice is based on).

    A marker written by this program settles it; an old tape is matched against the records by the
    names that have a backup folder on it (tape_scan.guess_tape_ids).
    """
    try:
        con = db.connect(cfg.db_path)
        try:
            known = sorted({r["tape_id"] for r in db.list_tapes(con)})
            guesses = guess_tape_ids(con, cfg.tape_root)
        finally:
            con.close()
    except Exception:  # an unreadable database only means no suggestions
        known, guesses = [], []
    likely = [g.tape_id for g in guesses]
    ids = likely + [t for t in known if t not in likely]
    try:
        marker = read_tape_marker(cfg.tape_root)
    except OSError:
        return "", ids, f"找不到磁带 {cfg.tape_root}"
    if marker:
        return marker, ids, f"磁带上的标记：{marker}"
    if not guesses:
        return "", ids, "记录里没有对得上的磁带"
    winner = clear_winner(guesses)
    if winner:
        g = guesses[0]
        return winner, ids, f"按记录判断：{g.tape_id}（对上 {g.matched} / {g.total} 人）"
    shown = "、".join(f"{g.tape_id}（{g.matched} / {g.total} 人）" for g in guesses[:4])
    return "", ids, f"按记录可能是：{shown}"


PROGRESS_STEPS = 1000


def _hms(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


class TapeScanDialog(QDialog):
    log_line = Signal(str)
    run_finished = Signal(str, str)  # result, message
    scan_done = Signal()             # a scan ended (records may have been added)

    def __init__(self, cfg: Config, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self._scanner: TapeScanner | None = None
        self._thread: threading.Thread | None = None

        self._started = 0.0
        self.setObjectName("page")
        self.setWindowTitle("扫描磁带")
        self.setModal(False)
        self.setMinimumWidth(620)
        self.resize(660, 480)

        self.tape_box = filter_box(200)  # filled in by detect(); another id can be picked or typed
        self.tape_box.lineEdit().setPlaceholderText("例如 MB2FEQ")
        self.basis_label = label("", "hint")

        self.start_button = QPushButton("开始扫描")
        set_prop(self.start_button, "primary", True)
        self.start_button.clicked.connect(self._start)
        self.stop_button = QPushButton("停止")
        set_prop(self.stop_button, "danger", True)
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop)
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.close)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(label("磁带号"))
        row.addWidget(self.tape_box)
        row.addSpacing(4)
        row.addWidget(self.start_button)
        row.addWidget(self.stop_button)
        row.addStretch(1)
        row.addWidget(self.close_button)

        self.bar = QProgressBar()
        self.bar.setRange(0, PROGRESS_STEPS)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        self.now_label = label("", "hint")
        self.result_label = label("")
        self.result_label.setWordWrap(True)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)

        layout = QVBoxLayout(self)
        page_margins(layout)
        layout.addLayout(row)
        layout.addWidget(self.basis_label)
        layout.addWidget(self.bar)
        layout.addWidget(self.now_label)
        layout.addWidget(self.result_label)
        layout.addWidget(self.log_view, 1)

        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._poll)
        self.log_line.connect(self.log_view.appendPlainText)
        self.run_finished.connect(self._on_finished)

    # ------------------------------------------------------------ actions

    def detect(self) -> None:
        """Work out which tape is inserted (again: the tape may have been changed since the last time)."""
        tape_id, ids, basis = identify(self.cfg)
        self.tape_box.clear()
        self.tape_box.addItems(ids)
        self.tape_box.setCurrentText(tape_id)
        self.basis_label.setText(basis)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _set_running(self, running: bool) -> None:
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        self.tape_box.setEnabled(not running)
        self.close_button.setEnabled(not running)

    def _start(self) -> None:
        self.log_view.clear()
        self.result_label.setText("")
        self.bar.setValue(0)
        self._started = time.monotonic()
        self._scanner = TapeScanner(self.cfg.db_path, self.cfg.tape_root, self.tape_box.currentText(),
                                    on_log=self.log_line.emit)
        self._set_running(True)
        self._thread = threading.Thread(target=self._work, args=(self._scanner,), daemon=True)
        self._thread.start()
        self.timer.start()

    def _stop(self) -> None:
        if self._scanner:
            self._scanner.stop()
        self.stop_button.setEnabled(False)
        self.log_line.emit("正在停止，请稍候……")

    def _work(self, scanner: TapeScanner) -> None:  # worker thread
        result, message = scanner.run()
        self.run_finished.emit(result, message)

    def _poll(self) -> None:
        s = self._scanner
        if s is None:
            return
        if s.owners_total:
            self.bar.setValue(int(min(1.0, s.owners_done / s.owners_total) * PROGRESS_STEPS))
        lines = []  # where the scan is (cleared when it ends), then the numbers so far
        if s.owners_total and s.current:
            lines.append(f"第 {min(s.owners_done + 1, s.owners_total)} / {s.owners_total} 人：{s.current}")
        lines.append(f"用时 {_hms(time.monotonic() - self._started)}　"
                     f"已列出 {s.listed:,} 个文件，补充 {s.added_files:,} 个")
        self.now_label.setText("\n".join(lines))

    def _on_finished(self, result: str, message: str) -> None:
        self.timer.stop()
        if self._thread:
            self._thread.join()
        self._poll()  # the final numbers stay visible
        self._set_running(False)
        scanner = self._scanner
        assert scanner is not None
        if result == "done":
            self.bar.setValue(PROGRESS_STEPS)
            text = message
        elif result == "stopped":
            text = f"已停止：已补充 {scanner.added_files} 个文件，再次扫描会接着补充。"
        else:
            text = f"出错了：{message}"
        self.result_label.setText(text)
        set_prop(self.result_label, "status", {"done": "ok", "stopped": "warn"}.get(result, "fail"))
        self.scan_done.emit()
        if result == "error":
            QMessageBox.warning(self, self.windowTitle(), text)

    # ------------------------------------------------------------ closing

    def _refuse_while_running(self) -> bool:
        if self.is_running():
            QMessageBox.information(self, self.windowTitle(), "正在扫描。请先点击“停止”，等待停止完成后再关闭。")
            return True
        return False

    def reject(self) -> None:
        if not self._refuse_while_running():
            super().reject()

    def closeEvent(self, event) -> None:
        if self._refuse_while_running():
            event.ignore()
        else:
            super().closeEvent(event)
