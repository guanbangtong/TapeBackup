"""Live progress numbers of a backup run, read by the UI from another thread."""

from __future__ import annotations

import threading


class Progress:
    """Live numbers for the UI. Copy threads only add to counters; the UI polls snapshot()."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.job_id: int | None = None
        self.owner = ""
        self.phase = "idle"          # idle | scan | stage | tape | verify | cleanup
        self.phase_unit = "bytes"    # bytes | files
        self.phase_done = 0
        self.phase_total = 0
        self.job_done = 0            # every byte counts twice: once staged, once on tape
        self.job_total = 0
        self.batch_seq = 0
        self.batch_estimate = 0      # expected number of batches for this job
        self.current_file = ""
        self.scan_files = 0
        self.scan_bytes = 0
        self.tape_id = ""

    def add(self, n: int) -> None:
        with self._lock:
            self.phase_done += n
            self.job_done += n

    def step(self) -> None:
        """One item done in a phase counted in files."""
        with self._lock:
            self.phase_done += 1

    def drop(self, size: int) -> None:
        """A file left the current phase without being processed (failed or put back in the queue)."""
        with self._lock:
            self.phase_total -= size

    def snapshot(self) -> dict:
        with self._lock:
            job_total = self.job_total
            return {
                "job_id": self.job_id,
                "owner": self.owner,
                "phase": self.phase,
                "phase_unit": self.phase_unit,
                "phase_done": max(0, min(self.phase_done, self.phase_total)),
                "phase_total": max(0, self.phase_total),
                "job_done": max(0, min(self.job_done, job_total)),
                "job_total": job_total,
                "batch_seq": self.batch_seq,
                "batch_estimate": self.batch_estimate,
                "current_file": self.current_file,
                "scan_files": self.scan_files,
                "scan_bytes": self.scan_bytes,
                "tape_id": self.tape_id,
            }
