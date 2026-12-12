"""Minimal reader for Minecraft's binary NBT format (big-endian, gzip-compressed).

Hypixel's auction endpoints give each item as ``item_bytes``: base64 of a gzipped NBT
compound ``{i: [ {id, Count, tag: {...}, Damage} ]}``. Only reading is needed.
"""

from __future__ import annotations

import base64
import gzip
import struct
from typing import Any

_B = struct.Struct(">b")
_H = struct.Struct(">H")
_h = struct.Struct(">h")
_i = struct.Struct(">i")
_q = struct.Struct(">q")
_f = struct.Struct(">f")
_d = struct.Struct(">d")


class NBTError(ValueError):
    pass


class _Reader:
    __slots__ = ("buf", "pos")

    def __init__(self, buf: bytes):
        self.buf = buf
        self.pos = 0

    def _take(self, n: int) -> bytes:
        p = self.pos
        if p + n > len(self.buf):
            raise NBTError("truncated NBT")
        self.pos = p + n
        return self.buf[p:p + n]

    def _unpack(self, s: struct.Struct):
        v = s.unpack_from(self.buf, self.pos)[0]
        self.pos += s.size
        return v

    def string(self) -> str:
        n = self._unpack(_H)
        return self._take(n).decode("utf-8", "replace")

    def payload(self, t: int) -> Any:
        try:
            if t == 1:
                return self._unpack(_B)
            if t == 2:
                return self._unpack(_h)
            if t == 3:
                return self._unpack(_i)
            if t == 4:
                return self._unpack(_q)
            if t == 5:
                return self._unpack(_f)
            if t == 6:
                return self._unpack(_d)
            if t == 7:
                return self._take(self._unpack(_i))
            if t == 8:
                return self.string()
            if t == 9:
                et = self._take(1)[0]
                n = self._unpack(_i)
                return [self.payload(et) for _ in range(n)]
            if t == 10:
                out = {}
                while True:
                    tt = self._take(1)[0]
                    if tt == 0:
                        return out
                    name = self.string()
                    out[name] = self.payload(tt)
            if t == 11:
                n = self._unpack(_i)
                return [self._unpack(_i) for _ in range(n)]
            if t == 12:
                n = self._unpack(_i)
                return [self._unpack(_q) for _ in range(n)]
        except struct.error as e:
            raise NBTError("truncated NBT") from e
        raise NBTError(f"unknown tag type {t}")


def read(raw: bytes) -> Any:
    """Parse uncompressed NBT bytes holding one named root tag."""
    r = _Reader(raw)
    t = r._take(1)[0]
    if t == 0:
        return None
    r.string()
    return r.payload(t)


def decode_item_bytes(item_bytes: str) -> dict:
    """Decode an auction's ``item_bytes`` and return the first item's NBT ``tag`` compound
    (holds ``ExtraAttributes`` and ``display``). Returns {} if there is no tag."""
    try:
        root = read(gzip.decompress(base64.b64decode(item_bytes)))
    except (OSError, ValueError, EOFError) as e:
        raise NBTError(str(e)) from e
    items = (root or {}).get("i") or []
    return (items[0].get("tag") or {}) if items else {}
