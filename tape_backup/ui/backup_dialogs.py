"""Dialogs of the backup page: insert/confirm a tape, choose the folders where only raw files are deleted."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.copier import is_private_folder, long_path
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


LOADED = Qt.UserRole + 1  # an item whose subfolders have been listed


class RawOnlyDialog(QDialog):
    """Tick the folders of one source where the deletion removes only raw files.

    The tree lists one level at a time (when a folder is expanded), so opening it never walks the whole NAS.
    """

    def __init__(self, source: str, dirs: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.source = source
        self.setWindowTitle("只删 raw 的文件夹")
        self.setMinimumSize(560, 460)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.root = self._new_item(None, os.path.basename(os.path.normpath(source)) or source, ".")
        self.tree.itemExpanded.connect(self._fill)
        self._fill(self.root)
        self.root.setExpanded(True)
        for rel in dirs:
            self._find(rel).setCheckState(0, Qt.Checked)

        ok = QPushButton("确定")
        ok.setProperty("primary", True)
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(label(source, "hint"))
        layout.addWidget(self.tree, 1)
        layout.addLayout(buttons)

    def _new_item(self, parent: QTreeWidgetItem | None, name: str, rel: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem([name])
        item.setData(0, Qt.UserRole, rel)
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)  # not tristate: a folder and its subfolder are chosen separately
        item.setCheckState(0, Qt.Unchecked)
        item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
        if parent is None:
            self.tree.addTopLevelItem(item)
        else:
            parent.addChild(item)
        return item

    def _fill(self, item: QTreeWidgetItem) -> None:
        """List the subfolders of item, once. Links and the private folder are left out."""
        if item.data(0, LOADED):
            return
        item.setData(0, LOADED, True)
        rel = item.data(0, Qt.UserRole)
        folder = self.source if rel == "." else os.path.join(self.source, rel)
        names = []
        try:
            with os.scandir(long_path(folder)) as it:
                for entry in it:
                    try:
                        if entry.is_symlink() or entry.is_junction() or not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if rel == "." and is_private_folder(self.source, entry.name):
                        continue
                    names.append(entry.name)
        except OSError:
            pass  # unreadable: shown without subfolders
        known = {item.child(i).text(0).lower() for i in range(item.childCount())}
        for name in sorted(names, key=str.lower):
            if name.lower() not in known:
                self._new_item(item, name, name if rel == "." else os.path.join(rel, name))
        if item.childCount() == 0:
            item.setChildIndicatorPolicy(QTreeWidgetItem.DontShowIndicatorWhenChildless)

    def _find(self, rel: str) -> QTreeWidgetItem:
        """The item for a saved folder, loading the levels above it; added even if it no longer exists."""
        item = self.root
        if os.path.normpath(rel) in (".", ""):
            return item
        path = ""
        for part in os.path.normpath(rel).split(os.sep):
            self._fill(item)
            item.setExpanded(True)
            path = os.path.join(path, part) if path else part
            child = next((item.child(i) for i in range(item.childCount())
                          if item.child(i).text(0).lower() == part.lower()), None)
            item = child or self._new_item(item, part, path)
        return item

    def dirs(self) -> list[str]:
        """The ticked folders, relative to the source ("." for the whole source)."""
        out, stack = [], [self.root]
        while stack:
            item = stack.pop()
            if item.checkState(0) == Qt.Checked:
                out.append(item.data(0, Qt.UserRole))
            stack.extend(item.child(i) for i in range(item.childCount()))
        return sorted(out, key=str.lower)
