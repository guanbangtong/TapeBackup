"""copy_file with overlap=True (reading in a background thread while writing) must behave exactly like
taking turns: same bytes, same checksum, same cleanup on errors and stop, and no thread left behind."""

from __future__ import annotations

import builtins
import hashlib
import os
import random
import threading
import time

import pytest

from tape_backup.core import copier, readahead
from tape_backup.core.copier import CopyError, HashMismatch, Stopped, copy_file

CHUNK = 4096


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make(path, size: int, seed: int = 1) -> bytes:
    data = random.Random(seed).randbytes(size)
    path.write_bytes(data)
    return data


def readers_left() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == readahead.THREAD_NAME]


def copy(*args, **kw):
    """copy_file, but a copy that hangs (two threads waiting for each other) fails the test instead of
    blocking the whole test run."""
    outcome: dict = {}

    def run():
        try:
            outcome["result"] = copy_file(*args, **kw)
        except BaseException as e:
            outcome["error"] = e

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive(), "copy_file hangs"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


class Wrapped:
    """A file whose reads or writes fail, stall or are slow after a while."""

    def __init__(self, f, *, fail_read_after=None, fail_write_after=None, read_delay=0.0, write_delay=0.0):
        self._f = f
        self._reads = 0
        self._written = 0
        self.fail_read_after, self.fail_write_after = fail_read_after, fail_write_after
        self.read_delay, self.write_delay = read_delay, write_delay

    def readinto(self, b):
        self._reads += 1
        time.sleep(self.read_delay)
        if self.fail_read_after is not None and self._reads > self.fail_read_after:
            raise OSError(5, "read error")
        return self._f.readinto(b)

    def write(self, b):
        time.sleep(self.write_delay)
        if self.fail_write_after is not None and self._written >= self.fail_write_after:
            raise OSError(28, "No space left on device")
        n = self._f.write(b)
        self._written += n
        return n

    def __getattr__(self, name):
        return getattr(self._f, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._f.close()


def patch_open(monkeypatch, **by_name):
    """by_name: file name -> Wrapped options for that file."""

    def fake_open(path, mode="r", *args, **kw):
        f = builtins.open(path, mode, *args, **kw)
        for name, options in by_name.items():
            if os.path.basename(str(path)).startswith(name):
                return Wrapped(f, **options)
        return f

    monkeypatch.setattr(copier, "open", fake_open, raising=False)


@pytest.mark.parametrize("size", [0, 1, CHUNK, CHUNK + 1, 300_001])
def test_overlap_gives_the_same_copy(tmp_path, size):
    data = make(tmp_path / "src.bin", size)
    os.utime(tmp_path / "src.bin", (1_600_000_000, 1_600_000_000))
    for overlap in (False, True):
        got: list[int] = []
        dst = tmp_path / f"out_{overlap}.bin"
        assert copy(str(tmp_path / "src.bin"), str(dst), on_bytes=got.append, chunk=CHUNK,
                         expect_sha=sha(data), overlap=overlap) == (size, sha(data))
        assert dst.read_bytes() == data and sum(got) == size
        assert os.path.getmtime(dst) == pytest.approx(1_600_000_000, abs=1)
    assert not readers_left()


@pytest.mark.parametrize("overlap", [False, True])
def test_read_error_mid_copy(tmp_path, monkeypatch, overlap):
    make(tmp_path / "src.bin", 50_000)
    patch_open(monkeypatch, **{"src.bin": {"fail_read_after": 3}})
    got: list[int] = []
    with pytest.raises(CopyError) as ei:
        copy(str(tmp_path / "src.bin"), str(tmp_path / "dst.bin"), on_bytes=got.append, chunk=CHUNK,
                  overlap=overlap)
    assert ei.value.side == "src"
    assert sorted(os.listdir(tmp_path)) == ["src.bin"]  # neither dst nor dst.part
    assert sum(got) == 0 and got
    assert not readers_left()


@pytest.mark.parametrize("overlap", [False, True])
def test_write_error_mid_copy_does_not_hang(tmp_path, monkeypatch, overlap):
    make(tmp_path / "src.bin", 200_000)
    patch_open(monkeypatch, **{"dst.bin": {"fail_write_after": 10_000}})
    got: list[int] = []
    with pytest.raises(CopyError) as ei:  # the reader is waiting for a free buffer when the write fails
        copy(str(tmp_path / "src.bin"), str(tmp_path / "dst.bin"), on_bytes=got.append, chunk=CHUNK,
             overlap=overlap)
    assert ei.value.side == "dst"
    assert sorted(os.listdir(tmp_path)) == ["src.bin"]
    assert sum(got) == 0 and got
    assert not readers_left()


@pytest.mark.parametrize("overlap", [False, True])
def test_stop_mid_copy(tmp_path, overlap):
    make(tmp_path / "src.bin", 100_000)
    got: list[int] = []
    with pytest.raises(Stopped):
        copy(str(tmp_path / "src.bin"), str(tmp_path / "dst.bin"), should_stop=lambda: len(got) >= 3,
                  on_bytes=got.append, chunk=CHUNK, overlap=overlap)
    assert sorted(os.listdir(tmp_path)) == ["src.bin"]
    assert sum(got) == 0 and len(got) > 3
    assert not readers_left()


@pytest.mark.parametrize("overlap", [False, True])
def test_bad_checksum_is_refused(tmp_path, overlap):
    make(tmp_path / "src.bin", 50_000)
    (tmp_path / "dst.bin").write_bytes(b"old")
    with pytest.raises(HashMismatch):
        copy(str(tmp_path / "src.bin"), str(tmp_path / "dst.bin"), chunk=CHUNK, expect_sha="0" * 64,
                  overlap=overlap)
    assert (tmp_path / "dst.bin").read_bytes() == b"old"
    assert not (tmp_path / "dst.bin.part").exists()
    assert not readers_left()


def test_overlap_reads_while_writing(tmp_path, monkeypatch):
    """Reading and writing equally slow: taking turns costs their sum, overlapping about the larger one."""
    make(tmp_path / "src.bin", 8 * CHUNK)
    patch_open(monkeypatch, **{"src.bin": {"read_delay": 0.05}, "dst": {"write_delay": 0.05}})
    timing = {False: {}, True: {}}
    for overlap in (False, True):
        copy(str(tmp_path / "src.bin"), str(tmp_path / f"dst_{overlap}.bin"), chunk=CHUNK,
                  timing=timing[overlap], overlap=overlap)
    in_turn, overlapped = timing[False], timing[True]
    assert in_turn["total"] >= in_turn["read"] + in_turn["write"]
    assert overlapped["read"] >= 9 * 0.05 * 0.9 and overlapped["write"] >= 8 * 0.05 * 0.9
    assert overlapped["total"] < 0.75 * (overlapped["read"] + overlapped["write"])
    assert overlapped["wait"] < in_turn["wait"] / 2  # the writer rarely waits for data
