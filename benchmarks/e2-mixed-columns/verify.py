"""Rebuild independent block expectations and decode physical archives without archive.py."""
from collections import Counter
from hashlib import sha256
import re
from struct import pack, unpack_from

import zstandard
from rkv1.transforms import csv_columns_decode, csv_columns_encode

BLOCK = 65536
SAFE_FIELD = re.compile(rb'(?:[^"\r]*|"(?:[^"]|"")*")')


def column_frame(raw):
    lines = raw.split(b"\n")
    body = lines[1:-1]
    if not 2 <= len(body) <= 16384:
        return None
    separator = next((x for x in (b";", b",", b"\t") if x in body[0]), None)
    if separator is None:
        return None
    rows, ends = [], []
    for line in body:
        has_cr = line.endswith(b"\r")
        ends.append(has_cr)
        row = line.removesuffix(b"\r").split(separator)
        if (not 2 <= len(row) <= 128 or (rows and len(row) != len(rows[0]))
                or any(b"\r" in field or SAFE_FIELD.fullmatch(field) is None for field in row)):
            return None
        rows.append(row)
    prefix, suffix = lines[0] + b"\n", lines[-1]
    lanes = [b"\n".join(column) for column in zip(*rows, strict=True)]
    framed = (pack("<8sBHHIII", b"RKVDCOL1", separator[0], len(rows), len(lanes), len(prefix), len(suffix), len(raw))
              + prefix + suffix + bytes(ends) + b"".join(pack("<BI", 0, len(lane)) + lane for lane in lanes))
    return framed if len(framed) <= 4 * len(raw) + 256 else None


def unfold(data, length):
    magic, separator, rows, columns, pre, post, total = unpack_from("<8sBHHIII", data)
    if (magic != b"RKVDCOL1" or total != length or separator not in (9, 44, 59)
            or not 2 <= rows <= 16384 or not 2 <= columns <= 128 or rows * columns > length):
        raise ValueError("reference column header")
    start, stop = data[25:25 + pre], data[25 + pre:25 + pre + post]
    cursor = 25 + pre + post + rows
    ends = data[cursor - rows:cursor]
    if len(ends) != rows or any(bit > 1 for bit in ends):
        raise ValueError("reference line endings")
    separator = bytes([separator])
    collection = []
    for _ in range(columns):
        form, n = unpack_from("<BI", data, cursor)
        cursor += 5
        parts = data[cursor:cursor + n].split(b"\n")
        cursor += n
        if form != 0 or len(parts) != rows or any(separator in field or b"\r" in field for field in parts):
            raise ValueError("reference literal column")
        collection.append(parts)
    out = start + b"".join(separator.join(row) + (b"\r\n" if end else b"\n")
                           for row, end in zip(zip(*collection, strict=True), ends, strict=True)) + stop
    if cursor != len(data) or len(out) != length:
        raise ValueError("reference exact column length")
    return out


def expected_alternatives(source):
    codec = zstandard.ZstdCompressor(level=3, write_checksum=True, write_content_size=True)
    result = []
    for pos in range(0, len(source), BLOCK):
        raw = source[pos:pos + BLOCK]
        alt = {0: (len(raw), raw), 1: (len(raw), codec.compress(raw))}
        for method, framed in ((2, csv_columns_encode(raw)), (3, column_frame(raw))):
            if framed is not None:
                alt[method] = len(framed), codec.compress(framed)
        result.append(alt)
    return result


def check_archive(encoded, source, arm, reference):
    allowed = {"raw": (0, 1), "legacy": (0, 1, 2), "mixed": (0, 1, 2, 3)}[arm]
    magic, count, size = unpack_from("<8sII", encoded)
    if magic != b"RKVECOL1" or count != len(reference) or size != len(source):
        raise ValueError("reference archive header")
    cursor = 16 + count * 45
    codec = zstandard.ZstdDecompressor()
    observed = Counter()
    for n, alternatives in enumerate(reference):
        method, raw_B, coded_B, stored_B, digest = unpack_from("<BIII32s", encoded, 16 + n * 45)
        expected = min((m for m in allowed if m in alternatives), key=lambda m: (len(alternatives[m][1]), m))
        size, packed = alternatives[expected]
        block = source[BLOCK * n:BLOCK * (n + 1)]
        payload = encoded[cursor:cursor + stored_B]
        cursor += stored_B
        if (method != expected or coded_B != size or stored_B != len(packed) or payload != packed
                or raw_B != len(block) or digest != sha256(block).digest()):
            raise ValueError("reference payload or indexed choice differs")
        if method != 0:
            if zstandard.frame_content_size(payload) != coded_B:
                raise ValueError("reference Zstd content size")
            payload = codec.decompress(payload, max_output_size=coded_B, allow_extra_data=False)
        if method == 2:
            payload = csv_columns_decode(payload, raw_B)
        if method == 3:
            payload = unfold(payload, raw_B)
        if payload != block:
            raise ValueError("reference original differs")
        observed[str(method)] += 1
    if cursor != len(encoded):
        raise ValueError("reference unexpected trailing payload")
    return dict(observed)
