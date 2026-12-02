"""Engine, part 4 (optional): delete the NAS source of a finished job.

What may be deleted is decided in source_cleanup; this part adds when (job done, waiting time over, tape re-checked).

The methods run on an Engine (see engine.py), which provides self.con, self.cfg, self.progress, self.log ...
"""

from __future__ import annotations

import math
import os
import sqlite3
import time
from datetime import datetime

from . import db, media, source_cleanup
from .copier import (
    format_bytes,
    long_path,
)
from .engine_base import (
    EngineError,
    JobError,
)
from .media import (
    raw_media_path,
    read_tape_marker,
    tar_media_path,
)


class DeleteMixin:

    def _delete_source(self, job: sqlite3.Row) -> None:
        """For a finished job that asked for it: delete from the NAS what is safely on tape.

        The rules for what may be deleted are in source_cleanup. This method adds the conditions:
        the job is DONE, the waiting time since the last tape write has passed (LTFS writes its
        index to the tape periodically; before that a power cut could lose what was just written),
        and the files on the tape that is in the drive are checked once more.
        """
        con = self.con
        job = con.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if job is None or job["status"] != "DONE" or not job["delete_source"] or job["source_deleted_at"]:
            return
        job_id, owner, source = job["id"], job["owner"], job["source_path"]
        p = self.progress
        p.job_id, p.owner = job_id, owner
        if not os.path.isdir(long_path(source)):
            parent = os.path.dirname(os.path.normpath(source))
            if parent and parent != source and not os.path.isdir(long_path(parent)):
                # The NAS itself is not reachable; that is not the same as "the folder is gone".
                raise JobError(f"无法访问 {parent}，NAS 可能暂时断开。源数据还没有删除，连上后重新点击开始即可。")
            self.log(f"{owner}：源文件夹 {source} 已经不存在，无需删除。")
            self._record_deletion(job_id, 0, 0, 0)
            return
        self._check_job(job)
        self._check_delete_paths(source)

        # 1. Wait until the tape has had time to write its index.
        last = con.execute(
            "SELECT MAX(b.archived_at) FROM batches b JOIN jobs j ON j.id=b.job_id "
            "WHERE j.owner=? COLLATE NOCASE AND j.legacy=0",
            (owner,),
        ).fetchone()[0]
        delay = max(0.0, self.cfg.delete_delay_minutes * 60)
        if last and delay:
            since = time.time() - datetime.strptime(last, "%Y-%m-%d %H:%M:%S").timestamp()
            wait = min(delay, max(0.0, delay - since))  # never longer than the delay, whatever the clock says
            if wait > 0:
                self.log(f"{owner}：等待 {math.ceil(wait / 60)} 分钟让磁带机把目录写入磁带，之后删除 NAS 源数据。")
                with p._lock:
                    p.phase, p.phase_unit = "delete", "seconds"
                    p.phase_total, p.phase_done = int(delay), int(delay - wait)
                    p.current_file = ""
                deadline = time.monotonic() + wait
                while (left := deadline - time.monotonic()) > 0:
                    self._check_stop()
                    p.phase_done = int(delay - left)
                    time.sleep(min(0.2, left))

        # 2. Decide file by file, then check the tape in the drive once more.
        with p._lock:
            p.phase, p.phase_unit = "delete", "files"
            p.phase_total = p.phase_done = 0
            p.current_file = ""
        self.log(f"{owner}：核对 NAS 上的文件与备份记录 ...")
        candidates, kept, protected = source_cleanup.plan_deletion(
            con, owner, source, self._stop.is_set, db.raw_only_dirs(job)
        )
        problems = self._recheck_on_tape(owner, candidates)
        if problems:
            raise EngineError(
                f"磁带上有 {len(problems)} 个文件与备份记录不符（例如 {problems[0]}），"
                f"所以没有删除 {source} 里的任何数据。请检查磁带后重新点击开始。"
            )

        # 3. Delete, then empty the NAS recycle folder of this source so the space is really freed.
        p.phase_total = len(candidates)

        def on_file(rel_path: str) -> None:
            p.current_file = rel_path
            p.step()

        self.log(f"{owner}：删除 NAS 上已备份的 {len(candidates)} 个文件 ...")
        try:
            deleted, deleted_bytes, not_deleted = source_cleanup.delete_files(
                source, candidates, self._stop.is_set, on_file
            )
        except BaseException as error:
            # Keep count of what is already gone, so the totals are right after the run resumes.
            partial = getattr(error, "partial_deletion", None)
            if partial and partial[0]:
                with self.con:
                    self.con.execute(
                        "UPDATE jobs SET deleted_files=deleted_files+?, deleted_bytes=deleted_bytes+? WHERE id=?",
                        (partial[0], partial[1], job_id),
                    )
            raise
        kept += not_deleted
        self._purge_recycle(owner, source)

        self._record_deletion(job_id, deleted, deleted_bytes, len(kept))
        row = con.execute("SELECT deleted_files, deleted_bytes FROM jobs WHERE id=?", (job_id,)).fetchone()
        deleted, deleted_bytes = row["deleted_files"], row["deleted_bytes"]
        text = f"{owner}：已删除 NAS 源数据 {deleted} 个文件，{format_bytes(deleted_bytes)}"
        if protected:
            text += f"；按设置保留 {protected} 个非 raw 文件"
        if kept:
            text += f"；{len(kept)} 个文件不在磁带上或已改动，保留在 {source}"
        self.log(text)
        for rel_path, reason in kept[:20]:
            self.log(f"    保留：{rel_path}（{reason}）")
        if len(kept) > 20:
            self.log(f"    …… 另有 {len(kept) - 20} 个")

    def _recheck_on_tape(self, owner: str, candidates: list[source_cleanup.Candidate]) -> list[str]:
        """Files recorded on the tape that is in the drive must really be there. Returns the ones that are not."""
        root = self.cfg.tape_root
        try:
            marker = read_tape_marker(root) if os.path.isdir(root) else None
        except OSError:
            marker = None
        here = [c for c in candidates if marker and c.tape_id == marker]
        tar_ok: dict[int, bool] = {}
        problems = []
        for item in here:
            self._check_stop()
            if item.kind == "raw":
                ok = media.file_size(raw_media_path(root, owner, item.rel_path)) == item.size
            else:
                if item.batch_id not in tar_ok:
                    batch = self._batch(item.batch_id)
                    tar_ok[item.batch_id] = bool(
                        batch is not None and item.tar_name and batch["tar_size"] is not None
                        and media.file_size(tar_media_path(root, owner, item.tar_name)) == batch["tar_size"]
                    )
                ok = tar_ok[item.batch_id]
            if not ok:
                problems.append(item.rel_path)
        elsewhere = len(candidates) - len(here)
        if here:
            text = f"{owner}：已在磁带 {marker} 上重新核对 {len(here)} 个文件"
            self.log(text + (f"；另有 {elsewhere} 个文件在其他磁带上，按备份记录处理" if elsewhere else ""))
        elif candidates:
            self.log(f"{owner}：这些文件所在的磁带不在磁带机里，按备份记录处理。")
        return problems

    def _check_delete_paths(self, source: str) -> None:
        """Stricter than _check_job: deleting is refused anywhere near this program's own folders."""
        if source_cleanup.is_link(source):
            raise JobError(f"源文件夹 {source} 是一个指向别处的链接，为安全起见不删除。")
        real = media.real_path(source)
        for label, other in (
            ("中转目录", self.cfg.staging_root),
            ("磁带", self.cfg.tape_root),
            ("记录存放目录", self.cfg.data_dir),
        ):
            if media.overlaps(real, media.real_path(other)):
                raise JobError(f"源文件夹 {source} 与{label}（{other}）重叠，不能删除。请把它从队列移除。")

    def _purge_recycle(self, owner: str, source: str) -> None:
        """Empty the NAS recycle folder that belongs to this source, if it is safe to do so."""
        recycle = source_cleanup.recycle_path(source, self.cfg.nas_recycle_dir)
        if not recycle or not os.path.isdir(long_path(recycle)):
            return
        real = media.real_path(recycle)
        for label, other in (
            ("源文件夹", source), ("中转目录", self.cfg.staging_root),
            ("磁带", self.cfg.tape_root), ("记录存放目录", self.cfg.data_dir),
        ):
            if media.overlaps(real, media.real_path(other)):
                self.log(f"警告：回收站位置 {recycle} 与{label}重叠，没有清空回收站。请检查设置里的“NAS 回收站文件夹名”。")
                return
        if source_cleanup.is_link(recycle):
            self.log(f"警告：回收站位置 {recycle} 是一个链接，没有清空回收站。")
            return
        self.progress.current_file = recycle
        files, size, errors = source_cleanup.purge_tree(recycle, self._stop.is_set)
        text = f"{owner}：已清空 NAS 回收站 {recycle}（{files} 个文件，{format_bytes(size)}）"
        self.log(text + (f"；{errors} 项无法删除" if errors else ""))

    def _record_deletion(self, job_id: int, files: int, size: int, kept: int) -> None:
        """Mark the deletion done. files/size are added to what an interrupted earlier attempt counted."""
        with self.con:
            self.con.execute(
                "UPDATE jobs SET source_deleted_at=?, deleted_files=deleted_files+?, "
                "deleted_bytes=deleted_bytes+?, kept_files=? WHERE id=?",
                (db.now(), files, size, kept, job_id),
            )
        self._notify(job_id)
