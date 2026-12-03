"""Run label-isolation and ranking controls using only owned text."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from time import monotonic, process_time

HERE = Path(__file__).resolve().parent


def digest(raw):
    return sha256(raw).hexdigest()


def write(path, rows):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n")


def command(root, case, args, error=None):
    p = subprocess.run([sys.executable, "-B", str(HERE / args[0]), *map(str, args[1:])],
                       capture_output=True, timeout=20, cwd=root)
    (root / (case + ".stdout")).write_bytes(p.stdout)
    (root / (case + ".stderr")).write_bytes(p.stderr)
    if error is None and p.returncode != 0:
        raise RuntimeError(f"owned positive step failed: {case}")
    if error is not None and (p.returncode == 0 or error.encode("utf-8") not in p.stderr):
        raise RuntimeError(f"owned failure control did not reach expected check: {case}")
    return p.returncode


def fixture(root):
    stage = root / "blind"
    stage.mkdir()
    old = ["signal signal signal unchanged"] * 6 + ["the original subset stays available", "retire this appendix paragraph", ""]
    new = ["signal signal signal unchanged"] * 6 + [
        "signal the newly introduced threshold remains specific to only this synthetic run and report",
        "",
    ]
    revisions = {}
    for label, body in (("initial", old), ("revised", new)):
        offset = 0
        records = []
        for i, text in enumerate(body):
            n = len(text.encode("utf-8")) + 1
            records.append({"index": i, "start_B": offset, "record_B": n,
                            "text_sha256": digest(text.encode("utf-8")), "text": text})
            offset += n
        revisions[label] = {"version": "owned-" + label,
                            "projection_sha256": digest(("\n".join(body) + "\n").encode("utf-8")), "paragraphs": records}
    edits = [{"id": i, "initial": [i], "revised": [i]} for i in range(7)]
    edits.extend(({"id": 7, "initial": [7], "revised": []},
                  {"id": 8, "initial": [], "revised": [7]},
                  {"id": 9, "initial": [8], "revised": []}))
    doc = {"paper": "owned-study", "versions": revisions, "edits": edits}
    write(stage / "corpus.jsonl", [doc])
    write(stage / "queries.jsonl", [{"paper": "owned-study", "comment_id": 1, "comment": "signal"},
                                   {"paper": "owned-study", "comment_id": 2, "comment": "unseenword"}])
    write(stage / "manifest.json", [{"files": {name: digest((stage / name).read_bytes())
                                              for name in ("corpus.jsonl", "queries.jsonl")},
                                      "papers": 1, "query_count": 2, "review_candidate_pairs": 20}])
    gold = root / "gold.jsonl"
    write(gold, [{"paper": "owned-study", "comment_id": 1, "positive": [6],
                  "negative": [i for i in range(10) if i != 6]},
                 {"paper": "owned-study", "comment_id": 2, "positive": [], "negative": list(range(10))}])
    return stage, gold


def altered(root, src, name, update):
    folder = root / name
    folder.mkdir()
    values = [json.loads(line) for line in (src / "rankings.jsonl").read_bytes().splitlines()]
    update(values)
    write(folder / "rankings.jsonl", values)
    original = json.loads((src / "prediction-receipt.json").read_bytes())
    raw = (folder / "rankings.jsonl").read_bytes()
    original["rankings_sha256"] = digest(raw)
    original["bytes"] = len(raw)
    write(folder / "prediction-receipt.json", [original])
    return folder


def wrong_version(values):
    values[0]["change_refs"][0]["revised"][0]["version"] = "owned-initial"


def missing_candidate(values):
    values[0]["full"].pop()


def wrong_score(values):
    values[0]["full"][0][1] += .001


def main(root):
    if sys.platform == "win32" and root.resolve().drive.upper() != "E:":
        raise ValueError("owned output drive")
    root.mkdir()
    start, cpu = monotonic(), process_time()
    stage, gold = fixture(root)
    predicted = root / "predicted"
    audit = root / "condition-audit.json"
    score = root / "scores.json"
    sha = digest(gold.read_bytes())
    command(root, "01-rank", ["rank.py", stage, predicted])
    command(root, "02-unsealed", ["verify.py", "score", stage, predicted, audit, gold, sha, score],
            "FileNotFoundError")
    command(root, "03-audit", ["verify.py", "audit", stage, predicted, audit])
    command(root, "04-label-hash", ["verify.py", "score", stage, predicted, audit, gold, "0"*64, score],
            "gold differs from frozen identity")
    command(root, "05-score", ["verify.py", "score", stage, predicted, audit, gold, sha, score])
    for name, modify, failure in (
        ("wrong-version", wrong_version, "wrong version or paragraph byte identity"),
        ("missing-candidate", missing_candidate, "incomplete or inconsistent full order"),
        ("wrong-score", wrong_score, "rank score mismatch"),
    ):
        modified = altered(root, predicted, name, modify)
        command(root, name, ["verify.py", "audit", stage, modified, root / (name + ".json")], failure)
    q = json.loads(score.read_bytes())
    if q["macro_recall_at_5"] != {"full": 0.0, "change": 1.0} or q["queries_without_positive"] != 1:
        raise AssertionError("owned gains or test denominator changed")
    out = {"complete": True, "owned_cases": 2, "negative_controls": 5,
           "formal_inputs_read": False, "owned_macro_recall_at_5": q["macro_recall_at_5"],
           "wall_s": monotonic()-start, "parent_cpu_s": process_time()-cpu,
           "rank_sha256": digest((HERE / "rank.py").read_bytes()), "verifier_sha256": digest((HERE / "verify.py").read_bytes())}
    write(root / "terminal.json", [out])
    print(json.dumps(out))


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
