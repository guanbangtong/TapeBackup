"""Backup page, right side: steps, progress bars, speed and the run log, refreshed by a timer."""

from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.copier import format_bytes
from .style import card, label, set_prop

BAR_RANGE = 1000
SPEED_WINDOW = 10.0  # seconds
STEPS = (
    ("scan", "扫描"), ("stage", "暂存"), ("tape", "写入磁带"), ("verify", "校验"), ("cleanup", "清理"),
    ("delete", "删除源数据"),
)
MAX_LOG_LINES = 5000


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h} 小时 {m:02d} 分" if h else f"{m} 分 {s:02d} 秒"


def make_bar(width: int | None = None) -> QProgressBar:
    bar = QProgressBar()
    bar.setRange(0, BAR_RANGE)
    bar.setTextVisible(False)
    if width:
        bar.setFixedWidth(width)
    return bar


class ProgressMixin:
    """Methods of BackupPage (see backup.py) that show the live progress of a run."""

    def _build_progress_card(self) -> QWidget:
        # idle: says what to do next
        self.idle_title = label("", "title")
        self.idle_title.setAlignment(Qt.AlignCenter)
        self.idle_text = label("", "hint")
        self.idle_text.setAlignment(Qt.AlignCenter)
        self.idle_text.setWordWrap(True)
        idle = QWidget()
        idle_layout = QVBoxLayout(idle)
        idle_layout.addStretch(2)
        idle_layout.addWidget(self.idle_title)
        idle_layout.addWidget(self.idle_text)
        idle_layout.addStretch(3)

        # running: one big figure, the trail of steps, what is happening right now
        self.percent_label = label("0%", "hero")
        self.job_caption = label("", "title")
        self.overall_bar = make_bar()
        self.step_labels: dict[str, QLabel] = {}
        self.step_arrows: dict[str, QLabel] = {}
        trail = QHBoxLayout()
        trail.setSpacing(6)
        for i, (key, text) in enumerate(STEPS):
            if i:
                arrow = label("›", "hint")
                self.step_arrows[key] = arrow
                trail.addWidget(arrow)
            step = QLabel(text)
            step.setProperty("step", "todo")
            self.step_labels[key] = step
            trail.addWidget(step)
        trail.addStretch()
        self.step_caption = QLabel("")
        for text in (self.job_caption, self.step_caption):  # long text wraps instead of widening the window
            text.setWordWrap(True)
        self.step_bar = make_bar()
        self.file_label = label("", "hint")
        self.file_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.speed_value, self.elapsed_value, self.left_value = (label("—", "number") for _ in range(3))
        figures = QHBoxLayout()
        figures.setSpacing(8)
        for caption, value in (("速度", self.speed_value), ("已用", self.elapsed_value), ("预计还需", self.left_value)):
            figures.addWidget(label(caption, "hint"))
            figures.addWidget(value)
            figures.addSpacing(14)
        figures.addStretch()

        running = QWidget()
        run_layout = QVBoxLayout(running)
        run_layout.setContentsMargins(0, 0, 0, 0)
        run_layout.setSpacing(8)
        run_layout.addWidget(self.percent_label)
        run_layout.addWidget(self.job_caption)
        run_layout.addWidget(self.overall_bar)
        run_layout.addSpacing(10)
        run_layout.addLayout(trail)
        run_layout.addWidget(self.step_caption)
        run_layout.addWidget(self.step_bar)
        run_layout.addWidget(self.file_label)
        run_layout.addSpacing(6)
        run_layout.addLayout(figures)
        run_layout.addStretch()

        self.stack = QStackedWidget()
        self.stack.addWidget(idle)
        self.stack.addWidget(running)

        self.start_button = QPushButton("开始备份")
        self.start_button.setProperty("primary", True)
        self.start_button.clicked.connect(self.start)
        self.stop_button = QPushButton("停止")
        self.stop_button.setProperty("danger", True)
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addWidget(self.start_button, 1)
        buttons.addWidget(self.stop_button)

        frame, layout = card(margins=20)
        frame.setMinimumWidth(430)
        layout.addWidget(self.stack, 1)
        layout.addLayout(buttons)
        return frame

    def _build_log_card(self) -> QWidget:
        """Collapsed to one line (the latest message) until the user wants to read the whole log."""
        self.log_toggle = QPushButton("▸ 运行记录")
        self.log_toggle.setProperty("flat", True)
        self.log_toggle.setCheckable(True)
        self.log_toggle.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)  # stays at the left when the log is open
        self.log_toggle.toggled.connect(self._toggle_log)
        self.log_latest = label("", "hint")
        self.log_latest.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(MAX_LOG_LINES)
        self.log.setFixedHeight(190)
        self.log.setVisible(False)

        frame, layout = card(margins=10, spacing=6)
        head = QHBoxLayout()
        head.addWidget(self.log_toggle)
        head.addWidget(self.log_latest, 1)
        head.addStretch()
        layout.addLayout(head)
        layout.addWidget(self.log)
        return frame

    def _toggle_log(self, shown: bool) -> None:
        self.log.setVisible(shown)
        self.log_latest.setVisible(not shown)
        self._update_log_toggle()
        if shown:
            bar = self.log.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _update_log_toggle(self) -> None:
        arrow = "▾" if self.log_toggle.isChecked() else "▸"
        count = f"（{self._log_count} 条）" if self._log_count else ""
        self.log_toggle.setText(f"{arrow} 运行记录{count}")

    @staticmethod
    def _job_percent(snap: dict) -> float:
        return 100.0 * snap["job_done"] / snap["job_total"] if snap["job_total"] else 0.0

    def _append_log(self, text: str) -> None:
        self.log.appendPlainText(text)
        self._log_count += text.count("\n") + 1
        self._update_log_toggle()
        last = text.strip().splitlines()[-1] if text.strip() else ""
        fm = QFontMetrics(self.log_latest.font())
        self.log_latest.setText(fm.elidedText(last, Qt.ElideRight, max(self.log_latest.width() - 8, 80)))
        self.log_latest.setToolTip(last)
        bar = self.log.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _tick(self) -> None:
        self._ticks += 1
        if self._ticks % 6 == 0:  # every 3 seconds; no need to query the tape drive more often
            self._update_space()
        if not self._running or self._engine is None:
            return
        snap = self._engine.progress.snapshot()
        self._current_job = snap["job_id"]
        self._update_steps(snap)
        self._update_bars(snap)
        self._update_live(snap)
        self._update_status_column(snap)
        self.title_progress.emit(f"{self._job_percent(snap):.0f}%")

    def _update_steps(self, snap: dict | None) -> None:
        phase = snap["phase"] if snap else "idle"
        job = self._jobs.get(snap["job_id"]) if snap else None
        deletes = bool(job and job["delete_source"]) or phase == "delete"
        self.step_labels["delete"].setVisible(deletes)
        self.step_arrows["delete"].setVisible(deletes)
        keys = [key for key, _ in STEPS]
        active = keys.index(phase) if phase in keys else -1
        for i, (key, text) in enumerate(STEPS):
            state = "done" if 0 <= i < active else "active" if i == active else "todo"
            step = self.step_labels[key]
            step.setText(f"✓ {text}" if state == "done" else text)
            set_prop(step, "step", state)

    def _update_bars(self, snap: dict) -> None:
        phase, unit = snap["phase"], snap["phase_unit"]
        total, done = snap["phase_total"], snap["phase_done"]
        pct = 100.0 if phase == "delete" else self._job_percent(snap)
        self.percent_label.setText(f"{pct:.0f}%")
        caption = snap["owner"] or ""
        if snap["batch_seq"] and phase != "delete":
            caption += f"，第 {snap['batch_seq']} 批（预计共 {max(snap['batch_estimate'], snap['batch_seq'])} 批）"
        self.job_caption.setText(caption)
        self.overall_bar.setValue(int(BAR_RANGE * pct / 100))

        if phase == "scan":
            self.step_bar.setRange(0, 0)  # indeterminate: the total is unknown while scanning
            self.step_caption.setText(f"已扫描 {snap['scan_files']:,} 个文件，{format_bytes(snap['scan_bytes'])}")
            return
        if self.step_bar.maximum() == 0:
            self.step_bar.setRange(0, BAR_RANGE)
        self.step_bar.setValue(int(BAR_RANGE * done / total) if total else 0)
        name = dict(STEPS).get(phase, "")
        if phase == "delete" and unit == "seconds":
            self.step_caption.setText(
                f"等待磁带机把目录写入磁带，{format_duration(total - done)}后删除 NAS 源数据"
            )
        elif phase == "delete":
            self.step_caption.setText(f"删除 NAS 源数据  {done:,} / {total:,} 个文件" if total else "核对 NAS 上的文件 …")
        elif phase == "cleanup" or total == 0:
            self.step_caption.setText(name)
        elif unit == "bytes":
            self.step_caption.setText(f"{name}  {format_bytes(done)} / {format_bytes(total)}")
        else:
            self.step_caption.setText(f"{name}  {done:,} / {total:,} 个文件")

    def _update_live(self, snap: dict) -> None:
        now = time.monotonic()
        # Samples from a different job are not comparable (job_done restarts), so start over.
        if self._samples and self._sample_job != snap["job_id"]:
            self._samples.clear()
        self._sample_job = snap["job_id"]
        self._samples.append((now, snap["job_done"]))
        while len(self._samples) > 2 and now - self._samples[0][0] > SPEED_WINDOW:
            self._samples.popleft()

        speed = 0.0
        t0, d0 = self._samples[0]
        if now - t0 >= 1.0:
            speed = (snap["job_done"] - d0) / (now - t0)
        copying = snap["phase"] in ("stage", "tape") and speed > 0
        self.speed_value.setText(f"{speed / 1024 ** 2:.0f} MB/s" if copying else "—")
        self.left_value.setText(
            format_duration((snap["job_total"] - snap["job_done"]) / speed) if copying and snap["job_total"] else "—"
        )
        self.elapsed_value.setText(format_duration(now - self._started_at))

        current = snap["current_file"]
        fm = QFontMetrics(self.file_label.font())
        self.file_label.setText(fm.elidedText(current, Qt.ElideMiddle, max(self.file_label.width() - 8, 50)))
        self.file_label.setToolTip(current)

    def _reset_progress(self) -> None:
        self._samples.clear()
        self._update_steps(None)
        self.percent_label.setText("0%")
        self.job_caption.setText("")
        self.overall_bar.setValue(0)
        self.step_caption.setText("")
        self.step_bar.setRange(0, BAR_RANGE)
        self.step_bar.setValue(0)
        self.file_label.setText("")
        for value in (self.speed_value, self.elapsed_value, self.left_value):
            value.setText("—")
