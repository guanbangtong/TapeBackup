"""Engine, part 2: copy a batch to the staging disk (raw files as they are, the rest into a tar).

The methods run on an Engine (see engine.py), which provides self.con, self.cfg, self.progress, self.log ...
"""

from __future__ import annotations

import os
import sqlite3
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import copier, media
from .copier import (
    PART_SUFFIX,
    CopyError,
    format_bytes,
    list_tar,
    long_path,
    prune_empty_dirs,
    remove_quietly,
    with_retry,
)
from .engine_base import (
    EngineError,
    JobError,
    StagingWriteError,
)
from .media import (
    archive_dir_name,
    raw_media_path,
    tar_member_name,
)


class StageMixin:

    def _stage(self, job: sqlite3.Row, batch: sqlite3.Row) -> bool:
        """Bring the batch onto the staging disk. Returns False if nothing could be staged."""
        con = self.con
        owner, batch_id = job["owner"], batch["id"]
        stage_root = os.path.join(self.cfg.staging_root, archive_dir_name(owner))
        tar_path = os.path.join(stage_root, batch["tar_name"]) if batch["tar_name"] else None

        rows = con.execute(
            "SELECT * FROM files WHERE batch_id=? AND status IN ('PENDING','STAGED') ORDER BY id", (batch_id,)
        ).fetchall()
        nonraw = [r for r in rows if r["kind"] == "nonraw"]
        raw = [r for r in rows if r["kind"] == "raw"]

        # What an interrupted earlier run left behind is reused only if it was recorded as complete.
        # (Its content is checked against the recorded SHA-256 when it is written to tape.)
        tar_ready = bool(
            nonraw
            and tar_path
            and batch["tar_size"] is not None
            and batch["tar_sha256"]
            and all(r["status"] == "STAGED" for r in nonraw)
            and media.file_size(tar_path) == batch["tar_size"]
        )
        raw_todo = [
            r for r in raw
            if not (r["status"] == "STAGED" and media.file_size(raw_media_path(self.cfg.staging_root, owner, r["rel_path"])) == r["size"])
        ]
        with con:
            if nonraw and not tar_ready:
                con.execute(
                    "UPDATE files SET status='PENDING', sha256=NULL WHERE batch_id=? AND kind='nonraw'", (batch_id,)
                )
                con.execute(
                    "UPDATE batches SET tar_size=NULL, tar_sha256=NULL, tar_written=NULL WHERE id=?", (batch_id,)
                )
            con.executemany(
                "UPDATE files SET status='PENDING', sha256=NULL, written=NULL WHERE id=?",
                [(r["id"],) for r in raw_todo],
            )

        todo_bytes = sum(r["size"] for r in raw_todo) + (0 if tar_ready else sum(r["size"] for r in nonraw))
        total_bytes = sum(r["size"] for r in rows)
        self._begin_phase(job["id"], "stage", done=total_bytes - todo_bytes, total=total_bytes)
        self.log(f"第 {batch['seq']} 批：暂存到中转盘，{format_bytes(todo_bytes)}")

        try:
            if nonraw and not tar_ready:
                assert tar_path is not None
                self._build_tar(job, batch, nonraw, tar_path)
            if raw_todo:
                self._stage_raw(job, raw_todo)
        except StagingWriteError as e:
            # Usually the disk filled up because files grew after the scan. Give back what could not
            # be staged (with fresh sizes, so the next plan is right) and carry on with what is here.
            self._release_unstaged(job, batch_id)
            if not con.execute(
                "SELECT COUNT(*) FROM files WHERE batch_id=? AND status='STAGED'", (batch_id,)
            ).fetchone()[0]:
                raise EngineError(f"{e}。请清理中转盘 {self.cfg.staging_root} 后重新点击开始，会从中断处继续。") from e
            self.log(f"警告：{e}。这一批先处理已经暂存好的文件，其余的留到下一批。")

        staged = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN kind='raw' THEN size END), 0), "
            "       COALESCE(SUM(kind='nonraw'), 0) FROM files WHERE batch_id=? AND status='STAGED'",
            (batch_id,),
        ).fetchone()
        if staged[0] == 0:
            with con:
                con.execute("DELETE FROM batches WHERE id=?", (batch_id,))
            prune_empty_dirs(stage_root)
            self.log(f"第 {batch['seq']} 批没有可备份的文件，已取消。")
            return False
        with con:
            if not staged[2]:  # no tar in this batch after all
                con.execute(
                    "UPDATE batches SET tar_name=NULL, tar_size=NULL, tar_sha256=NULL WHERE id=?", (batch_id,)
                )
            tar_size = self._batch(batch_id)["tar_size"] or 0
            con.execute("UPDATE batches SET status='STAGED', bytes=? WHERE id=?", (staged[1] + tar_size, batch_id))
        return True

    def _build_tar(self, job: sqlite3.Row, batch: sqlite3.Row, nonraw: list[sqlite3.Row], tar_path: str) -> None:
        con = self.con
        owner, source = job["owner"], job["source_path"]
        remove_quietly(tar_path)
        done: list[tuple[int, str, int]] = []  # (size, sha256, file id)
        try:
            with copier.TarWriter(tar_path) as tar:
                for row in nonraw:
                    self._check_stop()
                    self.progress.current_file = row["rel_path"]
                    src = os.path.join(source, row["rel_path"])
                    arcname = tar_member_name(owner, row["rel_path"])
                    try:
                        size, sha = with_retry(
                            lambda src=src, arcname=arcname: tar.add(
                                src, arcname, should_stop=self._stop.is_set, on_bytes=self.progress.add
                            ),
                            delay=self._retry_delay,
                            should_stop=self._stop.is_set,
                        )
                    except CopyError as e:
                        if e.side == "dst":
                            raise
                        self._source_failure(job, row, e)
                        continue
                    done.append((size, sha, row["id"]))
        except CopyError as e:  # writing the tar itself failed (also when closing it)
            raise StagingWriteError(f"写入中转盘失败（空间不足？）：{e}") from e

        if not done:
            remove_quietly(tar_path)
            return
        try:  # read the tar back: every member must be there with the size we wrote
            members = list_tar(tar_path)
        except (tarfile.TarError, OSError) as e:
            raise EngineError(f"tar 包校验失败：{tar_path}（{e}）") from e
        if len(members) != len(done) or sum(m[1] for m in members) != sum(d[0] for d in done):
            raise EngineError(f"tar 包内容与预期不符：{tar_path}")
        with con:  # members, tar size and tar checksum are recorded together: that is what marks the tar complete
            con.executemany("UPDATE files SET status='STAGED', size=?, sha256=? WHERE id=?", done)
            con.execute(
                "UPDATE batches SET tar_size=?, tar_sha256=? WHERE id=?", (media.file_size(tar_path), tar.sha256, batch["id"])
            )

    def _stage_raw(self, job: sqlite3.Row, rows: list[sqlite3.Row]) -> None:
        con = self.con
        owner, source = job["owner"], job["source_path"]
        abort = threading.Event()  # set when the main thread hits a fatal error, so workers stop too

        def should_stop() -> bool:
            return self._stop.is_set() or abort.is_set()

        def work(rel_path: str) -> tuple[int, str]:
            self.progress.current_file = rel_path
            src = os.path.join(source, rel_path)
            dst = raw_media_path(self.cfg.staging_root, owner, rel_path)
            return with_retry(
                lambda: copier.copy_file(src, dst, should_stop=should_stop, on_bytes=self.progress.add),
                delay=self._retry_delay,
                should_stop=should_stop,
            )

        pool = ThreadPoolExecutor(max_workers=max(1, int(self.cfg.threads)))
        try:
            futures = {pool.submit(work, r["rel_path"]): r for r in rows}
            for future in as_completed(futures):
                row = futures[future]
                try:
                    size, sha = future.result()
                except CopyError as e:
                    if e.side == "dst":
                        raise StagingWriteError(f"写入中转盘失败（空间不足？）：{e}") from e
                    self._source_failure(job, row, e)
                    continue
                con.execute("UPDATE files SET status='STAGED', size=?, sha256=? WHERE id=?", (size, sha, row["id"]))
                con.commit()
        except BaseException:
            abort.set()
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    def _source_failure(self, job: sqlite3.Row, row: sqlite3.Row, error: CopyError) -> None:
        """A source file could not be read after retries: skip that file, or pause the job if the NAS is gone."""
        if not os.path.isdir(long_path(job["source_path"])):
            raise JobError(f"源文件夹无法访问：{job['source_path']}（{error.cause}）。请检查 NAS 连接。")
        with self.con:
            self.con.execute(
                "UPDATE files SET status='FAILED', batch_id=NULL, error=? WHERE id=?", (str(error.cause), row["id"])
            )
        if row["kind"] == "raw":  # a copy from an earlier interrupted run must not linger on the staging disk
            self._remove_staged_raw(job["owner"], row["rel_path"])
        self.progress.drop(row["size"])
        self.log(f"警告：读取失败，已跳过：{row['rel_path']}（{error.cause}）")

    def _release_unstaged(self, job: sqlite3.Row, batch_id: int) -> None:
        """Take the files that are not staged out of the batch again, with their current sizes."""
        con = self.con
        rows = con.execute("SELECT * FROM files WHERE batch_id=? AND status='PENDING'", (batch_id,)).fetchall()
        updates = []
        for row in rows:
            now_size = media.file_size(os.path.join(job["source_path"], row["rel_path"]))
            updates.append((row["size"] if now_size is None else now_size, row["id"]))
            if row["kind"] == "raw":
                self._remove_staged_raw(job["owner"], row["rel_path"])
        with con:
            con.executemany("UPDATE files SET batch_id=NULL, size=? WHERE id=?", updates)

    def _remove_staged_raw(self, owner: str, rel_path: str) -> None:
        path = raw_media_path(self.cfg.staging_root, owner, rel_path)
        remove_quietly(path)
        remove_quietly(path + PART_SUFFIX)
