"""Indexed, independently reset PCM blocks for codec comparisons."""
from array import array
from hashlib import sha256
from pathlib import Path
from struct import Struct
import subprocess
import sys

import zstandard

BLOCK_ROWS = 4096
MAGIC = b"RKVPCM01"
HEADER = Struct("<8sIIII")
U32 = Struct("<I")
MODE_NAMES = ("zstd3", "zstd9", "planes", "temporal", "from-ch1", "from-ch2",
              "from-sum", "from-difference", "from-product", "from-reverse-difference",
              "flac5", "flac8", "native")
RANGES = ((137, 256), (BLOCK_ROWS - 70, 256), (2 * BLOCK_ROWS - 113, 2 * BLOCK_ROWS + 225))


def digest(raw):
    return sha256(raw).hexdigest()


def native_words(raw):
    v = array("H")
    v.frombytes(raw)
    if sys.byteorder != "little":
        v.byteswap()
    return v


def words_to_bytes(words):
    v = array("H", words)
    if sys.byteorder != "little":
        v.byteswap()
    return v.tobytes()


def split_planes(raw, channels):
    return b"".join(bytes(v) for i in range(channels)
                    for v in (raw[2*i::2*channels], raw[2*i+1::2*channels]))


def join_planes(raw, channels):
    rows = len(raw) // (2 * channels)
    data = bytearray(len(raw))
    for j in range(channels * 2):
        data[j::channels*2] = raw[j*rows:(j+1)*rows]
    return bytes(data)


def diff_temporal(words, channels, inverse=False):
    state = [0] * channels
    result = []
    for i, v in enumerate(words):
        channel = i % channels
        if inverse:
            sample = (v + state[channel]) & 65535
            result.append(sample)
            state[channel] = sample
        else:
            result.append((v - state[channel]) & 65535)
            state[channel] = v
    return result


def projected(x, y, mode):
    return (x, y, x+y, x-y, (x*y)>>16, y-x)[mode-4]


def zigzag(n):
    v = ((n + 32768) & 65535) - 32768
    return (v << 1) ^ (v >> 15)


def cross(words, mode, inverse=False):
    result = []
    triplet = iter(words)
    for x,y,t in zip(triplet, triplet, triplet, strict=True):
        p = projected(x,y,mode)
        v = (p + ((t >> 1) ^ -(t & 1))) & 65535 if inverse else zigzag(t - p)
        result.extend((x,y,v))
    return result


class Codec:
    def __init__(self, flac=None, native=None):
        self.base = {n: zstandard.ZstdCompressor(level=n, write_checksum=True, write_content_size=True)
                     for n in (3, 9)}
        self.reader = zstandard.ZstdDecompressor()
        self.flac = str(flac) if flac else None
        self.native = native
        self.flac_calls = 0
        self.flac_input_B = 0
        self.flac_output_B = 0

    def cli(self, raw, channels, level=None):
        if not self.flac:
            raise ValueError("reference FLAC tool not admitted")
        switch = ["--stdout", "--silent", "--force-raw-format", "--endian=little", "--sign=signed"]
        if level is None:
            switch.append("--decode")
        else:
            switch.extend([f"-{level}", "--threads=1", "--blocksize=4096", "--no-padding", "--no-seektable",
                           f"--channels={channels}", "--bps=16", "--sample-rate=16000", f"--input-size={len(raw)}"])
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self.flac_calls += 1
        self.flac_input_B += len(raw)
        p = subprocess.run([self.flac, *switch, "-"], input=raw, capture_output=True, timeout=15, creationflags=flags)
        if p.returncode or not p.stdout:
            raise ValueError("FLAC pipe failed (exit " + str(p.returncode) + ")")
        self.flac_output_B += len(p.stdout)
        return p.stdout

    def encode(self, data, code, channels):
        if code in (10, 11):
            return self.cli(data, channels, level=5 if code == 10 else 8)
        if code == 12:
            if channels != 3 or self.native is None:
                raise ValueError("native mode needs the frozen three-channel tool")
            transformed = self.native.convert(data)
        elif code == 3:
            transformed = split_planes(words_to_bytes(diff_temporal(native_words(data), channels)), channels)
        elif 4 <= code <= 9:
            if channels != 3:
                raise ValueError("fixed cross-channel mode requires three channels")
            transformed = split_planes(words_to_bytes(cross(native_words(data), code)), channels)
        elif code == 2:
            transformed = split_planes(data, channels)
        else:
            transformed = data
        return self.base[9 if code == 1 else 3].compress(transformed)

    def decode(self, payload, code, channels):
        cap = channels * 2 * BLOCK_ROWS
        if code in (10, 11):
            x = self.cli(payload, channels)
        else:
            if zstandard.frame_content_size(payload) != cap:
                raise ValueError("frame declared wrong output length")
            x = self.reader.decompress(payload, max_output_size=cap, allow_extra_data=False)
        if len(x) != cap:
            raise ValueError("invalid block output size")
        if code == 12:
            if channels != 3 or self.native is None:
                raise ValueError("native mode needs the frozen three-channel tool")
            return self.native.convert(x, inverse=True)
        if code == 3:
            return words_to_bytes(diff_temporal(native_words(join_planes(x, channels)), channels, inverse=True))
        if 4 <= code <= 9:
            if channels != 3:
                raise ValueError("fixed cross-channel mode requires three channels")
            return words_to_bytes(cross(native_words(join_planes(x, channels)), code, inverse=True))
        return join_planes(x, channels) if code == 2 else x


def make_archive(raw, channels, code, dst, codec):
    block = 2 * BLOCK_ROWS * channels
    if channels not in (2,3) or not raw or len(raw) % block or not 0 <= code < len(MODE_NAMES):
        raise ValueError("unsupported PCM archive input")
    frames = [codec.encode(raw[i:i+block], code, channels) for i in range(0,len(raw),block)]
    offsets = [0]
    for frame in frames:
        offsets.append(offsets[-1] + len(frame))
    with dst.open("xb") as out:
        out.write(HEADER.pack(MAGIC, channels, code, BLOCK_ROWS, len(frames)))
        out.write(b"".join(U32.pack(x) for x in offsets))
        for frame in frames:
            out.write(frame)
    return {"payload_B": offsets[-1], "framing_B": HEADER.size + 4 * len(offsets)}


class Held:
    def __init__(self, path, codec):
        self.path = path
        self.codec = codec
        self.app_bytes = 0
        self.source = path.open("rb")
        try:
            magic, self.channels, self.code, block, self.nblocks = HEADER.unpack(self.read(HEADER.size))
            if (magic != MAGIC or block != BLOCK_ROWS or self.channels not in (2,3)
                    or not 0 <= self.code < len(MODE_NAMES) or not 1 <= self.nblocks <= 64):
                raise ValueError("unknown PCM archive")
            raw = self.read(4 * (1 + self.nblocks))
            self.offsets = [x[0] for x in U32.iter_unpack(raw)]
            self.start_payload = HEADER.size + len(raw)
            if (self.offsets[0] != 0 or self.start_payload + self.offsets[-1] != path.stat().st_size
                    or any(a >= b or b-a > self.channels*2*BLOCK_ROWS + 4096
                           for a,b in zip(self.offsets, self.offsets[1:]))):
                raise ValueError("invalid PCM archive index")
        except Exception:
            self.source.close()
            raise

    def read(self, n):
        x = self.source.read(n)
        self.app_bytes += len(x)
        if len(x) != n:
            raise ValueError("truncated compressed archive read")
        return x

    def restore(self, start, rows):
        limit = self.nblocks * BLOCK_ROWS
        if not 0 <= start < limit or not 0 < rows <= limit-start:
            raise ValueError("range outside PCM archive")
        first = start // BLOCK_ROWS
        last = (start + rows - 1) // BLOCK_ROWS
        parts = []
        for i in range(first,last+1):
            a,b = self.offsets[i:i+2]
            self.source.seek(self.start_payload + a)
            parts.append(self.codec.decode(self.read(b-a), self.code, self.channels))
        step = self.channels * 2
        offset = (start - first*BLOCK_ROWS) * step
        return b"".join(parts)[offset:offset+step*rows]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.source.close()


def aux_only(raw):
    result = bytearray(4 * (len(raw)//6))
    for i in range(4):
        result[i::4] = raw[i::6]
    return bytes(result)
