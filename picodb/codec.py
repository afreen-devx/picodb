"""Compact, self-describing binary encoding for Python values.

Used to serialize B+tree nodes, rows and catalog entries into pages.
Supported types: None, int (64-bit), float, str, bytes, tuple, list.
Tuples and lists are kept distinct so composite keys round-trip as tuples
(and therefore stay comparable to tuples built by the query layer).
"""

import struct

_NONE, _INT, _FLOAT, _STR, _BYTES, _TUPLE, _LIST = range(7)

_I64 = struct.Struct(">q")
_F64 = struct.Struct(">d")
_U32 = struct.Struct(">I")

_INT_MIN, _INT_MAX = -(2**63), 2**63 - 1


def encode(value) -> bytes:
    out = bytearray()
    _encode(value, out)
    return bytes(out)


def _encode(v, out: bytearray) -> None:
    if v is None:
        out.append(_NONE)
    elif isinstance(v, int):  # includes bool
        if not _INT_MIN <= v <= _INT_MAX:
            raise OverflowError(f"integer out of 64-bit range: {v}")
        out.append(_INT)
        out += _I64.pack(int(v))
    elif isinstance(v, float):
        out.append(_FLOAT)
        out += _F64.pack(v)
    elif isinstance(v, str):
        b = v.encode("utf-8")
        out.append(_STR)
        out += _U32.pack(len(b))
        out += b
    elif isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        out.append(_BYTES)
        out += _U32.pack(len(b))
        out += b
    elif isinstance(v, (tuple, list)):
        out.append(_TUPLE if isinstance(v, tuple) else _LIST)
        out += _U32.pack(len(v))
        for item in v:
            _encode(item, out)
    else:
        raise TypeError(f"cannot encode value of type {type(v).__name__}")


def decode(data):
    value, pos = _decode(memoryview(data), 0)
    if pos != len(data):
        raise ValueError("trailing bytes after encoded value")
    return value


def _decode(buf: memoryview, pos: int):
    tag = buf[pos]
    pos += 1
    if tag == _NONE:
        return None, pos
    if tag == _INT:
        return _I64.unpack_from(buf, pos)[0], pos + 8
    if tag == _FLOAT:
        return _F64.unpack_from(buf, pos)[0], pos + 8
    if tag in (_STR, _BYTES):
        (n,) = _U32.unpack_from(buf, pos)
        pos += 4
        raw = bytes(buf[pos:pos + n])
        return (raw.decode("utf-8") if tag == _STR else raw), pos + n
    if tag in (_TUPLE, _LIST):
        (n,) = _U32.unpack_from(buf, pos)
        pos += 4
        items = []
        for _ in range(n):
            item, pos = _decode(buf, pos)
            items.append(item)
        return (tuple(items) if tag == _TUPLE else items), pos
    raise ValueError(f"unknown type tag {tag}")
