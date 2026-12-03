"""Independently verify frozen rankings before opening author relevance labels."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path
import random
import re
from statistics import mean
import sys
from time import monotonic, process_time

ROLES = ("initial", "revised")
METHODS = ("full", "change")
CAP = 16 << 20
SEED = 20261203
TRIALS = 10000
TOP_K = 5


def contents(path):
    with path.open("rb") as f:
        raw = f.read(CAP + 1)
    if not 0 < len(raw) <= CAP:
        raise ValueError("missing or oversized analysis input")
    return raw


def digest(raw):
    return sha256(raw).hexdigest()


def key(row):
    return row["paper"], row["comment_id"]


def rows(data):
    return map(json.loads, data.splitlines())


def unique(line_items, identity):
    result = {}
    for row in line_items:
        k = identity(row)
        if k in result:
            raise ValueError("duplicate identity")
        result[k] = row
    return result


def write(path, value):
    if sys.platform == "win32" and path.resolve().drive.upper() != "E:":
        raise ValueError("output must be on the E drive under Windows")
    with path.open("x", encoding="utf-8") as f:
        json.dump(value, f, indent=2, allow_nan=False)
        f.write("\n")


def count(text):
    return Counter(re.findall(r"[a-z0-9]{2,}", text.casefold()))


def dense_score(tokens, docs):
    stats = {term: sum(term in d for d in docs.values()) for term in tokens}
    lengths = {i: sum(b.values()) for i, b in docs.items()}
    length_avg = mean(lengths.values())
    total = len(docs)
    out = {}
    for i, bag in docs.items():
        values = []
        for token in tokens:
            tf = bag[token]
            if tf:
                df = stats[token]
                idf = math.log1p((total - df + 0.5) / (df + 0.5))
                normalization = 1.2 * (1 - 0.75 + 0.75 * lengths[i] / length_avg)
                values.append(idf * (tf * (1.2 + 1) / (tf + normalization)))
        out[i] = math.fsum(values)
    return out


def prepare(doc):
    edits = unique(doc["edits"], lambda r: r["id"])
    vectors = {k: [count(row["text"]) for row in doc["versions"][k]["paragraphs"]] for k in ROLES}
    both = {}
    changed = {}
    for edit_id, edit in edits.items():
        sides = [sum((vectors[k][i] for i in edit[k]), Counter()) for k in ROLES]
        before, after = sides
        both[edit_id] = before + after
        changed[edit_id] = Counter({w: abs(before[w] - after[w]) for w in before.keys() | after.keys()
                                    if before[w] != after[w]})
    return edits, both, changed


def review_scores(q, doc, prepared, prediction):
    edits, both, changed = prepared
    tokens = sorted(set(count(q["comment"])))
    bg = dense_score(tokens, both)
    dd = dense_score(tokens, changed)
    for mode in METHODS:
        want = bg if mode == "full" else {i: dd[i] + 0.25 * bg[i] for i in bg}
        order = sorted(want, key=lambda i: (-want[i], i))
        actual = prediction[mode]
        if len(actual) != len(order) or [i for i, _ in actual] != order:
            raise ValueError("incomplete or inconsistent full order")
        if any(type(score) is not float or not math.isfinite(score) or score != want[i] for i, score in actual):
            raise ValueError("rank score mismatch")
        refs = prediction[mode + "_refs"]
        if [r["edit"] for r in refs] != order[:TOP_K]:
            raise ValueError("top-k reference coverage")
        for record in refs:
            edit = edits[record["edit"]]
            for k in ROLES:
                version = doc["versions"][k]
                if len(record[k]) != len(edit[k]):
                    raise ValueError("paragraph references dropped")
                for index, actual_ref in zip(edit[k], record[k], strict=True):
                    para = version["paragraphs"][index]
                    text_sha = digest(para["text"].encode("utf-8"))
                    expected = {"version": version["version"], "index": index,
                                "projection_sha256": version["projection_sha256"], "text_sha256": text_sha,
                                "start_B": para["start_B"], "record_B": para["record_B"]}
                    if actual_ref != expected or para["text_sha256"] != text_sha:
                        raise ValueError("wrong version or paragraph byte identity")


def label_free_inputs(stage):
    manifest_raw = contents(stage / "manifest.json")
    manifest = json.loads(manifest_raw)
    if set(manifest["files"]) != {"corpus.jsonl", "queries.jsonl"}:
        raise ValueError("sealed input whitelist")
    inputs = {}
    for name, expected in manifest["files"].items():
        raw = contents(stage / name)
        if digest(raw) != expected:
            raise ValueError("sealed input bytes")
        inputs[name] = raw
    return manifest, digest(manifest_raw), inputs


def audit(stage, run, dest):
    start, cpu = monotonic(), process_time()
    manifest, manifest_sha, sources = label_free_inputs(stage)
    receipt_raw = contents(run / "prediction-receipt.json")
    receipt = json.loads(receipt_raw)
    ranking_raw = contents(run / "rankings.jsonl")
    if (not receipt["complete"] or receipt["input_manifest_sha256"] != manifest_sha
            or receipt["rankings_sha256"] != digest(ranking_raw)
            or receipt["ranker_sha256"] != digest(contents(Path(__file__).with_name("rank.py")))):
        raise ValueError("rank receipt and runner identity")
    docs = unique(rows(sources["corpus.jsonl"]), lambda a: a["paper"])
    queries = unique(rows(sources["queries.jsonl"]), key)
    predictions = unique(rows(ranking_raw), key)
    prepared = {n: prepare(doc) for n, doc in docs.items()}
    if queries.keys() != predictions.keys():
        raise ValueError("prediction query scope")
    refs = 0
    pairs = 0
    for k, q in queries.items():
        pred = predictions[k]
        doc = docs[k[0]]
        pack = prepared[k[0]]
        review_scores(q, doc, pack, pred)
        refs += sum(len(e[j]) for mode in METHODS for e in pred[mode + "_refs"] for j in ROLES)
        pairs += len(pack[0])
    if (len(queries), len(docs), pairs) != (manifest["query_count"], manifest["papers"], manifest["review_candidate_pairs"]):
        raise ValueError("audit denominator mismatch")
    out = {"verified": True, "query_count": len(queries), "papers": len(docs), "pairs_per_method": pairs,
           "paragraph_references": refs, "input_manifest_sha256": manifest_sha, "rankings_sha256": digest(ranking_raw),
           "prediction_receipt_sha256": digest(receipt_raw), "auditor_sha256": digest(Path(__file__).read_bytes()),
           "wall_s": monotonic()-start, "self_cpu_s": process_time()-cpu}
    write(dest, out)
    return out


def paired_interval(differences):
    rng = random.Random(SEED)
    draws = sorted(mean(rng.choices(differences, k=len(differences))) for _ in range(TRIALS))
    return [draws[249], draws[9749]]


def score(stage, run, passed, labels, expected_label_sha, output):
    start, cpu = monotonic(), process_time()
    manifest, manifest_sha, sources = label_free_inputs(stage)
    witness = json.loads(contents(passed))
    ranking = contents(run / "rankings.jsonl")
    if (not witness["verified"] or digest(ranking) != witness["rankings_sha256"]
            or witness["input_manifest_sha256"] != manifest_sha
            or witness["prediction_receipt_sha256"] != digest(contents(run / "prediction-receipt.json"))
            or witness["auditor_sha256"] != digest(Path(__file__).read_bytes())):
        raise ValueError("label opening before auditable complete predictions")
    gold = contents(labels)
    if digest(gold) != expected_label_sha:
        raise ValueError("gold differs from frozen identity")
    docs = unique(rows(sources["corpus.jsonl"]), lambda a: a["paper"])
    predictions = unique(rows(ranking), key)
    annotated = unique(rows(gold), key)
    if predictions.keys() != annotated.keys():
        raise ValueError("label coverage changed")
    summaries = {mode: defaultdict(list) for mode in METHODS}
    groups = {mode: Counter() for mode in METHODS}
    no_positive = 0
    disposition = []
    for k, label in annotated.items():
        doc = docs[k[0]]
        edits = {i["id"]: i for i in doc["edits"]}
        if (set(label) != {"paper", "comment_id", "positive", "negative"}
                or len(set(label["positive"])) != len(label["positive"])
                or len(set(label["negative"])) != len(label["negative"])):
            raise ValueError("label schema or repetitions")
        yes, no = set(label["positive"]), set(label["negative"])
        if yes & no or yes | no != edits.keys():
            raise ValueError("unexpected candidate coverage by labels")
        no_positive += not yes
        outcome = {"paper": k[0], "comment_id": k[1], "positive_count": len(yes)}
        for mode in METHODS:
            top = {code for code, _ in predictions[k][mode][:TOP_K]}
            found = len(yes & top)
            outcome[mode] = found
            if yes:
                summaries[mode][k[0]].append(found / len(yes))
                groups[mode]["queries_all_positives_at_5"] += found == len(yes)
                for code in yes:
                    e = edits[code]
                    shape = "both" if e["initial"] and e["revised"] else "insert" if e["revised"] else "delete"
                    groups[mode][shape + "_denominator"] += 1
                    groups[mode][shape + "_hit_at_5"] += code in top
            else:
                groups[mode]["no_positive_negative_results_at_5"] += len(top & no)
        disposition.append(outcome)
    if not summaries["full"] or summaries["full"].keys() != summaries["change"].keys():
        raise ValueError("reference sample has no comparable positive papers")
    paper_means = {mode: {p: mean(summaries[mode][p]) for p in sorted(summaries[mode])} for mode in METHODS}
    differences = [paper_means["change"][p] - paper_means["full"][p] for p in sorted(paper_means["full"])]
    improvement = mean(differences)
    ci = paired_interval(differences)
    result = {"papers": manifest["papers"], "queries": len(annotated), "positive_papers": len(differences),
              "queries_without_positive": no_positive, "macro_recall_at_5": {m: mean(v.values()) for m, v in paper_means.items()},
              "change_minus_full": improvement, "paired_bootstrap_95": ci, "paired_bootstrap_seed": SEED,
              "paired_bootstrap_trials": TRIALS, "minimum_point_gain": .05, "confidence_lower_must_exceed": 0,
              "reached_prespecified_schema": improvement >= .05 and ci[0] > 0,
              "diagnostics": {k: dict(v) for k, v in groups.items()}, "label_sha256": digest(gold),
              "audit_sha256": digest(contents(passed)), "scoring_wall_s": monotonic()-start,
              "scoring_self_cpu_s": process_time()-cpu, "individual_queries": disposition}
    write(output, result)
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="phase", required=True)
    for op in ("audit", "score"):
        p = sub.add_parser(op)
        p.add_argument("stage", type=Path)
        p.add_argument("run", type=Path)
        p.add_argument("witness", type=Path)
        if op == "score":
            p.add_argument("labels", type=Path)
            p.add_argument("label_sha")
            p.add_argument("output", type=Path)
    a = cli.parse_args()
    if a.phase == "audit":
        print(json.dumps(audit(a.stage, a.run, a.witness)))
    else:
        result = score(a.stage, a.run, a.witness, a.labels, a.label_sha, a.output)
        print(json.dumps({k: v for k, v in result.items() if k != "individual_queries"}))
