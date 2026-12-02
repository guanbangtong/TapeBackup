"""Backup page: tape and disk space on top, the queue on the left, the live progress on the right.

The engine runs in a worker thread. Its callbacks only emit signals (which are queued
to the UI thread); the progress display is driven by a 500 ms timer that reads
engine.progress.snapshot(), so no widget is ever touched from the worker.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections import deque

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.config import Config
from ..core.copier import format_bytes
from ..core.engine import Engine, normalize_tape_id, read_tape_marker
from .style import card, label, page_margins, set_prop
from .backup_dialogs import TITLE, TapePrompt
from .backup_progress import BAR_RANGE, ProgressMixin, make_bar
from .backup_queue import QueueMixin


class BackupPage(QueueMixin, ProgressMixin, QWidget):
    jobs_changed = Signal()
    busy_changed = Signal(bool)
    title_progress = Signal(str)

    # worker thread -> UI thread
    _log_line = Signal(str)
    _job_update = Signal(int)
    _ask_tape = Signal(str, str)
    _finished = Signal(str, str)
    def __init__(self, cfg: Config, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setObjectName("page")
        self._engine: Engine | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._current_job: int | None = None
        self._jobs: dict[int, dict] = {}       # job id -> row, as last loaded into the queue table
        self._loading = False                  # the table is being filled: ignore its change signals
        self._samples: deque[tuple[float, int]] = deque()
        self._sample_job: int | None = None
        self._started_at = 0.0
        self._tape_answer: str | None = None
        self._tape_event = threading.Event()
        self._ticks = 0
        self._log_count = 0

        self._build_ui()

        self._log_line.connect(self._append_log)
        self._job_update.connect(lambda _id: self._on_job_update())
        self._ask_tape.connect(self._show_tape_prompt)
        self._finished.connect(self._on_finished)

        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        self.refresh()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        page_margins(outer)
        outer.addWidget(self._build_media_card())
        middle = QHBoxLayout()
        middle.setSpacing(12)
        middle.addWidget(self._build_queue_card(), 5)
        middle.addWidget(self._build_progress_card(), 4)
        outer.addLayout(middle, 1)
        outer.addWidget(self._build_log_card())
        self._reset_progress()

    def _build_media_card(self) -> QWidget:
        """One strip: which tape is in the drive and how much room the tape and the staging disk have."""
        self.tape_edit = QLineEdit()
        self.tape_edit.setPlaceholderText("例如 MB2FEQ")
        self.tape_edit.setFixedWidth(150)
        self.tape_edit.textChanged.connect(self._upper_tape_id)
        self.read_button = QPushButton("从磁带读取")
        self.read_button.setProperty("flat", True)
        self.read_button.clicked.connect(self.read_tape)
        self.tape_bar, self.tape_label = make_bar(110), label("—", "hint")
        self.staging_caption = label("", "title")
        self.staging_bar, self.staging_label = make_bar(110), label("—", "hint")

        frame, layout = card(margins=14)
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(label("磁带号", "title"))
        row.addWidget(self.tape_edit)
        row.addWidget(self.read_button)
        row.addSpacing(8)
        row.addWidget(self.tape_bar)
        row.addWidget(self.tape_label)
        row.addStretch(1)
        row.addWidget(self.staging_caption)
        row.addWidget(self.staging_bar)
        row.addWidget(self.staging_label)
        layout.addLayout(row)
        return frame

    def is_running(self) -> bool:
        return self._running

    def refresh(self) -> None:
        self._load_queue()
        self._update_space()

    def _upper_tape_id(self, text: str) -> None:
        if text != text.upper():
            pos = self.tape_edit.cursorPosition()
            self.tape_edit.setText(text.upper())
            self.tape_edit.setCursorPosition(pos)

    def read_tape(self) -> None:
        if not os.path.isdir(self.cfg.tape_root):
            QMessageBox.warning(self, TITLE, f"未检测到磁带（{self.cfg.tape_root}）。请插入磁带后再试。")
            return
        try:
            marker = read_tape_marker(self.cfg.tape_root)
        except OSError as e:
            QMessageBox.warning(self, TITLE, f"无法读取磁带：{e}")
            return
        if marker:
            self.tape_edit.setText(marker)
        else:
            QMessageBox.information(self, TITLE, "这盘磁带还没有磁带号（没有用本软件写过）。请手动输入一个磁带号。")

    def _update_space(self) -> None:
        # A long staging path must not widen the window: show it shortened, whole in the tooltip.
        fm = QFontMetrics(self.staging_caption.font())
        self.staging_caption.setText("中转盘 " + fm.elidedText(self.cfg.staging_root, Qt.ElideMiddle, 130))
        self.staging_caption.setToolTip(self.cfg.staging_root)
        self._show_space(self.staging_bar, self.staging_label, self.cfg.staging_root, "无法读取")
        self._show_space(self.tape_bar, self.tape_label, self.cfg.tape_root, "未检测到磁带")

    @staticmethod
    def _show_space(bar: QProgressBar, text: QLabel, path: str, missing: str) -> None:
        """The bar fills as the disk fills, and turns amber when less than a tenth is left."""
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            bar.setValue(0)
            text.setText(missing)
            text.setToolTip("")
            return
        used = 1 - usage.free / usage.total if usage.total else 0
        bar.setValue(int(BAR_RANGE * used))
        set_prop(bar, "tone", "warn" if used > 0.9 else "")
        text.setText(f"剩余 {format_bytes(usage.free)}")
        text.setToolTip(f"剩余 {format_bytes(usage.free)}，总容量 {format_bytes(usage.total)}")

    def start(self) -> None:
        if self._running:
            return
        if not self._jobs:
            QMessageBox.information(self, TITLE, "还没有要备份的文件夹，请先添加。")
            return
        tape_id = normalize_tape_id(self.tape_edit.text())
        if not tape_id:
            QMessageBox.warning(self, TITLE, "请输入磁带号（字母、数字、横线、下划线），或点“从磁带读取”。")
            return
        self.tape_edit.setText(tape_id)
        if not self._confirm_deletions():
            return

        self._engine = Engine(
            self.cfg,
            on_log=self._log_line.emit,
            ask_tape=self._ask_tape_blocking,
            on_job_update=self._job_update.emit,
        )
        self._running = True
        self._current_job = None
        self._samples.clear()
        self._started_at = time.monotonic()
        self._set_busy_ui(True)
        self.busy_changed.emit(True)
        self._thread = threading.Thread(target=self._worker, args=(self._engine, tape_id), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._running or self._engine is None:
            return
        self._engine.stop()
        self.stop_button.setEnabled(False)
        self.stop_button.setText("正在停止…")

    def _worker(self, engine: Engine, tape_id: str) -> None:
        try:
            result = engine.run(tape_id)
        except Exception as e:  # engine.run already catches everything; this is a last resort
            result = ("error", f"意外错误：{e!r}")
        self._finished.emit(*result)

    def _set_busy_ui(self, busy: bool) -> None:
        self.add_button.setEnabled(not busy)
        self.remove_button.setEnabled(not busy)
        self.start_button.setEnabled(not busy)
        self.read_button.setEnabled(not busy)
        self.tape_edit.setReadOnly(busy)
        self.stop_button.setEnabled(busy)
        self.stop_button.setText("停止")
        self.stack.setCurrentIndex(1 if busy else 0)
        self._load_queue()  # the delete checkboxes are locked while running

    def _ask_tape_blocking(self, reason: str, suggested: str | None) -> str | None:
        """Called on the worker thread: wait until the UI thread has shown the dialog and stored the answer."""
        self._tape_event.clear()
        self._tape_answer = None
        self._ask_tape.emit(reason, suggested or "")
        self._tape_event.wait()
        return self._tape_answer

    def _show_tape_prompt(self, reason: str, suggested: str) -> None:
        QApplication.beep()
        dialog = TapePrompt(reason, suggested, self)
        answer = dialog.tape_id() if dialog.exec() == QDialog.Accepted else None
        if answer:
            self.tape_edit.setText(answer)
        self._tape_answer = answer
        self._tape_event.set()

    def _on_job_update(self) -> None:
        self._load_queue()
        self.jobs_changed.emit()

    def _on_finished(self, result: str, message: str) -> None:
        self._running = False
        self._engine = None
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        self._reset_progress()
        self._set_busy_ui(False)
        self._update_space()
        self.jobs_changed.emit()
        self.busy_changed.emit(False)
        self.title_progress.emit("")
        if result == "done":
            QApplication.beep()
            QMessageBox.information(self, TITLE, message)
        elif result == "error":
            QApplication.beep()
            self.log_toggle.setChecked(True)  # the details are in the log
            QMessageBox.critical(self, TITLE, message)
