"""Measure comparable encode and exact read operations, with physical archives retained."""
from hashlib import sha256
from time import perf_counter_ns, process_time_ns

from archive import Reader, range_specs, write


def timed(operation, *args):
    wall, cpu = perf_counter_ns(), process_time_ns()
    value = operation(*args)
    return value, {"wall_ns": perf_counter_ns() - wall, "self_cpu_ns": process_time_ns() - cpu}


def read_with_open(path, spec=None):
    with Reader(path) as reader:
        value = reader.whole() if spec is None else reader.read(*spec)
        return value, reader.bytes_read


def agree(value, raw, metrics, consumed):
    if value != raw:
        raise ValueError("restoration or range differs from original")
    return {**metrics, "returned_B": len(value), "read_archive_B": consumed,
            "returned_sha256": sha256(value).hexdigest()}


def trial(path, raw, arm, guard):
    guard()
    result, clocks = timed(write, path, raw, arm)
    output = {"arm": arm, **result, "pack": clocks}
    guard()
    (value, consumed), clocks = timed(read_with_open, path)
    output["restore"] = agree(value, raw, clocks, consumed)
    output["ranges"] = []
    with Reader(path) as reader:
        output["resident_index_B"] = reader.bytes_read
        for idx, spec in enumerate(range_specs(len(raw))):
            guard()
            offset, length = spec
            expected = raw[offset:offset + length]
            read_before = reader.bytes_read
            if idx % 2:
                value, wall = timed(reader.read, *spec)
                (fresh, consumed), cold = timed(read_with_open, path, spec)
            else:
                (fresh, consumed), cold = timed(read_with_open, path, spec)
                value, wall = timed(reader.read, *spec)
            output["ranges"].append({"offset": offset, "length": length,
                                     "reopen": agree(fresh, expected, cold, consumed),
                                     "resident": agree(value, expected, wall, reader.bytes_read - read_before)})
    output["sha256"] = sha256(path.read_bytes()).hexdigest()
    guard()
    return output
