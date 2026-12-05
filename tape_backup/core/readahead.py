"""Where copy_file gets its data from: read and hashed in turn with the writing, or ahead of it in a thread.

On the way to tape, reading the staging disk (with hashing) and writing the tape take about as long as
each other (3:14 and 3:19 for a 3 TB batch), so doing them at the same time nearly halves the tape phase.
Both kinds hand out the file chunk by chunk, keep its SHA-256 and the seconds spent reading and hashing,
and raise the source's own exception (an OSError) where the reading failed.
"""

from __future__ import annotations

import hashlib
import queue
import threading
import time
from io import RawIOBase
from typing import Iterator

THREAD_NAME = "tape-readahead"
BUFFERS = 4  # chunks in flight at most: one being read, one being written, two waiting
_clock = time.perf_counter


class InTurn:
    """Read and hash the next chunk only when the caller asks for it."""

    def __init__(self, fsrc: RawIOBase, chunk: int) -> None:
        self.digest = hashlib.sha256()
        self.read = 0.0  # seconds
        self.hash = 0.0
        self._fsrc = fsrc
        self._buf = bytearray(chunk)

    def __enter__(self) -> "InTurn":
        return self

    def __exit__(self, *exc) -> None:
        pass

    def __iter__(self) -> Iterator[memoryview]:
        view = memoryview(self._buf)
        while True:
            t0 = _clock()
            n = self._fsrc.readinto(self._buf)
            t1 = _clock()
            self.read += t1 - t0
            if not n:
                return
            self.digest.update(view[:n])
            self.hash += _clock() - t1
            yield view[:n]


class ReadAhead:
    """Read and hash in a background thread while the caller writes the chunks it already has.

    Only BUFFERS chunks exist; a chunk is reused once the caller asks for the next one, which bounds the
    memory. Leaving the `with` block stops the thread and waits for it, so the file can then be closed.
    """

    def __init__(self, fsrc: RawIOBase, chunk: int) -> None:
        self.digest = hashlib.sha256()
        self.read = 0.0  # seconds, spent in the reading thread
        self.hash = 0.0
        self._fsrc = fsrc
        self._ready: queue.Queue = queue.Queue()  # (buffer, n); None at the end; or the exception that ended reading
        self._free: queue.Queue = queue.Queue()   # buffers to read into
        for _ in range(BUFFERS):
            self._free.put(bytearray(chunk))
        self._quit = threading.Event()
        self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)

    def __enter__(self) -> "ReadAhead":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._quit.set()      # the caller may have given up early (stop, write error)
        self._free.put(None)  # wakes the reader if it is waiting for a buffer
        self._thread.join()

    def _run(self) -> None:
        try:
            while True:
                buf = self._free.get()
                if buf is None or self._quit.is_set():
                    return
                t0 = _clock()
                n = self._fsrc.readinto(buf)
                t1 = _clock()
                self.read += t1 - t0
                if not n:
                    self._ready.put(None)
                    return
                self.digest.update(memoryview(buf)[:n])  # in file order: this thread reads the chunks in turn
                self.hash += _clock() - t1
                self._ready.put((buf, n))
        except BaseException as e:  # handed to the caller, who raises it
            self._ready.put(e)

    def __iter__(self) -> Iterator[memoryview]:
        while True:
            item = self._ready.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            buf, n = item
            yield memoryview(buf)[:n]
            self._free.put(buf)  # the caller has written it
