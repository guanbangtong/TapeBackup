"""删除范围（指定文件夹只删 raw）、个人隐私文件夹 <名字>_1、忽略失败记录。所有数据都在 tmp_path。"""

from __future__ import annotations

import os
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import pytest

from tape_backup.core import db, source_cleanup as cleanup
from tape_backup.ui.backup_dialogs import RawOnlyDialog
from tape_backup.ui.backup_queue import COL_DELETE, scope_text
from tape_backup.ui.records import source_cell, status_cell
from test_engine import Env, files_under


@pytest.fixture
def env(tmp_path):
    world = Env(tmp_path)
    world.cfg.delete_delay_minutes = 0
    world.cfg.nas_recycle_dir = ""
    return world


def queue(env, source, dirs=None, delete=True):
    con = db.connect(env.cfg.db_path)
    try:
        job_id = db.add_job(con, Path(source).name, str(source), delete_source=delete)
        if dirs is not None:
            db.set_raw_only_dirs(con, job_id, dirs)
        return job_id
    finally:
        con.close()


def remaining(source) -> set[str]:
    return {rel.replace("\\", "/") for rel in files_under(source)}


SPEC = {
    "keep/a.raw": b"r1",
    "keep/a.txt": b"t1",
    "keep/deep/b.RAW": b"r2",   # 扩展名大小写不同也算 raw
    "keep/deep/b.txt": b"t2",
    "other/c.raw": b"r3",
    "other/c.txt": b"t3",
    "top.txt": b"t4",
}


# ---------------------------------------------------------------- 只删 raw

def test_chosen_folder_keeps_non_raw_rest_is_deleted(env):
    """方案 B：指定的文件夹里只删 raw；没指定的地方照常全删。"""
    source = env.make_source("Owner", SPEC)
    job_id = queue(env, source, ["keep"])
    assert env.run()[0] == "done"
    assert remaining(source) == {"keep/a.txt", "keep/deep/b.txt"}
    row = env.one("SELECT * FROM jobs WHERE id=?", job_id)
    assert (row["deleted_files"], row["kept_files"]) == (5, 0)
    assert any("按设置保留 2 个非 raw 文件" in line for line in env.logs)


def test_no_folder_chosen_deletes_everything_as_before(env):
    source = env.make_source("Owner", SPEC)
    queue(env, source, [])
    assert env.run()[0] == "done"
    assert not Path(source).exists()


def test_whole_source_chosen_deletes_only_raw(env):
    source = env.make_source("Owner", SPEC)
    queue(env, source, ["."])
    assert env.run()[0] == "done"
    assert remaining(source) == {"keep/a.txt", "keep/deep/b.txt", "other/c.txt", "top.txt"}


def test_similar_folder_name_is_not_protected_and_case_is_ignored(env):
    source = env.make_source("Owner", {"data/x.txt": b"1", "data2/y.txt": b"2", "Data/sub/z.raw": b"3"})
    queue(env, source, ["DATA"])
    assert env.run()[0] == "done"
    assert remaining(source) == {"data/x.txt"}


def test_scope_cannot_change_after_deletion(env):
    source = env.make_source("Owner", {"a.txt": b"1"})
    job_id = queue(env, source, [])
    assert env.run()[0] == "done"
    con = db.connect(env.cfg.db_path)
    try:
        db.set_raw_only_dirs(con, job_id, ["x"])
        assert db.raw_only_dirs(con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()) == []
    finally:
        con.close()


def test_raw_only_dirs_parsing():
    assert db.raw_only_dirs({"raw_only_dirs": "a\\b\nc"}) == ["a\\b", "c"]
    assert db.raw_only_dirs({"raw_only_dirs": ""}) == []


def test_set_raw_only_dirs_cleans_input(tmp_path):
    con = db.connect(str(tmp_path / "d" / "x.db"))
    try:
        job_id = db.add_job(con, "Owner", str(tmp_path), delete_source=True)
        db.set_raw_only_dirs(con, job_id, ["b/", "a\\x\\", "B", "."])
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        assert db.raw_only_dirs(row) == [".", "a\\x", "b"]
    finally:
        con.close()


@pytest.mark.parametrize("rel, dirs, expected", [
    ("keep\\a.txt", ["keep"], True),
    ("keep", ["keep"], False),            # 和文件夹同名的文件不在文件夹“里面”
    ("keeper\\a.txt", ["keep"], False),
    ("a.txt", ["."], True),
    ("a\\b\\c.txt", ["a\\b"], True),
    ("a\\bc\\c.txt", ["a\\b"], False),
    ("x.txt", [], False),
])
def test_in_folders(rel, dirs, expected):
    assert cleanup.in_folders(rel, dirs) is expected


# ---------------------------------------------------------------- 个人隐私文件夹

def test_private_folder_is_skipped_by_backup_and_deletion(env):
    source = env.make_source("Owner", {
        "a.txt": b"1",
        "Owner_1/secret.raw": b"s",
        "sub/Owner_1/inner.txt": b"2",   # 只有顶层那个才是隐私文件夹
        "Owner_10/x.txt": b"3",
    })
    job_id = queue(env, source, [])
    assert env.run()[0] == "done"
    row = env.one("SELECT * FROM jobs WHERE id=?", job_id)
    assert row["failed_files"] == 0
    backed_up = {r["rel_path"] for r in env.rows("SELECT rel_path FROM files WHERE job_id=?", job_id)}
    assert backed_up == {"a.txt", "sub\\Owner_1\\inner.txt", "Owner_10\\x.txt"}
    assert remaining(source) == {"Owner_1/secret.raw"}   # 没备份，也没删
    assert row["kept_files"] == 0
    assert any("跳过个人隐私文件夹：Owner_1" in line for line in env.logs)


# ---------------------------------------------------------------- 忽略失败记录

def add_failed(env, job_id):
    con = db.connect(env.cfg.db_path)
    try:
        with con:
            con.execute("INSERT INTO files(job_id, rel_path, size, kind, status, error) "
                        "VALUES (?, 'Owner_1\\', 0, 'nonraw', 'FAILED', 'WinError 59')", (job_id,))
            con.execute("UPDATE jobs SET failed_files=1 WHERE id=?", (job_id,))
    finally:
        con.close()


def test_ignore_failed_turns_job_into_done(env):
    source = env.make_source("Owner", {"a.txt": b"1"})
    job_id = queue(env, source, delete=False)
    assert env.run()[0] == "done"
    add_failed(env, job_id)
    con = db.connect(env.cfg.db_path)
    try:
        assert status_cell(con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())[0] == "warn"
        assert db.ignore_failed_files(con, job_id) == 1
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        assert row["failed_files"] == 0
        assert status_cell(row) == ("ok", "完成")
        assert db.failed_files(con, job_id) == []
        assert row["done_files"] == 1   # 备份成功的记录不受影响
    finally:
        con.close()


def test_ignore_failed_refuses_unfinished_job(env):
    source = env.make_source("Owner", {"a.txt": b"1"})
    job_id = queue(env, source, delete=False)
    add_failed(env, job_id)   # 任务还在排队
    con = db.connect(env.cfg.db_path)
    try:
        assert db.ignore_failed_files(con, job_id) == 0
        assert len(db.failed_files(con, job_id)) == 1
    finally:
        con.close()


# ---------------------------------------------------------------- 界面

@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_scope_text():
    assert scope_text({"delete_source": 0, "raw_only_dirs": "a"}) == ""
    assert scope_text({"delete_source": 1, "raw_only_dirs": ""}) == "全部"
    assert scope_text({"delete_source": 1, "raw_only_dirs": "a\nb"}) == "2 处只删 raw"


def items_by_rel(dlg):
    out, stack = {}, [dlg.root]
    while stack:
        item = stack.pop()
        out[item.data(0, 256)] = item  # Qt.UserRole
        stack.extend(item.child(i) for i in range(item.childCount()))
    return out


def test_folder_tree_lists_one_level_and_ticks_several(qapp, tmp_path):
    from PySide6.QtCore import Qt
    src = tmp_path / "Owner"
    for d in ("raw_data/2025", "Analysis", "Owner_1/secret", "sub/Owner_1"):
        (src / d).mkdir(parents=True)
    (src / "notes.txt").write_text("x")
    dlg = RawOnlyDialog(str(src), [])
    top = [dlg.root.child(i).text(0) for i in range(dlg.root.childCount())]
    assert top == ["Analysis", "raw_data", "sub"]          # 文件不列；顶层隐私文件夹不列；按名字排序
    raw = next(dlg.root.child(i) for i in range(dlg.root.childCount()) if dlg.root.child(i).text(0) == "raw_data")
    assert raw.childCount() == 0                             # 展开前不读下一层
    raw.setExpanded(True)
    assert [raw.child(i).text(0) for i in range(raw.childCount())] == ["2025"]
    raw.child(0).setCheckState(0, Qt.Checked)
    items_by_rel(dlg)["Analysis"].setCheckState(0, Qt.Checked)
    assert dlg.dirs() == ["Analysis", os.path.join("raw_data", "2025")]
    dlg.root.setCheckState(0, Qt.Checked)
    assert "." in dlg.dirs()


def test_folder_tree_shows_saved_choices_even_if_gone(qapp, tmp_path):
    src = tmp_path / "Owner"
    (src / "a" / "b").mkdir(parents=True)
    dlg = RawOnlyDialog(str(src), ["A\\B", "gone"])           # 大小写不同；已不存在的也要显示出来
    assert sorted(dlg.dirs(), key=str.lower) == sorted([os.path.join("a", "b"), "gone"], key=str.lower)
    by_rel = items_by_rel(dlg)
    assert os.path.join("a", "b") in by_rel and "gone" in by_rel
    assert len([r for r in by_rel if r.lower() == "a"]) == 1  # 没有重复的 a


def test_queue_cell_ticks_and_shows_scope(qapp, env):
    from tape_backup.ui.backup import BackupPage
    source = env.make_source("Owner", {"a.raw": b"1"})
    job_id = queue(env, source, ["raw_data"])
    page = BackupPage(env.cfg)
    cell = page.table.cellWidget(0, COL_DELETE)
    assert cell.check.isChecked() and cell.check.isEnabled()
    assert cell.scope.text() == "1 处只删 raw" and not cell.scope.isHidden()
    cell.check.setChecked(False)
    assert env.one("SELECT delete_source FROM jobs WHERE id=?", job_id)["delete_source"] == 0
    assert cell.scope.isHidden()
    cell.check.setChecked(True)
    assert cell.scope.text() == "1 处只删 raw" and not cell.scope.isHidden()
    page._running = True
    page.edit_scope(job_id)   # 运行中不打开对话框，什么也不改
    assert db.raw_only_dirs(env.one("SELECT * FROM jobs WHERE id=?", job_id)) == ["raw_data"]
    page._running = False
    page.close()


def test_records_column_shows_scope():
    base = {"source_deleted_at": None, "delete_source": 1, "raw_only_dirs": "a\nb",
            "deleted_files": 0, "deleted_bytes": 0, "kept_files": 0}
    assert source_cell(base)[:2] == ("warn", "待删除 · 2 处只删 raw")
    assert source_cell({**base, "raw_only_dirs": ""})[:2] == ("warn", "待删除")
    done = {**base, "source_deleted_at": "2026-12-02 10:00:00", "deleted_files": 3}
    kind, text, tip = source_cell(done)
    assert (kind, text) == ("ok", "已删除 · 2 处只删 raw") and "只删 raw：a、b" in tip
