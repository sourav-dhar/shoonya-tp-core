"""Craft hostile tar.gz archives into an output directory. usage: craft.py <outdir>"""
import gzip, io, os, sys, tarfile, struct

out = sys.argv[1]
os.makedirs(out, exist_ok=True)
MT = 1767225600


def hdr(name, size=0, typ=b"0", mode=0o644, uid=0, gid=0, uname=b"", gname=b"", linkname=b"", prefix=b"", magic=b"ustar  \0"):
    b = bytearray(512)
    n = name if isinstance(name, bytes) else name.encode()
    b[0:len(n[:100])] = n[:100]
    b[100:108] = ("%07o\0" % mode).encode()
    b[108:116] = ("%07o\0" % uid).encode()
    b[116:124] = ("%07o\0" % gid).encode()
    b[124:136] = ("%011o\0" % size).encode()
    b[136:148] = ("%011o\0" % MT).encode()
    b[148:156] = b"        "
    b[156:157] = typ
    b[157:157 + len(linkname)] = linkname
    b[257:265] = magic
    b[265:265 + len(uname)] = uname
    b[297:297 + len(gname)] = gname
    b[345:345 + len(prefix)] = prefix
    chk = sum(b)
    b[148:156] = ("%06o\0 " % chk).encode()
    return bytes(b)


def pad(data):
    return data + b"\0" * ((-len(data)) % 512)


def member(name, data=b"", **kw):
    return hdr(name, len(data), **kw) + pad(data)


END = b"\0" * 1024
BODY = b"<html>" + b"x" * 600 + b"</html>"
ROOT = member(".", typ=b"5", mode=0o755)
IDX = member("./index.html", BODY)


def pax_rec(k, v):
    s = " %s=%s\n" % (k, v)
    n = len(s)
    while True:
        r = str(n) + s
        if len(r) == n:
            return r.encode()
        n = len(r)


def gz(data, name):
    with open(os.path.join(out, name + ".tar.gz"), "wb") as f:
        f.write(gzip.compress(data, mtime=0))


def ok(extra=b"", name="000-baseline"):
    gz(ROOT + IDX + extra + END, name)


ok()
# 1 global pax header changing path of following members
g = pax_rec("path", "./evil/x")
gz(ROOT + hdr("pax_g", len(g), typ=b"g") + pad(g) + IDX + END, "01-global-pax")
# 2 per-member pax header
p = pax_rec("path", "../../escape")
gz(ROOT + hdr("pax_x", len(p), typ=b"x") + pad(p) + IDX + END, "02-member-pax-path")
# 2b pax with harmless comment only
p = pax_rec("comment", "hello")
gz(ROOT + hdr("pax_x", len(p), typ=b"x") + pad(p) + IDX + END, "02b-member-pax-comment")
# 3 pax uid override
p = pax_rec("uid", "1000")
gz(ROOT + hdr("pax_x", len(p), typ=b"x") + pad(p) + IDX + END, "03-pax-uid")
# 4 old GNU sparse type S
gz(ROOT + IDX + member("./sparse.bin", b"abc", typ=b"S"), "04-gnu-sparse-S")
# 5 pax sparse 1.0 on a regular file
p = pax_rec("GNU.sparse.major", "1") + pax_rec("GNU.sparse.minor", "0") + pax_rec("GNU.sparse.name", "./index.html") + pax_rec("GNU.sparse.realsize", "99999")
gz(ROOT + hdr("pax_x", len(p), typ=b"x") + pad(p) + member("./sp", b"x" * 10) + IDX + END, "05-pax-sparse10")
# 6 lone zero block, then hidden member (GNU tar continues, Python stops)
gz(ROOT + IDX + b"\0" * 512 + member("./static/evil.js", b"alert(1)") + END, "06-lone-zero-then-member")
# 6b two zero blocks, then member (GNU tar stops, but -i would continue)
gz(ROOT + IDX + END + member("./static/evil.js", b"alert(1)") + END, "06b-eof-then-member")
# 7 second gzip member
gz_a = gzip.compress(ROOT + IDX + END, mtime=0)
gz_b = gzip.compress(member("./evil.js", b"x") + END, mtime=0)
open(os.path.join(out, "07-second-gzip-member.tar.gz"), "wb").write(gz_a + gz_b)
# 8 trailing garbage after gzip
open(os.path.join(out, "08-gzip-trailing-garbage.tar.gz"), "wb").write(gz_a + b"GARBAGE-NOT-GZIP")
open(os.path.join(out, "08b-gzip-trailing-zeros.tar.gz"), "wb").write(gz_a + b"\0" * 64)
# 9 symlink / hardlink / devices / fifo / contiguous
gz(ROOT + IDX + member("./link", typ=b"2", linkname=b"/etc/passwd") + END, "09-symlink")
gz(ROOT + IDX + member("./hl", typ=b"1", linkname=b"./index.html") + END, "10-hardlink")
gz(ROOT + IDX + member("./dev", typ=b"3") + END, "11-chardev")
gz(ROOT + IDX + member("./fifo", typ=b"6") + END, "12-fifo")
gz(ROOT + IDX + member("./cont", b"x", typ=b"7") + END, "13-contiguous")
# dup names
gz(ROOT + IDX + member("./index.html", b"evil") + END, "14-duplicate-file")
gz(ROOT + IDX + member("./a", typ=b"5", mode=0o755) + member("./a", b"x") + END, "15-dir-then-file-same-name")
# NFC/NFD, case
gz(ROOT + IDX + member("./café.js", b"1") + member("./café.js", b"2") + END, "16-nfc-nfd")
gz(ROOT + IDX + member("./A.js", b"1") + member("./a.js", b"2") + END, "17-case-collision")
# traversal
gz(ROOT + IDX + member("./a/../b", b"x") + END, "18-dotdot-mid")
gz(ROOT + IDX + member("../b", b"x") + END, "19-dotdot-lead")
gz(ROOT + IDX + member("/etc/x", b"x") + END, "20-absolute")
gz(ROOT + IDX + member("./x\ny", b"x") + END, "21-newline-name")
gz(ROOT + IDX + member("./-rf", b"x") + END, "22-dash-name")
gz(ROOT + IDX + member("./a/", b"x") + END, "23-file-trailing-slash-REGTYPE")
gz(ROOT + IDX + member("./a//b", b"x") + END, "24-double-slash")
gz(ROOT + IDX + member("././b", b"x") + END, "25-dot-component")
gz(ROOT + IDX + member("./‮exe.js", b"x") + member("./z​w.js", b"x") + END, "26-bidi-zerowidth")
gz(ROOT + IDX + member("./\u0085c1.js", b"x") + END, "26b-c1-control")
# modes, owners
gz(ROOT + IDX + member("./suid", b"x", mode=0o4755) + END, "27-setuid")
gz(ROOT + IDX + member("./gw", b"x", mode=0o664) + END, "28-group-writable")
gz(ROOT + IDX + member("./sticky", b"x", mode=0o1644) + END, "28b-sticky")
gz(ROOT + IDX + member("./own", b"x", uid=1000) + END, "29-uid")
gz(ROOT + IDX + member("./own", b"x", uname=b"bob") + END, "30-uname")
gz(ROOT + IDX + member("./exec", b"x", mode=0o755) + END, "30b-exec-bit")
# prefix field with GNU magic and ustar magic
gz(ROOT + IDX + member("b", b"x", prefix=b"./a") + END, "31-prefix-gnu-magic")
gz(ROOT + IDX + member("b", b"x", prefix=b"./a", magic=b"ustar\x0000") + END, "32-prefix-ustar-magic")
gz(ROOT + IDX + member("index.js", b"x", prefix=b".", magic=b"ustar  \0") + END, "32b-prefix-dot-gnu")
# no ./ prefix
gz(ROOT + member("index.html", BODY) + END, "33-no-dot-prefix")
# duplicate root
gz(ROOT + ROOT + IDX + END, "34-duplicate-root")
# long name via GNU L
ln = "./" + "d" * 150 + "/f.js"
with tarfile.open(fileobj=(buf := io.BytesIO()), mode="w", format=tarfile.GNU_FORMAT) as t:
    for nm, typ in ((".", tarfile.DIRTYPE), ("./index.html", tarfile.REGTYPE), (ln, tarfile.REGTYPE)):
        ti = tarfile.TarInfo(nm); ti.type = typ; ti.mode = 0o755 if typ == tarfile.DIRTYPE else 0o644; ti.mtime = MT
        d = BODY if typ == tarfile.REGTYPE else b""
        ti.size = len(d)
        t.addfile(ti, io.BytesIO(d) if d else None)
gz(buf.getvalue(), "35-gnu-longname-ok")
# long name via GNU L with path ..
ln = b"./ok/" + b"d" * 120 + b"/../../../x"
payload = ln + b"\0"
gz(ROOT + IDX + hdr("././@LongLink", len(payload), typ=b"L") + pad(payload) + hdr("short", 1) + pad(b"x") + END, "36-gnu-L-dotdot")
# GNU K (long link)
payload = b"/etc/passwd\0"
gz(ROOT + IDX + hdr("././@LongLink", len(payload), typ=b"K") + pad(payload) + hdr("./l2", 0, typ=b"2", linkname=b"x") + END, "37-gnu-K-symlink")
# no index.html
gz(ROOT + member("./other.html", BODY) + END, "38-no-index")
# index.html is a dir
gz(ROOT + member("./index.html", typ=b"5", mode=0o755) + END, "39-index-is-dir")
# truncated tar (size field larger than data)
gz(ROOT + hdr("./index.html", 5000) + b"x" * 100, "40-truncated")
# implicit dir then file replaces
gz(ROOT + IDX + member("./d/f", b"x") + member("./d", b"y") + END, "41-file-replaces-implicit-dir")
gz(ROOT + IDX + member("./f", b"x") + member("./f/g", b"y") + END, "42-file-as-dir")
# V7 / AREG with trailing slash (dir)
gz(ROOT + IDX + member("./v7dir/", typ=b"\0") + END, "43-areg-trailing-slash-dir")
# ustar dir mode 0775
gz(ROOT + IDX + member("./dd", typ=b"5", mode=0o775) + END, "44-dir-0775")
gz(ROOT + IDX + member("./dd", typ=b"5", mode=0o700) + END, "45-dir-0700")
# volume header V, and D dumpdir, M multivolume
gz(ROOT + IDX + member("./vol", b"", typ=b"V") + END, "46-volume-label")
# non-UTF8 name
gz(ROOT + IDX + member(b"./bad\xff\xfe.js", b"x") + END, "47-non-utf8")
# corrupt header checksum
bad = bytearray(member("./cs.js", b"x")); bad[148:156] = b"0000000\0"
gz(ROOT + IDX + bytes(bad) + END, "48-bad-checksum")
# numeric base-256 size
b2 = bytearray(hdr("./big.js", 0)); b2[124:136] = b"\x80" + (10).to_bytes(11, "big")
# recompute checksum
b2[148:156] = b"        "; b2[148:156] = ("%06o\0 " % sum(b2)).encode()
gz(ROOT + IDX + bytes(b2) + b"x" * 10 + b"\0" * 502 + END, "49-base256-size")
# member name only "." as file
gz(ROOT + IDX + member(".", b"x") + END, "50-dot-as-file")
# no end marker at all
gz(ROOT + IDX, "51-no-end-marker")
# huge declared size (sparse hole-like) regular: 400MB claimed, data absent
gz(ROOT + IDX + hdr("./huge.bin", 400_000_000) , "52-claimed-huge-truncated")
# gzip with FNAME and extra
raw = gzip.compress(ROOT + IDX + END, mtime=0)
open(os.path.join(out, "53-gzip-ok-baseline-copy.tar.gz"), "wb").write(raw)
# not gzip: plain tar
open(os.path.join(out, "54-plain-tar-not-gz.tar.gz"), "wb").write(ROOT + IDX + END)
# bz2 content
import bz2
open(os.path.join(out, "55-bz2.tar.gz"), "wb").write(bz2.compress(ROOT + IDX + END))
