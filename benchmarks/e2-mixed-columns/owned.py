"""Check exact physical blocks, original bytes, fallback and read bounds on owned inputs."""
from hashlib import sha256
import json
from pathlib import Path
import sys

from archive import Reader, expand, range_specs
from measure import trial
from verify import check_archive, column_frame, expected_alternatives


def refuse(operation):
    try:
        operation()
    except (ValueError, OSError):
        return
    raise AssertionError("invalid archive or range was accepted")


def main(out):
    out.mkdir()
    mixed = b"name,reading,status\r\n" + b"".join(
        f'"sensor {n % 47}",{n % 521:03d}.{n % 97:02d},"{n % 2}"'.encode()
        + (b"\r\n" if n % 2 else b"\n") for n in range(6000)) + b"partial-row"
    numeric = b"x,y,z\r\n" + b"".join(f"{n % 31},{n % 1234},{n % 59}\r\n".encode() for n in range(6000))
    fallback = b'key,value\n' + b'"has,delimiter",1\n' * 4000 + b'unfinished'
    fixture_methods = {}
    rows = []
    for label, raw in (("mixed", mixed), ("numeric", numeric), ("fallback", fallback)):
        reference = expected_alternatives(raw)
        fixture_methods[label] = {}
        for name in ("raw", "legacy", "mixed"):
            path = out / f"{label}-{name}.ecol"
            result = trial(path, raw, name, lambda: None)
            observed = check_archive(path.read_bytes(), raw, name, reference)
            if observed != {str(k): v for k, v in result["methods"].items()}:
                raise AssertionError("index choices differ")
            if [(x["offset"], x["length"]) for x in result["ranges"]] != range_specs(len(raw)):
                raise AssertionError("fixed ranges differ")
            fixture_methods[label][name] = observed
            rows.append({"fixture": label, **result})
    mixed_path = out / "mixed-mixed.ecol"
    if "3" not in fixture_methods["mixed"]["mixed"] or "3" in fixture_methods["fallback"]["mixed"]:
        raise AssertionError("fixture does not exercise mixed encoding and exact fallback")
    with Reader(mixed_path) as reader:
        refuse(lambda: reader.read(-1, 1))
        refuse(lambda: reader.read(0, -1))
        refuse(lambda: reader.read(reader.total, 1))
        if reader.read(reader.total, 0) != b"":
            raise AssertionError("empty end of file range")
    frame = mixed_path.read_bytes()
    for label, changed in {
        "bad-header": b"!" + frame[1:],
        "bad-digest": frame[:29] + bytes([frame[29] ^ 1]) + frame[30:],
        "truncated": frame[:-1],
        "trailing": frame + b"!",
    }.items():
        path = out / (label + ".ecol")
        path.write_bytes(changed)

        def read_bad():
            with Reader(path) as reader:
                reader.whole()

        refuse(read_bad)
    for raw in (b'a,b\n"ok",1\n"a""b",2\nsuffix', b'a,b\n"bad,a",1\nstart,2\nsuffix',
                b'a,b\nnot"valid,1\nstart,2\nsuffix', b'p\n0;ok\r\n1;\r\nsuffix'):
        if expand(raw, False)[0] != column_frame(raw):
            raise AssertionError("independent eligibility or physical column layout differs")
    payload = {"complete": True, "formal_inputs": 0, "fixtures": 3, "archives": len(rows),
               "range_reads": sum(2 * len(x["ranges"]) for x in rows), "bad_archive_refusals": 4,
               "bad_range_refusals": 3, "methods": fixture_methods,
               "programs": {name: sha256((Path(__file__).parent / name).read_bytes()).hexdigest()
                            for name in ("archive.py", "measure.py", "verify.py", "owned.py")}}
    (out / "observations.json").write_text(json.dumps(rows, indent=2), encoding="utf8")
    (out / "terminal.json").write_text(json.dumps(payload, indent=2), encoding="utf8")
    print(json.dumps(payload))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
