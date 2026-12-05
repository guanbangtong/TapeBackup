"""The scan window: fills in the tape id by itself and never blocks the rest of the program."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from tape_backup.core import db
from tape_backup.core.media import write_tape_marker
from tape_backup.ui.records import RecordsPage
from tape_backup.ui.tape_scan_dialog import identify
from test_tape_scan import LIHUA, WANGWEI, import_csv, make_cfg, old_backup


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def cfg(tmp_path):
    cfg = make_cfg(tmp_path)
    old_backup(tmp_path / "tape", "LiHua", LIHUA)
    old_backup(tmp_path / "tape", "WangWei", WANGWEI)
    db.connect(cfg.db_path).close()
    return cfg


def test_scan_window_does_not_block_the_other_pages(qapp, cfg, tmp_path):
    import_csv(cfg, tmp_path, [("OLD01", "LiHua"), ("OLD01", "WangWei")])
    page = RecordsPage(cfg)
    page.show()
    page.scan_tape()  # returns at once instead of waiting until the window is closed
    window = page.scan_window
    assert window is not None and window.isVisible()
    assert not window.isModal() and QApplication.activeModalWidget() is None
    assert window.tape_box.currentText() == "OLD01"
    window.start_button.click()
    assert page.is_scanning() or window.result_label.text()
    while page.is_scanning():
        qapp.processEvents()
    qapp.processEvents()
    assert "补充 5 个文件" in window.result_label.text()
    assert sum(j["done_files"] for j in page.jobs) == 5  # the records page refreshed by itself
    window.close()
    page.close()


def test_tape_id_comes_from_the_marker_first(cfg, tmp_path):
    import_csv(cfg, tmp_path, [("OLD01", "LiHua"), ("OLD01", "WangWei")])
    assert identify(cfg)[0] == "OLD01"
    write_tape_marker(cfg.tape_root, "REAL01")
    tape_id, _ids, basis = identify(cfg)
    assert tape_id == "REAL01" and "REAL01" in basis


def test_unknown_tape_leaves_the_id_empty(cfg, tmp_path):
    tape_id, ids, _basis = identify(cfg)
    assert tape_id == "" and ids == []
    import_csv(cfg, tmp_path, [("OLD01", "LiHua"), ("OLD02", "WangWei")])
    tape_id, ids, basis = identify(cfg)
    assert tape_id == "" and ids[:2] == ["OLD01", "OLD02"] and "OLD01" in basis and "OLD02" in basis
