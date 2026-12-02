"""Backup page, left side: the queue of folders to back up and their delete settings."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from ..core import db
from ..core.copier import format_bytes
from ..core.engine import Engine, valid_owner_name
from ..core.source_cleanup import recycle_path
from .style import STATUS_COLORS, card, label, setup_table, status_item
from .backup_dialogs import TITLE, RawOnlyDialog

COL_NAME, COL_SOURCE, COL_SIZE, COL_STATUS, COL_DELETE = range(5)


def scope_text(job: dict) -> str:
    """What the delete cell says next to its tick: how much of the source will be deleted."""
    if not job["delete_source"]:
        return ""
    dirs = db.raw_only_dirs(job)
    return f"{len(dirs)} 处只删 raw" if dirs else "全部"


class DeleteCell(QWidget):
    """Queue cell: tick to delete the source after the backup; the text next to it opens the folders
    where only raw files are deleted."""

    def __init__(self, job: dict, can_tick: bool, can_scope: bool) -> None:
        super().__init__()
        self.check = QCheckBox()
        self.check.setChecked(bool(job["delete_source"]))
        self.check.setEnabled(can_tick)
        self.scope = QPushButton(scope_text(job))
        self.scope.setProperty("flat", True)
        self.scope.setCursor(Qt.PointingHandCursor)
        self.scope.setEnabled(can_scope)
        self.scope.setVisible(bool(job["delete_source"]))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 4, 0)
        layout.setSpacing(4)
        layout.addWidget(self.check)
        layout.addWidget(self.scope)
        layout.addStretch()

    def show_job(self, job: dict) -> None:
        self.scope.setText(scope_text(job))
        self.scope.setVisible(bool(job["delete_source"]))


class QueueMixin:
    """Methods of BackupPage (see backup.py) that manage the queue table."""

    def _build_queue_card(self) -> QWidget:
        self.add_button = QPushButton("添加文件夹…")
        self.add_button.clicked.connect(self.add_folder)
        self.remove_button = QPushButton("移除")
        self.remove_button.setProperty("flat", True)
        self.remove_button.clicked.connect(self.remove_selected)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["名称", "源文件夹", "大小", "状态", "备份后删除源数据"])
        setup_table(self.table)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COL_SOURCE, QHeaderView.Stretch)
        for col, width in ((COL_NAME, 120), (COL_SIZE, 86), (COL_STATUS, 150), (COL_DELETE, 160)):
            header.setSectionResizeMode(col, QHeaderView.Fixed)
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeaderItem(COL_DELETE).setToolTip(
            "勾选后，这个文件夹备份完成并在磁带上核对无误，就把 NAS 上已备份的文件删除，并清空它的回收站。"
        )

        self.queue_hint = label("", "hint")
        self.queue_hint.setWordWrap(True)

        frame, layout = card()
        head = QHBoxLayout()
        head.addWidget(label("待备份", "title"))
        head.addStretch()
        head.addWidget(self.remove_button)
        head.addWidget(self.add_button)
        layout.addLayout(head)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.queue_hint)
        return frame

    def _load_queue(self) -> None:
        try:
            con = db.connect(self.cfg.db_path)
            try:
                jobs = [dict(row) for row in db.queue_jobs(con)]
            finally:
                con.close()
        except Exception as e:  # unreadable data folder: show an empty queue, the settings tab can fix it
            self._append_log(f"无法读取备份队列：{e}")
            jobs = []
        self._jobs = {job["id"]: job for job in jobs}
        selected = self._selected_job_id()

        self.table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            name = QTableWidgetItem(job["owner"])
            name.setData(Qt.UserRole, job["id"])
            source = QTableWidgetItem(job["source_path"])
            source.setToolTip(job["source_path"])
            size = QTableWidgetItem(format_bytes(job["total_bytes"]) if job["scanned"] else "—")
            size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            for col, item in ((COL_NAME, name), (COL_SOURCE, source), (COL_SIZE, size),
                              (COL_STATUS, status_item("wait", "")), (COL_DELETE, QTableWidgetItem())):
                self.table.setItem(row, col, item)
            # Not changeable during a run; a finished job only stays here because it is ticked.
            cell = DeleteCell(job, can_tick=not self._running and job["status"] != "DONE",
                              can_scope=not self._running and not job["source_deleted_at"])
            cell.check.toggled.connect(lambda checked, job_id=job["id"]: self._delete_toggled(job_id, checked))
            cell.scope.clicked.connect(lambda _=False, job_id=job["id"]: self.edit_scope(job_id))
            target = recycle_path(job["source_path"], self.cfg.nas_recycle_dir)
            dirs = db.raw_only_dirs(job)
            cell.setToolTip(
                f"备份完成并在磁带上核对后，删除 {job['source_path']} 里已备份的文件"
                + (f"，并清空 {target}" if target else "") + "。"
                + ("\n只删 raw：" + "、".join(dirs) if dirs else "")
            )
            self.table.setCellWidget(row, COL_DELETE, cell)
            if job["id"] == selected:
                self.table.selectRow(row)
        self._update_status_column(None)
        self._update_idle_text()

    def _selected_job_id(self) -> int | None:
        row = self.table.currentRow()
        item = self.table.item(row, COL_NAME) if row >= 0 else None
        return item.data(Qt.UserRole) if item else None

    def _delete_toggled(self, job_id: int, checked: bool) -> None:
        con = db.connect(self.cfg.db_path)
        try:
            db.set_delete_source(con, job_id, checked)
        finally:
            con.close()
        job = self._jobs[job_id]
        job["delete_source"] = int(checked)
        for row in range(self.table.rowCount()):
            if self.table.item(row, COL_NAME).data(Qt.UserRole) == job_id:
                self.table.cellWidget(row, COL_DELETE).show_job(job)
        self._update_idle_text()

    def edit_scope(self, job_id: int) -> None:
        job = self._jobs.get(job_id)
        if self._running or job is None or not job["delete_source"] or job["source_deleted_at"]:
            return
        dlg = RawOnlyDialog(job["source_path"], db.raw_only_dirs(job), self)
        if dlg.exec() != QDialog.Accepted:
            return
        con = db.connect(self.cfg.db_path)
        try:
            db.set_raw_only_dirs(con, job_id, dlg.dirs())
        finally:
            con.close()
        self._load_queue()

    def _update_status_column(self, snap: dict | None) -> None:
        for row in range(self.table.rowCount()):
            job = self._jobs.get(self.table.item(row, COL_NAME).data(Qt.UserRole))
            if job is None:
                continue
            if self._running and snap is not None and job["id"] == snap["job_id"]:
                if snap["phase"] == "delete":
                    kind, text = "run", "等待删除源数据" if snap["phase_unit"] == "seconds" else "正在删除源数据"
                else:
                    kind, text = "run", f"进行中 {self._job_percent(snap):.0f}%"
            elif job["status"] == "DONE":
                kind, text = "warn", "已备份，待删除源数据"
            elif job["status"] == "RUNNING":
                kind, text = "warn", "未完成，可继续"
            else:
                kind, text = "wait", "等待"
            item = self.table.item(row, COL_STATUS)
            if item.text() != f"●  {text}":
                item.setText(f"●  {text}")
                item.setForeground(QColor(STATUS_COLORS[kind]))

    def _update_idle_text(self) -> None:
        jobs = list(self._jobs.values())
        deleting = sum(1 for job in jobs if job["delete_source"])
        if not jobs:
            title = "没有待备份的文件夹"
        elif any(job["status"] in ("RUNNING", "DONE") for job in jobs):
            title = "有未完成的任务"
        else:
            title = f"{len(jobs)} 个文件夹等待备份"
        self.idle_title.setText(title)
        self.idle_text.setText("")
        self.idle_text.setVisible(False)
        self.queue_hint.setText(f"{deleting} 个文件夹备份后删除源数据" if deleting else "")
        self.queue_hint.setVisible(bool(deleting))

    def add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择要备份的文件夹")
        if not folder:
            return
        folder = os.path.normpath(folder)
        name = os.path.basename(folder)
        if not name:  # a drive root such as E:\
            name, ok = QInputDialog.getText(self, TITLE, "这个位置没有文件夹名，请输入一个名称（例如姓名）：")
            name = name.strip()
            if not ok or not name:
                return
        con = db.connect(self.cfg.db_path)
        moved = False
        try:
            while True:
                if not valid_owner_name(name):
                    QMessageBox.warning(self, TITLE, f"“{name}”不能用作名称（不能含 \\ / : * ? \" < > | ，不能以点或空格结尾）。")
                    return
                history = db.owner_history(con, name)
                if history["active"]:
                    QMessageBox.warning(self, TITLE, f"“{name}”已在队列中，不能重复添加。")
                    return
                # Same name, different folder: mixing two data sets under one name would skip or overwrite files.
                known = {os.path.normcase(os.path.normpath(s)) for s in history["sources"]}
                if not known or os.path.normcase(folder) in known:
                    break
                box = QMessageBox(self)
                box.setWindowTitle(TITLE)
                box.setIcon(QMessageBox.Warning)
                box.setText(
                    f"名称“{name}”以前备份的是另一个位置：\n{history['sources'][0]}\n\n"
                    f"现在选的是：\n{folder}\n\n这两个是同一份数据吗？"
                )
                same = box.addButton("是同一份数据（只是位置变了）", QMessageBox.AcceptRole)
                rename = box.addButton("不是，换一个名称", QMessageBox.ActionRole)
                box.addButton("取消", QMessageBox.RejectRole)
                box.exec()
                if box.clickedButton() is same:
                    moved = True
                    break
                if box.clickedButton() is not rename:
                    return
                name, ok = QInputDialog.getText(self, TITLE, "请输入一个新的名称（例如加上姓名或日期）：", text=name)
                name = name.strip()
                if not ok or not name:
                    return
            if moved:
                # Backup records only count for the folder they were made of, so a moved folder starts over.
                QMessageBox.information(
                    self, TITLE,
                    f"位置变了，无法确认新位置的文件和以前备份的完全一样，所以这次会把 {folder} 里的所有文件"
                    "重新备份一遍。\n磁带上以前的同名文件会保留在记录里，可以照常查询和取回。",
                )
            elif history["archived_files"] > 0:
                QMessageBox.information(
                    self, TITLE,
                    f"“{name}”以前备份过（已有 {history['archived_files']} 个文件在磁带上）。\n"
                    "这次只会备份新增或有变化的文件。",
                )
            elif history["legacy_only"]:
                answer = QMessageBox.question(
                    self, TITLE,
                    f"“{name}”只有一条旧的备份记录，没有文件清单，无法判断哪些文件已经备份过。\n"
                    "继续的话，这个文件夹里的所有文件都会重新备份一遍。\n\n是否继续添加？",
                )
                if answer != QMessageBox.Yes:
                    return
            db.add_job(con, name, folder, delete_source=self.cfg.delete_source_default)
        finally:
            con.close()
        self.refresh()
        self.jobs_changed.emit()

    def remove_selected(self) -> None:
        job = self._jobs.get(self._selected_job_id())
        if job is None:
            QMessageBox.information(self, TITLE, "请先在列表里选中要移除的一行。")
            return
        if job["status"] == "DONE":  # backed up; only the deletion of its source is still pending
            answer = QMessageBox.question(
                self, TITLE,
                f"“{job['owner']}”已经备份完成，只是还没删除 NAS 上的源数据。\n\n移除后不再删除，数据留在 NAS 上。确定吗？",
            )
            if answer != QMessageBox.Yes:
                return
            con = db.connect(self.cfg.db_path)
            try:
                db.set_delete_source(con, job["id"], False)
            finally:
                con.close()
        elif job["status"] == "QUEUED" and not job["scanned"]:
            con = db.connect(self.cfg.db_path)
            try:
                db.remove_queued_job(con, job["id"])
            finally:
                con.close()
        else:
            answer = QMessageBox.question(
                self, TITLE,
                f"“{job['owner']}”已经开始备份。放弃它会删除中转盘上还没写入磁带的副本，不能恢复。\n"
                "已经写入磁带的文件仍会保留在记录里，以后再次备份时会自动跳过。\n\n确定放弃吗？",
            )
            if answer != QMessageBox.Yes:
                return
            try:
                Engine(self.cfg).abandon_job(job["id"])
            except Exception as e:
                QMessageBox.critical(self, TITLE, f"放弃任务失败：{e}")
        self.refresh()
        self.jobs_changed.emit()

    def _confirm_deletions(self) -> bool:
        """Deleting from the NAS cannot be undone: show exactly what will go and ask once."""
        targets = [job for job in self._jobs.values() if job["delete_source"]]
        if not targets:
            return True
        lines = []
        for job in targets:
            lines.append(f"• {job['source_path']}")
            dirs = db.raw_only_dirs(job)
            if dirs:
                lines.append("   只删 raw：" + "、".join(dirs))
            recycle = recycle_path(job["source_path"], self.cfg.nas_recycle_dir)
            if recycle:
                lines.append(f"   回收站 {recycle}（整个清空）")
        box = QMessageBox(self)
        box.setWindowTitle(TITLE)
        box.setIcon(QMessageBox.Warning)
        box.setText(
            "以下文件夹备份完成后，会删除 NAS 上的源数据：\n\n" + "\n".join(lines) + "\n\n"
            "只删除已经在磁带上、且备份后没有改动过的文件；其余文件会留在 NAS 上。\n"
            f"删除前会等待 {self.cfg.delete_delay_minutes:g} 分钟，并在磁带上重新核对。\n\n"
            "删除后无法恢复。确定开始吗？"
        )
        go = box.addButton("开始备份", QMessageBox.AcceptRole)
        box.setDefaultButton(box.addButton("取消", QMessageBox.RejectRole))
        box.exec()
        return box.clickedButton() is go
