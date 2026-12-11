"""Fixed-size page manager with a redo write-ahead log (WAL).

File layout
-----------
The database file is an array of 4 KiB pages. Page 0 holds the header:

    magic (8s) | page_size (u32) | page_count (u32) | catalog_root (u32)

Durability protocol (per commit)
--------------------------------
1. Every dirty page (plus the header) is appended to ``<db>-wal`` as a frame:
   ``page_no (u32) | crc32 (u32) | page bytes``.
2. A commit record is written: ``0xFFFFFFFF | crc-of-frame-headers | n_frames``.
3. The WAL is fsync'ed.                 <- the commit point
4. Pages are copied into the main file, which is fsync'ed.
5. The WAL is deleted.

On open, a WAL with a valid commit record is replayed (redo); a WAL without
one (the process died during step 1-2) is discarded. Either way the database
ends up at a transaction boundary — never half-written.

Uncommitted changes live only in memory (``_dirty``), so rollback is simply
dropping them. Savepoints record the previous version of each page a statement touches,
which gives cheap statement-level atomicity inside explicit transactions.
"""

import os
import struct
import zlib
from collections import OrderedDict

from .errors import SimulatedCrash, StorageError

PAGE_SIZE = 4096
MAGIC = b"PICODB\x00\x01"
_HEADER = struct.Struct(">8sIII")
WAL_MAGIC = b"PICOWAL1"
_FRAME = struct.Struct(">II")
_U32 = struct.Struct(">I")
COMMIT_MARKER = 0xFFFFFFFF


class Pager:
    def __init__(self, path: str, cache_pages: int = 4096):
        self.path = path
        self.wal_path = path + "-wal"
        self.cache_pages = cache_pages
        self.fault = None  # test hook: "after_wal" | "torn_wal"
        self.stats = {"disk_reads": 0, "pages_written": 0, "commits": 0}

        self._clean: "OrderedDict[int, bytes]" = OrderedDict()
        self._dirty: dict[int, bytes] = {}
        self._decoded: dict[int, tuple] = {}  # page_no -> (bytes, decoded node)
        self._undo = None  # page_no -> previous dirty bytes (None = was clean)

        exists = os.path.exists(path)
        self._f = open(path, "r+b" if exists else "w+b")
        self.recovered_frames = self._recover()

        if os.fstat(self._f.fileno()).st_size == 0:
            self.is_new = True
            self.page_count = 1
            self.catalog_root = 0
            self._dirty[0] = self._header_bytes()
        else:
            self.is_new = False
            self._load_header()

    # ------------------------------------------------------------------ header
    def _header_bytes(self) -> bytes:
        raw = _HEADER.pack(MAGIC, PAGE_SIZE, self.page_count, self.catalog_root)
        return raw.ljust(PAGE_SIZE, b"\x00")

    def _load_header(self) -> None:
        self._f.seek(0)
        raw = self._f.read(_HEADER.size)
        if len(raw) < _HEADER.size:
            raise StorageError("database file is truncated")
        magic, page_size, page_count, catalog_root = _HEADER.unpack(raw)
        if magic != MAGIC:
            raise StorageError("not a PicoDB database file")
        if page_size != PAGE_SIZE:
            raise StorageError(f"unsupported page size {page_size}")
        self.page_count = page_count
        self.catalog_root = catalog_root

    # ------------------------------------------------------------ page access
    def read(self, pno: int) -> bytes:
        data = self._dirty.get(pno)
        if data is not None:
            return data
        data = self._clean.get(pno)
        if data is not None:
            self._clean.move_to_end(pno)
            return data
        if not 0 <= pno < self.page_count:
            raise StorageError(f"page {pno} out of range (page_count={self.page_count})")
        self._f.seek(pno * PAGE_SIZE)
        data = self._f.read(PAGE_SIZE)
        if len(data) != PAGE_SIZE:
            raise StorageError(f"short read on page {pno}")
        self.stats["disk_reads"] += 1
        self._cache_clean(pno, data)
        return data

    def write(self, pno: int, data: bytes, decoded=None) -> None:
        if len(data) > PAGE_SIZE:
            raise StorageError(f"page {pno} overflow ({len(data)} bytes)")
        if not 0 < pno < self.page_count:
            raise StorageError(f"cannot write page {pno}")
        data = bytes(data).ljust(PAGE_SIZE, b"\x00")
        self._remember(pno)
        self._dirty[pno] = data
        self._clean.pop(pno, None)
        if decoded is not None:
            self._decoded[pno] = (data, decoded)
        else:
            self._decoded.pop(pno, None)

    def allocate(self) -> int:
        pno = self.page_count
        self.page_count += 1
        self._remember(pno)
        self._dirty[pno] = bytes(PAGE_SIZE)
        return pno

    def read_decoded(self, pno: int, loader):
        """Return ``loader(page_bytes)``, memoized while the page is unchanged."""
        data = self.read(pno)
        hit = self._decoded.get(pno)
        if hit is not None and hit[0] is data:
            return hit[1]
        obj = loader(data)
        if len(self._decoded) >= self.cache_pages:
            self._decoded.clear()
        self._decoded[pno] = (data, obj)
        return obj

    def _cache_clean(self, pno: int, data: bytes) -> None:
        self._clean[pno] = data
        while len(self._clean) > self.cache_pages:
            old, _ = self._clean.popitem(last=False)
            self._decoded.pop(old, None)

    @property
    def has_changes(self) -> bool:
        return bool(self._dirty)

    # ------------------------------------------------------------ transactions
    def savepoint(self) -> None:
        """Start recording undo information (O(pages touched), not O(dirty pages))."""
        self._undo = {}
        self._undo_meta = (self.page_count, self.catalog_root)

    def release(self) -> None:
        self._undo = None

    def restore(self) -> None:
        """Undo every page change made since ``savepoint()``."""
        for pno, old in self._undo.items():
            if old is None:
                self._dirty.pop(pno, None)
            else:
                self._dirty[pno] = old
        self.page_count, self.catalog_root = self._undo_meta
        self._undo = None
        self._decoded.clear()

    def _remember(self, pno: int) -> None:
        if self._undo is not None and pno not in self._undo:
            self._undo[pno] = self._dirty.get(pno)

    def rollback(self) -> None:
        self._undo = None
        self._dirty.clear()
        self._decoded.clear()
        self._load_header()

    def commit(self) -> None:
        if not self._dirty:
            return
        self._dirty[0] = self._header_bytes()
        frames = sorted(self._dirty.items())

        with open(self.wal_path, "wb") as wal:
            wal.write(WAL_MAGIC)
            chain = 0
            for i, (pno, data) in enumerate(frames):
                header = _FRAME.pack(pno, zlib.crc32(data))
                if self.fault == "torn_wal" and i == len(frames) // 2:
                    wal.write(header + data[: PAGE_SIZE // 2])
                    wal.flush()
                    raise SimulatedCrash("crashed while writing the WAL")
                wal.write(header)
                wal.write(data)
                chain = zlib.crc32(header, chain)
            wal.write(_FRAME.pack(COMMIT_MARKER, chain) + _U32.pack(len(frames)))
            wal.flush()
            os.fsync(wal.fileno())

        if self.fault == "after_wal":
            raise SimulatedCrash("crashed after WAL commit, before checkpoint")

        self._apply(frames)
        os.remove(self.wal_path)

        for pno, data in frames:
            self._cache_clean(pno, data)
        self._dirty.clear()
        self.is_new = False
        self.stats["commits"] += 1
        self.stats["pages_written"] += len(frames)

    def _apply(self, frames) -> None:
        for pno, data in frames:
            self._f.seek(pno * PAGE_SIZE)
            self._f.write(data)
        self._f.flush()
        os.fsync(self._f.fileno())

    def _recover(self) -> int:
        """Replay a committed WAL left by a crash; discard an incomplete one."""
        if not os.path.exists(self.wal_path):
            return 0
        with open(self.wal_path, "rb") as wal:
            data = wal.read()

        frames, committed = [], False
        if data[: len(WAL_MAGIC)] == WAL_MAGIC:
            pos, chain = len(WAL_MAGIC), 0
            while pos + _FRAME.size <= len(data):
                pno, crc = _FRAME.unpack_from(data, pos)
                header = data[pos:pos + _FRAME.size]
                pos += _FRAME.size
                if pno == COMMIT_MARKER:
                    committed = (
                        pos + 4 <= len(data)
                        and crc == chain
                        and _U32.unpack_from(data, pos)[0] == len(frames)
                    )
                    break
                page = data[pos:pos + PAGE_SIZE]
                pos += PAGE_SIZE
                if len(page) != PAGE_SIZE or zlib.crc32(page) != crc:
                    break  # torn frame -> transaction never committed
                frames.append((pno, page))
                chain = zlib.crc32(header, chain)

        if committed:
            self._apply(frames)
        os.remove(self.wal_path)
        return len(frames) if committed else 0

    def close(self) -> None:
        self._f.close()
