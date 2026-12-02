"""Engine, part 1: find what to back up and divide it into batches.

The methods run on an Engine (see engine.py), which provides self.con, self.cfg, self.progress, self.log ...
"""

from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime

from . import db, source_cleanup
from .copier import (
    format_bytes,
    is_private_folder,
    long_path,
)
from .engine_base import (
    MTIME_TOLERANCE,
    TAR_END_OVERHEAD,
    EngineError,
    JobError,
)
from .media import (
    tar_member_cost,
)


class ScanMixin:

    def _scan(self, job: sqlite3.Row) -> None:
        """List the source folder and queue every file that is not on tape yet.

        A file counts as already on tape when an archived record from a backup of this same folder
        has the same relative path, size and modification time.
        """
        con = self.con
        source = job["source_path"]
        p = self.progress
        p.phase, p.phase_unit = "scan", "files"
        p.phase_done = p.phase_total = 0
        p.scan_files = p.scan_bytes = 0
        p.current_file = ""
        self.log(f"扫描 {source} ...")

        archived: dict[tuple[str, int], list[float | None]] = {}
        for row in con.execute(
            "SELECT f.rel_path, f.size, f.mtime, j.source_path FROM files f JOIN jobs j ON j.id=f.job_id "
            "WHERE j.owner=? COLLATE NOCASE AND f.status='ARCHIVED'",
            (job["owner"],),
        ):
            # Only backups of this very folder count: a folder elsewhere with the same name is other data.
            if source_cleanup.same_source(row["source_path"], source):
                archived.setdefault((row["rel_path"].lower(), row["size"]), []).append(row["mtime"])

        def on_tape(rel: str, size: int, mtime: float) -> bool:
            return any(
                m is None or abs(m - mtime) <= MTIME_TOLERANCE for m in archived.get((rel.lower(), size), ())
            )

        found: list[tuple[str, int, float, str]] = []
        unreadable: list[tuple[str, str]] = []  # (path, reason): recorded as FAILED so they are not overlooked
        skipped = 0
        stack = [""]
        while stack:
            self._check_stop()
            rel_dir = stack.pop()
            abs_dir = os.path.join(source, rel_dir) if rel_dir else source
            try:
                entries = os.scandir(long_path(abs_dir))
            except OSError as e:
                if not rel_dir:
                    raise JobError(f"无法读取源文件夹 {source}：{e}") from e
                unreadable.append((rel_dir + os.sep, f"扫描时无法读取这个文件夹：{e}"))
                self.log(f"警告：无法读取子文件夹，其中的文件未备份：{rel_dir}（{e}）")
                continue
            with entries:
                for entry in entries:
                    rel = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
                    try:
                        if entry.is_symlink() or entry.is_junction():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if not rel_dir and is_private_folder(source, entry.name):
                                self.log(f"跳过个人隐私文件夹：{rel}")
                                continue
                            stack.append(rel)
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError as e:
                        unreadable.append((rel, f"扫描时无法读取：{e}"))
                        self.log(f"警告：无法读取，未备份：{rel}（{e}）")
                        continue
                    if on_tape(rel, st.st_size, st.st_mtime):
                        skipped += 1
                        continue
                    kind = "raw" if self.cfg.is_raw(entry.name) else "nonraw"
                    found.append((rel, st.st_size, st.st_mtime, kind))
                    p.scan_files += 1
                    p.scan_bytes += st.st_size
                    p.current_file = rel

        found.sort(key=lambda item: item[0].lower())
        total_bytes = sum(item[1] for item in found)
        with con:  # all or nothing: a half-recorded scan would silently drop files
            con.executemany(
                "INSERT INTO files(job_id, rel_path, size, mtime, kind) VALUES (?,?,?,?,?)",
                [(job["id"], rel, size, mtime, kind) for rel, size, mtime, kind in found],
            )
            con.executemany(
                "INSERT INTO files(job_id, rel_path, size, kind, status, error) VALUES (?,?,0,'nonraw','FAILED',?)",
                [(job["id"], rel, reason) for rel, reason in unreadable],
            )
            con.execute(
                "UPDATE jobs SET scanned=1, total_files=?, total_bytes=? WHERE id=?",
                (len(found), total_bytes, job["id"]),
            )
        text = f"扫描完成：{len(found)} 个文件待备份，共 {format_bytes(total_bytes)}"
        if skipped:
            text += f"；{skipped} 个文件已在磁带上，跳过"
        if unreadable:
            text += f"；{len(unreadable)} 项无法读取"
        self.log(text)
        self._notify(job["id"])

    def _plan_batch(self, job: sqlite3.Row) -> sqlite3.Row | None:
        """Pick the pending files for the next batch: as many as fit on the staging disk and on the tape."""
        con = self.con
        job_id, owner = job["id"], job["owner"]
        while True:
            pending = con.execute(
                "SELECT id, size, kind, rel_path FROM files "
                "WHERE job_id=? AND status='PENDING' AND batch_id IS NULL "
                "ORDER BY (kind='raw'), id",  # non-raw first so the tar goes out with the first batch
                (job_id,),
            ).fetchall()
            if not pending:
                return None

            self._ensure_tape(0)
            stage_cap = self._free(self.cfg.staging_root) - self.cfg.reserve_staging_bytes
            tape_cap = self._free(self.cfg.tape_root) - self.cfg.reserve_tape_bytes
            remaining = min(stage_cap, tape_cap)

            selected: list[int] = []
            has_tar = False
            alone: list[tuple[sqlite3.Row, int]] = []  # what each file would need as the only one in a batch
            for row in pending:
                if row["kind"] == "nonraw":
                    cost = tar_member_cost(owner, row["rel_path"], row["size"])
                    alone.append((row, cost + TAR_END_OVERHEAD))
                    if not has_tar:
                        cost += TAR_END_OVERHEAD  # the first member opens the tar
                else:
                    cost = row["size"]
                    alone.append((row, cost))
                if cost <= remaining:
                    selected.append(row["id"])
                    remaining -= cost
                    has_tar = has_tar or row["kind"] == "nonraw"
            if selected:
                break

            # Nothing fits right now. Files that can never fit are failed; anything else is a
            # condition the user can fix (change tape, free the staging disk), so the run pauses.
            stage_max = self._total(self.cfg.staging_root) - self.cfg.reserve_staging_bytes
            tape_max = self._total(self.cfg.tape_root) - self.cfg.reserve_tape_bytes
            hopeless = [(row, need) for row, need in alone if need > stage_max or need > tape_max]
            if hopeless:
                with con:
                    for row, need in hopeless:
                        where = "中转盘" if need > stage_max else "一盘磁带"
                        con.execute(
                            "UPDATE files SET status='FAILED', error=? WHERE id=?",
                            (f"文件（{format_bytes(row['size'])}）比{where}的总容量还大，无法备份", row["id"]),
                        )
                self.log(f"警告：{len(hopeless)} 个文件比中转盘或磁带的容量还大，无法备份。")
                continue
            smallest = min(need for _row, need in alone)
            if smallest <= stage_cap:
                self._ensure_tape(smallest)  # the tape is what is full: this asks for another one
                continue
            raise EngineError(
                f"中转盘 {self.cfg.staging_root} 空间不足：可用 {format_bytes(max(stage_cap, 0))}，"
                f"而剩下最小的文件需要 {format_bytes(smallest)}。请清理中转盘后重新点击开始，会从中断处继续。"
            )

        seq = con.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM batches WHERE job_id=?", (job_id,)).fetchone()[0]
        with con:
            cur = con.execute(
                "INSERT INTO batches(job_id, seq, tape_id, status, created_at) VALUES (?,?,?, 'STAGING', ?)",
                (job_id, seq, self.tape_id, db.now()),
            )
            batch_id = cur.lastrowid
            assert batch_id is not None
            if has_tar:
                # Timestamp + batch id: never collides with a tar already on a tape.
                tar_name = f"{owner}_nonraw_{datetime.now():%Y%m%d_%H%M%S}_b{batch_id}.tar"
                con.execute("UPDATE batches SET tar_name=? WHERE id=?", (tar_name, batch_id))
            con.executemany("UPDATE files SET batch_id=? WHERE id=?", [(batch_id, fid) for fid in selected])
        self.log(f"第 {seq} 批：{len(selected)} 个文件")
        return self._batch(batch_id)

    def _set_batch_estimate(self, job_id: int, batch: sqlite3.Row) -> None:
        con = self.con
        in_batch = con.execute(
            "SELECT COALESCE(SUM(size), 0) FROM files WHERE batch_id=?", (batch["id"],)
        ).fetchone()[0]
        waiting = con.execute(
            "SELECT COALESCE(SUM(size), 0) FROM files WHERE job_id=? AND status='PENDING' AND batch_id IS NULL",
            (job_id,),
        ).fetchone()[0]
        self.progress.batch_seq = batch["seq"]
        self.progress.batch_estimate = batch["seq"] + (math.ceil(waiting / in_batch) if in_batch else 0)
