#!/usr/bin/env python3
"""Rewrites hard-coded Tonkeeper hosts inside the ChainKit AARs (class-file constant pools) to our server.
usage: patch_chainkit.py in.aar out.aar"""
import struct, sys, zipfile, io
R = [(b"https://multi.tonkeeper.com", b"https://keeper.dropgrams.com/multi"),
     (b"https://tonapi.io", b"https://keeper.dropgrams.com")]

def patch_class(d):
    if b"multi.tonkeeper.com" not in d and b"tonapi.io" not in d: return d
    out = bytearray(d[:10]); count = struct.unpack(">H", d[8:10])[0]; i = 10; n = 1
    while n < count:
        tag = d[i]
        if tag == 1:
            ln = struct.unpack(">H", d[i+1:i+3])[0]; b = d[i+3:i+3+ln]
            for a, c in R: b = b.replace(a, c)
            out += b"\x01" + struct.pack(">H", len(b)) + b; i += 3 + ln
        else:
            size = {3:5,4:5,9:5,10:5,11:5,12:5,17:5,18:5,15:4,16:3,7:3,8:3,19:3,20:3,5:9,6:9}[tag]
            out += d[i:i+size]; i += size
            if tag in (5, 6): n += 1
        n += 1
    return bytes(out + d[i:])

def patch_jar(data):
    zin = zipfile.ZipFile(io.BytesIO(data)); buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for it in zin.infolist():
            b = zin.read(it.filename)
            z.writestr(it.filename, patch_class(b) if it.filename.endswith(".class") else b)
    return buf.getvalue()

zin = zipfile.ZipFile(sys.argv[1])
with zipfile.ZipFile(sys.argv[2], "w", zipfile.ZIP_DEFLATED) as z:
    for it in zin.infolist():
        b = zin.read(it.filename)
        z.writestr(it, patch_jar(b) if it.filename == "classes.jar" else b)
