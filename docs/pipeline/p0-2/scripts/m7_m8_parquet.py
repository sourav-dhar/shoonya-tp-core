import json, os, resource, sys, time

sys.path.insert(0, "/s")
import pyarrow as pa
import pyarrow.parquet as pq
from rangefile import RangeFile, resolve


def rss_mb():
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS"):
            return int(line.split()[1]) / 1024


def peak_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


DS = "HuggingFaceFW/fineweb"
FILE = "sample/10BT/000_00000.parquet"
url0 = f"https://huggingface.co/datasets/{DS}/resolve/main/{FILE}"
final, hosts, hdr = resolve(url0)
print(
    "redirect hosts:",
    hosts,
    "x-linked-size",
    hdr.get("x-linked-size") or hdr.get("content-length"),
    "x-repo-commit",
    hdr.get("x-repo-commit"),
)
size = int(hdr.get("x-linked-size") or hdr.get("content-length"))
print("size", size, "rss at start MB %.0f peak %.0f" % (rss_mb(), peak_mb()))
f = RangeFile(final, size)
t0 = time.perf_counter()
pf = pq.ParquetFile(f, buffer_size=0)
md = pf.metadata
print(
    "metadata read: %.0f ms, requests %d, bytes %d, created_by %s"
    % ((time.perf_counter() - t0) * 1000, f.requests, f.bytes, md.created_by)
)
print("requests:", f.log)
print(
    "rows",
    md.num_rows,
    "row groups",
    md.num_row_groups,
    "columns",
    md.num_columns,
    "format version",
    md.format_version,
)
cols = [pf.schema_arrow.names]
print("schema:", pf.schema_arrow.names)
rg = [md.row_group(i) for i in range(md.num_row_groups)]
tb = sorted(g.total_byte_size for g in rg)
nr = sorted(g.num_rows for g in rg)
print("rows per group: min %d median %d max %d" % (nr[0], nr[len(nr) // 2], nr[-1]))
print(
    "total_byte_size (uncompressed) MB: min %.1f median %.1f max %.1f"
    % (tb[0] / 1e6, tb[len(tb) // 2] / 1e6, tb[-1] / 1e6)
)
want = ["text", "id", "url"]


def projected(g):
    comp = unc = 0
    for j in range(g.num_columns):
        c = g.column(j)
        if c.path_in_schema in want:
            comp += c.total_compressed_size
            unc += c.total_uncompressed_size
    return comp, unc


pc = [projected(g) for g in rg]
print(
    "projected (text,id,url) compressed MB: min %.1f median %.1f max %.1f ; uncompressed max %.1f"
    % (
        min(p[0] for p in pc) / 1e6,
        sorted(p[0] for p in pc)[len(pc) // 2] / 1e6,
        max(p[0] for p in pc) / 1e6,
        max(p[1] for p in pc) / 1e6,
    )
)
g0 = rg[0]
print("row group 0 columns:")
for j in range(g0.num_columns):
    c = g0.column(j)
    print(
        "  %-16s %-12s comp %.1f MB unc %.1f MB pages-index %s encodings %s codec %s"
        % (
            c.path_in_schema,
            c.physical_type,
            c.total_compressed_size / 1e6,
            c.total_uncompressed_size / 1e6,
            c.has_offset_index if hasattr(c, "has_offset_index") else "?",
            c.encodings,
            c.compression,
        )
    )
print("rss after metadata MB %.0f peak %.0f" % (rss_mb(), peak_mb()))

# pick the row group with the smallest projected compressed size, read it in batches of 1000
i = min(range(len(pc)), key=lambda k: pc[k][0])
print(
    "reading row group",
    i,
    "rows",
    rg[i].num_rows,
    "projected compressed %.1f MB" % (pc[i][0] / 1e6),
)
if pc[i][0] > 64 * 1024 * 1024:
    print("SKIP: smallest projected row group above the 64 MB per-range cap")
else:
    b0 = f.bytes
    r0 = f.requests
    t0 = time.perf_counter()
    nrows = 0
    chars = 0
    first = None
    for batch in pf.iter_batches(batch_size=1000, row_groups=[i], columns=want):
        nrows += batch.num_rows
        if first is None:
            first = (time.perf_counter() - t0) * 1000
        chars += sum(len(x) for x in batch.column("text").to_pylist())
    print(
        "row group read: %d rows, %d text chars, first batch after %.0f ms, total %.0f ms, requests %d, bytes %.1f MB"
        % (
            nrows,
            chars,
            first,
            (time.perf_counter() - t0) * 1000,
            f.requests - r0,
            (f.bytes - b0) / 1e6,
        )
    )
    print("largest single range request: %.1f MB" % (max(l for _, l, _ in f.log) / 1e6))
    print("rss now MB %.0f ; PEAK RSS MB %.0f" % (rss_mb(), peak_mb()))
print("total transferred this run MB %.1f" % (f.bytes / 1e6))
