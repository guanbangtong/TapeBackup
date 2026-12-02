"""Backup engine: scan -> stage on the local disk -> write to tape -> verify -> clean up, batch by batch.

No UI code here. A front end drives it like this:

    engine = Engine(cfg, on_log=..., ask_tape=..., on_job_update=...)
    result, message = engine.run(tape_id)      # blocking; call it from a worker thread
    engine.stop()                              # from any thread; run() returns ("stopped", "")
    engine.progress.snapshot()                 # from any thread; poll it with a timer

Create a new Engine for every run: one that was stopped stays stopped.

Callbacks (all called from the thread that runs run()):
    on_log(text)                       one human-readable line
    ask_tape(reason, suggested) -> id  a tape must be inserted/changed/confirmed; block until the user
                                       answers, return the tape id they confirmed, or None to stop
    on_job_update(job_id)              a job's row changed (status, counters)

Every step is recorded in the database before the next one starts, so an interrupted
run (stop button, crash, power loss) continues where it left off the next time run() is called.

Rules that protect data:
  * Staging copies are deleted only in _cleanup, and _cleanup only runs for a batch whose row says
    ARCHIVED, which is written only after every file of the batch was found on tape with the right size.
  * A file gets its real name (on the staging disk and on tape) only when it is complete and its
    SHA-256 is right; until then it is "<name>.part". So an archived file on tape is only ever
    replaced by a complete, verified newer version.
  * What is "already on tape" after an interruption is decided by what this program recorded as
    completely written (files.written / batches.tar_written), never by a same-sized file alone.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import traceback
from datetime import datetime
from typing import Callable

from . import db, media
from .copier import (
    CopyError,
    Stopped,
    format_bytes,
    long_path,
    prune_empty_dirs,
    remove_quietly,
)
from .engine_base import (
    EJECT_REMINDER,
    MAX_ATTEMPTS,
    MTIME_TOLERANCE,
    PHASES,
    TAPE_DRIVE,
    TAR_END_OVERHEAD,
    EngineError,
    JobError,
    StagingWriteError,
)
from .media import (
    archive_dir_name,
    normalize_tape_id,
    raw_media_path,
    read_tape_marker,
    tar_media_path,
    tar_member_cost,
    tar_member_name,
    valid_owner_name,
)
from .progress import Progress
from .config import Config
from .engine_delete import DeleteMixin
from .engine_scan import ScanMixin
from .engine_stage import StageMixin
from .engine_tape import TapeMixin

# Names other modules and the tests import from here.
__all__ = [
    "EJECT_REMINDER", "MAX_ATTEMPTS", "MTIME_TOLERANCE", "PHASES", "TAPE_DRIVE", "TAR_END_OVERHEAD",
    "CopyError", "Engine", "EngineError", "JobError", "Progress", "StagingWriteError", "Stopped",
    "archive_dir_name", "db", "normalize_tape_id", "raw_media_path", "read_tape_marker", "tar_media_path",
    "tar_member_cost", "tar_member_name", "valid_owner_name",
]


class Engine(ScanMixin, StageMixin, TapeMixin, DeleteMixin):
    def __init__(
        self,
        cfg: Config,
        *,
        on_log: Callable[[str], None] | None = None,
        ask_tape: Callable[[str, str | None], str | None] | None = None,
        on_job_update: Callable[[int], None] | None = None,
        disk_free: Callable[[str], int] | None = None,
        disk_total: Callable[[str], int] | None = None,
        retry_delay: float = 2.0,
    ) -> None:
        self.cfg = cfg
        self.progress = Progress()
        self.tape_id = ""
        self._on_log = on_log
        self._ask_tape = ask_tape
        self._on_job_update = on_job_update
        self._free = disk_free or (lambda path: shutil.disk_usage(path).free)
        self._total = disk_total or (lambda path: shutil.disk_usage(path).total)
        self._retry_delay = retry_delay
        self._stop = threading.Event()
        self._confirmed_unmarked = ""  # tape id the user confirmed for a tape that carries no marker
        self.con: sqlite3.Connection = None  # type: ignore[assignment]  # opened in run()

    def stop(self) -> None:
        """Ask the engine to stop. The file in flight is abandoned and redone next time."""
        self._stop.set()

    def run(self, tape_id: str) -> tuple[str, str]:
        """Process every unfinished and queued job. Returns ('done'|'stopped'|'error', message)."""
        if not TAPE_DRIVE.acquire(blocking=False):
            return "error", "正在从磁带取回文件，磁带机被占用。请等取回完成后再开始备份。"
        try:
            return self._run(tape_id)
        finally:
            TAPE_DRIVE.release()

    def _run(self, tape_id: str) -> tuple[str, str]:
        self.tape_id = normalize_tape_id(tape_id)
        self.progress.tape_id = self.tape_id
        try:
            os.makedirs(self.cfg.staging_root, exist_ok=True)
            self.con = db.connect(self.cfg.db_path)
        except (OSError, sqlite3.Error) as e:
            return "error", f"无法打开记录数据库或中转目录：{e}"
        try:
            pending = db.pending_deletions(self.con)  # backed up earlier, source not deleted yet
            jobs = db.active_jobs(self.con)
            if not jobs and not pending:
                return "done", "队列里没有需要备份的任务。"
            failed = 0
            skipped: list[str] = []
            for job in pending + jobs:
                try:
                    if job["status"] == "DONE":
                        self._delete_source(job)
                    else:
                        failed += self._run_job(job)
                except JobError as e:  # this job cannot run; the others still can
                    self.log(f"任务 {job['owner']} 未完成：{e}")
                    skipped.append(f"{job['owner']}：{e}")
            total = len(pending) + len(jobs)
            if skipped:
                return "error", (
                    f"{len(skipped)} 个任务未完成（其余 {total - len(skipped)} 个已完成）。"
                    "问题解决后重新点击开始即可继续：\n\n" + "\n".join(skipped)
                )
            message = f"全部完成，共 {total} 个任务。"
            if failed:
                message += f"\n有 {failed} 个文件未能备份，可在“记录”页查看。"
            return "done", f"{message}\n\n{EJECT_REMINDER}"
        except Stopped:
            self.log("已停止。下次点击开始会从中断处继续。")
            return "stopped", ""
        except EngineError as e:
            self.log(f"错误：{e}")
            return "error", str(e)
        except Exception as e:  # a bug or an unexpected system error: stop rather than guess
            self.log("意外错误：\n" + traceback.format_exc())
            return "error", f"意外错误：{e!r}"
        finally:
            self.progress.phase = "idle"
            self.progress.current_file = ""
            self.con.close()

    def abandon_job(self, job_id: int) -> None:
        """Give up an unfinished job. Call only while the engine is not running.

        Staging copies of batches that never reached tape are deleted. What is already
        on tape stays recorded; the job is kept as CANCELLED if it archived anything.
        """
        con = db.connect(self.cfg.db_path)
        try:
            job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None or job["status"] not in ("RUNNING", "QUEUED"):
                return
            stage_root = os.path.join(self.cfg.staging_root, archive_dir_name(job["owner"]))
            for batch in con.execute("SELECT * FROM batches WHERE job_id=? AND cleaned=0", (job_id,)).fetchall():
                for row in con.execute(
                    "SELECT rel_path FROM files WHERE batch_id=? AND kind='raw'", (batch["id"],)
                ):
                    self._remove_staged_raw(job["owner"], row["rel_path"])
                if batch["tar_name"]:
                    remove_quietly(os.path.join(stage_root, batch["tar_name"]))
            prune_empty_dirs(stage_root)
            with con:
                con.execute("DELETE FROM files WHERE job_id=? AND status NOT IN ('ARCHIVED','REPLACED')", (job_id,))
                con.execute("DELETE FROM batches WHERE job_id=? AND status!='ARCHIVED'", (job_id,))
                con.execute("UPDATE batches SET cleaned=1 WHERE job_id=?", (job_id,))
                kept = con.execute("SELECT COUNT(*) FROM files WHERE job_id=?", (job_id,)).fetchone()[0]
                if kept:
                    self._update_counters(con, job_id)
                    con.execute(
                        "UPDATE jobs SET status='CANCELLED', finished_at=? WHERE id=?", (db.now(), job_id)
                    )
                else:
                    con.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        finally:
            con.close()

    def log(self, text: str) -> None:
        line = f"{datetime.now():%H:%M:%S}  {text}"
        try:
            os.makedirs(self.cfg.log_dir, exist_ok=True)
            with open(os.path.join(self.cfg.log_dir, f"{datetime.now():%Y-%m-%d}.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        if self._on_log:
            self._on_log(line)

    def _run_job(self, job: sqlite3.Row) -> int:
        """Run one job to completion. Returns the number of files that could not be backed up."""
        con = self.con
        job_id = job["id"]
        p = self.progress
        p.job_id, p.owner = job_id, job["owner"]
        p.batch_seq = p.batch_estimate = 0
        p.job_done = p.job_total = 0
        self.log(f"开始任务：{job['owner']}（{job['source_path']}）")
        self._check_job(job)

        con.execute(
            "UPDATE jobs SET status='RUNNING', started_at=COALESCE(started_at, ?) WHERE id=?", (db.now(), job_id)
        )
        con.commit()
        self._notify(job_id)

        if not job["scanned"]:
            self._scan(job)

        while True:
            self._check_stop()
            batch = con.execute(
                "SELECT * FROM batches WHERE job_id=? AND (status!='ARCHIVED' OR cleaned=0) ORDER BY id LIMIT 1",
                (job_id,),
            ).fetchone()
            if batch is None:
                batch = self._plan_batch(job)
                if batch is None:
                    break
            else:
                self.log(f"继续未完成的第 {batch['seq']} 批（状态 {batch['status']}）")
            batch_id = batch["id"]
            self._set_batch_estimate(job_id, batch)

            if batch["status"] == "STAGING":
                if not self._stage(job, batch):
                    continue
                batch = self._batch(batch_id)
            if batch["status"] == "STAGED":
                if not self._to_tape(job, batch):
                    continue
                batch = self._batch(batch_id)
            self._cleanup(job, batch)
            self._notify(job_id)

        failed = self._finish(job)
        self._delete_source(job)
        return failed

    def _check_job(self, job: sqlite3.Row) -> None:
        """Refuse a job whose name or source folder would make the program work on its own files."""
        owner, source = job["owner"], job["source_path"]
        if not valid_owner_name(owner):
            raise JobError(f"名称“{owner}”不能用作文件夹名。请把它从队列移除，换一个名称重新添加。")
        if not os.path.isdir(long_path(source)):
            raise JobError(f"源文件夹不存在或无法访问：{source}")
        real = media.real_path(source)
        own_staging = os.path.join(self.cfg.staging_root, archive_dir_name(owner))
        for label, other in (
            ("这个名称在中转盘上的暂存文件夹", own_staging),
            ("磁带", self.cfg.tape_root),
            ("记录存放目录", self.cfg.data_dir),
        ):
            if media.overlaps(real, media.real_path(other)):
                raise JobError(f"源文件夹 {source} 与{label}（{other}）重叠，不能备份。请把它从队列移除。")

    def _finish(self, job: sqlite3.Row) -> int:
        con = self.con
        job_id = job["id"]
        with con:
            self._update_counters(con, job_id)
            con.execute("UPDATE jobs SET status='DONE', finished_at=? WHERE id=?", (db.now(), job_id))
        prune_empty_dirs(os.path.join(self.cfg.staging_root, archive_dir_name(job["owner"])))
        self._begin_phase(job_id, "cleanup", done=0, total=0, unit="files")  # re-base: the job bar ends at 100%
        row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        tapes = con.execute(
            "SELECT GROUP_CONCAT(DISTINCT tape_id) FROM batches WHERE job_id=? AND status='ARCHIVED'", (job_id,)
        ).fetchone()[0]
        text = f"任务完成：{row['owner']}，{row['done_files']} 个文件，{format_bytes(row['done_bytes'])}"
        if tapes:
            text += f"，磁带 {tapes}"
        if row["failed_files"]:
            text += f"；{row['failed_files']} 个文件未能备份"
        self.log(text)
        self._notify(job_id)

        if self.cfg.db_backup_dir:
            try:
                dest = db.backup_database(con, self.cfg.db_path, self.cfg.db_backup_dir)
                self.log(f"记录数据库已备份到 {dest}")
            except (OSError, sqlite3.Error) as e:
                self.log(f"警告：记录数据库备份到 NAS 失败（{e}），不影响已完成的磁带备份。")
        return row["failed_files"]

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise Stopped()

    def _notify(self, job_id: int) -> None:
        if self._on_job_update:
            self._on_job_update(job_id)

    def _batch(self, batch_id: int) -> sqlite3.Row:
        return self.con.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()

    def _begin_phase(self, job_id: int, phase: str, *, done: int, total: int, unit: str = "bytes",
                     on_tape: int = 0) -> None:
        """Switch the progress display to a new phase and re-base the job total from the database.

        on_tape: bytes of the current batch that are on tape but not yet recorded as ARCHIVED.
        """
        sums = dict(
            self.con.execute(
                "SELECT status, COALESCE(SUM(size), 0) FROM files WHERE job_id=? GROUP BY status", (job_id,)
            ).fetchall()
        )
        archived = sums.get("ARCHIVED", 0) + sums.get("REPLACED", 0)
        staged = sums.get("STAGED", 0) + archived
        failed = sums.get("FAILED", 0)
        p = self.progress
        with p._lock:
            p.phase, p.phase_unit = phase, unit
            p.phase_done, p.phase_total = done, total
            p.job_total = 2 * sum(sums.values())
            p.job_done = staged + archived + 2 * failed + on_tape
            p.current_file = ""

    @staticmethod
    def _update_counters(con: sqlite3.Connection, job_id: int) -> None:
        con.execute(
            "UPDATE jobs SET "
            " done_files=(SELECT COUNT(*) FROM files WHERE job_id=:j AND status IN ('ARCHIVED','REPLACED')),"
            " done_bytes=(SELECT COALESCE(SUM(size),0) FROM files WHERE job_id=:j AND status IN ('ARCHIVED','REPLACED')),"
            " failed_files=(SELECT COUNT(*) FROM files WHERE job_id=:j AND status='FAILED') "
            "WHERE id=:j",
            {"j": job_id},
        )
