"""Engine, part 3: write a batch to tape, verify it, clean up the staging copies; change tapes.

The methods run on an Engine (see engine.py), which provides self.con, self.cfg, self.progress, self.log ...
"""

from __future__ import annotations

import os
import sqlite3

from . import copier, db, media
from .copier import (
    CopyError,
    Stopped,
    format_bytes,
    long_path,
    prune_empty_dirs,
    remove_quietly,
    with_retry,
)
from .engine_base import (
    MAX_ATTEMPTS,
    EngineError,
)
from .media import (
    archive_dir_name,
    normalize_tape_id,
    raw_media_path,
    read_tape_marker,
    tar_media_path,
)


def _hms(seconds: float) -> str:
    """Seconds as h:mm:ss for the log."""
    seconds = max(0, round(seconds))
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


class TapeMixin:

    def _to_tape(self, job: sqlite3.Row, batch: sqlite3.Row) -> bool:
        """Write the staged batch to tape and verify it. Returns False if nothing was left to archive."""
        con = self.con
        owner, batch_id = job["owner"], batch["id"]
        staging, tape = self.cfg.staging_root, self.cfg.tape_root

        rows = con.execute("SELECT * FROM files WHERE batch_id=? AND status='STAGED'", (batch_id,)).fetchall()
        nonraw = [r for r in rows if r["kind"] == "nonraw"]
        raw = sorted((r for r in rows if r["kind"] == "raw"), key=lambda r: r["rel_path"].lower())

        # (label, source on staging disk, destination on tape, size, sha256, tape it was written to, file row or None for the tar)
        items: list[tuple[str, str, str, int, str, str | None, sqlite3.Row | None]] = []
        if nonraw:
            name = batch["tar_name"]
            items.append((name, tar_media_path(staging, owner, name), tar_media_path(tape, owner, name),
                          batch["tar_size"], batch["tar_sha256"], batch["tar_written"], None))
        for r in raw:
            items.append((r["rel_path"], raw_media_path(staging, owner, r["rel_path"]),
                          raw_media_path(tape, owner, r["rel_path"]), r["size"], r["sha256"], r["written"], r))

        # After an interruption, what this program recorded as completely written to the tape that is
        # in the drive now (and is still there) is not written again. Asking for space may lead to a
        # tape change, so repeat until the tape stays the same.
        while True:
            self._ensure_tape(0)
            current = self.tape_id
            written = {i for i, item in enumerate(items) if item[5] == current and media.file_size(item[2]) == item[3]}
            need = sum(item[3] for i, item in enumerate(items) if i not in written)
            self._ensure_tape(need)
            if self.tape_id == current:
                break
        if batch["tape_id"] != self.tape_id:
            with con:
                con.execute("UPDATE batches SET tape_id=? WHERE id=?", (self.tape_id, batch_id))
            self.log(f"第 {batch['seq']} 批改为写入磁带 {self.tape_id}")

        total = sum(item[3] for item in items)
        self._begin_phase(job["id"], "tape", done=total - need, total=total, on_tape=total - need)
        self.log(f"第 {batch['seq']} 批：写入磁带 {self.tape_id}，{format_bytes(need)}")

        timing: dict[str, float] = {}
        for index, (label, src, dst, size, sha, _written, row) in enumerate(items):
            self._check_stop()
            self.progress.current_file = label
            if index in written:
                continue
            try:
                # The data read back from the staging disk must be what was read from the NAS;
                # only then does the file get its real name on tape.
                with_retry(
                    lambda src=src, dst=dst, sha=sha: copier.copy_file(
                        src, dst, should_stop=self._stop.is_set, on_bytes=self.progress.add,
                        chunk=copier.TAPE_CHUNK, expect_sha=sha, timing=timing, overlap=True,
                    ),
                    delay=self._retry_delay,
                    should_stop=self._stop.is_set,
                )
            except CopyError as e:
                if e.side == "dst":
                    raise EngineError(
                        f"写入磁带失败：{e}。中转盘上的数据已保留，处理好磁带后重新点击开始即可继续。"
                    ) from e
                self._requeue(job, batch, row, nonraw, size, f"中转盘上的副本无法读取或已损坏（{e.cause}）")
                continue
            if row is None:
                con.execute("UPDATE batches SET tar_written=? WHERE id=?", (self.tape_id, batch_id))
            else:
                con.execute("UPDATE files SET written=? WHERE id=?", (self.tape_id, row["id"]))
            con.commit()
        if timing:
            # Reading runs alongside writing, so the parts overlap; "等数据" is how long the tape side
            # waited for the reading side: large means the staging disk is the slow side.
            other = timing["total"] - timing["write"] - timing["wait"]
            self.log(
                f"第 {batch['seq']} 批写磁带用时 {_hms(timing['total'])}：读中转盘 {_hms(timing['read'])}，"
                f"算校验 {_hms(timing['hash'])}，写磁带 {_hms(timing['write'])}，"
                f"等数据 {_hms(timing['wait'])}，其他 {_hms(other)}"
            )

        # Verify: every file of the batch must exist on tape with the expected size.
        rows = con.execute("SELECT * FROM files WHERE batch_id=? AND status='STAGED'", (batch_id,)).fetchall()
        if not rows:
            with con:
                con.execute("DELETE FROM batches WHERE id=?", (batch_id,))
            self.log(f"第 {batch['seq']} 批的文件都需要重新暂存，已退回队列。")
            return False
        staged_ids = {r["id"] for r in rows}
        has_tar = any(r["kind"] == "nonraw" for r in rows)
        checks = [item for item in items if (has_tar if item[6] is None else item[6]["id"] in staged_ids)]
        self._begin_phase(job["id"], "verify", done=0, total=len(checks), unit="files",
                          on_tape=sum(item[3] for item in checks))
        for label, _src, dst, size, _sha, _written, _row in checks:
            self._check_stop()
            self.progress.current_file = label
            on_tape = media.file_size(dst)
            if on_tape != size:
                found = "不存在" if on_tape is None else f"大小为 {on_tape}"
                raise EngineError(
                    f"磁带校验失败：{label} 在磁带上{found}，应为 {size} 字节。"
                    "中转盘上的数据已保留，重新点击开始会重写这个文件。"
                )
            self.progress.step()

        # Only now is the batch recorded as archived; _cleanup deletes staging copies based on this record.
        stamp = db.now()
        tar_size = batch["tar_size"] if has_tar else 0
        new_raw_paths = {r["rel_path"].lower() for r in rows if r["kind"] == "raw"}
        with con:
            # A changed file was written over its old copy on this tape: the old record is no longer true.
            old = con.execute(
                "SELECT f.id, f.rel_path FROM files f JOIN jobs j ON j.id=f.job_id "
                "WHERE j.owner=? COLLATE NOCASE AND f.status='ARCHIVED' AND f.kind='raw' AND f.tape_id=?",
                (owner, self.tape_id),
            ).fetchall() if new_raw_paths else []
            con.executemany(
                "UPDATE files SET status='REPLACED' WHERE id=?",
                [(r["id"],) for r in old if r["rel_path"].lower() in new_raw_paths],
            )
            con.execute(
                "UPDATE files SET status='ARCHIVED', tape_id=?, "
                "tar_name=CASE WHEN kind='nonraw' THEN ? END WHERE batch_id=? AND status='STAGED'",
                (self.tape_id, batch["tar_name"], batch_id),
            )
            con.execute(
                "UPDATE batches SET status='ARCHIVED', archived_at=?, bytes=? WHERE id=?",
                (stamp, sum(r["size"] for r in rows if r["kind"] == "raw") + tar_size, batch_id),
            )
            self._update_counters(con, job["id"])
        self.log(f"第 {batch['seq']} 批已写入磁带 {self.tape_id} 并校验通过（{len(rows)} 个文件）")
        return True

    def _requeue(self, job: sqlite3.Row, batch: sqlite3.Row, row: sqlite3.Row | None,
                 nonraw: list[sqlite3.Row], size: int, reason: str) -> None:
        """A staged copy turned out unusable: send the file (or all members of the tar) back to be staged again."""
        con = self.con
        owner = job["owner"]
        if row is None:  # the tar
            targets = nonraw
            remove_quietly(tar_media_path(self.cfg.staging_root, owner, batch["tar_name"]))
            label = batch["tar_name"]
        else:
            targets = [row]
            self._remove_staged_raw(owner, row["rel_path"])
            label = row["rel_path"]
        with con:
            for target in targets:
                if target["attempts"] + 1 >= MAX_ATTEMPTS:
                    con.execute(
                        "UPDATE files SET status='FAILED', batch_id=NULL, error=?, attempts=attempts+1 WHERE id=?",
                        (reason, target["id"]),
                    )
                else:
                    con.execute(
                        "UPDATE files SET status='PENDING', batch_id=NULL, sha256=NULL, written=NULL, "
                        "attempts=attempts+1 WHERE id=?",
                        (target["id"],),
                    )
            if row is None:
                con.execute(
                    "UPDATE batches SET tar_name=NULL, tar_size=NULL, tar_sha256=NULL, tar_written=NULL WHERE id=?",
                    (batch["id"],),
                )
        self.progress.drop(size)
        self.log(f"警告：{label}：{reason}，将重新暂存。")

    def _cleanup(self, job: sqlite3.Row, batch: sqlite3.Row) -> None:
        """Delete the staging copies of a batch that is recorded as ARCHIVED."""
        con = self.con
        batch = self._batch(batch["id"])
        if batch["status"] != "ARCHIVED":  # the first rule from the module docstring
            raise EngineError(f"内部错误：第 {batch['seq']} 批尚未归档，拒绝删除中转文件。")
        owner = job["owner"]
        stage_root = os.path.join(self.cfg.staging_root, archive_dir_name(owner))
        self._begin_phase(job["id"], "cleanup", done=0, total=0, unit="files")

        paths = [
            raw_media_path(self.cfg.staging_root, owner, r["rel_path"])
            for r in con.execute(
                "SELECT rel_path FROM files WHERE batch_id=? AND kind='raw' AND status IN ('ARCHIVED','REPLACED')",
                (batch["id"],),
            )
        ]
        if batch["tar_name"]:
            paths.append(os.path.join(stage_root, batch["tar_name"]))
        for path in paths:
            try:
                os.remove(long_path(path))
            except FileNotFoundError:
                pass
            except OSError as e:
                raise EngineError(
                    f"磁带已写入并校验通过，但无法删除中转文件 {path}（{e}）。"
                    "请关闭占用它的程序后重新点击开始。"
                ) from e
        prune_empty_dirs(stage_root)
        with con:
            con.execute("UPDATE batches SET cleaned=1 WHERE id=?", (batch["id"],))

    def _ensure_tape(self, need_bytes: int) -> None:
        """Make sure the right tape is inserted, identified, and has need_bytes free; ask the user otherwise."""
        root = self.cfg.tape_root
        while True:
            self._check_stop()
            suggested = None
            confirming = ""
            if not os.path.isdir(root):
                reason = f"找不到磁带盘 {root}，请插入磁带。"
            else:
                try:
                    marker = read_tape_marker(root)
                except OSError as e:
                    marker = None
                    reason = f"无法读取磁带 {root}（{e}），请检查磁带。"
                else:
                    free = self._free(root) - self.cfg.reserve_tape_bytes
                    if marker and marker != self.tape_id:
                        suggested = marker
                        reason = (
                            f"磁带上记录的磁带号是 {marker}，与输入的 {self.tape_id or '（空）'} 不一致。"
                            "请确认磁带号。"
                        )
                    elif not self.tape_id:
                        reason = "请输入当前磁带的磁带号。"
                    elif not marker and self._confirmed_unmarked != self.tape_id and self._tape_known(self.tape_id):
                        # Two cartridges must never share an id: records would point at the wrong one.
                        suggested = confirming = self.tape_id
                        reason = (
                            f"这盘磁带上还没有磁带号标记，但记录里已经有磁带 {self.tape_id} 的数据。\n"
                            f"如果这就是那一盘（例如以前用旧脚本写过的磁带），请再次确认磁带号 {self.tape_id}；"
                            "如果这是另一盘磁带，请输入一个新的磁带号。"
                        )
                    elif free < need_bytes:
                        reason = (
                            f"磁带 {self.tape_id} 剩余空间不足（可用 {format_bytes(max(free, 0))}，"
                            f"需要 {format_bytes(need_bytes)}）。请换一盘磁带，并输入新磁带的磁带号。"
                        )
                    else:
                        if not marker:
                            try:
                                media.write_tape_marker(root, self.tape_id)
                            except OSError as e:
                                raise EngineError(f"无法写入磁带 {root}（是否写保护？）：{e}") from e
                            self.log(f"已在磁带上标记磁带号 {self.tape_id}")
                        return
            self.log(reason)
            answer = self._ask_tape(reason, suggested) if self._ask_tape else None
            new_id = normalize_tape_id(answer)
            if not new_id:
                raise Stopped()
            if new_id == confirming:
                self._confirmed_unmarked = new_id
            self.tape_id = new_id
            self.progress.tape_id = new_id

    def _tape_known(self, tape_id: str) -> bool:
        return self.con.execute(
            "SELECT 1 FROM batches WHERE tape_id=? AND status='ARCHIVED' LIMIT 1", (tape_id,)
        ).fetchone() is not None
