"""Pure-Python decoder for SQLite's binary JSONB format (used by Medal DBs on SQLite < 3.45)."""

from __future__ import annotations

import json
import struct
from typing import Any

# Official SQLite JSONB element type codes (low nibble of header byte)
_NULL = 0
_TRUE = 1
_FALSE = 2
_INT = 3
_INT5 = 4
_FLOAT = 5
_FLOAT5 = 6
_TEXT = 7
_TEXTJ = 8
_TEXT5 = 9
_TEXTRAW = 10
_ARRAY = 11
_OBJECT = 12


def _read_header(buf: bytes, pos: int) -> tuple[int, int, int]:
    """Return (type_code, payload_start, payload_end) for the element at pos."""
    if pos >= len(buf):
        raise ValueError("Unexpected end of JSONB buffer")
    header = buf[pos]
    type_code = header & 0x0F
    size_code = (header >> 4) & 0x0F
    pos += 1

    if size_code <= 11:
        length = size_code
    elif size_code == 12:
        if pos + 1 > len(buf):
            raise ValueError("Truncated JSONB 1-byte length")
        length = buf[pos]
        pos += 1
    elif size_code == 13:
        if pos + 2 > len(buf):
            raise ValueError("Truncated JSONB 2-byte length")
        (length,) = struct.unpack_from(">H", buf, pos)
        pos += 2
    elif size_code == 14:
        if pos + 4 > len(buf):
            raise ValueError("Truncated JSONB 4-byte length")
        (length,) = struct.unpack_from(">I", buf, pos)
        pos += 4
    else:  # size_code == 15
        if pos + 8 > len(buf):
            raise ValueError("Truncated JSONB 8-byte length")
        (length,) = struct.unpack_from(">Q", buf, pos)
        pos += 8

    end = pos + length
    if end > len(buf):
        raise ValueError("JSONB element extends past buffer end")
    return type_code, pos, end


def _decode_at(buf: bytes, pos: int) -> tuple[Any, int]:
    type_code, start, end = _read_header(buf, pos)
    payload = buf[start:end]

    if type_code == _NULL:
        return None, end
    if type_code == _TRUE:
        return True, end
    if type_code == _FALSE:
        return False, end
    if type_code in (_INT, _INT5):
        raw = payload.decode("ascii", errors="strict")
        return int(raw, 0), end
    if type_code in (_FLOAT, _FLOAT5):
        raw = payload.decode("ascii", errors="strict")
        return float(raw), end
    if type_code in (_TEXT, _TEXTRAW):
        return payload.decode("utf-8", errors="replace"), end
    if type_code in (_TEXTJ, _TEXT5):
        text = payload.decode("utf-8", errors="replace")
        try:
            return json.loads(f'"{text}"'), end
        except json.JSONDecodeError:
            return text, end
    if type_code == _ARRAY:
        items: list[Any] = []
        cur = start
        while cur < end:
            val, cur = _decode_at(buf, cur)
            items.append(val)
        return items, end
    if type_code == _OBJECT:
        obj: dict[str, Any] = {}
        cur = start
        while cur < end:
            key, cur = _decode_at(buf, cur)
            if cur >= end:
                raise ValueError("JSONB object missing value for key")
            val, cur = _decode_at(buf, cur)
            obj[str(key)] = val
        return obj, end

    raise ValueError(f"Unsupported SQLite JSONB type code: {type_code}")


def decode_sqlite_jsonb(data: bytes | bytearray | memoryview) -> Any:
    """Decode a complete SQLite JSONB blob into Python objects."""
    buf = bytes(data)
    if not buf:
        raise ValueError("Empty JSONB buffer")
    val, _end = _decode_at(buf, 0)
    return val
