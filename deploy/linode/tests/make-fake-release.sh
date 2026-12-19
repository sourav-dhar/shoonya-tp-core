#!/usr/bin/env bash
# Write a fake frontend release the way the frontend's release job would publish it, signed with a throwaway key,
# plus a latest.json in the GitHub "latest release" API shape. Test helper only: needs GNU tar, python3, ssh-keygen.
#
#   make-fake-release.sh <dir> <tag> --key <private key> [options]
#
# Output: <dir>/latest.json and <dir>/download/<tag>/{<tag>.tar.gz,SHA256SUMS,SHA256SUMS.sig}
# (browser_download_url is file://<dir>/download/<tag>/<name> unless --url-prefix says otherwise).
#
# Options (each one builds a defect for a fail-closed test):
#   --api-host <h>           host written into main.<hash>.js as https://<h> (default api.example.invalid; "" = none)
#   --no-marker              index.html without id="root"
#   --no-title               index.html without the page title
#   --small-index            index.html under 500 bytes
#   --no-main-file           index.html names a main bundle that the build does not hold (and the manifest omits it)
#   --main-bytes <n>         size of the main bundle (default 1100000)
#   --prerelease | --draft   mark the release in latest.json
#   --missing-sig            publish no SHA256SUMS.sig (and no entry for it in latest.json)
#   --tamper                 flip one byte of the archive after signing (checksum no longer matches)
#   --truncate               cut the archive file to half its size after latest.json recorded the full size
#   --chunks <n>             number of lazy chunks (default 2)       --chunk-prefix <p> (default lazy)
#   --sums-tag <other tag>   SHA256SUMS names <other tag>.tar.gz (a replayed older SHA256SUMS), still validly signed
#   --edit-sums              append a second line to SHA256SUMS after signing (signature no longer matches)
#   --extra-sums-line        sign a SHA256SUMS that has two lines
#   --corrupt-sig            replace SHA256SUMS.sig with junk
#   --url-prefix <p>         browser_download_url prefix (default file://<dir>/download/)
#   --namespace <ns>         signature namespace (default shoonya-frontend-release)
#   --json-tag <t>           tag_name in latest.json (default the tag)
#   --json-size-archive <n>  size of the archive in latest.json
#   --big-unpacked <MiB>     add a file of that many MiB of zeros (compresses to almost nothing)
#   --many <n>               add n empty files
#   --archive <file>         publish this ready-made archive instead of packing the fake build
#   --extra-file <relpath>   add a small file the manifest does not list
#   --manifest-dir-entry     the manifest lists a directory as if it were a file
#   --locked-dir             a listed file inside a directory of mode 000 (the puller must make it readable)
#   --external-script <url>  index.html also loads a script from that URL
#   --evil <kind>            append one hostile member: traversal, traversal-inner, absolute, noprefix, newline,
#                            symlink, hardlink, device, fifo, gap-symlink (a garbage block, then a symlink),
#                            collision (file ./coll then ./coll/b), pax-sparse, pax-pax, pax-global-path, space,
#                            unicode, dotfile, dashname       (--traversal and --symlink-member are aliases)
set -euo pipefail

usage() { sed -n '2,/^set -e/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//' >&2; exit 2; }
[ $# -ge 2 ] || usage
dir=$1; tag=$2; shift 2
mkdir -p "$dir"; dir=$(cd "$dir" && pwd)

key=""; api_host="api.example.invalid"; marker=1; title=1; small_index=0; no_main_file=0; main_bytes=1100000; prerelease=false; draft=false; missing_sig=0
tamper=0; truncate=0; chunks=2; chunk_prefix=lazy; sums_tag=""; edit_sums=0; extra_sums_line=0; corrupt_sig=0
url_prefix=""; namespace="shoonya-frontend-release"; json_tag=""; json_size_archive=""; big_mb=0; many=0; evil=""; extra_file=""; use_archive=""; manifest_dir=0; locked_dir=0; external_script=""

while [ $# -gt 0 ]; do
  case "$1" in
    --key) key=$2; shift 2 ;;
    --api-host) api_host=$2; shift 2 ;;
    --no-marker) marker=0; shift ;;
    --no-title) title=0; shift ;;
    --small-index) small_index=1; shift ;;
    --no-main-file) no_main_file=1; shift ;;
    --main-bytes) main_bytes=$2; shift 2 ;;
    --prerelease) prerelease=true; shift ;;
    --draft) draft=true; shift ;;
    --missing-sig) missing_sig=1; shift ;;
    --tamper) tamper=1; shift ;;
    --truncate) truncate=1; shift ;;
    --chunks) chunks=$2; shift 2 ;;
    --chunk-prefix) chunk_prefix=$2; shift 2 ;;
    --sums-tag) sums_tag=$2; shift 2 ;;
    --edit-sums) edit_sums=1; shift ;;
    --extra-sums-line) extra_sums_line=1; shift ;;
    --corrupt-sig) corrupt_sig=1; shift ;;
    --url-prefix) url_prefix=$2; shift 2 ;;
    --namespace) namespace=$2; shift 2 ;;
    --json-tag) json_tag=$2; shift 2 ;;
    --json-size-archive) json_size_archive=$2; shift 2 ;;
    --big-unpacked) big_mb=$2; shift 2 ;;
    --many) many=$2; shift 2 ;;
    --extra-file) extra_file=$2; shift 2 ;;
    --archive) use_archive=$2; shift 2 ;;
    --manifest-dir-entry) manifest_dir=1; shift ;;
    --locked-dir) locked_dir=1; shift ;;
    --external-script) external_script=$2; shift 2 ;;
    --evil) evil=$2; shift 2 ;;
    --traversal) evil=traversal; shift ;;
    --symlink-member) evil=symlink; shift ;;
    *) echo "unknown option $1" >&2; usage ;;
  esac
done
[ -n "$key" ] && [ -r "$key" ] || { echo "--key <private key> is required" >&2; exit 2; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
build="$work/build"
dl="$dir/download/$tag"
rm -rf "$dl"; mkdir -p "$dl" "$build/static/js"

hash=$(printf '%s' "$tag" | sha256sum | cut -c1-8)

# index.html: at least 500 bytes, like the real build
{
  printf '<!doctype html><html lang="en"><head><meta charset="utf-8">'
  [ "$title" = 1 ] && printf '<title>Shoonya TP Studio</title>'
  printf '<script defer="defer" src="/static/js/main.%s.js"></script>' "$hash"
  [ -z "$external_script" ] || printf '<script src="%s"></script>' "$external_script"
  printf '</head><body>'
  if [ "$marker" = 1 ]; then printf '<div id="root" style="height: 100%%;"></div>'; else printf '<div id="app"></div>'; fi
  [ "$small_index" = 1 ] || printf '<!-- %s -->' "$(head -c 700 /dev/zero | tr '\0' 'x')"
  printf '</body></html>\n'
} > "$build/index.html"

# main bundle: 1.1 MB, names the API origin
{
  printf 'console.log("%s");\n' "$tag"
  [ -n "$api_host" ] && printf 'var API="https://%s";\n' "$api_host"
  head -c "$main_bytes" /dev/zero | tr '\0' 'x'
  printf '\n'
} > "$build/static/js/main.$hash.js"

# lazy chunks and the manifest
manifest_files="{\"index.html\": \"/index.html\""
[ "$no_main_file" = 1 ] || manifest_files="$manifest_files, \"main.js\": \"/static/js/main.$hash.js\""
i=1
while [ "$i" -le "$chunks" ]; do
  name="${chunk_prefix}${i}.chunk.js"
  printf '/* chunk %s of %s */\n' "$i" "$tag" > "$build/static/js/$name"
  manifest_files="$manifest_files, \"$name\": \"/static/js/$name\""
  i=$((i + 1))
done
[ "$manifest_dir" = 0 ] || manifest_files="$manifest_files, \"dirent\": \"/static/js\""
if [ "$locked_dir" = 1 ]; then
  mkdir -p "$build/static/locked"; printf '/* locked */\n' > "$build/static/locked/asset.js"
  manifest_files="$manifest_files, \"locked.js\": \"/static/locked/asset.js\""
fi
printf '{"files": %s}, "entrypoints": ["static/js/main.%s.js"]}\n' "$manifest_files" "$hash" > "$build/asset-manifest.json"
[ "$no_main_file" = 0 ] || rm "$build/static/js/main.$hash.js"

[ "$big_mb" -gt 0 ] && truncate -s "${big_mb}M" "$build/big.bin"
if [ -n "$extra_file" ]; then mkdir -p "$build/$(dirname "$extra_file")"; printf 'extra\n' > "$build/$extra_file"; fi
if [ "$many" -gt 0 ]; then
  mkdir -p "$build/static/many"
  (cd "$build/static/many" && seq 1 "$many" | sed 's/^/f/' | xargs touch)
fi

[ "$locked_dir" = 0 ] || chmod 000 "$build/static/locked"

# pack with the frontend's own packer (the vendored archive.py, as scripts/release/package.sh does); a hostile
# kind starts from that valid archive and appends its member. Only --locked-dir (a directory of mode 000, which
# the packer never writes) is packed with GNU tar.
packer=$(dirname "${BASH_SOURCE[0]}")/../frontend-archive.py
archive="$dl/$tag.tar.gz"
if [ -n "$use_archive" ]; then
  cp "$use_archive" "$archive"
elif [ -z "$evil" ] && [ "$locked_dir" = 1 ]; then
  tar --sort=name --owner=0 --group=0 --numeric-owner --mtime='2026-01-01 00:00Z' -C "$build" -cf - . | gzip -n -9 > "$archive"
elif [ -z "$evil" ]; then
  python3 -I "$packer" pack "$build" "$archive"
else
  python3 -I "$packer" pack "$build" "$work/base.tar.gz"
  gzip -dc "$work/base.tar.gz" > "$work/a.tar"
  python3 -I - "$work/a.tar" "$evil" <<'PY'
import io, sys, tarfile
path, kind = sys.argv[1], sys.argv[2]
tf = tarfile.open(path, 'a', format=tarfile.GNU_FORMAT)
def reg(name, data=b'owned\n'):
    ti = tarfile.TarInfo(name); ti.size = len(data); ti.mode = 0o644
    tf.addfile(ti, io.BytesIO(data))
def special(name, typ, link=''):
    ti = tarfile.TarInfo(name); ti.type = typ; ti.linkname = link; ti.mode = 0o644
    tf.addfile(ti)
if kind == 'traversal': reg('../evil.txt')
elif kind == 'traversal-inner': reg('./static/../../evil.txt')
elif kind == 'absolute': reg('/tmp/evil-absolute.txt')
elif kind == 'noprefix': reg('evil.txt')
elif kind == 'newline': reg('./evil\nname.txt')
elif kind == 'symlink': special('./static/js/link', tarfile.SYMTYPE, '/etc/passwd')
elif kind == 'hardlink': special('./static/js/hard', tarfile.LNKTYPE, './index.html')
elif kind == 'device': special('./dev0', tarfile.CHRTYPE)
elif kind == 'fifo': special('./pipe0', tarfile.FIFOTYPE)
elif kind == 'space': reg('./with space.txt')
elif kind == 'unicode': reg('./caf\u00e9.txt')
elif kind == 'dotfile': reg('./.htaccess')
elif kind == 'dashname': reg('./-rf')
elif kind == 'collision': reg('./coll'); reg('./coll/b')
elif kind in ('gap-symlink', 'pax-sparse', 'pax-pax', 'pax-global-path'): pass   # raw blocks, below
else: sys.exit('unknown evil kind ' + kind)
tf.close()

# kinds written as raw 512-byte blocks after the last real member
def hdr(name, size=0, typ=b'0', link=b''):
    h = bytearray(512)
    def put(off, b, ln): h[off:off + ln] = b[:ln].ljust(ln, b'\0')
    put(0, name, 100); put(100, b'0000644\0', 8); put(108, b'0000000\0', 8); put(116, b'0000000\0', 8)
    put(124, b'%011o\0' % size, 12); put(136, b'%011o\0' % 0, 12); put(148, b'        ', 8)
    put(156, typ, 1); put(157, link, 100); put(257, b'ustar  \0', 8)   # the GNU magic, like the packer's own headers
    h[148:156] = b'%06o\0 ' % sum(h)
    return bytes(h)
def pad(b): return b + b'\0' * ((-len(b)) % 512)
def rec(k, v):
    body = b' %s=%s\n' % (k, v)
    ln = len(body) + 1
    while len(b'%d' % ln) + len(body) != ln: ln = len(b'%d' % ln) + len(body)
    return b'%d' % ln + body
def pax(recs, typ=b'x'):
    data = b''.join(rec(k, v) for k, v in recs)
    return hdr(b'./PaxHeader', len(data), typ) + pad(data)
def reg_block(name, data=b'x'): return hdr(name, len(data)) + pad(data)
extra = None
if kind == 'gap-symlink': extra = b'\x01' * 512 + hdr(b'./static/leak', 0, b'2', b'/etc/hostname')
elif kind == 'pax-sparse':
    extra = pax([(b'GNU.sparse.numblocks', b'1'), (b'GNU.sparse.offset', b'8999999000'), (b'GNU.sparse.numbytes', b'5')]) + reg_block(b'./sp00n', b'hello')
elif kind == 'pax-pax': extra = pax([(b'comment', b'one')]) + pax([(b'comment', b'two')]) + reg_block(b'./second')
elif kind == 'pax-global-path': extra = pax([(b'path', b'./replaced-by-global')], b'g') + reg_block(b'./third')
if extra is not None:
    data = open(path, 'rb').read().rstrip(b'\0')
    data += b'\0' * ((-len(data)) % 512)
    open(path, 'wb').write(data + extra + b'\0' * 1024)
PY
  gzip -n -9 -c "$work/a.tar" > "$archive"
fi

archive_size=$(stat -c %s "$archive")
[ -n "$json_size_archive" ] || json_size_archive=$archive_size

# SHA256SUMS and its signature
sum=$(sha256sum "$archive" | cut -d' ' -f1)
printf '%s  %s.tar.gz\n' "$sum" "${sums_tag:-$tag}" > "$dl/SHA256SUMS"
[ "$extra_sums_line" = 1 ] && printf '%s  other.tar.gz\n' "$sum" >> "$dl/SHA256SUMS"
if [ "$missing_sig" = 0 ]; then
  ssh-keygen -Y sign -q -f "$key" -n "$namespace" "$dl/SHA256SUMS" </dev/null
  [ -s "$dl/SHA256SUMS.sig" ] || { echo "signing produced no signature" >&2; exit 1; }
fi
[ "$edit_sums" = 1 ] && printf '%s  extra.tar.gz\n' "$sum" >> "$dl/SHA256SUMS"
[ "$corrupt_sig" = 1 ] && printf -- '-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n' > "$dl/SHA256SUMS.sig"
sums_size=$(stat -c %s "$dl/SHA256SUMS")
sig_size=0; [ "$missing_sig" = 0 ] && sig_size=$(stat -c %s "$dl/SHA256SUMS.sig")

# defects applied after latest.json's sizes are fixed
if [ "$tamper" = 1 ]; then
  python3 -I - "$archive" <<'PY'
import sys
p = sys.argv[1]
b = bytearray(open(p, 'rb').read())
b[len(b) // 2] ^= 0xFF
open(p, 'wb').write(bytes(b))
PY
fi
[ "$truncate" = 1 ] && truncate -s $((archive_size / 2)) "$archive"

# latest.json in the GitHub API shape
python3 -I - "$dir/latest.json" "${json_tag:-$tag}" "$prerelease" "$draft" "${url_prefix:-file://$dir/download/}" "$tag" \
  "$json_size_archive" "$sums_size" "$sig_size" "$missing_sig" <<'PY'
import json, sys
out, jtag, pre, dra, prefix, tag, asz, ssz, gsz, missing = sys.argv[1:11]
assets = [
    {"name": tag + ".tar.gz", "size": int(asz), "browser_download_url": prefix + tag + "/" + tag + ".tar.gz"},
    {"name": "SHA256SUMS", "size": int(ssz), "browser_download_url": prefix + tag + "/SHA256SUMS"},
]
if missing != "1":
    assets.append({"name": "SHA256SUMS.sig", "size": int(gsz), "browser_download_url": prefix + tag + "/SHA256SUMS.sig"})
json.dump({"tag_name": jtag, "draft": dra == "true", "prerelease": pre == "true", "assets": assets}, open(out, "w"))
PY
chmod -R a+rX "$dir"
