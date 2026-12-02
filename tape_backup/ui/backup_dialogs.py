"""Dialogs of the backup page: insert/confirm a tape, choose the folders where only raw files are deleted."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.engine import normalize_tape_id
from .style import label

TITLE = "磁带备份"


class TapePrompt(QDialog):
    """Asks the user to insert or confirm a tape. Closing the window counts as 'stop'."""

    def __init__(self, reason: str, suggested: str | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("需要处理磁带")
        self.setModal(True)
        self.setMinimumWidth(480)

        text = QLabel(reason)
        text.setWordWrap(True)
        self.edit = QLineEdit(suggested or "")
        self.edit.setPlaceholderText("磁带号，例如 MB2FEQ")
        self.edit.textChanged.connect(self._upper)
        self.warning = label("", "hint")

        ok = QPushButton("确定")
        ok.setProperty("primary", True)
        ok.setDefault(True)
        ok.clicked.connect(self._accept)
        stop = QPushButton("停止备份")
        stop.setProperty("danger", True)
        stop.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(stop)
        buttons.addWidget(ok)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(text)
        layout.addWidget(label("磁带号", "hint"))
        layout.addWidget(self.edit)
        layout.addWidget(self.warning)
        layout.addLayout(buttons)

    def _upper(self, text: str) -> None:
        if text != text.upper():
            pos = self.edit.cursorPosition()
            self.edit.setText(text.upper())
            self.edit.setCursorPosition(pos)

    def _accept(self) -> None:
        if normalize_tape_id(self.edit.text()):
            self.accept()
        else:
            self.warning.setText("磁带号只能包含字母、数字、横线和下划线。")

    def tape_id(self) -> str:
        return normalize_tape_id(self.edit.text())


class RawOnlyDialog(QDialog):
    """Pick the folders of one source where the deletion removes only raw files."""

    def __init__(self, source: str, dirs: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.source = source
        self.setWindowTitle("只删 raw 的文件夹")
        self.setMinimumSize(520, 320)
        self.list = QListWidget()
        for d in dirs:
            self.list.addItem(d)

        add = QPushButton("添加…")
        add.clicked.connect(self._add)
        remove = QPushButton("移除")
        remove.setProperty("flat", True)
        remove.clicked.connect(lambda: [self.list.takeItem(self.list.row(i)) for i in self.list.selectedItems()])
        ok = QPushButton("确定")
        ok.setProperty("primary", True)
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(add)
        buttons.addWidget(remove)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(label(source, "hint"))
        layout.addWidget(self.list, 1)
        layout.addLayout(buttons)

    def _add(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择文件夹", self.source)
        if not folder:
            return
        rel = relative_inside(self.source, folder)
        if rel is None:
            QMessageBox.warning(self, self.windowTitle(), f"请选择 {self.source} 里面的文件夹。")
            return
        if not self.list.findItems(rel, Qt.MatchFixedString):  # case-insensitive, like Windows paths
            self.list.addItem(rel)

    def dirs(self) -> list[str]:
        return [self.list.item(i).text() for i in range(self.list.count())]


def relative_inside(source: str, folder: str) -> str | None:
    r"""folder relative to source ("." for source itself), or None when it is not inside source."""
    try:
        rel = os.path.relpath(os.path.normpath(folder), os.path.normpath(source))
    except ValueError:  # another drive
        return None
    if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
        return None
    return rel
