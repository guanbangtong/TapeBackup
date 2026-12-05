"""Scanning a tape written by the old scripts fills in the records of old backups: raw files one by one,
tars only by their size (their contents would have to be read from the tape).

The "old tape" is built here the way the old scripts did it: raw files copied to <owner>_archive\\<owner>\\,
everything else in <owner>_archive\\<owner>_nonraw_<date>.tar with members named <owner>/<path>.
"""

from __future__ import annotations

import csv
import io
import os
import random
import tarfile
from datetime import datetime
from pathlib import Path

import pytest

from tape_backup.core import db, source_cleanup, tape_scan
from tape_backup.core.config import Config
from tape_backup.core.engine import Engine
from tape_backup.core.engine_base import TAPE_DRIVE
from tape_backup.core.restore import Restorer
from tape_backup.core.tape_scan import TapeScanner

OLD_TIME = datetime(2025, 3, 14, 9, 30).timestamp()
TAR_TIME = datetime(2025, 3, 20, 18, 5).timestamp()  # the tar is built after the files were last changed


def blob(seed: int, size: int) -> bytes:
    return random.Random(seed).randbytes(size)


LIHUA = {
    "a.raw": blob(1, 5000),
    "sub/deep/b.raw": blob(2, 20000),
    "数据/实验一.raw": blob(3, 3000),
    "empty.raw": b"",
    "notes.txt": blob(4, 1500),
    "图像/结果 图.tif": blob(5, 30000),
    "x/y/z/deep.dat": blob(6, 2500),
    "empty.txt": b"",
}
WANGWEI = {"run1.raw": blob(7, 7000), "readme.md": blob(8, 900)}


def raw_of(files: dict[str, bytes]) -> dict[str, bytes]:
    return {rel: data for rel, data in files.items() if rel.endswith(".raw")}


def expected_raw() -> set[tuple[str, str]]:
    return {("LiHua", r) for r in raw_of(LIHUA)} | {("WangWei", r) for r in raw_of(WANGWEI)}


def tar_bytes(cfg: Config, owner: str) -> int:
    folder = os.path.join(cfg.tape_root, f"{owner}_archive")
    return sum(os.path.getsize(os.path.join(folder, n)) for n in os.listdir(folder) if n.endswith(".tar"))


def make_cfg(tmp_path) -> Config:
    return Config(staging_root=str(tmp_path / "staging"), tape_root=str(tmp_path / "tape"),
                  data_dir=str(tmp_path / "data"), reserve_staging_gb=0, reserve_tape_gb=0, threads=2)


def old_backup(tape, owner: str, files: dict[str, bytes], tar_name: str | None = None) -> None:
    """Put one owner's backup on the tape folder the way the old scripts did."""
    folder = tape / f"{owner}_archive"
    nonraw = {rel: data for rel, data in files.items() if not rel.lower().endswith(".raw")}
    for rel, data in files.items():
        if rel.lower().endswith(".raw"):
            path = folder / owner / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            os.utime(path, (OLD_TIME, OLD_TIME))
    if nonraw:
        folder.mkdir(parents=True, exist_ok=True)
        tar_path = folder / (tar_name or f"{owner}_nonraw_20250320.tar")
        with tarfile.open(tar_path, "w") as tar:
            dirs = {owner} | {f"{owner}/{p}" for rel in nonraw for p in _parents(rel)}
            for d in sorted(dirs):  # bsdtar also stores the folders
                info = tarfile.TarInfo(d)
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            for rel, data in nonraw.items():
                info = tarfile.TarInfo(f"{owner}/{rel}")
                info.size, info.mtime = len(data), int(OLD_TIME)
                tar.addfile(info, _reader(data))
        os.utime(tar_path, (TAR_TIME, TAR_TIME))


def _parents(rel: str) -> list[str]:
    parts = rel.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def _reader(data: bytes) -> io.BytesIO:
    return io.BytesIO(data)


def scan(cfg: Config, tape_id: str, **kw) -> tuple[TapeScanner, tuple[str, str], list[str]]:
    logs: list[str] = []
    scanner = TapeScanner(cfg.db_path, cfg.tape_root, tape_id, on_log=logs.append, **kw)
    return scanner, scanner.run(), logs


def query(cfg: Config, sql: str, *args):
    con = db.connect(cfg.db_path)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def recorded(cfg: Config) -> dict[tuple[str, str], dict]:
    """(owner, rel_path with /) -> file row, for every archived file."""
    con = db.connect(cfg.db_path)
    try:
        rows = db.search_files(con)
    finally:
        con.close()
    out = {(r["owner"], r["rel_path"].replace(os.sep, "/")): dict(r) for r in rows}
    assert len(out) == len(rows), "a file is recorded twice"
    return out


@pytest.fixture
def old_tape(tmp_path):
    cfg = make_cfg(tmp_path)
    tape = tmp_path / "tape"
    old_backup(tape, "LiHua", LIHUA)
    old_backup(tape, "WangWei", WANGWEI)
    (tape / "speedtest").mkdir()  # not a backup: ignored
    (tape / "speedtest" / "x.bin").write_bytes(b"x")
    return cfg


# ---------------------------------------------------------------- what a scan records

def test_raw_files_of_an_old_tape_become_searchable_and_restorable(old_tape, tmp_path):
    cfg = old_tape
    scanner, (result, message), logs = scan(cfg, "old01")  # lower case is accepted
    assert result == "done", message
    rows = recorded(cfg)
    assert set(rows) == expected_raw()  # what is inside the tars is not listed
    assert scanner.added_files == len(rows)
    for (owner, rel), row in rows.items():
        assert row["tape_id"] == "OLD01" and row["sha256"] is None
        assert row["size"] == len((LIHUA if owner == "LiHua" else WANGWEI)[rel])
        assert row["kind"] == "raw" and row["tar_name"] is None

    asked: list[str] = []
    restorer = Restorer(cfg, list(rows.values()), str(tmp_path / "dest"),
                        ask_tape=lambda tape_id, reason: asked.append(tape_id) or True, on_log=logs.append)
    assert restorer.run()[0] == "done"
    assert asked == ["OLD01"]  # an old tape has no marker: the user confirms it is the right one
    for (owner, rel), _row in rows.items():
        data = (LIHUA if owner == "LiHua" else WANGWEI)[rel]
        assert (tmp_path / "dest" / owner / rel).read_bytes() == data
    assert any("未校验" in line for line in logs)


def test_new_record_gets_the_backup_date_and_size(old_tape):
    cfg = old_tape
    assert scan(cfg, "OLD01")[1][0] == "done"
    jobs = query(cfg, "SELECT j.*, b.bytes AS batch_bytes, b.tape_id FROM jobs j JOIN batches b ON b.job_id=j.id "
                      "ORDER BY j.owner")
    assert [j["owner"] for j in jobs] == ["LiHua", "WangWei"]
    for job, files in zip(jobs, (LIHUA, WANGWEI), strict=True):
        size = sum(len(d) for d in raw_of(files).values()) + tar_bytes(cfg, job["owner"])  # raw files + tars
        assert job["legacy"] == 1 and job["from_scan"] == 1 and job["status"] == "DONE"
        assert job["source_path"] == ""
        assert job["done_files"] == len(raw_of(files)) and job["done_bytes"] == size and job["batch_bytes"] == size
        assert job["finished_at"] == "2025-03-20 18:05:00"  # the tar's time, the newest on the tape
        assert job["tape_id"] == "OLD01"


def test_imported_csv_record_gets_the_file_list(old_tape, tmp_path):
    cfg = old_tape
    csv_path = tmp_path / "archive_index.csv"
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "tape_id", "owner", "size_tb"])
        w.writerow(["2025-03-21", "OLD01", "LiHua", "0.5"])
        w.writerow(["2025-03-21", "OTHER", "LiHua", "1.0"])  # another tape: not touched
    con = db.connect(cfg.db_path)
    db.import_legacy_csv(con, str(csv_path))
    con.close()

    assert scan(cfg, "OLD01")[1][0] == "done"
    lihua = query(cfg, "SELECT j.*, b.tape_id, b.bytes AS batch_bytes FROM jobs j JOIN batches b ON b.job_id=j.id "
                       "WHERE j.owner='LiHua' ORDER BY b.tape_id")
    assert [(j["tape_id"], j["done_files"], j["from_scan"]) for j in lihua] == [("OLD01", len(raw_of(LIHUA)), 0), ("OTHER", 0, 0)]
    assert lihua[0]["done_bytes"] == lihua[0]["batch_bytes"] == int(0.5 * db.TB)  # the old scripts' number stays
    assert lihua[0]["finished_at"] == "2025-03-21 00:00:00"
    files = query(cfg, "SELECT DISTINCT job_id FROM files f JOIN jobs j ON j.id=f.job_id WHERE j.owner='LiHua'")
    assert [r["job_id"] for r in files] == [lihua[0]["id"]]


# ---------------------------------------------------------------- nothing twice

def test_scanning_again_adds_nothing(old_tape):
    cfg = old_tape
    assert scan(cfg, "OLD01")[1][0] == "done"
    before = recorded(cfg)
    sizes = query(cfg, "SELECT j.done_bytes, b.bytes FROM jobs j JOIN batches b ON b.job_id=j.id ORDER BY j.id")
    scanner, (result, _), _ = scan(cfg, "OLD01")
    assert result == "done" and scanner.added_files == 0
    assert scanner.skipped_files == len(expected_raw())
    assert recorded(cfg) == before
    assert query(cfg, "SELECT j.done_bytes, b.bytes FROM jobs j JOIN batches b ON b.job_id=j.id ORDER BY j.id") == sizes
    assert len(query(cfg, "SELECT id FROM jobs")) == 2


def test_scanning_never_opens_a_file_on_the_tape(old_tape, monkeypatch):
    """Reading a file means moving the tape (hours for the tars); the folder list is already in memory."""
    cfg = old_tape
    broken = os.path.join(cfg.tape_root, "WangWei_archive", "WangWei_nonraw_20250101.tar")
    with open(broken, "wb") as f:  # a damaged tar is counted by its size like any other
        f.write(b"not a tar" * 100)
    real_open = io.open
    tape = os.path.normcase(os.path.abspath(cfg.tape_root))

    def guarded_open(file, *args, **kw):
        if isinstance(file, (str, os.PathLike)) and tape in os.path.normcase(os.path.abspath(file)):
            raise AssertionError(f"a file on the tape was opened: {file}")
        return real_open(file, *args, **kw)

    monkeypatch.setattr("builtins.open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    scanner, (result, message), _ = scan(cfg, "OLD01")
    assert result == "done", message
    assert set(recorded(cfg)) == expected_raw()
    wangwei = query(cfg, "SELECT done_bytes FROM jobs WHERE owner='WangWei'")[0]["done_bytes"]
    assert wangwei == len(WANGWEI["run1.raw"]) + tar_bytes(cfg, "WangWei")


def test_tars_listed_by_an_earlier_version_are_not_counted_twice(old_tape):
    """An earlier version listed the files inside the tars; those rows stay and their tar is not added again."""
    cfg = old_tape
    assert scan(cfg, "OLD01")[1][0] == "done"
    tar = "LiHua_nonraw_20250320.tar"
    con = db.connect(cfg.db_path)
    with con:
        job = con.execute("SELECT j.id, b.id AS batch_id FROM jobs j JOIN batches b ON b.job_id=j.id "
                          "WHERE j.owner='LiHua'").fetchone()
        con.execute("INSERT INTO files(job_id, batch_id, rel_path, size, mtime, kind, status, tape_id, tar_name) "
                    "VALUES (?, ?, 'notes.txt', 1500, 0, 'nonraw', 'ARCHIVED', 'OLD01', ?)",
                    (job["id"], job["batch_id"], tar))
    con.close()
    old_backup(Path(cfg.tape_root), "LiHua", {"new.raw": blob(9, 100)})  # one more raw file
    assert scan(cfg, "OLD01")[1][0] == "done"
    lihua = query(cfg, "SELECT done_bytes FROM jobs WHERE owner='LiHua'")[0]["done_bytes"]
    assert lihua == sum(len(d) for d in raw_of(LIHUA).values()) + 100 + 1500


def test_stopped_scan_completes_when_run_again(old_tape):
    cfg = old_tape
    holder: dict[str, TapeScanner] = {}

    def stop_after_first_owner(line: str) -> None:
        if line.startswith("LiHua："):
            holder["s"].stop()

    holder["s"] = TapeScanner(cfg.db_path, cfg.tape_root, "OLD01", on_log=stop_after_first_owner)
    assert holder["s"].run()[0] == "stopped"
    part = recorded(cfg)
    assert part and len(part) < len(expected_raw())
    assert scan(cfg, "OLD01")[1][0] == "done"
    assert set(recorded(cfg)) == expected_raw()


def test_backups_made_by_this_program_are_not_recorded_again(tmp_path):
    cfg = make_cfg(tmp_path)
    source = tmp_path / "nas" / "LiHua"
    for rel, data in LIHUA.items():
        (source / rel).parent.mkdir(parents=True, exist_ok=True)
        (source / rel).write_bytes(data)
    os.makedirs(cfg.tape_root)  # the pretend tape is inserted
    con = db.connect(cfg.db_path)
    db.add_job(con, "LiHua", str(source))
    con.close()
    assert Engine(cfg, ask_tape=lambda reason, suggested: None, retry_delay=0).run("TAPE01")[0] == "done"
    before = recorded(cfg)
    old_backup(tmp_path / "tape", "WangWei", WANGWEI)  # an old backup on the same tape

    scanner, (result, message), _ = scan(cfg, "TAPE01")
    assert result == "done", message
    assert scanner.added_files == len(raw_of(WANGWEI))
    after = recorded(cfg)
    assert {k: v for k, v in after.items() if k[0] == "LiHua"} == before
    assert [j["owner"] for j in query(cfg, "SELECT owner FROM jobs WHERE legacy=1")] == ["WangWei"]  # its own tar too


# ---------------------------------------------------------------- safety: old records never delete or skip NAS data

def test_scanned_records_never_allow_deleting_the_nas_source(old_tape, tmp_path):
    cfg = old_tape
    assert scan(cfg, "OLD01")[1][0] == "done"
    source = tmp_path / "nas" / "LiHua"  # the very same files are still on the NAS
    for rel, data in LIHUA.items():
        (source / rel).parent.mkdir(parents=True, exist_ok=True)
        (source / rel).write_bytes(data)
        os.utime(source / rel, (OLD_TIME, OLD_TIME))
    con = db.connect(cfg.db_path)
    try:
        deletable, kept, _ = source_cleanup.plan_deletion(con, "LiHua", str(source))
    finally:
        con.close()
    assert deletable == [] and len(kept) == len(LIHUA)  # recorded raw files and unrecorded ones alike


def test_new_backup_after_a_scan_still_copies_everything(old_tape, tmp_path):
    cfg = old_tape
    assert scan(cfg, "OLD01")[1][0] == "done"
    source = tmp_path / "nas" / "LiHua"
    for rel, data in LIHUA.items():
        (source / rel).parent.mkdir(parents=True, exist_ok=True)
        (source / rel).write_bytes(data)
        os.utime(source / rel, (OLD_TIME, OLD_TIME))
    cfg.tape_root = str(tmp_path / "tape02")
    os.makedirs(cfg.tape_root)
    con = db.connect(cfg.db_path)
    job_id = db.add_job(con, "LiHua", str(source))
    con.close()
    assert Engine(cfg, ask_tape=lambda reason, suggested: None, retry_delay=0).run("TAPE02")[0] == "done"
    job = query(cfg, "SELECT * FROM jobs WHERE id=?", job_id)[0]
    assert job["done_files"] == len(LIHUA)  # the old copy has no checksum, so nothing is skipped


# ---------------------------------------------------------------- refusals and damaged data

def test_marker_of_another_tape_is_refused(old_tape):
    cfg = old_tape
    (open(os.path.join(cfg.tape_root, "TAPE_ID_REAL01.txt"), "wb")).close()
    _, (result, message), _ = scan(cfg, "OLD01")
    assert result == "error" and "REAL01" in message
    assert recorded(cfg) == {}
    assert scan(cfg, "real01")[1][0] == "done"


@pytest.mark.parametrize("tape_id", ["", "  ", "A B", "盘1"])
def test_unusable_tape_id_is_refused(old_tape, tape_id):
    assert scan(old_tape, tape_id)[1][0] == "error"
    assert recorded(old_tape) == {}


def test_missing_drive_or_busy_drive_is_refused(old_tape, tmp_path):
    cfg = old_tape
    gone = TapeScanner(cfg.db_path, str(tmp_path / "nothing"), "OLD01")
    assert gone.run()[0] == "error"
    assert TAPE_DRIVE.acquire(blocking=False)
    try:
        _, (result, message), _ = scan(cfg, "OLD01")
    finally:
        TAPE_DRIVE.release()
    assert result == "error" and "磁带机" in message
    assert recorded(cfg) == {}


# ---------------------------------------------------------------- progress and telling which tape it is

def test_progress_counts_owners_and_files(old_tape):
    scanner, (result, _), _ = scan(old_tape, "OLD01")
    assert result == "done"
    assert scanner.owners_total == scanner.owners_done == 2
    assert scanner.listed == len(expected_raw())


def import_csv(cfg: Config, tmp_path, rows: list[tuple[str, ...]]) -> None:
    """Old records: (tape id, owner) or (tape id, owner, size in TB as the old CSV wrote it)."""
    path = tmp_path / "archive_index.csv"
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "tape_id", "owner", "size_tb"])
        for i, (tape_id, owner, *size) in enumerate(rows):
            w.writerow([f"2025-01-{i + 1:02d}", tape_id, owner, size[0] if size else "0.1"])
    con = db.connect(cfg.db_path)
    db.import_legacy_csv(con, str(path))
    con.close()


def guesses(cfg: Config):
    con = db.connect(cfg.db_path)
    try:
        found = tape_scan.guess_tape_ids(con, cfg.tape_root)
    finally:
        con.close()
    return found, tape_scan.clear_winner(found)


def test_tape_is_recognised_from_who_is_on_it(old_tape, tmp_path):
    cfg = old_tape  # LiHua and WangWei
    import_csv(cfg, tmp_path, [("OLD01", "LiHua"), ("OLD01", "WangWei"), ("OLD02", "LiHua"), ("OLD02", "ZhaoLei"),
                               ("OLD03", "ZhaoLei")])
    found, winner = guesses(cfg)
    assert [(g.tape_id, g.matched, g.total, g.extra) for g in found] == [("OLD01", 2, 2, 0), ("OLD02", 1, 2, 1)]
    assert winner == "OLD01"


def test_equally_likely_tapes_are_left_to_the_user(tmp_path):
    cfg = make_cfg(tmp_path)
    old_backup(tmp_path / "tape", "LiHua", LIHUA)
    import_csv(cfg, tmp_path, [("OLD01", "LiHua"), ("OLD01", "WangWei"), ("OLD02", "LiHua"), ("OLD02", "ZhaoLei")])
    found, winner = guesses(cfg)
    assert [g.tape_id for g in found] == ["OLD01", "OLD02"] and winner == ""
    import_csv(cfg, tmp_path, [("OLD03", "LiHua")])  # a tape holding only LiHua fits best
    assert guesses(cfg)[1] == "OLD03"


def test_no_tape_or_no_records_gives_no_guess(old_tape, tmp_path):
    assert guesses(old_tape) == ([], "")
    import_csv(old_tape, tmp_path, [("OLD01", "LiHua")])
    old_tape.tape_root = str(tmp_path / "no_drive")
    assert guesses(old_tape) == ([], "")


def test_zero_size_csv_record_takes_the_scanned_size(old_tape, tmp_path):
    cfg = old_tape
    import_csv(cfg, tmp_path, [("OLD01", "LiHua", "0"), ("OLD01", "WangWei", "0.2"), ("OLD09", "LiHua", "0")])
    holder: dict[str, TapeScanner] = {}

    def stop_after_raw(line: str) -> None:  # LiHua is recorded, WangWei not yet
        if line.startswith("LiHua："):
            holder["s"].stop()

    holder["s"] = TapeScanner(cfg.db_path, cfg.tape_root, "OLD01", on_log=stop_after_raw)
    assert holder["s"].run()[0] == "stopped"
    assert scan(cfg, "OLD01")[1][0] == "done"  # the rest is added by a second scan

    rows = {(r["owner"], r["tape_id"]): r for r in query(
        cfg, "SELECT j.owner, j.done_bytes, j.total_bytes, b.tape_id, b.bytes FROM jobs j JOIN batches b ON b.job_id=j.id")}
    lihua = sum(len(d) for d in raw_of(LIHUA).values()) + tar_bytes(cfg, "LiHua")
    assert (rows["LiHua", "OLD01"]["done_bytes"], rows["LiHua", "OLD01"]["bytes"]) == (lihua, lihua)
    assert rows["WangWei", "OLD01"]["done_bytes"] == int(0.2 * db.TB)  # a noted size stays
    assert rows["LiHua", "OLD09"]["done_bytes"] == 0                    # another tape: not touched
    con = db.connect(cfg.db_path)
    tapes = {r["tape_id"]: r["bytes"] for r in db.list_tapes(con)}
    con.close()
    assert tapes["OLD01"] == lihua + int(0.2 * db.TB)


def test_zero_size_record_scanned_before_sizes_were_filled_gets_its_size(old_tape, tmp_path):
    """An earlier version put the files on a 0 B record without its size, the tars' contents included
    (seen on MB2FEO: CaiDanni 56405 files, 0 B); a later scan finds nothing new on the tape."""
    cfg = old_tape
    import_csv(cfg, tmp_path, [("OLD01", "LiHua", "0"), ("OLD01", "WangWei", "0")])
    assert scan(cfg, "OLD01")[1][0] == "done"
    con = db.connect(cfg.db_path)
    with con:  # back to what the earlier version left
        for owner, files in (("LiHua", LIHUA), ("WangWei", WANGWEI)):
            job = con.execute("SELECT j.id, b.id AS batch_id FROM jobs j JOIN batches b ON b.job_id=j.id "
                              "WHERE j.owner=?", (owner,)).fetchone()
            con.executemany(
                "INSERT INTO files(job_id, batch_id, rel_path, size, mtime, kind, status, tape_id, tar_name) "
                "VALUES (?, ?, ?, ?, 0, 'nonraw', 'ARCHIVED', 'OLD01', ?)",
                [(job["id"], job["batch_id"], rel.replace("/", os.sep), len(data), f"{owner}_nonraw_20250320.tar")
                 for rel, data in files.items() if not rel.endswith(".raw")])
        con.execute("UPDATE jobs SET from_scan=0, total_bytes=0, done_bytes=0")
        con.execute("UPDATE batches SET bytes=0")
    con.close()

    scanner, (result, _), _ = scan(cfg, "OLD01")
    assert result == "done" and scanner.added_files == 0
    sizes = {r["owner"]: (r["done_bytes"], r["bytes"]) for r in query(
        cfg, "SELECT j.owner, j.done_bytes, b.bytes FROM jobs j JOIN batches b ON b.job_id=j.id")}
    for owner, files in (("LiHua", LIHUA), ("WangWei", WANGWEI)):
        size = sum(len(d) for d in files.values())  # every file listed; the tar is not counted again
        assert sizes[owner] == (size, size)


def test_zero_size_records_left_are_named(old_tape, tmp_path):
    cfg = old_tape
    import_csv(cfg, tmp_path, [("OLD01", "LiHua", "0"), ("OLD01", "ZhaoLei", "0")])
    _, (result, _), logs = scan(cfg, "OLD01")
    assert result == "done"
    assert logs[-2] == "仍是 0 B：ZhaoLei（磁带上没有 ZhaoLei_archive）"
