"""Fill in the records of backups made before this program (the old scripts) by reading a tape's folder list.

The old scripts used the same layout as this program: <tape>\\<owner>_archive\\<owner>\\... holds the
raw files, <tape>\\<owner>_archive\\*.tar the rest. Only the folder list is read (LTFS keeps it in memory),
never a file: the raw files are recorded one by one, the tars only by their size. Listing what is inside a
tar would mean reading it from the tape, a jump per file inside, which takes hours for one person.
What is found becomes records of old backups (jobs.legacy=1), whose raw files can be searched and
restored but never allow deleting NAS data (source_cleanup.py only trusts this program's own records),
and have no checksum (a restore reports them as unverified).

Files this program already knows on this tape (its own backups, an earlier scan) are skipped, so a
stopped scan can simply be run again. Each owner is committed as a whole.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import traceback
from datetime import datetime
from typing import Callable, NamedTuple

from . import db
from .copier import Stopped, format_bytes, long_path
from .engine_base import TAPE_DRIVE
from .media import archive_dir_name, normalize_tape_id, read_tape_marker, valid_owner_name

ARCHIVE_SUFFIX = archive_dir_name("")  # "_archive"

# (rel_path, size, mtime)
Found = tuple[str, int, float]


class ScanError(Exception):
    """The scan cannot run. The message is shown to the user."""


class TapeScanner:
    def __init__(self, db_path: str, tape_root: str, tape_id: str,
                 on_log: Callable[[str], None] | None = None) -> None:
        self.db_path = db_path
        self.tape_root = tape_root
        self.tape_id = normalize_tape_id(tape_id)
        self._on_log = on_log
        self._stop = threading.Event()
        # Progress, read by the UI while the scan runs.
        self.current = ""      # the owner being listed now
        self.owners_total = 0
        self.owners_done = 0
        self.listed = 0        # raw files seen on the tape so far, recorded or not
        self.added_files = 0
        self.added_bytes = 0
        self.skipped_files = 0  # already recorded on this tape

    def stop(self) -> None:
        self._stop.set()

    def log(self, text: str) -> None:
        if self._on_log:
            self._on_log(text)

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise Stopped()

    def run(self) -> tuple[str, str]:
        """Scan the inserted tape. Returns ('done'|'stopped'|'error', message)."""
        if not TAPE_DRIVE.acquire(blocking=False):
            return "error", "磁带机正在使用（备份或取回中），请等它结束后再扫描。"
        con = None
        try:
            self._check_tape()
            con = db.connect(self.db_path)
            self._scan(con)
            message = (f"扫描完成：补充 {self.added_files} 个文件，{format_bytes(self.added_bytes)}；"
                       f"已有记录跳过 {self.skipped_files} 个")
            self.log(message + "。")
            return "done", message + "。"
        except Stopped:
            self.log(f"已停止。已补充 {self.added_files} 个文件，再次扫描会接着补充。")
            return "stopped", ""
        except ScanError as e:
            self.log(f"错误：{e}")
            return "error", str(e)
        except Exception as e:  # a bug or an unexpected system error: stop rather than guess
            self.log("意外错误：\n" + traceback.format_exc())
            return "error", f"意外错误：{e!r}"
        finally:
            self.current = ""
            if con is not None:
                con.close()
            TAPE_DRIVE.release()

    def _check_tape(self) -> None:
        if not self.tape_id:
            raise ScanError("请填写磁带号（字母、数字、- 或 _）。")
        if not os.path.isdir(self.tape_root):
            raise ScanError(f"找不到磁带 {self.tape_root}，请确认磁带已插入并已加载。")
        marker = read_tape_marker(self.tape_root)
        if marker and marker != self.tape_id:
            raise ScanError(f"插入的磁带上标记的是 {marker}，和填写的 {self.tape_id} 不一致。")

    # ------------------------------------------------------------ scanning

    def _scan(self, con: sqlite3.Connection) -> None:
        known_raw, known_tars = _recorded(con, self.tape_id)
        owners = owners_on_tape(self.tape_root)
        if not owners:
            raise ScanError(f"磁带 {self.tape_root} 上没有 <名字>{ARCHIVE_SUFFIX} 文件夹，没有可补充的备份。")
        self.log(f"磁带 {self.tape_id}：{len(owners)} 个人的备份")
        self.owners_total = len(owners)
        for owner in owners:
            self._scan_owner(con, owner, known_raw, known_tars)
            self.owners_done += 1
        self._report_zero(con, owners)

    def _report_zero(self, con: sqlite3.Connection, owners: list[str]) -> None:
        """Name the old records of this tape that still say 0 B, so they can be looked into."""
        on_tape = {o.lower() for o in owners}
        left = [r["owner"] for r in con.execute(
            "SELECT j.owner FROM jobs j JOIN batches b ON b.job_id=j.id "
            "WHERE j.legacy=1 AND b.tape_id=? AND j.done_bytes=0 ORDER BY j.owner", (self.tape_id,))]
        if left:
            names = "、".join(n if n.lower() in on_tape else f"{n}（磁带上没有 {archive_dir_name(n)}）" for n in left)
            self.log(f"仍是 0 B：{names}")

    def _scan_owner(self, con: sqlite3.Connection, owner: str,
                    known_raw: set[tuple[str, str]], known_tars: set[tuple[str, str]]) -> None:
        folder = os.path.join(self.tape_root, archive_dir_name(owner))
        self.current = owner
        raw = self._list_raw(os.path.join(folder, owner))
        # Tars this program wrote, or whose contents an earlier version of the scan listed, are counted
        # through their files already.
        tars = [t for t in _tars(folder) if (owner.lower(), t[0].lower()) not in known_tars]
        new_raw = [f for f in raw if (owner.lower(), f[0].lower()) not in known_raw]
        self.skipped_files += len(raw) - len(new_raw)
        if not new_raw and not tars and not _size_to_fill(con, owner, self.tape_id):
            return  # nothing new, and the record's size is already right
        self._check_stop()
        tar_bytes = sum(t[1] for t in tars)
        self._add(con, owner, new_raw, tar_bytes, _stamp(raw + tars))
        note = f"，tar {len(tars)} 个（{format_bytes(tar_bytes)}）" if tars else ""
        self.log(f"{owner}：raw 文件 {len(new_raw)} 个{note}")

    def _list_raw(self, top: str) -> list[Found]:
        found: list[Found] = []
        stack = [""]
        while stack:
            self._check_stop()
            rel_dir = stack.pop()
            path = os.path.join(top, rel_dir) if rel_dir else top
            try:
                entries = list(os.scandir(long_path(path)))
            except FileNotFoundError:
                if not rel_dir:
                    return found  # this owner has no raw files on the tape
                entries = []
            except OSError as e:
                self.log(f"警告：无法读取磁带上的文件夹 {path}，其中的文件没有记录（{e}）")
                continue
            for entry in entries:
                rel = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
                if entry.is_dir(follow_symlinks=False):
                    stack.append(rel)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    found.append((rel, st.st_size, st.st_mtime))
                    self.listed += 1
        return found

    def _add(self, con: sqlite3.Connection, owner: str, files: list[Found], tar_bytes: int, stamp: str) -> None:
        """Record new raw files; a record whose size comes from the scan gets its files plus the tars."""
        with con:  # the record and its files are saved together or not at all
            job_id, batch_id, own_size = _legacy_job(con, owner, self.tape_id, stamp)
            con.executemany(
                "INSERT INTO files(job_id, batch_id, rel_path, size, mtime, kind, status, tape_id) "
                "VALUES (?, ?, ?, ?, ?, 'raw', 'ARCHIVED', ?)",
                [(job_id, batch_id, rel, n, mtime, self.tape_id) for rel, n, mtime in files],
            )
            con.execute("UPDATE jobs SET total_files=total_files+?, done_files=done_files+? WHERE id=?",
                        (len(files), len(files), job_id))
            if own_size:  # otherwise an old CSV record keeps the size the old scripts noted
                # Set, not added: scanning again gives the same size.
                size = con.execute("SELECT COALESCE(SUM(size), 0) FROM files WHERE job_id=?",
                                   (job_id,)).fetchone()[0] + tar_bytes
                con.execute("UPDATE jobs SET total_bytes=?, done_bytes=? WHERE id=?", (size, size, job_id))
                con.execute("UPDATE batches SET bytes=? WHERE id=?", (size, batch_id))
        self.added_files += len(files)
        self.added_bytes += sum(f[1] for f in files)


def owners_on_tape(tape_root: str) -> list[str]:
    """Names with a <name>_archive folder on the tape. Reads only the tape's folder list (LTFS keeps it in memory)."""
    owners = (
        name[: -len(ARCHIVE_SUFFIX)] for name in os.listdir(tape_root)
        if name.lower().endswith(ARCHIVE_SUFFIX) and os.path.isdir(os.path.join(tape_root, name))
    )
    return sorted((o for o in owners if valid_owner_name(o)), key=str.lower)


class Guess(NamedTuple):
    tape_id: str
    matched: int  # names on the inserted tape that this tape's records have
    total: int    # names on the inserted tape
    extra: int    # names in this tape's records that are not on the inserted tape


def guess_tape_ids(con: sqlite3.Connection, tape_root: str) -> list[Guess]:
    """Which recorded tape the inserted one probably is, from who has a backup folder on it. Best first.

    A tape is a better match the more of the names on the inserted tape its records have, and then the
    fewer names its records have that are not on the inserted tape. Old tapes carry no marker, but the
    imported archive_index.csv says whose backup went to which tape.
    """
    try:
        on_tape = {o.lower() for o in owners_on_tape(tape_root)}
    except OSError:  # no tape in the drive
        return []
    recorded: dict[str, set[str]] = {}
    for r in con.execute(
        "SELECT DISTINCT j.owner, b.tape_id FROM jobs j JOIN batches b ON b.job_id=j.id "
        "WHERE b.status='ARCHIVED' AND b.tape_id IS NOT NULL"
    ):
        recorded.setdefault(r["tape_id"], set()).add(r["owner"].lower())
    guesses = [
        Guess(tape_id, len(names & on_tape), len(on_tape), len(names - on_tape))
        for tape_id, names in recorded.items() if names & on_tape
    ]
    return sorted(guesses, key=lambda g: (-g.matched, g.extra, g.tape_id))


def clear_winner(guesses: list[Guess]) -> str:
    """The best guess if it fits strictly better than the next one, else '' (the user has to choose)."""
    if not guesses:
        return ""
    if len(guesses) > 1 and (guesses[0].matched, guesses[0].extra) == (guesses[1].matched, guesses[1].extra):
        return ""
    return guesses[0].tape_id


def _recorded(con: sqlite3.Connection, tape_id: str) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """What is already recorded on this tape: {(owner, raw rel_path)} and {(owner, tar name)}, lower case.

    Includes files this program is still writing (written=tape) so a half-done backup is not taken for old data.
    """
    raw = {
        (r["owner"].lower(), r["rel_path"].lower())
        for r in con.execute(
            "SELECT j.owner, f.rel_path FROM files f JOIN jobs j ON j.id=f.job_id "
            "WHERE f.kind='raw' AND (f.tape_id=? OR f.written=?)", (tape_id, tape_id))
    }
    tars = {
        (r["owner"].lower(), r["tar_name"].lower())
        for r in con.execute(
            "SELECT j.owner, f.tar_name FROM files f JOIN jobs j ON j.id=f.job_id "
            "WHERE f.tar_name IS NOT NULL AND f.tape_id=? "
            "UNION SELECT j.owner, b.tar_name FROM batches b JOIN jobs j ON j.id=b.job_id "
            "WHERE b.tar_name IS NOT NULL AND (b.tape_id=? OR b.tar_written=?)", (tape_id, tape_id, tape_id))
    }
    return raw, tars


def _size_to_fill(con: sqlite3.Connection, owner: str, tape_id: str) -> bool:
    """Whether this owner has an old record on this tape whose size should come from the tape.

    Such a record may already hold all its files (scanned before sizes were filled in), so it is
    sized again even when the tape shows nothing new.
    """
    return con.execute(
        "SELECT 1 FROM jobs j JOIN batches b ON b.job_id=j.id WHERE j.legacy=1 AND j.owner=? COLLATE NOCASE "
        "AND b.tape_id=? AND (j.from_scan=1 OR j.done_bytes=0) LIMIT 1", (owner, tape_id),
    ).fetchone() is not None


def _legacy_job(con: sqlite3.Connection, owner: str, tape_id: str, stamp: str) -> tuple[int, int, bool]:
    """(job id, batch id, sizes kept by the scan) of the old-backup record of this owner on this tape.

    An imported CSV record is used if there is one (the newest); otherwise a record is made for the scan.
    A CSV record with a size keeps it (what the old scripts noted); one that says 0 B takes the size found
    on the tape instead, and is marked from_scan so that later scans keep it up to date.
    """
    row = con.execute(
        "SELECT j.id AS job_id, b.id AS batch_id, j.from_scan, j.done_bytes FROM jobs j "
        "JOIN batches b ON b.job_id=j.id "
        "WHERE j.legacy=1 AND j.owner=? COLLATE NOCASE AND b.tape_id=? "
        "ORDER BY j.from_scan DESC, j.finished_at DESC, j.id DESC LIMIT 1",
        (owner, tape_id),
    ).fetchone()
    if row:
        if not row["from_scan"] and row["done_bytes"] == 0:
            con.execute("UPDATE jobs SET from_scan=1 WHERE id=?", (row["job_id"],))
            return row["job_id"], row["batch_id"], True
        return row["job_id"], row["batch_id"], bool(row["from_scan"])
    cur = con.execute(
        "INSERT INTO jobs(owner, source_path, status, legacy, from_scan, scanned, created_at, started_at, "
        "finished_at) VALUES (?, '', 'DONE', 1, 1, 1, ?, ?, ?)",
        (owner, stamp, stamp, stamp),
    )
    job_id = cur.lastrowid
    cur = con.execute(
        "INSERT INTO batches(job_id, seq, tape_id, status, cleaned, bytes, created_at, archived_at) "
        "VALUES (?, 1, ?, 'ARCHIVED', 1, 0, ?, ?)",
        (job_id, tape_id, stamp, stamp),
    )
    assert job_id is not None and cur.lastrowid is not None
    return job_id, cur.lastrowid, True


def _tars(folder: str) -> list[Found]:
    """(name, size, mtime) of the tars in an owner's <owner>_archive folder, from the folder list only."""
    entries = [e for e in os.scandir(long_path(folder)) if e.is_file() and e.name.lower().endswith(".tar")]
    return sorted((e.name, e.stat().st_size, e.stat().st_mtime) for e in entries)


def _stamp(found: list[Found]) -> str:
    """When the old backup was made, as far as the tape tells: the newest time among its files and tars.

    The old scripts kept the files' own times, and a tar's time is when it was built, shortly before
    being copied to tape; so this is close to, and never after, the real backup date.
    """
    newest = max((f[2] for f in found), default=datetime.now().timestamp())
    return datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M:%S")
