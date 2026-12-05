"""Records page: what has been backed up, when, to which tape."""

from __future__ import annotations

import csv
import sqlite3

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import db
from ..core.config import Config
from ..core.copier import format_bytes
from .style import auto_width, bulk_update, label, page_margins, setup_table, status_item
from .tape_scan_dialog import TapeScanDialog

HEADERS = ["日期", "名称", "磁带号", "大小", "文件数", "批次", "状态", "NAS 源数据", "源文件夹"]
LEGACY_COLUMNS = {"date", "tape_id", "owner", "size_tb"}


class NumItem(QTableWidgetItem):
    """Shows text but sorts by a number."""

    def __init__(self, text: str, number: float) -> None:
        super().__init__(text)
        self.setData(Qt.UserRole, number)
        self.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)

    def __lt__(self, other: QTableWidgetItem) -> bool:  # type: ignore[override]
        return self.data(Qt.UserRole) < other.data(Qt.UserRole)


def status_text(job: sqlite3.Row) -> str:
    return status_cell(job)[1]


def status_cell(job: sqlite3.Row) -> tuple[str, str]:
    if job["legacy"]:
        return "wait", "旧记录"
    s = job["status"]
    if s == "DONE":
        if job["failed_files"] > 0:
            return "warn", f"完成，{job['failed_files']} 个文件失败"
        return "ok", "完成"
    kind, text = {"RUNNING": ("run", "未完成"), "QUEUED": ("wait", "等待中"), "CANCELLED": ("wait", "已放弃")}.get(s, ("wait", s))
    return kind, text


def source_cell(job: sqlite3.Row) -> tuple[str, str, str]:
    """(kind, text, tooltip) for the NAS source column; kind is '' for an empty cell."""
    dirs = db.raw_only_dirs(job)
    scope = f" · {len(dirs)} 处只删 raw" if dirs else ""
    scope_tip = "只删 raw：" + "、".join(dirs) if dirs else ""
    if job["source_deleted_at"]:
        tip = (f"删除了 {job['deleted_files']} 个文件，{format_bytes(job['deleted_bytes'])}；"
               f"保留 {job['kept_files']} 个（备份后新增或改动过）\n"
               + (scope_tip + "\n" if dirs else "")
               + f"{job['source_deleted_at']}")
        return "ok", "已删除" + scope, tip
    if job["delete_source"] == 1:
        return "warn", "待删除" + scope, scope_tip
    return "", "", ""


def source_text(job: sqlite3.Row) -> str:
    return source_cell(job)[1]


def job_matches(job: sqlite3.Row, words: list[str]) -> bool:
    """True if every word (lower case) appears in the job's name, tape ids or source folder."""
    text = f"{job['owner']} {job['tapes'] or ''} {job['source_path']}".lower()
    return all(w in text for w in words)


def make_table(headers: list[str], multi_select: bool = False) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    setup_table(t, multi_select=multi_select)
    return t


class RecordsPage(QWidget):
    records_changed = Signal()

    def __init__(self, cfg: Config, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.cfg = cfg
        self.con: sqlite3.Connection | None = None
        self.db_path = ""
        self.jobs: list[sqlite3.Row] = []
        self.tape_count = 0
        self.scan_window: TapeScanDialog | None = None

        self.table = make_table(HEADERS)
        self.table.setSortingEnabled(True)
        header = self.table.horizontalHeader()
        auto_width(self.table, *range(len(HEADERS) - 1))
        header.setSectionResizeMode(len(HEADERS) - 1, QHeaderView.Interactive)
        header.setStretchLastSection(True)  # source folder takes the rest, never below 160 px
        self.table.setColumnWidth(len(HEADERS) - 1, 160)
        header.setMinimumSectionSize(60)

        self.tape_table = make_table(["磁带号", "已写入", "最近使用"])
        self.tape_table.setSortingEnabled(True)
        tape_header = self.tape_table.horizontalHeader()
        tape_header.setStretchLastSection(False)
        tape_header.setSectionResizeMode(0, QHeaderView.Stretch)
        auto_width(self.tape_table, 1, 2)

        self.find = QLineEdit()
        self.find.setPlaceholderText("查找名称、磁带号或文件夹")
        self.find.setClearButtonEnabled(True)
        self.find.setMinimumWidth(230)

        self.refresh_button = QPushButton("刷新")
        self.import_button = QPushButton("导入旧记录…")
        self.scan_button = QPushButton("扫描磁带…")
        self.export_button = QPushButton("导出 CSV…")
        self.failed_button = QPushButton("查看失败的文件")
        self.restore_button = QPushButton("取回整个备份…")
        self.failed_button.setEnabled(False)
        self.restore_button.setEnabled(False)

        self.status = label("", "hint")
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(label("备份记录", "title"))
        top.addSpacing(4)
        top.addWidget(self.status)
        top.addStretch(1)
        top.addWidget(self.find)
        top.addSpacing(4)
        for b in (self.refresh_button, self.import_button, self.scan_button, self.export_button, self.failed_button, self.restore_button):
            top.addWidget(b)

        side = QWidget()
        side.setFixedWidth(300)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(8)
        side_layout.addWidget(label("磁带一览", "title"))
        side_layout.addWidget(self.tape_table, 1)

        body = QHBoxLayout()
        body.setSpacing(12)
        body.addWidget(self.table, 1)
        body.addWidget(side)

        layout = QVBoxLayout(self)
        page_margins(layout)
        layout.addLayout(top)
        layout.addLayout(body, 1)

        self.refresh_button.clicked.connect(self.refresh)
        self.import_button.clicked.connect(lambda: self.import_legacy())
        self.scan_button.clicked.connect(self.scan_tape)
        self.export_button.clicked.connect(lambda: self.export_csv())
        self.failed_button.clicked.connect(self.show_failed)
        self.restore_button.clicked.connect(self.restore)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.find.textChanged.connect(self._apply_find)

        self.refresh()

    # ------------------------------------------------------------ data

    def _connect(self) -> sqlite3.Connection:
        if self.con is None or self.db_path != self.cfg.db_path:
            if self.con is not None:
                self.con.close()
            self.con = db.connect(self.cfg.db_path)
            self.db_path = self.cfg.db_path
        return self.con

    def refresh(self) -> None:
        selected = self.selected_job()
        selected_id = selected["id"] if selected else None
        try:
            con = self._connect()
            self.jobs = db.list_jobs(con)
            tapes = db.list_tapes(con)
        except Exception as e:
            self.status.setText(f"无法读取记录数据库：{e}")
            return

        t = self.table
        with bulk_update(t):
            t.setRowCount(len(self.jobs))
            for i, j in enumerate(self.jobs):
                stamp = (j["finished_at"] or j["created_at"])[:16]  # no seconds
                no_list = j["legacy"] and not j["done_files"]  # an old record without a file list
                files = "—" if no_list else str(j["done_files"])
                cells = [
                    QTableWidgetItem(stamp),
                    QTableWidgetItem(j["owner"]),
                    QTableWidgetItem(j["tapes"] or ""),
                    NumItem(format_bytes(j["done_bytes"]), j["done_bytes"]),
                    NumItem(files, -1 if no_list else j["done_files"]),
                    NumItem(str(j["batch_count"]), j["batch_count"]),
                    status_item(*status_cell(j)),
                    QTableWidgetItem(),
                    QTableWidgetItem(j["source_path"]),
                ]
                kind, text, tip = source_cell(j)
                if kind:
                    cells[7] = status_item(kind, text)
                    cells[7].setToolTip(tip)
                cells[0].setData(Qt.UserRole, i)  # index into self.jobs, survives sorting
                cells[8].setToolTip(j["source_path"])
                for col, item in enumerate(cells):
                    t.setItem(i, col, item)
        t.sortByColumn(0, Qt.DescendingOrder)
        if selected_id is not None:
            for r in range(t.rowCount()):
                if self.jobs[t.item(r, 0).data(Qt.UserRole)]["id"] == selected_id:
                    t.selectRow(r)
                    break

        tt = self.tape_table
        with bulk_update(tt):
            tt.setRowCount(len(tapes))
            for i, r in enumerate(tapes):
                tt.setItem(i, 0, QTableWidgetItem(r["tape_id"]))
                tt.setItem(i, 1, NumItem(format_bytes(r["bytes"] or 0), r["bytes"] or 0))
                tt.setItem(i, 2, QTableWidgetItem((r["last_used"] or "")[:10]))

        self.tape_count = len(tapes)
        self._apply_find()

    def _words(self) -> list[str]:
        return self.find.text().lower().split()

    def visible_jobs(self) -> list[sqlite3.Row]:
        """The records the find box lets through, newest first."""
        words = self._words()
        return [j for j in self.jobs if job_matches(j, words)]

    def _apply_find(self) -> None:
        """Hide the rows that do not match the find box."""
        words = self._words()
        t = self.table
        shown = 0
        with bulk_update(t):
            for r in range(t.rowCount()):
                hide = not job_matches(self.jobs[t.item(r, 0).data(Qt.UserRole)], words)
                t.setRowHidden(r, hide)
                shown += not hide
        for index in t.selectionModel().selectedRows():
            if t.isRowHidden(index.row()):
                t.clearSelection()
                break
        if words:
            self.status.setText(f"找到 {shown} 条（共 {len(self.jobs)} 条）")
        else:
            self.status.setText(f"共 {len(self.jobs)} 条，{self.tape_count} 盘磁带")
        self._selection_changed()

    def selected_job(self) -> sqlite3.Row | None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        return self.jobs[self.table.item(rows[0].row(), 0).data(Qt.UserRole)]

    def _selection_changed(self) -> None:
        job = self.selected_job()
        self.failed_button.setEnabled(bool(job and job["failed_files"] > 0))
        self.restore_button.setEnabled(bool(job and job["done_files"] > 0))

    # ------------------------------------------------------------ actions

    def import_legacy(self, path: str | None = None) -> bool:
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, "选择旧的 archive_index.csv", "", "CSV 文件 (*.csv)")
            if not path:
                return False
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                header = set(next(csv.reader(f), []))
            if not LEGACY_COLUMNS <= {h.strip() for h in header}:
                raise ValueError("第一行应包含 date, tape_id, owner, size_tb 这几列")
            imported, skipped = db.import_legacy_csv(self._connect(), path)
        except (OSError, UnicodeDecodeError, csv.Error, ValueError) as e:
            QMessageBox.warning(
                self, "导入旧记录", f"这个文件的格式不对，无法导入。\n请选择旧版程序生成的 archive_index.csv。\n\n{e}"
            )
            return False
        QMessageBox.information(self, "导入旧记录", f"导入 {imported} 条，跳过 {skipped} 条重复")
        self.refresh()
        self.records_changed.emit()
        return True

    def scan_tape(self) -> None:
        """Open the scan window without blocking: the other pages stay usable during a scan."""
        if self.scan_window is None:
            self.scan_window = TapeScanDialog(self.cfg, self)
            self.scan_window.scan_done.connect(self._scan_done)
        window = self.scan_window
        if not window.is_running():
            window.detect()
        window.show()
        window.raise_()
        window.activateWindow()

    def is_scanning(self) -> bool:
        return self.scan_window is not None and self.scan_window.is_running()

    def _scan_done(self) -> None:
        self.refresh()
        self.records_changed.emit()

    def export_csv(self, path: str | None = None) -> bool:
        jobs = self.visible_jobs()  # what the find box shows; everything when it is empty
        if not jobs:
            QMessageBox.information(self, "导出", "当前没有记录可导出。")
            return False
        if path is None:
            path, _ = QFileDialog.getSaveFileName(self, "导出 CSV", "备份记录.csv", "CSV 文件 (*.csv)")
            if not path:
                return False
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:  # BOM so Excel reads Chinese correctly
                w = csv.writer(f)
                w.writerow(HEADERS)
                for j in jobs:
                    w.writerow([
                        j["finished_at"] or j["created_at"], j["owner"], j["tapes"] or "", j["done_bytes"],
                        "" if j["legacy"] and not j["done_files"] else j["done_files"], j["batch_count"], status_text(j), source_text(j), j["source_path"],
                    ])
        except OSError as e:
            QMessageBox.warning(self, "导出", f"无法写入文件：\n{e}")
            return False
        self.status.setText(f"已导出 {len(jobs)} 条到 {path}")
        return True

    def failed_dialog(self, job: sqlite3.Row) -> QDialog:
        rows = db.failed_files(self._connect(), job["id"])
        dlg = QDialog(self)
        dlg.setWindowTitle(f"失败的文件 - {job['owner']}")
        dlg.resize(820, 420)
        table = make_table(["文件", "大小", "原因"])
        with bulk_update(table):
            table.setRowCount(len(rows))
            for i, r in enumerate(rows):
                table.setItem(i, 0, QTableWidgetItem(r["rel_path"]))
                table.setItem(i, 1, NumItem(format_bytes(r["size"]), r["size"]))
                table.setItem(i, 2, QTableWidgetItem(r["error"] or ""))
        fh = table.horizontalHeader()
        fh.setStretchLastSection(False)
        fh.setSectionResizeMode(0, QHeaderView.Stretch)
        auto_width(table, 1)
        fh.setSectionResizeMode(2, QHeaderView.Stretch)
        close = QPushButton("关闭")
        close.clicked.connect(dlg.accept)
        ignore = QPushButton("忽略")
        ignore.setProperty("flat", True)
        ignore.setEnabled(job["status"] == "DONE" and bool(rows))
        ignore.clicked.connect(lambda: self._ignore_failed(job, len(rows), dlg))
        note = label(f"共 {len(rows)} 个文件没有备份成功（读取失败）。这些文件不在磁带上。", "hint")
        buttons = QHBoxLayout()
        buttons.addWidget(ignore)
        buttons.addStretch()
        buttons.addWidget(close)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(note)
        layout.addWidget(table, 1)
        layout.addLayout(buttons)
        return dlg

    def _ignore_failed(self, job: sqlite3.Row, count: int, dlg: QDialog) -> None:
        answer = QMessageBox.question(
            dlg, "忽略失败的文件",
            f"删除这 {count} 条失败记录，{job['owner']} 的这次备份显示为“完成”。\n这些文件仍然不在磁带上。",
        )
        if answer != QMessageBox.Yes:
            return
        db.ignore_failed_files(self._connect(), job["id"])
        dlg.accept()
        self.refresh()
        self.records_changed.emit()

    def show_failed(self) -> None:
        job = self.selected_job()
        if job:
            self.failed_dialog(job).exec()

    def restore(self) -> None:
        job = self.selected_job()
        if not job:
            return
        from .restore_dialog import RestoreDialog

        rows = db.files_of_job(self._connect(), job["id"])
        RestoreDialog(self.cfg, rows, self).exec()
