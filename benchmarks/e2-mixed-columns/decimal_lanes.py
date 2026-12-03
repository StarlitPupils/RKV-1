"""Reversible decimal digit planes for CSV byte blocks, including literal columns."""
import re
from struct import Struct

MAX_RAW = 65536
TUPLE = Struct("<8sBHHIII")
COL = Struct("<BI")
MAGIC = b"RKVDCOL1"
NUMBER = re.compile(rb'("?)([+-]?)([0-9]*)(\.?)([0-9]*)(?:([eE])([+-]?)([0-9]+))?\1')
MARK = {b"": 0, b"+": 1, b"-": 2}
SIGN = (b"", b"+", b"-")


def split_rows(raw):
    first,last=raw.find(b"\n"),raw.rfind(b"\n")
    if first<0 or last<=first:
        return None
    head,tail=raw[:first+1],raw[last+1:]
    inner=raw[first+1:last].split(b"\n")
    if not 2<=len(inner)<=16384:
        return None
    sep=next((s for s in (b";",b",",b"\t") if s in inner[0]),None)
    if sep is None:
        return None
    rows=[]
    line_ends=bytearray()
    for line in inner:
        cr=line.endswith(b"\r")
        line_ends.append(int(cr))
        cols=(line[:-1] if cr else line).split(sep)
        if not 2<=len(cols)<=128 or (rows and len(cols)!=len(rows[0])) or any(b"\r" in x for x in cols):
            return None
        # Unquoted cells may contain no double quote. Quoted cells can use doubled quotes.
        if any(b'"' in x and (len(x)<2 or not (x.startswith(b'"') and x.endswith(b'"'))
                             or b'"' in x[1:-1].replace(b'""',b'')) for x in cols):
            return None
        rows.append(cols)
    return head,tail,sep,bytes(line_ends),list(zip(*rows,strict=True))


def pack_digits(cells):
    flags,ilens,flens,elens=(bytearray() for _ in range(4))
    banks=[tuple(bytearray() for _ in range(32)) for _ in range(3)]
    for cell in cells:
        if len(cell)>100 or (m:=NUMBER.fullmatch(cell)) is None:
            return None
        quote,sign,whole,point,frac,etype,esign,exponent=m.groups()
        exponent=exponent or b""
        if not (whole or frac) or (not point and frac) or max(len(whole),len(frac),len(exponent))>32:
            return None
        flags.append(MARK[sign] | (4 if quote else 0) | (8 if point else 0)
                     | (16 if etype else 0) | (32 if etype==b"E" else 0) | (MARK[esign or b""]<<6))
        ilens.append(len(whole))
        flens.append(len(frac))
        elens.append(len(exponent))
        for lanes,positions in zip(banks,(whole[::-1],frac,exponent),strict=True):
            for i,digit in enumerate(positions):
                lanes[i].append(digit)
    return b"".join([flags,ilens,flens,elens]+[lane for bank in banks for lane in bank])


def unpack_digits(raw,rows):
    if len(raw)<4*rows:
        raise ValueError("short decimal shape maps")
    flags, ilens, flens, elens=(raw[k*rows:(k+1)*rows] for k in range(4))
    if max(max(ilens),max(flens),max(elens))>32 or len(raw)!=4*rows+sum(ilens)+sum(flens)+sum(elens):
        raise ValueError("decimal lane bounds")
    at=4*rows
    banks=[]
    for lens in (ilens,flens,elens):
        sizes=[0]*32
        for n in lens:
            for j in range(n):
                sizes[j]+=1
        streams=[]
        for size in sizes:
            run=raw[at:at+size]
            if run and not run.isdigit():
                raise ValueError("decimal lanes must contain digits")
            streams.append(iter(run))
            at+=size
        banks.append(streams)
    result=[]
    for f,ni,nf,ne in zip(flags,ilens,flens,elens,strict=True):
        sign=f&3
        exp_sign=f>>6
        if (sign>=3 or exp_sign>=3 or not (ni or nf) or (nf and not f&8)
                or bool(f&16)!=bool(ne) or (not f&16 and (f&32 or exp_sign))):
            raise ValueError("unsupported decimal shape")
        integer=b"".join(bytes((next(lane),)) for lane in reversed(banks[0][:ni]))
        fraction=bytes(next(lane) for lane in banks[1][:nf])
        exponent=bytes(next(lane) for lane in banks[2][:ne])
        quote=b'"' if f&4 else b""
        point=b"." if f&8 else b""
        tail=((b"E" if f&32 else b"e")+SIGN[exp_sign]+exponent) if ne else b""
        result.append(quote+SIGN[sign]+integer+point+fraction+tail+quote)
    return result


def expand(raw,enable_digits):
    if not 0<len(raw)<=MAX_RAW:
        raise ValueError("unsupported raw block size")
    parsed=split_rows(raw)
    if parsed is None:
        return None,0
    prefix,suffix,sep,ends,columns=parsed
    result=[TUPLE.pack(MAGIC,sep[0],len(ends),len(columns),len(prefix),len(suffix),len(raw)),prefix,suffix,ends]
    typed=0
    for cells in columns:
        digits=pack_digits(cells) if enable_digits else None
        if digits is None:
            lane=b"\n".join(cells)
            result.extend((COL.pack(0,len(lane)),lane))
        else:
            typed+=1
            result.extend((COL.pack(1,len(digits)),digits))
    out=b"".join(result)
    return (out,typed) if len(out)<=4*len(raw)+256 else (None,0)


def restore(coded,expected):
    if not TUPLE.size<=len(coded)<=4*expected+256 or not 0<expected<=MAX_RAW:
        raise ValueError("expanded frame bounds")
    magic,sepc,nrows,ncols,left,right,rawlen=TUPLE.unpack_from(coded)
    if (magic!=MAGIC or sepc not in (9,44,59) or rawlen!=expected
            or not 2<=nrows<=16384 or not 2<=ncols<=128 or ncols*nrows>expected
            or left+right+nrows+TUPLE.size>len(coded) or left+right>expected):
        raise ValueError("expanded frame header")
    off=TUPLE.size
    prefix=coded[off:off+left]
    off+=left
    suffix=coded[off:off+right]
    off+=right
    endings=coded[off:off+nrows]
    off+=nrows
    if any(e not in (0,1) for e in endings):
        raise ValueError("invalid row endings")
    delimiter=bytes([sepc])
    amount=left+right+sum(endings)+nrows*ncols
    columns=[]
    for _ in range(ncols):
        if off+COL.size>len(coded):
            raise ValueError("truncated column header")
        form,n=COL.unpack_from(coded,off)
        off+=COL.size
        if off+n>len(coded) or form not in (0,1):
            raise ValueError("invalid column lane")
        chunk=coded[off:off+n]
        off+=n
        fields=unpack_digits(chunk,nrows) if form else chunk.split(b"\n",nrows)
        if len(fields)!=nrows or any(delimiter in v or b"\r" in v for v in fields):
            raise ValueError("column fields do not match frame")
        amount+=sum(map(len,fields))
        if amount>expected:
            raise ValueError("reconstruction exceeds declared size")
        columns.append(fields)
    if off!=len(coded) or amount!=expected:
        raise ValueError("column size mismatch")
    rows=(delimiter.join(c)+(b"\r\n" if cr else b"\n") for c,cr in zip(zip(*columns,strict=True),endings,strict=True))
    return prefix+b"".join(rows)+suffix
