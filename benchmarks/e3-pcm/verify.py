"""Reparse real PCM archives and independently restore all indexed payloads."""
import argparse
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from statistics import median
from struct import pack, unpack_from
import subprocess
import sys
from time import monotonic,process_time

import zstandard

HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
RAW=ROOT/"pcm-window-preparation-01"
RUN=HERE/"formal-01"
PLAN=HERE/"measurement-plan.json"
ROWS=4096
FORMATS=("zstd3","zstd9","planes","temporal","from-ch1","from-ch2","from-sum",
         "from-difference","from-product","from-reverse-difference","flac5","flac8","native")
FLAC=ROOT/"flac-reference-01/flac.exe"


def sha(data):
    return sha256(data).hexdigest()


def unflac(payload):
    args=[str(FLAC), "-d", "-c", "-s", "--force-raw-format", "--endian=little", "--sign=signed", "-"]
    flags=subprocess.CREATE_NO_WINDOW if sys.platform=="win32" else 0
    p=subprocess.run(args,input=payload,capture_output=True,timeout=15,creationflags=flags)
    if p.returncode or not p.stdout:
        raise ValueError("reference decoder refused owned archive")
    return p.stdout


def numeric_inverse(payload,n,mode):
    planes=[payload[j*ROWS:(j+1)*ROWS] for j in range(2*n)]
    parsed=zip(*planes,strict=True)
    out=bytearray()
    prev=[0]*n
    history=[[0 for _ in range(6)] for _ in range(64)] if mode=="native" else None
    for row in parsed:
        t=[row[c*2] + 256*row[c*2+1] for c in range(n)]
        if mode=="temporal":
            t=[(state+value)%65536 for state,value in zip(prev,t,strict=True)]
            prev=t
        elif mode not in ("planes",):
            x,y,residue=t
            a=(x,y,x+y,x-y,x*y//65536,y-x)
            if mode=="native":
                entry=history[(x//8192)*8+y//8192]
                index=min(range(6),key=lambda i:entry[i])
            else:
                index=FORMATS.index(mode)-4
            d=-(residue+1)//2 if residue%2 else residue//2
            final=(a[index]+d)%65536
            if history is not None:
                for i,g in enumerate(a):
                    diff=(final-g+32768)%65536-32768
                    entry[i]=entry[i]-entry[i]//16+min(abs(diff),1024)
            t[-1]=final
        out.extend(pack("<"+"H"*n,*t))
    return bytes(out)


def decode_archive(payload,expected_codec,channels,blocks):
    if len(payload)<24:
        raise ValueError("truncated header")
    sign,n,algo,rows,num=unpack_from("<8sIIII",payload)
    if (sign,n,algo,rows,num)!=(b"RKVPCM01",channels,FORMATS.index(expected_codec),ROWS,blocks):
        raise ValueError("index format identity")
    boundary=24+(num+1)*4
    offsets=unpack_from("<"+"I"*(num+1),payload,24)
    if offsets[0] or offsets[-1]+boundary!=len(payload) or any(b<=a for a,b in zip(offsets,offsets[1:])):
        raise ValueError("invalid measured offsets")
    maxout=2*n*ROWS
    restored=[]
    for a,b in zip(offsets,offsets[1:]):
        frame=payload[boundary+a:boundary+b]
        if expected_codec.startswith("flac"):
            data=unflac(frame)
        else:
            if zstandard.frame_content_size(frame)!=maxout:
                raise ValueError("declared sample length invalid")
            data=zstandard.ZstdDecompressor().decompress(frame,max_output_size=maxout,allow_extra_data=False)
            if expected_codec not in ("zstd3","zstd9"):
                data=numeric_inverse(data,n,expected_codec)
        if len(data)!=maxout:
            raise ValueError("restored block sample length")
        restored.append(data)
    return b"".join(restored),boundary,offsets


def metrics(rec, native_debit, plain_method, aux_bytes):
    base=rec["methods"][plain_method]
    native=rec["methods"]["native"]
    comparator=base["bytes"]
    required=max(4096,ceil(comparator/10))
    size_gain=comparator-native["bytes"]-native_debit
    a,b=median(native["full_ms"]),median(base["full_ms"])
    return {"winner":plain_method,"best_bytes":comparator,"native_bytes":native["bytes"],
            "debit_B":native_debit,"raw_gain_B":comparator-native["bytes"],"net_gain_B":size_gain,
            "required_B":required,"pass":size_gain>=required,
            "primary_time_guard":a<=1.5*b and a-b<=20,"native_ms":a,"best_ms":b,
            "optimistic_room_B":comparator-required-aux_bytes,
            "whole_flac_B":rec["whole_flac"]["bytes"]}


def main():
    begin,cpu=monotonic(),process_time()
    planraw=PLAN.read_bytes()
    plan=json.loads(planraw)
    terminal=(RUN/"terminal.json").read_bytes()
    state=json.loads(terminal)
    if not state["complete"] or sha(planraw)!=state["plan_sha256"] or state["windows"]!=12:
        raise ValueError("measurement incomplete or plan identity")
    debit=plan["native_payment"]["specific_B"]+plan["native_payment"]["reserved_integration_B"]
    records=[]
    archives=blocks=ranges=0
    for inp,rec in zip(plan["inputs"],state["items"],strict=True):
        if inp!=rec["source"]:
            raise ValueError("frozen source changed")
        reference=(RAW/inp["path"]).read_bytes()
        if sha(reference)!=inp["sha256"]:
            raise ValueError("source bytes no longer match")
        row=RUN/rec["directory"]
        pairs=bytearray(4*(len(reference)//6))
        for lane in range(4):
            pairs[lane::4]=reference[lane::6]
        if set(rec["methods"])!=set(FORMATS) or set(rec["aux"])!=set(plan["aux_only_modes"]):
            raise ValueError("method denominator")
        for table,n,raw in ((rec["methods"],3,reference),(rec["aux"],2,pairs)):
            for method,data in table.items():
                physical=(row/data["file"]).read_bytes()
                if len(physical)!=data["bytes"] or sha(physical)!=data["sha256"]:
                    raise ValueError("archive SHA mismatch")
                b=len(raw)//(2*n*ROWS)
                decoded,head,offsets=decode_archive(physical,method,n,b)
                if decoded!=raw or head!=data["framing_B"] or offsets[-1]!=data["payload_B"]:
                    raise ValueError("independent restoration or payload identity")
                archives+=1
                blocks+=b
                if n==3:
                    if len(data["full_ms"])!=3 or data["app_full_B"]!=[offsets[-1]]*3 or data["app_index_B"]!=head:
                        raise ValueError("complete operation ledger")
                    for span,wants in zip(data["ranges"],plan["range_samples"],strict=True):
                        start,count=wants
                        first,last=start//ROWS,(start+count-1)//ROWS
                        if ((span["start"],span["rows"])!=(start,count)
                                or span["app_compressed_B"]!=offsets[last+1]-offsets[first]
                                or span["output_sha256"]!=sha(raw[6*start:6*(start+count)])):
                            raise ValueError("range identity or compressed read bound")
                        ranges+=1
        whole=(row/"whole.flac").read_bytes()
        if len(whole)!=rec["whole_flac"]["bytes"] or sha(whole)!=rec["whole_flac"]["sha256"] or unflac(whole)!=reference:
            raise ValueError("sequence-only FLAC checksum or output")
        winner=min((k for k in rec["methods"] if k!="native"),key=lambda k:(rec["methods"][k]["bytes"],k))
        aux_bytes=min(a["bytes"] for a in rec["aux"].values())
        item=metrics(rec,debit,winner,aux_bytes)
        checks=((item["winner"],rec["winner_indexed_simple"]),(item["net_gain_B"],rec["gain_after_debit_B"]),
                (item["required_B"],rec["minimum_required_B"]),(item["pass"],rec["primary_size_pass"]),
                (item["primary_time_guard"],rec["tool_api_time_guard_pass"]),
                (item["optimistic_room_B"],rec["aux_ceiling_before_target_and_implementation_B"]))
        if any(a!=b for a,b in checks):
            raise ValueError("calculated results differ")
        records.append({"id":inp["path"],"role":inp["role"],"aux_only_best_B":aux_bytes,**item})
    summary={"verified":True,"physical_indexed_archives":archives,"verified_blocks":blocks,
             "whole_stream_flac":len(records),"checked_range_receipts":ranges,
             "winner_by_mode":{k:sum(r["winner"]==k for r in records) for k in FORMATS if any(r["winner"]==k for r in records)},
             "validation_n":sum(x["role"]!="development" for x in records),
             "validation_size_pass":sum(x["role"]!="development" and x["pass"] for x in records),
             "validation_aux_positive":sum(x["role"]!="development" and x["optimistic_room_B"]>0 for x in records),
             "archives_and_readouts_sha256":sha(terminal),"measurement_plan_sha256":sha(planraw),
             "self_cpu_s":process_time()-cpu,"wall_s":monotonic()-begin,"records":records}
    with (RUN/"independent-audit.json").open("x",encoding="utf-8") as f:
        json.dump(summary,f,indent=2,allow_nan=False)
        f.write("\n")
    print(json.dumps({k:v for k,v in summary.items() if k!="records"}),flush=True)


if __name__=="__main__":
    c=argparse.ArgumentParser(description=__doc__)
    c.parse_args()
    main()
