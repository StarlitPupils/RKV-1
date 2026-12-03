"""Owned PCM controls for the storage and independent reconstruction path."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from struct import pack
import sys
from time import monotonic,process_time

from pcm_frames import BLOCK_ROWS, MODE_NAMES, Codec, Held, aux_only, make_archive
import verify


def reject(call):
    try:
        call()
    except (ValueError, OSError):
        return
    raise AssertionError("invalid case was accepted")


def main(out, flac, native_dir):
    if sys.platform == "win32" and out.resolve().drive.upper() != "E:":
        raise ValueError("owned artifacts must remain on E under Windows")
    out.mkdir()
    native=None
    if native_dir:
        sys.path.insert(0,str(native_dir.resolve()))
        from native_wrapper import NativeExpert
        native=NativeExpert()
    t,cpu=monotonic(),process_time()
    raw=b"".join(pack("<HHH",i*17%65536,(i//9)*243%65536,(i*15+7*(i//53))%65536)
                 for i in range(3*BLOCK_ROWS))
    codec=Codec(flac,native)
    if flac is not None:
        verify.FLAC=flac
    indices=list(range(10))
    if flac:
        indices.extend((10,11))
    if native:
        indices.append(12)
    files={}
    for i in indices:
        path=out/(MODE_NAMES[i]+".pcmidx")
        make_archive(raw,3,i,path,codec)
        with Held(path,codec) as h:
            assert h.restore(0,3*BLOCK_ROWS)==raw
            start=BLOCK_ROWS-20
            assert h.restore(start,64)==raw[6*start:6*(start+64)]
            reject(lambda:h.restore(3*BLOCK_ROWS,1))
        archived=path.read_bytes()
        result,_,_=verify.decode_archive(archived,MODE_NAMES[i],3,3)
        assert result==raw
        files[path.name]={"bytes":len(archived),"sha256":sha256(archived).hexdigest()}
    aux=aux_only(raw)
    a=out/"aux-temporal.pcmidx"
    make_archive(aux,2,3,a,codec)
    assert verify.decode_archive(a.read_bytes(),"temporal",2,3)[0]==aux
    physical=(out/"zstd3.pcmidx").read_bytes()
    bad=out/"truncated.pcmidx"
    bad.write_bytes(physical[:-1])
    reject(lambda:Held(bad,codec))
    bad=out/"duplicate-offset.pcmidx"
    bad.write_bytes(physical[:28]+b"\0\0\0\0"+physical[32:])
    reject(lambda:Held(bad,codec))
    reject(lambda:verify.decode_archive(physical,"zstd9",3,3))
    reject(lambda:make_archive(raw[:-1],3,0,out/"out-of-scope",codec))
    record={"complete":True,"owned_frames":3*BLOCK_ROWS,"tested_modes":len(indices),
            "auxiliary_trajectory_restored":True,"range_refusals":len(indices),
            "other_refusals":4,"flac_pcm_pipe_roundtrip":bool(flac),
            "native_independent_python_inverse":bool(native),"formal_inputs":0,"archives":files,
            "wall_s":monotonic()-t,"self_cpu_s":process_time()-cpu}
    with (out/"terminal.json").open("x",encoding="utf8") as f:
        json.dump(record,f,indent=2)
        f.write("\n")
    print(json.dumps({k:v for k,v in record.items() if k!="archives"}))


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("output",type=Path)
    p.add_argument("--flac",type=Path)
    p.add_argument("--native-dir",type=Path)
    a=p.parse_args()
    main(a.output.resolve(),a.flac,a.native_dir)
