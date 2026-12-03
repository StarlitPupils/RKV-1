"""Equal-index archive with unchanged development mixed-column eligibility."""
from collections import Counter
from hashlib import sha256
import os
from pathlib import Path
from struct import Struct
import sys

import zstandard

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
if (ROOT / ".tools/e2-decimal-lanes-01").is_dir():
    sys.path.insert(0, str(ROOT / ".tools/e2-decimal-lanes-01"))
from decimal_lanes import MAX_RAW, expand, restore
from rkv1.transforms import csv_columns_decode, csv_columns_encode

MAGIC = b"RKVECOL1"
HEADER = Struct("<8sII")
UNIT = Struct("<BIII32s")
ARMS = {"raw": (0, 1), "legacy": (0, 1, 2), "mixed": (0, 1, 2, 3)}
CAP = 16 << 20


def compressor():
    return zstandard.ZstdCompressor(level=3, write_checksum=True, write_content_size=True)


def encode(raw, codec, methods):
    options = [(len(raw), 0, raw, len(raw))]
    compressed = codec.compress(raw)
    options.append((len(compressed), 1, compressed, len(raw)))
    if 2 in methods:
        v1 = csv_columns_encode(raw)
        if v1 is not None:
            compressed = codec.compress(v1)
            options.append((len(compressed), 2, compressed, len(v1)))
    if 3 in methods:
        mixed, digit_columns = expand(raw, False)
        if digit_columns:
            raise ValueError("unexpected digit lanes")
        if mixed is not None:
            compressed = codec.compress(mixed)
            options.append((len(compressed), 3, compressed, len(mixed)))
    _, method, payload, coded = min(options)
    return method, payload, coded


def write(path, raw, arm):
    if not 0 < len(raw) <= CAP:
        raise ValueError("original length")
    codec = compressor()
    entries = bytearray()
    payloads = []
    counts = Counter()
    for offset in range(0, len(raw), MAX_RAW):
        block = raw[offset:offset + MAX_RAW]
        method, payload, coded = encode(block, codec, ARMS[arm])
        entries.extend(UNIT.pack(method, len(block), coded, len(payload), sha256(block).digest()))
        payloads.append(payload)
        counts[method] += 1
    with path.open("xb") as out:
        out.write(HEADER.pack(MAGIC, len(payloads), len(raw)))
        out.write(entries)
        out.writelines(payloads)
        out.flush()
        os.fsync(out.fileno())
        return {"archive_B": out.tell(), "methods": dict(counts)}


class Reader:
    def __init__(self, path):
        self.file = path.open("rb")
        self.bytes_read = 0
        try:
            magic, count, self.total = HEADER.unpack(self._read(HEADER.size))
            if magic != MAGIC or not 0 < self.total <= CAP or count != (self.total + MAX_RAW - 1) // MAX_RAW:
                raise ValueError("invalid archive header")
            index = self._read(count * UNIT.size)
            self.entries = []
            offset = HEADER.size + len(index)
            length_on_disk = os.fstat(self.file.fileno()).st_size
            for n, entry in enumerate(UNIT.iter_unpack(index)):
                method, raw, coded, stored, digest = entry
                if (method not in ARMS["mixed"] or raw != min(MAX_RAW, self.total - n * MAX_RAW)
                        or not 0 < stored <= raw or not 0 < coded <= 4 * raw + 256
                        or (method == 0 and (raw != stored or raw != coded))
                        or (method == 1 and raw != coded) or offset + stored > length_on_disk):
                    raise ValueError("invalid archive entry")
                self.entries.append((offset, method, raw, coded, stored, digest))
                offset += stored
            if offset != length_on_disk:
                raise ValueError("trailing archive data")
            self.codec = zstandard.ZstdDecompressor()
        except BaseException:
            self.file.close()
            raise

    def _read(self, size):
        data = self.file.read(size)
        self.bytes_read += len(data)
        if len(data) != size:
            raise ValueError("short archive read")
        return data

    def block(self, number):
        offset, method, raw, coded, stored, digest = self.entries[number]
        self.file.seek(offset)
        data = self._read(stored)
        if method != 0:
            if zstandard.frame_content_size(data) != coded:
                raise ValueError("Zstd frame size differs from index")
            data = self.codec.decompress(data, max_output_size=coded, allow_extra_data=False)
            if method == 2:
                data = csv_columns_decode(data, raw)
            if method == 3:
                data = restore(data, raw)
        if len(data) != raw or sha256(data).digest() != digest:
            raise ValueError("block digest differs")
        return data

    def whole(self):
        return b"".join(self.block(number) for number in range(len(self.entries)))

    def read(self, offset, length):
        if offset < 0 or length < 0 or offset + length > self.total:
            raise ValueError("range outside original")
        if length == 0:
            return b""
        first, last = offset // MAX_RAW, (offset + length - 1) // MAX_RAW
        within = offset % MAX_RAW
        return b"".join(self.block(n) for n in range(first, last + 1))[within:within + length]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.file.close()


def range_specs(size):
    length = min(1024, size)
    return [(max(0, min(offset, size - length)), length)
            for offset in (257, MAX_RAW - 256, size // 3, size // 2 - 128, 2 * size // 3, size - length)]
