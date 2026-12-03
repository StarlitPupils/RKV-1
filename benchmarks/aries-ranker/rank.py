"""Run the two frozen ARIES ranking methods on a label-free staged corpus."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sys
from time import monotonic, process_time

TOP_K = 5
K1 = 1.2
B = 0.75
FULL_WEIGHT = 0.25
TOKEN = re.compile(r"[a-z0-9]{2,}")
MAX_INPUT = 16 << 20
MAX_OUTPUT = 16 << 20
RANK_TIME_LIMIT_S = 90


def digest(data):
    return sha256(data).hexdigest()


def storage_ok(path):
    return sys.platform != "win32" or path.resolve().drive.upper() == "E:"


def read_bounded(path, cap=MAX_INPUT):
    with path.open("rb") as stream:
        data = stream.read(cap + 1)
    if not 0 < len(data) <= cap:
        raise ValueError(f"file outside byte cap: {path.name}")
    return data


def rows(data):
    return [json.loads(s) for s in data.splitlines()]


def line(obj):
    return (json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def write_json(path, item):
    with path.open("xb") as f:
        f.write(line(item))


def terms(text):
    if not isinstance(text, str):
        raise ValueError("rank input is not text")
    return Counter(TOKEN.findall(text.casefold()))


class BM25:
    def __init__(self, bags):
        self.bags = bags
        self.postings = defaultdict(list)
        self.lengths = {}
        for code, bag in bags.items():
            self.lengths[code] = sum(bag.values())
            for term, tf in bag.items():
                self.postings[term].append((code, tf))
        self.average = sum(self.lengths.values()) / len(bags)
        self.idf = {word: math.log1p((len(bags) - len(postings) + .5) / (len(postings) + .5))
                    for word, postings in self.postings.items()}

    def scores(self, query):
        hits = defaultdict(list)
        for token in sorted(query):
            for code, tf in self.postings.get(token, ()):
                z = K1 * (1 - B + B * self.lengths[code] / self.average)
                hits[code].append(self.idf[token] * (tf * (K1 + 1) / (tf + z)))
        return {code: math.fsum(hits[code]) for code in self.bags}


def indexes(doc):
    vectors = {}
    for role in ("initial", "revised"):
        vectors[role] = [terms(row["text"]) for row in doc["versions"][role]["paragraphs"]]
    full = {}
    delta = {}
    refs = {}
    for edit in doc["edits"]:
        code = edit["id"]
        if type(code) is not int or code < 0 or code in refs:
            raise ValueError("duplicate or invalid edit ID")
        before, after = Counter(), Counter()
        for role, target in (("initial", before), ("revised", after)):
            used = edit[role]
            if (type(used) is not list or any(type(i) is not int or not 0 <= i < len(vectors[role]) for i in used)
                    or len(set(used)) != len(used)):
                raise ValueError("invalid paragraph positions")
            for index in used:
                target.update(vectors[role][index])
        if not (edit["initial"] or edit["revised"]):
            raise ValueError("empty edit")
        full[code] = before + after
        delta[code] = (before - after) + (after - before)
        refs[code] = edit
    if not refs:
        raise ValueError("empty revision catalog")
    return BM25(full), BM25(delta), refs


def ordering(scores):
    return [[code, scores[code]] for code in sorted(scores, key=lambda code: (-scores[code], code))]


def locations(doc, refs, ranking):
    picks = []
    for code, _ in ranking[:TOP_K]:
        item = {"edit": code}
        for role in ("initial", "revised"):
            revision = doc["versions"][role]
            item[role] = [{"version": revision["version"], "projection_sha256": revision["projection_sha256"],
                           **{k: revision["paragraphs"][i][k] for k in ("index", "start_B", "record_B", "text_sha256")}}
                          for i in refs[code][role]]
        picks.append(item)
    return picks


def open_blind(path):
    if not storage_ok(path):
        raise ValueError("stage must be on the E drive")
    manifest_raw = read_bounded(path / "manifest.json")
    manifest = json.loads(manifest_raw)
    if set(manifest["files"]) != {"corpus.jsonl", "queries.jsonl"}:
        raise ValueError("unexpected staged paths")
    data = {}
    for name, expected in manifest["files"].items():
        raw = read_bounded(path / name)
        if digest(raw) != expected:
            raise ValueError("staged file hash mismatch")
        data[name] = raw
    return manifest, digest(manifest_raw), data


def rank(input_dir, output_dir):
    manifest, input_sha, data = open_blind(input_dir)
    if not storage_ok(output_dir):
        raise ValueError("output must be on the E drive under Windows")
    output_dir.mkdir()
    cutoff = monotonic() + RANK_TIME_LIMIT_S
    start, cpu = monotonic(), process_time()
    run = {"complete": False, "input_manifest_sha256": input_sha,
           "ranker_sha256": digest(Path(__file__).read_bytes()), "rows": 0, "bytes": 0}
    try:
        papers = {}
        for doc in rows(data["corpus.jsonl"]):
            if doc["paper"] in papers:
                raise ValueError("duplicate paper")
            papers[doc["paper"]] = (doc, indexes(doc))
        run["setup_wall_s"] = monotonic() - start
        run["setup_cpu_s"] = process_time() - cpu
        query_keys = set()
        count_candidates = 0
        rank_sha = sha256()
        with (output_dir / "rankings.partial").open("xb") as f:
            for query in rows(data["queries.jsonl"]):
                if (set(query) != {"paper", "comment_id", "comment"}
                        or type(query["comment_id"]) is not int or not query["comment"].strip()):
                    raise ValueError("unexpected query fields")
                key = query["paper"], query["comment_id"]
                if key in query_keys or monotonic() > cutoff:
                    raise ValueError("repeated query or rank deadline")
                query_keys.add(key)
                doc, (base, variable, refs) = papers[query["paper"]]
                q = terms(query["comment"])
                ordinary = base.scores(q)
                changed = variable.scores(q)
                elementary = ordering(ordinary)
                proposal = ordering({k: changed[k] + FULL_WEIGHT * ordinary[k] for k in ordinary})
                row = {"paper": key[0], "comment_id": key[1], "full": elementary, "change": proposal,
                       "full_refs": locations(doc, refs, elementary), "change_refs": locations(doc, refs, proposal)}
                encoded = line(row)
                if run["bytes"] + len(encoded) > MAX_OUTPUT:
                    raise ValueError("ranking byte cap")
                f.write(encoded)
                rank_sha.update(encoded)
                run["bytes"] += len(encoded)
                run["rows"] += 1
                count_candidates += len(refs)
        if (run["rows"] != manifest["query_count"] or len(papers) != manifest["papers"]
                or count_candidates != manifest["review_candidate_pairs"]):
            raise ValueError("prediction denominators differ from sealed inputs")
        (output_dir / "rankings.partial").rename(output_dir / "rankings.jsonl")
        run.update(complete=True, papers=len(papers), review_candidate_pairs=count_candidates,
                   rankings_sha256=rank_sha.hexdigest())
    except Exception as exc:
        run["error_type"] = type(exc).__name__
        raise
    finally:
        run.update(wall_s=monotonic()-start, self_cpu_s=process_time()-cpu, full_tree_cpu_s=None, peak_rss_B=None)
        write_json(output_dir / "prediction-receipt.json", run)
    return run


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("input", type=Path)
    cli.add_argument("output", type=Path)
    a = cli.parse_args()
    print(json.dumps(rank(a.input.resolve(), a.output.resolve())))
