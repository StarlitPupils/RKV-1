"""Measure the frozen real PCM comparator once using physically stored archives."""
import argparse
from hashlib import file_digest
import json
from math import ceil
from pathlib import Path
import re
from statistics import median
import sys
from time import monotonic, perf_counter_ns, process_time

import zstandard.backend_c as backend
from pcm_frames import (BLOCK_ROWS, MODE_NAMES, RANGES, Codec, Held, aux_only,
                        digest, make_archive)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OLD = ROOT.parent / "e3-native-expert-screen"
MATERIAL = ROOT / "pcm-window-preparation-01"
FLAC = ROOT / "flac-reference-01"
PLAN = HERE / "measurement-plan.json"
OUT = HERE / "formal-01"
TIMING_REPEATS = 3
AUX_MODES = (2, 3, 11)
CAP_S = 360
DISK_CAP = 64 << 20
RESERVE_B = 1024


def load(path):
    return json.loads(path.read_bytes())


def save(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value,f,indent=2,allow_nan=False)
        f.write("\n")


def hashfile(path):
    with path.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()


def freeze():
    previous = load(OLD / "parent-run-01.json")
    a = load(MATERIAL / "independent-audit.json")
    b = load(FLAC / "verified-toolchain.json")
    m = load(MATERIAL / "terminal.json")
    if (not previous["complete"] or not a["verified"] or not b["complete"] or not m["complete"]
            or a["manifest_sha256"] != hashfile(MATERIAL / "terminal.json")):
        raise ValueError("existing artifacts failed admission")
    names = ("expert_planes_02.dll","expert_planes_02.c","adaptive.py","native_wrapper.py")
    prior = {n: {"sha256": hashfile(OLD/n), "bytes": (OLD/n).stat().st_size} for n in names}
    if any(x["sha256"] != previous["frozen_sha256"][n] for n,x in prior.items()):
        raise ValueError("historical native predictor identity")
    paths = {"flac.exe":b["exe_sha256"],"libFLAC.dll":b["dll_sha256"]}
    if any(hashfile(FLAC/name) != sha for name,sha in paths.items()):
        raise ValueError("reference binary mismatch")
    inputs = []
    if [row["scene"] for row in m["scenes"]] != ["NFIELD","OOFFICE","STRAFFIC"]:
        raise ValueError("recording cohorts")
    for row in m["scenes"]:
        for w in row["windows"]:
            path = row["scene"] + "/" + w["file"]
            if not re.fullmatch(r"[A-Z]+/window-0[1-4]\.pcm", path) or hashfile(MATERIAL/path) != w["sha256"]:
                raise ValueError("PCM projection changed")
            inputs.append({"path":path, "role":row["role"], "sha256":w["sha256"], "bytes":w["bytes"]})
    if len(inputs)!=12 or len({i["path"] for i in inputs}) != 12 or sum(i["bytes"] for i in inputs) != 2359296:
        raise ValueError("projection denominator")
    return {"script_sha256": {p:hashfile(HERE/p) for p in ("measure.py","pcm_frames.py","verify.py","owned.py")},
            "preparation_audit_sha256":hashfile(MATERIAL/"independent-audit.json"), "inputs":inputs,
            "frozen_old_native":prior, "flac_toolchain":paths, "flac_cli_plus_dll_B":b["tool_pair_B"],
            "codec_zstd":{"version":backend.__version__, "binary_sha256":hashfile(Path(backend.__file__))},
            "modes":list(MODE_NAMES), "aux_only_modes":[MODE_NAMES[k] for k in AUX_MODES],
            "aux_only_bound_scope":"ignore target bytes while retaining the chosen complete two-channel archive",
            "flac_indices":"per-block independent FLAC streams with the same outer offset table",
            "whole_flac_stream":"extra size and full roundtrip only",
            "block_rows":BLOCK_ROWS, "timing_repeats":TIMING_REPEATS, "time_tolerance":{"ratio_limit":1.5,"extra_ms_limit":20},
            "range_samples":[list(rec) for rec in RANGES], "native_payment":{
                "specific_B":sum(prior[p]["bytes"] for p in ("expert_planes_02.dll","native_wrapper.py","adaptive.py")),
                "reserved_integration_B":RESERVE_B, "prior_win64_runtime_only":True},
            "primary_size_saving_pct":10,"primary_size_saving_B":4096,
            "single_window_charges_native_once":True,"baseline_uses_existing_codec_installation":True,
            "max_wall_s":CAP_S,"max_output_B":DISK_CAP,"real_trial_max":1,"model_training_or_external_calls":0}


def check_held(path, raw, channels, codec):
    step = 2*channels
    init = perf_counter_ns()
    with Held(path,codec) as h:
        open_ms = (perf_counter_ns()-init)/1e6
        index_B = h.app_bytes
        full_ms = []
        full_B = []
        for _ in range(TIMING_REPEATS):
            before = h.app_bytes
            t = perf_counter_ns()
            got = h.restore(0,len(raw)//step)
            full_ms.append((perf_counter_ns()-t)/1e6)
            full_B.append(h.app_bytes-before)
            if got != raw:
                raise ValueError("complete restore byte miss")
        samples = []
        for start,rows in RANGES:
            before=h.app_bytes
            t=perf_counter_ns()
            got=h.restore(start,rows)
            elapsed=(perf_counter_ns()-t)/1e6
            if got != raw[step*start:step*(start+rows)]:
                raise ValueError("range restore byte miss")
            samples.append({"start":start,"rows":rows,"wall_ms":elapsed,"app_compressed_B":h.app_bytes-before,
                            "output_sha256":digest(got)})
    return {"open_index_ms":open_ms,"app_index_B":index_B,"full_ms":full_ms,"app_full_B":full_B,"ranges":samples}


def main(plan_sha):
    raw_plan = PLAN.read_bytes()
    scope = json.loads(raw_plan)
    if HERE.drive.upper() != "E:" or digest(raw_plan) != plan_sha or scope != freeze():
        raise ValueError("formal plan identity")
    OUT.mkdir()
    start,cpu=monotonic(),process_time()
    items = []
    state = {"complete":False,"plan_sha256":plan_sha,"windows":0}
    try:
        sys.path.insert(0,str(OLD))
        from native_wrapper import NativeExpert
        t0=perf_counter_ns()
        codec=Codec(FLAC/"flac.exe",NativeExpert())
        state["codec_init_ms"]=(perf_counter_ns()-t0)/1e6
        for ix, item in enumerate(scope["inputs"]):
            raw=(MATERIAL/item["path"]).read_bytes()
            if digest(raw)!=item["sha256"] or len(raw)!=item["bytes"]:
                raise ValueError("PCM changed while dispatching")
            scene, name=item["path"].split("/")
            local=OUT/(scene+"-"+Path(name).stem)
            local.mkdir()
            records={}
            for j in range(len(MODE_NAMES)):
                if monotonic()-start>=CAP_S:
                    raise TimeoutError("real encoded measurement deadline")
                k=(ix+j)%len(MODE_NAMES)
                mode=MODE_NAMES[k]
                arch=local/(mode+".pcmidx")
                t=perf_counter_ns()
                framing=make_archive(raw,3,k,arch,codec)
                elapsed=(perf_counter_ns()-t)/1e6
                records[mode]={"file":arch.name, "bytes":arch.stat().st_size, "sha256":hashfile(arch),
                               "encode_ms":elapsed, **framing, **check_held(arch,raw,3,codec)}
            packed=aux_only(raw)
            aux={}
            for k in AUX_MODES:
                mode=MODE_NAMES[k]
                arch=local/("aux-"+mode+".pcmidx")
                framing=make_archive(packed,2,k,arch,codec)
                with Held(arch,codec) as h:
                    if h.restore(0,len(packed)//4)!=packed:
                        raise ValueError("auxiliary eligibility bytes")
                aux[mode]={"file":arch.name,"bytes":arch.stat().st_size,"sha256":hashfile(arch),**framing}
            whole=codec.cli(raw,3,level=8)
            suffix=local/"whole.flac"
            with suffix.open("xb") as f:
                f.write(whole)
            if codec.cli(whole,3)!=raw:
                raise ValueError("whole-stream reference bytes")
            winner,winner_row=min(((k,v) for k,v in records.items() if k!="native"),key=lambda v:(v[1]["bytes"],v[0]))
            plain=winner_row["bytes"]
            native=records["native"]
            debit=sum(scope["native_payment"][k] for k in ("specific_B","reserved_integration_B"))
            required=max(4096,ceil(plain/10))
            native_ms=median(native["full_ms"])
            reference_ms=median(winner_row["full_ms"])
            aa=min(a["bytes"] for a in aux.values())
            items.append({"source":item,"directory":local.name,"methods":records,"aux":aux,
                          "whole_flac":{"bytes":len(whole),"sha256":digest(whole)},
                          "winner_indexed_simple":winner,"primary_debit_B":debit,
                          "gain_after_debit_B":plain-native["bytes"]-debit,"minimum_required_B":required,
                          "primary_size_pass":plain-native["bytes"]-debit>=required,
                          "tool_api_time_guard_pass":native_ms<=1.5*reference_ms and native_ms-reference_ms<=20,
                          "aux_ceiling_before_target_and_implementation_B":plain-required-aa,
                          "formally_scored_as_speed":False})
            state["windows"]+=1
            if sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file())>DISK_CAP:
                raise ValueError("raw results exceeded cap")
            print(json.dumps({"completed_window":local.name,"indexed_modes":len(records)}),flush=True)
        state.update(complete=True, flac_calls=codec.flac_calls, flac_cli_read_B=codec.flac_input_B,
                     flac_cli_write_B=codec.flac_output_B)
    except Exception as exc:
        state["error_type"]=type(exc).__name__
        raise
    finally:
        state.update(wall_s=monotonic()-start,self_cpu_s=process_time()-cpu, child_cpu_s=None,system_io_B=None,
                     tree_peak_rss_B=None,items=items)
        save(OUT/"terminal.json",state)
        print(json.dumps({k:v for k,v in state.items() if k!="items"}),flush=True)


if __name__=="__main__":
    c=argparse.ArgumentParser()
    c.add_argument("--freeze",action="store_true")
    c.add_argument("--plan-sha")
    a=c.parse_args()
    if a.freeze:
        save(PLAN,freeze())
        print(hashfile(PLAN))
    else:
        main(a.plan_sha)
