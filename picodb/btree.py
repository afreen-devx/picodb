"""Disk-backed B+tree.

Each node occupies exactly one page:

    kind (1 byte: 1=leaf, 2=internal) | payload length (u32) | codec payload

Leaves hold sorted (key, value) pairs and a ``next`` pointer to the right
sibling, so range scans walk the leaf chain without revisiting parents.
Internal nodes hold ``keys`` and ``children`` with len(children) == len(keys)+1;
child i covers keys < keys[i], child i+1 covers keys >= keys[i].

Design choices
--------------
* Nodes split by *byte size* rather than entry count, so variable-length
  rows pack pages efficiently. Entries are capped at PAGE_SIZE/4 so a split
  always produces two halves that fit.
* The root page number never changes: when the root splits, its contents
  move to a fresh page and the root becomes an internal node above it. This
  means the catalog never has to be rewritten after a split.
* Deletes are lazy (no merge/rebalance). Search stays correct because
  separator keys remain valid bounds; the cost is some under-filled pages
  after heavy deletes, which is the same trade-off many production engines make.
"""

from bisect import bisect_left, bisect_right

from .codec import decode, encode
from .errors import DuplicateKey, StorageError
from .pager import PAGE_SIZE

LEAF, INTERNAL = 1, 2
_PREFIX = 5
MAX_ENTRY_BYTES = PAGE_SIZE // 4


class Node:
    __slots__ = ("leaf", "keys", "vals", "next")

    def __init__(self, leaf: bool, keys: list, vals: list, next_page: int = 0):
        self.leaf = leaf
        self.keys = keys
        self.vals = vals  # values (leaf) or child page numbers (internal)
        self.next = next_page


def _load(data: bytes) -> Node:
    kind = data[0]
    if kind not in (LEAF, INTERNAL):
        raise StorageError(f"corrupt node page (kind={kind})")
    length = int.from_bytes(data[1:_PREFIX], "big")
    keys, vals, nxt = decode(data[_PREFIX:_PREFIX + length])
    return Node(kind == LEAF, keys, vals, nxt)


def _dump(node: Node) -> bytes:
    payload = encode([node.keys, node.vals, node.next])
    kind = LEAF if node.leaf else INTERNAL
    return bytes([kind]) + len(payload).to_bytes(4, "big") + payload


def _balanced_split(sizes: list[int], lo: int, hi: int) -> int:
    """Index where the cumulative byte size first reaches half, clamped to [lo, hi]."""
    half, acc = sum(sizes) / 2, 0
    for i, s in enumerate(sizes):
        acc += s
        if acc >= half:
            return max(lo, min(hi, i + 1))
    return hi


class BTree:
    def __init__(self, pager, root: int):
        self.pager = pager
        self.root = root

    @classmethod
    def create(cls, pager) -> "BTree":
        pno = pager.allocate()
        tree = cls(pager, pno)
        tree._put(pno, Node(True, [], [], 0))
        return tree

    # ----------------------------------------------------------------- helpers
    def _get(self, pno: int) -> Node:
        return self.pager.read_decoded(pno, _load)

    def _put(self, pno: int, node: Node) -> None:
        data = _dump(node)
        if len(data) > PAGE_SIZE:
            raise StorageError("B+tree node overflow")
        self.pager.write(pno, data, decoded=node)

    def _find_leaf(self, key) -> tuple[int, Node]:
        pno = self.root
        node = self._get(pno)
        while not node.leaf:
            pno = node.vals[bisect_right(node.keys, key)]
            node = self._get(pno)
        return pno, node

    # -------------------------------------------------------------- operations
    def get(self, key, default=None):
        _, node = self._find_leaf(key)
        i = bisect_left(node.keys, key)
        if i < len(node.keys) and node.keys[i] == key:
            return node.vals[i]
        return default

    def insert(self, key, value, replace: bool = False) -> None:
        if len(encode(key)) + len(encode(value)) > MAX_ENTRY_BYTES:
            raise StorageError(f"row too large (limit is {MAX_ENTRY_BYTES} bytes encoded)")
        split = self._insert(self.root, key, value, replace)
        if split is not None:
            sep, right = split
            left = self.pager.allocate()
            self._put(left, self._get(self.root))
            self._put(self.root, Node(False, [sep], [left, right]))

    def _insert(self, pno: int, key, value, replace: bool):
        node = self._get(pno)
        if node.leaf:
            i = bisect_left(node.keys, key)
            if i < len(node.keys) and node.keys[i] == key:
                if not replace:
                    raise DuplicateKey(f"duplicate key {key!r}")
                node.vals[i] = value
            else:
                node.keys.insert(i, key)
                node.vals.insert(i, value)
        else:
            i = bisect_right(node.keys, key)
            split = self._insert(node.vals[i], key, value, replace)
            if split is None:
                return None
            sep, right = split
            node.keys.insert(i, sep)
            node.vals.insert(i + 1, right)

        data = _dump(node)
        if len(data) <= PAGE_SIZE:
            self.pager.write(pno, data, decoded=node)
            return None
        return self._split(pno, node)

    def _split(self, pno: int, node: Node):
        rp = self.pager.allocate()
        n = len(node.keys)
        if node.leaf:
            sizes = [len(encode(k)) + len(encode(v)) for k, v in zip(node.keys, node.vals)]
            mid = _balanced_split(sizes, 1, n - 1)
            right = Node(True, node.keys[mid:], node.vals[mid:], node.next)
            left = Node(True, node.keys[:mid], node.vals[:mid], rp)
            sep = right.keys[0]
        else:
            sizes = [len(encode(k)) + 9 for k in node.keys]
            mid = _balanced_split(sizes, 1, n - 2)
            sep = node.keys[mid]
            left = Node(False, node.keys[:mid], node.vals[:mid + 1])
            right = Node(False, node.keys[mid + 1:], node.vals[mid + 1:])
        self._put(rp, right)
        self._put(pno, left)
        return sep, rp

    def delete(self, key) -> bool:
        pno, node = self._find_leaf(key)
        i = bisect_left(node.keys, key)
        if i < len(node.keys) and node.keys[i] == key:
            del node.keys[i]
            del node.vals[i]
            self._put(pno, node)
            return True
        return False

    def scan(self, start=None):
        """Yield (key, value) in key order, beginning at the first key >= start."""
        if start is None:
            node = self._get(self.root)
            while not node.leaf:
                node = self._get(node.vals[0])
            i = 0
        else:
            _, node = self._find_leaf(start)
            i = bisect_left(node.keys, start)
        while True:
            keys, vals = node.keys, node.vals
            while i < len(keys):
                yield keys[i], vals[i]
                i += 1
            if not node.next:
                return
            node = self._get(node.next)
            i = 0

    def max_key(self, default=None):
        node = self._get(self.root)
        while not node.leaf:
            node = self._get(node.vals[-1])
        if node.keys:
            return node.keys[-1]
        last = default  # rightmost leaf emptied by deletes: fall back to a scan
        for k, _ in self.scan():
            last = k
        return last

    def height(self) -> int:
        """Number of levels from the root to a leaf (1 for a single-page tree)."""
        h, node = 1, self._get(self.root)
        while not node.leaf:
            node = self._get(node.vals[0])
            h += 1
        return h

    def stats(self) -> dict:
        height, leaves, internal, entries = 0, 0, 0, 0
        level = [self.root]
        while level:
            height += 1
            nxt = []
            for pno in level:
                node = self._get(pno)
                if node.leaf:
                    leaves += 1
                    entries += len(node.keys)
                else:
                    internal += 1
                    nxt.extend(node.vals)
            level = nxt
        return {"height": height, "leaf_pages": leaves,
                "internal_pages": internal, "entries": entries}
