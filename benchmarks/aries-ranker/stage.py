"""Prepare exact ARIES ranking inputs and open reference rows only after audit."""
import argparse
import json
from pathlib import Path

from rank import MAX_INPUT, digest, line, read_bounded, rows, storage_ok, write_json

HERE = Path(__file__).resolve().parent
RESEARCH = HERE.parent
BIND = RESEARCH / "aries-paragraph-binding-01"
IDENTITY = RESEARCH / "aries-identity-tables-01"
BOUND_PLAN = RESEARCH / "ARIES-PARAGRAPH-BINDING-PLAN.json"
SCOPE = HERE / "binding.json"


def manifest_state():
    prior_raw = read_bounded(BOUND_PLAN)
    previous = json.loads(prior_raw)
    refs = {}
    for name in ("independent-audit.json", "projection-manifest.json", "evaluation-denominators.json",
                 "terminal.json", "queries.jsonl"):
        refs[name] = digest(read_bounded(BIND / name))
    authority = json.loads(read_bounded(BIND / "independent-audit.json"))
    if (not authority["verified"] or authority["projection_manifest_sha256"] != refs["projection-manifest.json"]
            or authority["source_review_rows"] != 196 or authority["manuscript_projections"] != 84):
        raise ValueError("independent source audit incomplete")
    work = {}
    for name in ("stage.py", "rank.py", "verify.py"):
        work[name] = digest(read_bounded(HERE / name))
    return {"source_plan_sha256": digest(prior_raw), "bound_artifacts": refs,
            "code": work, "frozen_label_source_sha256": previous["identity_input"]["objects"]["edit_labels_test.jsonl"]["sha256"],
            "candidate_catalog_sha256": previous["identity_input"]["objects"]["paper_edits.jsonl"]["sha256"],
            "papers": 42, "query_count": 196, "review_candidate_pairs": 24920,
            "no_context_input": True, "formal_results_executed": False}


def active_scope(expected):
    data = read_bounded(SCOPE)
    if digest(data) != expected or json.loads(data) != manifest_state():
        raise ValueError("immutable source and boundaries mismatch")
    return json.loads(data)


def prepare(expected, target):
    b = active_scope(expected)
    raw = read_bounded(IDENTITY / "paper_edits.jsonl")
    if digest(raw) != b["candidate_catalog_sha256"]:
        raise ValueError("catalog acquired bytes changed")
    bound = json.loads(read_bounded(BOUND_PLAN))
    editors = {row["doc"]: row["slot"] for row in bound["test_docs"]}
    if len(editors) != b["papers"]:
        raise ValueError("paper aliases")
    versions = json.loads(read_bounded(BIND / "projection-manifest.json"))["versions"]
    papers = {}
    catalog = {r["doc_id"]: r for r in rows(raw) if r["doc_id"] in editors}
    for m in versions:
        data = read_bounded(BIND / m["projection"])
        if digest(data) != m["projection_sha256"]:
            raise ValueError("paragraph projection evidence mismatch")
        gaps = []
        for item, physical in zip(m["paragraphs"], rows(data), strict=True):
            if item["index"] != physical["paragraph"] or item["text_sha256"] != digest(physical["text"].encode("utf-8")):
                raise ValueError("declared paragraph location disagrees")
            gaps.append({"index": item["index"], "start_B": item["start_B"], "record_B": item["record_B"],
                         "text_sha256": item["text_sha256"], "text": physical["text"]})
        by_role = papers.setdefault(m["slot"], {})
        if m["revision"] in by_role:
            raise ValueError("duplicate revision role")
        by_role[m["revision"]] = {"version": m["pdf_id"], "projection_sha256": m["projection_sha256"],
                                  "paragraphs": gaps}
    corpus, queries = [], []
    counts = {}
    for doc, slot in sorted(editors.items(), key=lambda x: x[1]):
        projected = papers[slot]
        source = catalog[doc]
        if (projected["initial"]["version"], projected["revised"]["version"]) != (source["source_pdf_id"], source["target_pdf_id"]):
            raise ValueError("revision role differs from author catalog")
        edits = [{"id": e["edit_id"], "initial": e["source_idxs"], "revised": e["target_idxs"]} for e in source["edits"]]
        counts[slot] = len(edits)
        corpus.append({"paper": slot, "versions": projected, "edits": edits})
    for q in rows(read_bounded(BIND / "queries.jsonl")):
        queries.append({k: q[k] for k in ("paper", "comment_id", "comment")})
    n = sum(counts[q["paper"]] for q in queries)
    if (len(corpus), len(queries), n) != (b["papers"], b["query_count"], b["review_candidate_pairs"]):
        raise ValueError("input denominator lost")
    payload = {"corpus.jsonl": b"".join(map(line, corpus)), "queries.jsonl": b"".join(map(line, queries))}
    if not storage_ok(target) or any(len(r) > MAX_INPUT for r in payload.values()):
        raise ValueError("invalid stage storage or byte cap")
    target.mkdir()
    for name, data in payload.items():
        with (target / name).open("xb") as f:
            f.write(data)
    out = {"files": {k: digest(v) for k, v in payload.items()}, "papers": len(corpus),
           "query_count": len(queries), "review_candidate_pairs": n, "binding_sha256": expected}
    write_json(target / "manifest.json", out)
    return out


def unseal(expected, stage, audited, dest):
    b = active_scope(expected)
    stage_raw = read_bounded(stage / "manifest.json")
    stage_rec = json.loads(stage_raw)
    witness = json.loads(read_bounded(audited))
    if (stage_rec["binding_sha256"] != expected or not witness["verified"]
            or witness["input_manifest_sha256"] != digest(stage_raw)
            or witness["auditor_sha256"] != b["code"]["verify.py"]
            or witness["query_count"] != b["query_count"] or witness["pairs_per_method"] != b["review_candidate_pairs"]):
        raise ValueError("scoring inputs require sealed independent predictions")
    prior = json.loads(read_bounded(BOUND_PLAN))
    mapping = {r["doc"]: r["slot"] for r in prior["test_docs"]}
    gold = read_bounded(IDENTITY / "edit_labels_test.jsonl")
    if digest(gold) != b["frozen_label_source_sha256"]:
        raise ValueError("frozen author labels changed")
    output = [line({"paper": mapping[r["doc_id"]], "comment_id": r["comment_id"],
                    "positive": r["positive_edits"], "negative": r["negative_edits"]}) for r in rows(gold)]
    if len(output) != b["query_count"] or not storage_ok(dest):
        raise ValueError("unsealed label domain")
    payload = b"".join(output)
    with dest.open("xb") as f:
        f.write(payload)
    return digest(payload)


if __name__ == "__main__":
    c = argparse.ArgumentParser()
    p = c.add_subparsers(dest="action", required=True)
    p.add_parser("freeze")
    prepare_p = p.add_parser("prepare")
    prepare_p.add_argument("scope_sha")
    prepare_p.add_argument("out", type=Path)
    seal_p = p.add_parser("unseal")
    seal_p.add_argument("scope_sha")
    seal_p.add_argument("stage", type=Path)
    seal_p.add_argument("audit", type=Path)
    seal_p.add_argument("out", type=Path)
    a = c.parse_args()
    if a.action == "freeze":
        write_json(SCOPE, manifest_state())
        print(digest(read_bounded(SCOPE)))
    elif a.action == "prepare":
        print(json.dumps(prepare(a.scope_sha, a.out.resolve())))
    else:
        print(unseal(a.scope_sha, a.stage.resolve(), a.audit.resolve(), a.out.resolve()))
