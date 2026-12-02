"""Time the table pages in a REAL window with realistic data. Exit 0 = all within the limit, 2 = too slow.

Offscreen mode does not lay anything out, so it cannot catch a slow table: the same 300 records
took 26 ms offscreen and 18 s in a real window. That is why this runs as its own program with a
visible window; tests/test_ui_speed.py starts it.

Run:  .venv\\Scripts\\python.exe tools\\ui_speed_check.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)  # never offscreen

from PySide6.QtWidgets import QApplication  # noqa: E402

from tape_backup.core import db  # noqa: E402
from tape_backup.core.config import Config  # noqa: E402

# Upper scale agreed with the user (2026-12): at most 2000 backup records, 1 s for the records page.
JOBS = 2000
OWNERS = 120
FILES_PER_JOB = 100  # 200 000 files; a search shows at most 2000 of them
LIMITS = {"records": 1.0, "search": 0.5, "stats": 0.5}  # seconds per refresh


def make_db(cfg: Config) -> None:
    con = db.connect(cfg.db_path)
    owners = [f"Owner{i:03d}_张{i}" for i in range(OWNERS)]
    with con:
        for j in range(JOBS):
            owner = owners[j % OWNERS]
            stamp = f"20{20 + j % 7}-{1 + j % 12:02d}-{1 + j % 28:02d} 12:00:00"
            tape = f"MB{j // 40:04d}"
            job_id = con.execute(
                "INSERT INTO jobs(owner,source_path,status,created_at,finished_at,total_files,total_bytes,"
                "done_files,done_bytes,delete_source,source_deleted_at,deleted_files,raw_only_dirs) "
                "VALUES (?,?,'DONE',?,?,?,?,?,?,1,?,?,?)",
                (owner, f"X:\\{owner}\\项目数据\\2025\\质谱原始文件\\批次{j}", stamp, stamp,
                 FILES_PER_JOB, j * 10**9, FILES_PER_JOB, j * 10**9, stamp, FILES_PER_JOB,
                 "raw_data" if j % 3 == 0 else ""),
            ).lastrowid
            batch_id = con.execute(
                "INSERT INTO batches(job_id,seq,tape_id,status,bytes,created_at,archived_at) "
                "VALUES (?,1,?,'ARCHIVED',?,?,?)",
                (job_id, tape, j * 10**9, stamp, stamp),
            ).lastrowid
            con.executemany(
                "INSERT INTO files(job_id,batch_id,rel_path,size,kind,status,tape_id) "
                "VALUES (?,?,?,?,'raw','ARCHIVED',?)",
                [(job_id, batch_id, f"样品{k}\\sample_{j}_{k}.raw", 8 * 10**9, tape) for k in range(FILES_PER_JOB)],
            )
    con.close()


def timed(app: QApplication, fn, runs: int = 3) -> float:
    """Median of a few runs, so one busy moment of the PC does not decide the result."""
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        app.processEvents()  # include the layout the window really does
        times.append(time.perf_counter() - start)
    return sorted(times)[runs // 2]


def main() -> int:
    app = QApplication.instance() or QApplication([])
    if app.platformName() == "offscreen":
        print("必须在真实窗口里计时，不能用 offscreen。", file=sys.stderr)
        return 2
    from tape_backup.ui.records import RecordsPage
    from tape_backup.ui.search import SearchPage
    from tape_backup.ui.stats import StatsPage

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(staging_root=os.path.join(tmp, "s"), tape_root=os.path.join(tmp, "t"),
                     data_dir=os.path.join(tmp, "d"), reserve_staging_gb=0, reserve_tape_gb=0)
        make_db(cfg)
        results: list[tuple[str, float, float]] = []  # (what, seconds, limit)

        records = RecordsPage(cfg)
        records.resize(1400, 800)
        records.show()
        results.append((f"记录页 {JOBS} 条", timed(app, records.refresh), LIMITS["records"]))

        search = SearchPage(cfg)
        search.resize(1400, 800)
        search.show()
        search.keyword.setText("raw")
        results.append(("查询页 2000 条结果", timed(app, search.search), LIMITS["search"]))

        stats = StatsPage(cfg)
        stats.resize(1400, 800)
        stats.show()
        results.append((f"统计页 {OWNERS} 人", timed(app, stats.refresh), LIMITS["stats"]))

        for page in (records, search, stats):
            page.close()
            if hasattr(page, "con") and page.con is not None:
                page.con.close()

    for name, seconds, limit in results:
        print(f"{name}: {seconds * 1000:.0f} ms（上限 {limit * 1000:.0f} ms）")
    slow = [f"{name} {seconds:.2f} s > {limit} s" for name, seconds, limit in results if seconds > limit]
    if slow:
        print("太慢：" + "；".join(slow), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
