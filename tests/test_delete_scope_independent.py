"""独立测试：按需求（未看实现）检查"选定文件夹只删 raw"、私有文件夹 <名>_1、忽略失败文件。

所有数据都在 pytest 的 tmp_path 内。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tape_backup import db
from test_engine import Env, files_under, read, write


@pytest.fixture
def env(tmp_path):
    world = Env(tmp_path)
    world.cfg.delete_delay_minutes = 0
    world.cfg.nas_recycle_dir = ""
    return world


# ---------------------------------------------------------------- helpers

def sql(env, statement, *args):
    con = db.connect(env.cfg.db_path)
    try:
        with con:
            con.execute(statement, args)
    finally:
        con.close()


def enqueue(env, source, delete=False, owner="Owner"):
    con = db.connect(env.cfg.db_path)
    try:
        return db.add_job(con, owner, str(source), delete_source=delete)
    finally:
        con.close()


def set_dirs(env, job_id, dirs):
    con = db.connect(env.cfg.db_path)
    try:
        db.set_raw_only_dirs(con, job_id, dirs)
    finally:
        con.close()


def job(env, job_id):
    return env.one("SELECT * FROM jobs WHERE id=?", job_id)


def left(source) -> set[str]:
    """源文件夹里还剩下的文件（相对路径，小写，反斜杠）。"""
    return {k.lower() for k in files_under(source)}


def keys(*rels) -> set[str]:
    return {r.replace("/", "\\").lower() for r in rels}


def b(rel: str, n: int = 100) -> bytes:
    return (rel.encode("utf-8") * (n // max(1, len(rel)) + 1))[:n]


def run_with_scope(env, spec, dirs, owner="Owner", folder=None):
    """一步完成：建源、建任务（备份后删除）、设范围、跑一次（含删除）。"""
    source = Path(env.make_source(folder or owner, spec))
    job_id = enqueue(env, source, delete=True, owner=owner)
    if dirs is not None:
        set_dirs(env, job_id, dirs)
    status = env.run()
    assert status[0] == "done", status
    return source, job_id


def backup_then_scope(env, spec, dirs, owner="Owner"):
    """先只备份（不删），返回后由调用方改动源，再 delete_now() 触发删除。"""
    source = Path(env.make_source(owner, spec))
    job_id = enqueue(env, source, delete=False, owner=owner)
    assert env.run()[0] == "done"
    if dirs is not None:
        set_dirs(env, job_id, dirs)
    return source, job_id


def delete_now(env, job_id):
    sql(env, "UPDATE jobs SET delete_source=1 WHERE id=?", job_id)
    status = env.run()
    assert status[0] == "done", status
    assert job(env, job_id)["source_deleted_at"], "删除没有执行"


MIXED = ["keep/a.raw", "keep/a.txt", "keep/deep/b.RAW", "keep/deep/b.docx",
         "other/c.raw", "other/c.txt", "root.txt", "root.raw"]


# ---------------------------------------------------------------- 1. 范围的基本语义

def test_no_scope_deletes_everything(env):
    spec = {r: b(r) for r in MIXED}
    source, job_id = run_with_scope(env, spec, None)
    assert not source.exists() or left(source) == set()
    r = job(env, job_id)
    assert r["deleted_files"] == len(spec)
    assert r["deleted_bytes"] == sum(len(v) for v in spec.values())


def test_empty_scope_list_deletes_everything(env):
    spec = {r: b(r) for r in MIXED}
    source, job_id = run_with_scope(env, spec, [])
    assert not source.exists() or left(source) == set()


def test_scope_keeps_nonraw_inside_deletes_rest(env):
    spec = {r: b(r) for r in MIXED}
    source, job_id = run_with_scope(env, spec, ["keep"])
    # 选定文件夹内（任意深度）只删 raw（扩展名不分大小写），其他都留
    assert left(source) == keys("keep/a.txt", "keep/deep/b.docx")
    for rel in ("keep/a.txt", "keep/deep/b.docx"):
        assert read(source / rel) == spec[rel]
    r = job(env, job_id)
    assert r["deleted_files"] == 6
    assert r["source_deleted_at"]


def test_scope_dot_means_whole_source(env):
    spec = {r: b(r) for r in MIXED}
    source, _ = run_with_scope(env, spec, ["."])
    assert left(source) == keys("keep/a.txt", "keep/deep/b.docx", "other/c.txt", "root.txt")


@pytest.mark.parametrize("given", ["KEEP", "Keep/", "keep\\", "./keep", "keep/deep/.."])
def test_scope_spelling_variants(env, given):
    spec = {r: b(r) for r in MIXED}
    source, _ = run_with_scope(env, spec, [given])
    assert left(source) == keys("keep/a.txt", "keep/deep/b.docx")


def test_scope_case_insensitive_on_disk_side(env):
    # 磁盘上是 "Data\Sub"，选择时写 "data/SUB"
    spec = {r: b(r) for r in ["Data/Sub/x.txt", "Data/Sub/y.Raw", "Data/z.txt"]}
    source, _ = run_with_scope(env, spec, ["data/SUB"])
    assert left(source) == keys("Data/Sub/x.txt")


def test_scope_whole_component_only(env):
    spec = {r: b(r) for r in [
        "data/in.txt",          # 受保护
        "data2/x.txt",          # 不受保护：名字只是前缀相同
        "data.txt",
        "mydata/y.txt",
        "sub/data/z.txt",       # 选的是根下的 data，不是任意层的 data
    ]}
    source, _ = run_with_scope(env, spec, ["data"])
    assert left(source) == keys("data/in.txt")


def test_scope_prefix_choice_does_not_protect_longer_name(env):
    spec = {r: b(r) for r in ["dat/a.txt", "data/b.txt"]}
    source, _ = run_with_scope(env, spec, ["dat"])
    assert left(source) == keys("dat/a.txt")


def test_scope_pointing_at_a_file_protects_nothing_else(env):
    # 选了一个其实是文件的路径：其他文件照常删除；该文件本身是非 raw，最多被保留
    spec = {r: b(r) for r in ["notes.txt", "x.txt", "y.raw"]}
    source, _ = run_with_scope(env, spec, ["notes.txt"])
    assert left(source) <= keys("notes.txt")


def test_nested_scope_subfolder_only(env):
    spec = {r: b(r) for r in ["a/x.txt", "a/x.raw", "a/b/y.txt", "a/b/y.raw", "a/b/c/z.txt", "a/b/c/z.raw",
                              "a/bb/w.txt"]}
    source, _ = run_with_scope(env, spec, ["a/b"])
    assert left(source) == keys("a/b/y.txt", "a/b/c/z.txt")


def test_overlapping_scopes(env):
    spec = {r: b(r) for r in ["a/x.txt", "a/x.raw", "a/b/y.txt", "a/b/y.raw", "c/z.txt"]}
    source, _ = run_with_scope(env, spec, ["a/b", "a", "A"])
    assert left(source) == keys("a/x.txt", "a/b/y.txt")


def test_several_disjoint_scopes(env):
    spec = {r: b(r) for r in ["p/1.txt", "p/1.raw", "q/2.txt", "q/2.raw", "r/3.txt", "r/3.raw"]}
    source, _ = run_with_scope(env, spec, ["p", "r"])
    assert left(source) == keys("p/1.txt", "r/3.txt")


def test_scope_that_does_not_exist_changes_nothing(env):
    spec = {r: b(r) for r in ["a.txt", "a.raw"]}
    source, _ = run_with_scope(env, spec, ["no_such_folder"])
    assert left(source) == set()


def test_scope_escaping_source_protects_nothing_and_touches_nothing_outside(env):
    sibling = env.nas / "Neighbour"
    write(sibling / "n.raw", b"neighbour raw")
    write(sibling / "n.txt", b"neighbour txt")
    spec = {r: b(r) for r in ["a.txt", "a.raw"]}
    source, _ = run_with_scope(env, spec, ["../Neighbour", ".."])
    assert left(sibling) == keys("n.raw", "n.txt")
    # 越界的选择不能让源内文件被保护以外的方式处理：要么全删，要么（把 ".." 当成整体）只留非 raw
    assert left(source) in (set(), keys("a.txt"))


def test_uppercase_and_mixed_raw_extensions(env):
    spec = {r: b(r) for r in ["k/A.RAW", "k/b.Raw", "k/c.raw.txt", "k/d.txt.raw", "k/e.rawx", "k/zero.raw"]}
    spec["k/zero.raw"] = b""
    source, _ = run_with_scope(env, spec, ["k"])
    assert left(source) == keys("k/c.raw.txt", "k/e.rawx")


def test_custom_raw_extensions_config_case(env):
    env.cfg.raw_extensions = [".RAW", ".Wiff"]
    spec = {r: b(r) for r in ["k/a.raw", "k/b.wiff", "k/c.WIFF", "k/d.txt", "out/e.txt"]}
    source, _ = run_with_scope(env, spec, ["k"])
    assert left(source) == keys("k/d.txt")


def test_scope_with_unicode_folder(env):
    spec = {r: b(r) for r in ["原始数据/样本.raw", "原始数据/记录.xlsx", "其他/说明.txt"]}
    source, _ = run_with_scope(env, spec, ["原始数据"])
    assert left(source) == keys("原始数据/记录.xlsx")


# ---------------------------------------------------------------- 2. 旧安全规则在范围内仍成立

@pytest.mark.parametrize("change", ["size", "mtime", "content_same_size"])
def test_changed_raw_inside_scope_is_kept(env, change):
    spec = {r: b(r, 300) for r in ["keep/r.raw", "keep/t.txt", "keep/s.raw", "out/o.raw"]}
    source, job_id = backup_then_scope(env, spec, ["keep"])
    p = source / "keep/r.raw"
    if change == "size":
        write(p, b"changed" * 100)
    elif change == "mtime":
        st = os.stat(p)
        os.utime(p, (st.st_atime, st.st_mtime + 3600))
    else:
        data = bytearray(read(p))
        data[0] ^= 0xFF
        st = os.stat(p)
        write(p, bytes(data))
        os.utime(p, (st.st_atime, st.st_mtime + 10))
    delete_now(env, job_id)
    assert left(source) == keys("keep/r.raw", "keep/t.txt")


def test_changed_file_outside_scope_is_kept(env):
    spec = {r: b(r, 300) for r in ["keep/t.txt", "out/o.txt", "out/p.txt"]}
    source, job_id = backup_then_scope(env, spec, ["keep"])
    write(source / "out/o.txt", b"new version, longer than before" * 20)
    delete_now(env, job_id)
    assert left(source) == keys("keep/t.txt", "out/o.txt")


def test_added_after_backup_inside_scope_is_kept(env):
    spec = {r: b(r) for r in ["keep/r.raw", "keep/t.txt"]}
    source, job_id = backup_then_scope(env, spec, ["keep"])
    write(source / "keep/new.raw", b"not on tape")
    write(source / "keep/deep/new2.RAW", b"not on tape either")
    delete_now(env, job_id)
    assert left(source) == keys("keep/t.txt", "keep/new.raw", "keep/deep/new2.raw")


def test_failed_record_inside_scope_is_kept(env):
    spec = {r: b(r) for r in ["keep/r.raw", "keep/bad.raw", "keep/t.txt"]}
    source, job_id = backup_then_scope(env, spec, ["keep"])
    sql(env, "UPDATE files SET status='FAILED' WHERE job_id=? AND rel_path=?", job_id, "keep\\bad.raw")
    delete_now(env, job_id)
    assert left(source) == keys("keep/bad.raw", "keep/t.txt")


def test_real_failed_raw_inside_scope_is_kept(env):
    # 文件比中转盘还大 -> 真实的 FAILED
    spec = {"keep/big.raw": b("big", 200_000), "keep/s.raw": b("s", 1000), "keep/t.txt": b("t", 1000),
            "out/o.raw": b("o", 1000)}
    env.stage_cap = 100_000
    source, job_id = run_with_scope(env, spec, ["keep"])
    assert env.file_row("keep\\big.raw", job_id)["status"] == "FAILED"
    assert left(source) == keys("keep/big.raw", "keep/t.txt")
    assert read(source / "keep/big.raw") == spec["keep/big.raw"]


def test_scope_set_after_backup_before_deletion_is_used(env):
    spec = {r: b(r) for r in MIXED}
    source, job_id = backup_then_scope(env, spec, ["keep"])
    delete_now(env, job_id)
    assert left(source) == keys("keep/a.txt", "keep/deep/b.docx")


# ---------------------------------------------------------------- 3. 删除后不能再改范围

def test_scope_frozen_after_deletion(env):
    spec = {r: b(r) for r in MIXED}
    source, job_id = run_with_scope(env, spec, ["keep"])
    set_dirs(env, job_id, [])
    assert db.raw_only_dirs(job(env, job_id)) == ["keep"]
    set_dirs(env, job_id, ["other", "."])
    assert db.raw_only_dirs(job(env, job_id)) == ["keep"]


def test_scope_frozen_after_full_deletion(env):
    spec = {r: b(r) for r in ["a.txt"]}
    _, job_id = run_with_scope(env, spec, None)
    set_dirs(env, job_id, ["."])
    assert db.raw_only_dirs(job(env, job_id)) == []


# ---------------------------------------------------------------- 4. 同一文件夹第二次备份

def test_second_job_with_scope_keeps_files_archived_by_first_job(env):
    spec = {r: b(r) for r in ["keep/a.raw", "keep/a.txt", "out/o.txt"]}
    source = Path(env.make_source("Owner", spec))
    enqueue(env, source, delete=False)
    assert env.run()[0] == "done"
    write(source / "keep/new.txt", b"new nonraw")
    write(source / "keep/new.raw", b"new raw")
    j2 = enqueue(env, source, delete=True)
    set_dirs(env, j2, ["keep"])
    assert env.run()[0] == "done"
    # 安全方向：选定文件夹内的非 raw 无论是哪次备份的都不能删
    assert keys("keep/a.txt", "keep/new.txt") <= left(source)
    # 删除方向：新备份的 raw 必须删掉
    assert "keep\\new.raw" not in left(source)


def test_second_job_with_scope_deletes_raw_archived_by_first_job(env):
    """假设：已在磁带上且未变的文件（由旧任务备份）也算"已备份"，与旧行为一致。"""
    spec = {r: b(r) for r in ["keep/a.raw", "keep/a.txt", "out/o.txt"]}
    source = Path(env.make_source("Owner", spec))
    enqueue(env, source, delete=False)
    assert env.run()[0] == "done"
    j2 = enqueue(env, source, delete=True)
    set_dirs(env, j2, ["keep"])
    assert env.run()[0] == "done"
    assert left(source) == keys("keep/a.txt")


def test_rerun_after_scoped_delete_with_same_scope_keeps_nonraw(env):
    spec = {r: b(r) for r in MIXED}
    source, _ = run_with_scope(env, spec, ["keep"])
    write(source / "keep/later.raw", b"later raw")
    j2 = enqueue(env, source, delete=True)
    set_dirs(env, j2, ["KEEP"])
    assert env.run()[0] == "done"
    assert left(source) == keys("keep/a.txt", "keep/deep/b.docx")


def test_rerun_after_scoped_delete_without_scope_deletes_rest(env):
    """第二次不选范围：此前留下的非 raw 已在磁带上且未变，应全部删除（与"没选文件夹=照旧"一致）。"""
    spec = {r: b(r) for r in MIXED}
    source, _ = run_with_scope(env, spec, ["keep"])
    j2 = enqueue(env, source, delete=True)
    assert env.run()[0] == "done"
    assert left(source) == set()


def test_scope_of_one_job_does_not_leak_to_another_owner(env):
    a = {r: b(r) for r in ["keep/a.txt", "keep/a.raw"]}
    c = {r: b(r) for r in ["keep/c.txt", "keep/c.raw"]}
    sa = Path(env.make_source("Ann", a))
    sc = Path(env.make_source("Cat", c))
    ja = enqueue(env, sa, delete=True, owner="Ann")
    enqueue(env, sc, delete=True, owner="Cat")
    set_dirs(env, ja, ["keep"])
    assert env.run()[0] == "done"
    assert left(sa) == keys("keep/a.txt")
    assert left(sc) == set()


# ---------------------------------------------------------------- 5. 私有文件夹 <源文件夹名>_1

def private_spec(name="Owner_1"):
    return {f"{name}/secret.txt": b"private", f"{name}/secret.raw": b"private raw",
            f"{name}/sub/deep.txt": b"deep private"}


@pytest.mark.parametrize("name", ["Owner_1", "owner_1", "OWNER_1"])
def test_private_folder_skipped_and_untouched(env, name):
    spec = {r: b(r) for r in ["a.raw", "b.txt", "sub/c.txt"]}
    spec.update(private_spec(name))
    source, job_id = run_with_scope(env, spec, None)
    rows = env.rows("SELECT rel_path, status FROM files WHERE job_id=?", job_id)
    assert not [r for r in rows if r["rel_path"].lower().startswith("owner_1")], rows
    assert not [r for r in rows if r["status"] == "FAILED"]
    assert job(env, job_id)["failed_files"] == 0
    assert left(source) == keys(*private_spec(name))
    for rel, data in private_spec(name).items():
        assert read(source / rel) == data


def test_private_folder_untouched_with_scope_dot(env):
    spec = {r: b(r) for r in ["a.raw", "b.txt"]}
    spec.update(private_spec())
    source, _ = run_with_scope(env, spec, ["."])
    assert left(source) == keys("b.txt", *private_spec())


def test_private_folder_chosen_as_scope(env):
    spec = {r: b(r) for r in ["a.raw", "b.txt"]}
    spec.update(private_spec())
    source, _ = run_with_scope(env, spec, ["Owner_1"])
    assert left(source) == keys(*private_spec())


def test_private_name_follows_source_folder_not_owner(env):
    # 任务的 owner 叫 Owner，源文件夹叫 Bob：私有文件夹是 Bob_1，Owner_1 只是普通文件夹
    spec = {r: b(r) for r in ["x.txt", "Owner_1/y.txt", "Bob_1/z.txt"]}
    source, job_id = run_with_scope(env, spec, None, owner="Owner", folder="Bob")
    assert left(source) == keys("Bob_1/z.txt")
    rels = {r["rel_path"].lower() for r in env.rows("SELECT rel_path FROM files WHERE job_id=?", job_id)}
    assert "owner_1\\y.txt" in rels and not any(r.startswith("bob_1") for r in rels)


def test_deeper_private_name_and_suffix_variants_are_normal(env):
    spec = {r: b(r) for r in ["sub/Owner_1/a.txt", "Owner_10/b.txt", "Owner_1x/c.txt", "xOwner_1/d.txt",
                              "Owner_1.txt", "Owner_2/e.txt", "Owner/f.txt"]}
    source, job_id = run_with_scope(env, spec, None)
    assert left(source) == set()
    assert job(env, job_id)["deleted_files"] == len(spec)


def test_file_named_like_private_folder_is_not_lost(env):
    """源目录下一个叫 Owner_1 的*文件*（不是文件夹）：要么被备份后删除，要么原样留下；不能未备份就删。"""
    spec = {"Owner_1": b"a plain file", "x.txt": b"x"}
    source, job_id = run_with_scope(env, spec, None)
    row = env.rows("SELECT status FROM files WHERE job_id=? AND rel_path='Owner_1'", job_id)
    if not row or row[0]["status"] != "ARCHIVED":
        assert read(source / "Owner_1") == b"a plain file"


def test_private_folder_in_second_run(env):
    spec = {r: b(r) for r in ["a.txt"]}
    source = Path(env.make_source("Owner", spec))
    enqueue(env, source, delete=False)
    assert env.run()[0] == "done"
    for rel, data in private_spec("owner_1").items():
        write(source / rel, data)
    j2 = enqueue(env, source, delete=True)
    assert env.run()[0] == "done"
    assert job(env, j2)["total_files"] == 0
    assert left(source) == keys(*private_spec("owner_1"))


# ---------------------------------------------------------------- 6. ignore_failed_files

def failed_setup(env, delete=False):
    spec = {"big.raw": b("big", 200_000), "big.txt": b("bigt", 150_000), "s.raw": b("s", 1000), "t.txt": b("t", 500)}
    env.stage_cap = 100_000
    source = Path(env.make_source("Owner", spec))
    job_id = enqueue(env, source, delete=delete)
    assert env.run()[0] == "done"
    assert job(env, job_id)["failed_files"] == 2
    return source, job_id, spec


def ignore(env, job_id):
    con = db.connect(env.cfg.db_path)
    try:
        return db.ignore_failed_files(con, job_id)
    finally:
        con.close()


def test_ignore_failed_drops_only_failed(env):
    _, job_id, _ = failed_setup(env)
    before = env.rows("SELECT * FROM files WHERE job_id=? AND status!='FAILED' ORDER BY id", job_id)
    assert ignore(env, job_id) == 2
    assert job(env, job_id)["failed_files"] == 0
    assert not env.rows("SELECT * FROM files WHERE job_id=? AND status='FAILED'", job_id)
    after = env.rows("SELECT * FROM files WHERE job_id=? ORDER BY id", job_id)
    assert after == before
    assert ignore(env, job_id) == 0
    con = db.connect(env.cfg.db_path)
    try:
        assert db.failed_files(con, job_id) == []
    finally:
        con.close()


@pytest.mark.parametrize("status", ["RUNNING", "QUEUED", "CANCELLED"])
def test_ignore_failed_does_nothing_unless_done(env, status):
    _, job_id, _ = failed_setup(env)
    sql(env, "UPDATE jobs SET status=? WHERE id=?", status, job_id)
    assert ignore(env, job_id) == 0
    assert len(env.rows("SELECT * FROM files WHERE job_id=? AND status='FAILED'", job_id)) == 2
    assert job(env, job_id)["failed_files"] == 2


def test_ignore_failed_does_not_touch_other_jobs(env):
    _, j1, _ = failed_setup(env)
    # 第二个任务（另一个人）也有失败
    other = Path(env.make_source("Other", {"huge.raw": b("h", 200_000), "ok.txt": b"ok"}))
    j2 = enqueue(env, other, owner="Other")
    assert env.run()[0] == "done"
    assert job(env, j2)["failed_files"] == 1
    assert ignore(env, j1) == 2
    assert job(env, j2)["failed_files"] == 1
    assert len(env.rows("SELECT * FROM files WHERE job_id=? AND status='FAILED'", j2)) == 1


def test_ignore_unknown_job_returns_zero(env):
    assert ignore(env, 9999) == 0


def test_ignored_failed_file_still_never_deleted(env):
    """忽略失败记录后再删除源：没上磁带的文件依旧不能删。"""
    source, job_id, spec = failed_setup(env, delete=False)
    assert ignore(env, job_id) == 2
    env.stage_cap = None
    delete_now(env, job_id)
    assert left(source) == keys("big.raw", "big.txt")
    assert read(source / "big.raw") == spec["big.raw"]


def test_ignored_failed_file_inside_scope_never_deleted(env):
    spec = {"keep/big.raw": b("big", 200_000), "keep/s.raw": b("s", 1000), "keep/t.txt": b("t", 500)}
    env.stage_cap = 100_000
    source = Path(env.make_source("Owner", spec))
    job_id = enqueue(env, source)
    assert env.run()[0] == "done"
    set_dirs(env, job_id, ["keep"])
    assert ignore(env, job_id) == 1
    env.stage_cap = None
    delete_now(env, job_id)
    assert left(source) == keys("keep/big.raw", "keep/t.txt")
