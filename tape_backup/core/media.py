"""Where things are on the staging disk and on tape, the tape id marker, and small path helpers."""

from __future__ import annotations

import os
import re

from .copier import long_path


# ---------------------------------------------------------------- on-media layout

def archive_dir_name(owner: str) -> str:
    return f"{owner}_archive"


def raw_media_path(root: str, owner: str, rel_path: str) -> str:
    """Where a raw file lives under a staging or tape root: <root>\\<owner>_archive\\<owner>\\<rel_path>."""
    return os.path.join(root, archive_dir_name(owner), owner, rel_path)


def tar_media_path(root: str, owner: str, tar_name: str) -> str:
    return os.path.join(root, archive_dir_name(owner), tar_name)


def tar_member_name(owner: str, rel_path: str) -> str:
    """Name of a non-raw file inside its batch tar: <owner>/<rel_path with forward slashes>."""
    return f"{owner}/{rel_path.replace(os.sep, '/')}"


def tar_member_cost(owner: str, rel_path: str, size: int) -> int:
    """Upper bound of the space a file takes inside a tar: data, header, padding, PAX record for the name."""
    name_bytes = len(tar_member_name(owner, rel_path).encode("utf-8"))
    return size + 2048 + 512 * (name_bytes // 512 + 1)


_BAD_NAME_CHARS = set('\\/:*?"<>|')


def valid_owner_name(name: str) -> bool:
    """An owner name becomes a folder name on the staging disk and on tape, so it must be a plain one."""
    return bool(
        name
        and name == name.strip()
        and not name.endswith(".")
        and not any(c in _BAD_NAME_CHARS or ord(c) < 32 for c in name)
    )


# ---------------------------------------------------------------- tape identity
#
# The tape id is kept in the NAME of an empty file in the tape root (TAPE_ID_MB2FEQ.txt).
# LTFS keeps file names in its index, which is in memory once the tape is mounted, so
# checking the id never makes the drive seek away from where it is writing.

TAPE_MARKER_PREFIX = "TAPE_ID_"
TAPE_MARKER_SUFFIX = ".txt"
_TAPE_ID_RE = re.compile(r"[A-Z0-9][A-Z0-9_-]*")


def normalize_tape_id(text: str | None) -> str:
    """Upper-case and validate a tape id; '' if it is not usable."""
    text = (text or "").strip().upper()
    return text if _TAPE_ID_RE.fullmatch(text) else ""


def read_tape_marker(tape_root: str) -> str | None:
    """The tape id recorded on the inserted tape, or None for a tape never used by this program."""
    for name in sorted(os.listdir(tape_root)):
        upper = name.upper()
        if upper.startswith(TAPE_MARKER_PREFIX) and upper.endswith(TAPE_MARKER_SUFFIX.upper()):
            tape_id = normalize_tape_id(name[len(TAPE_MARKER_PREFIX): -len(TAPE_MARKER_SUFFIX)])
            if tape_id:
                return tape_id
    return None


def write_tape_marker(tape_root: str, tape_id: str) -> None:
    with open(os.path.join(tape_root, f"{TAPE_MARKER_PREFIX}{tape_id}{TAPE_MARKER_SUFFIX}"), "wb"):
        pass


# ---------------------------------------------------------------- paths

def file_size(path: str | None) -> int | None:
    """Size of a file, or None if it does not exist or cannot be read."""
    if not path:
        return None
    try:
        return os.stat(long_path(path)).st_size
    except OSError:
        return None


def real_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def overlaps(a: str, b: str) -> bool:
    """True if one of the two (normalised) paths is the other or lies inside it."""
    a, b = a.rstrip(os.sep), b.rstrip(os.sep)
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)
