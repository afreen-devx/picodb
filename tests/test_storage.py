"""Codec, pager and B+tree tests, including model-based randomized testing."""

import random

import pytest

from picodb.btree import BTree
from picodb.codec import decode, encode
from picodb.errors import DuplicateKey, StorageError
from picodb.pager import Pager


@pytest.mark.parametrize("value", [
    None, 0, -1, 2**63 - 1, -(2**63), 3.5, float("-inf"), "", "héllo ✓", b"\x00\xff",
    (1, "a", None), [1, [2, (3,)]], ((1, 5), 42),
])
def test_codec_roundtrip(value):
    assert decode(encode(value)) == value
    assert type(decode(encode(value))) is type(value)


def test_codec_rejects_unsupported():
    with pytest.raises(TypeError):
        encode({"a": 1})
    with pytest.raises(OverflowError):
        encode(2**64)


@pytest.mark.parametrize("seed", range(5))
def test_btree_matches_dict_model(path, seed):
    """Random inserts/updates/deletes must agree with a plain dict at every step."""
    rng = random.Random(seed)
    pager = Pager(path)
    tree = BTree.create(pager)
    model = {}
    for _ in range(6000):
        op = rng.random()
        k = rng.randrange(3000)
        if op < 0.6:
            v = "v" * rng.randrange(0, 300)
            tree.insert(k, v, replace=True)
            model[k] = v
        elif op < 0.85:
            assert tree.delete(k) == (k in model)
            model.pop(k, None)
        else:
            assert tree.get(k) == model.get(k)
    assert list(tree.scan()) == sorted(model.items())
    assert tree.stats()["height"] >= 2  # the test actually exercised splits

    # range scans start at the right place
    start = 1500
    assert [k for k, _ in tree.scan(start)] == sorted(k for k in model if k >= start)

    pager.commit()
    root = tree.root
    pager.close()
    pager = Pager(path)
    assert list(BTree(pager, root).scan()) == sorted(model.items())
    pager.close()


def test_btree_composite_keys_and_duplicates(path):
    pager = Pager(path)
    tree = BTree.create(pager)
    for i in range(2000):
        tree.insert(((2, f"name{i % 50:02d}"), i), None)
    with pytest.raises(DuplicateKey):
        tree.insert(((2, "name07"), 7), None)
    hits = []
    for (k, rid), _ in tree.scan(((2, "name07"),)):
        if k != (2, "name07"):
            break
        hits.append(rid)
    assert hits == list(range(7, 2000, 50))


def test_btree_rejects_oversized_entry(path):
    tree = BTree.create(Pager(path))
    with pytest.raises(StorageError):
        tree.insert(1, "x" * 5000)


def test_root_page_is_stable_across_splits(path):
    pager = Pager(path)
    tree = BTree.create(pager)
    root = tree.root
    for i in range(5000):
        tree.insert(i, "payload" * 5)
    assert tree.root == root
    assert tree.stats()["height"] >= 2


def test_pager_rollback_discards_uncommitted(path):
    pager = Pager(path)
    tree = BTree.create(pager)
    pager.commit()
    tree.insert(1, "kept")
    pager.commit()
    tree.insert(2, "discarded")
    pager.rollback()
    assert list(tree.scan()) == [(1, "kept")]


def test_rejects_non_database_file(tmp_path):
    p = tmp_path / "junk.db"
    p.write_bytes(b"this is not a database" * 400)
    with pytest.raises(StorageError):
        Pager(str(p))
