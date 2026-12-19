"""Four more archives in the same family as craft.py (the reviewer's 80-83): written for the backend's tests.
usage (from the directory that holds craft.py): python3 craft4.py"""
import sys, os, gzip
sys.argv = ["x", "/dev/null"]
exec(open("craft.py").read().split("def gz(")[0].replace("os.makedirs(out, exist_ok=True)", ""))
outd = "arch4"; os.makedirs(outd, exist_ok=True)
def w(name, data): open(f"{outd}/{name}.tar.gz", "wb").write(gzip.compress(data, mtime=0))
def longname(name, data=b"x"):
    payload = name.encode() + b"\0"
    return hdr("././@LongLink", len(payload), typ=b"L") + pad(payload) + member("short", data)
g = pax_rec("path", "./evil/x"); p = pax_rec("path", "./other/y")
w("80-global-and-member-pax", ROOT + hdr("pax_g", len(g), typ=b"g") + pad(g) + hdr("pax_x", len(p), typ=b"x") + pad(p) + IDX + END)
open(f"{outd}/81-second-gzip-zeros.tar.gz", "wb").write(gzip.compress(ROOT + IDX + END, mtime=0) + gzip.compress(b"\0" * 1024, mtime=0))
w("82-comp-300", ROOT + IDX + longname("./" + "c" * 300 + ".js") + END)
w("83-path-6000", ROOT + IDX + longname("./" + "d/" * 3000 + "f.js") + END)
