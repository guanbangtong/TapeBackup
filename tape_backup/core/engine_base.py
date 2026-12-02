"""Constants and errors shared by the parts of the backup engine."""

from __future__ import annotations

import tarfile
import threading

TAR_END_OVERHEAD = 2 * tarfile.RECORDSIZE  # end-of-archive blocks plus padding to a full record
MAX_ATTEMPTS = 3
# One tape drive: a backup and a restore must never use it at the same time.
TAPE_DRIVE = threading.Lock()
MTIME_TOLERANCE = 2.0  # seconds; file systems round modification times differently

# "delete" (optional, per job): wait, then remove the NAS source. Its unit is "seconds" while waiting.
PHASES = ("scan", "stage", "tape", "verify", "cleanup", "delete")

EJECT_REMINDER = "取出磁带前，请先在 LTFS 软件里正常弹出磁带，确保内容已完整写入。"


class EngineError(Exception):
    """The run cannot continue (tape or staging disk problem). The message is shown to the user."""


class JobError(Exception):
    """This job cannot run now (its source is missing or unusable). Other jobs in the queue still can."""


class StagingWriteError(EngineError):
    """Writing to the staging disk failed, most likely because it is full."""
