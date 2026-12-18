import json, os, random, resource, sys, time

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


H = "https://huggingface.co"
which = sys.argv[1]


def open_pq(url, budget):
    final, hosts, hdr = resolve(url)
    size = int(hdr.get("x-linked-size") or hdr.get("content-length"))
    f = RangeFile(final, size, budget=budget)
    t0 = time.perf_counter()
    pf = pq.ParquetFile(f, buffer_size=0)
    return f, pf, size, (time.perf_counter() - t0) * 1000


if which == "many":
    # 20 random row groups of the FineWeb shard, one process: steady-state RSS and rate
    f, pf, size, ms = open_pq(
        f"{H}/datasets/HuggingFaceFW/fineweb/resolve/main/sample/10BT/000_00000.parquet",
        120 * 1024 * 1024,
    )
    md = pf.metadata
    rng = random.Random(7)
    picks = rng.sample(range(md.num_row_groups), 20)
    t0 = time.perf_counter()
    rows = 0
    chars = 0
    per = []
    for i in picks:
        b0 = f.bytes
        t1 = time.perf_counter()
        for batch in pf.iter_batches(
            batch_size=1000, row_groups=[i], columns=["text", "id", "url"]
        ):
            rows += batch.num_rows
            chars += sum(len(x) for x in batch.column("text").to_pylist())
        per.append(((time.perf_counter() - t1) * 1000, (f.bytes - b0) / 1e6))
        time.sleep(0.5)
    ms_list = sorted(p[0] for p in per)
    print(
        "20 random row groups: rows %d, text chars %d, bytes %.1f MB (+ footer %.1f MB), ms per group p50 %.0f p95 %.0f max %.0f, MB per group min %.1f max %.1f"
        % (
            rows,
            chars,
            f.bytes / 1e6,
            4.04,
            ms_list[10],
            ms_list[18],
            ms_list[-1],
            min(p[1] for p in per),
            max(p[1] for p in per),
        )
    )
    print(
        "requests",
        f.requests,
        "RSS now %.0f MB, PEAK %.0f MB, pyarrow pool max %.0f MB"
        % (rss_mb(), peak_mb(), pa.default_memory_pool().max_memory() / 1e6),
    )
    # 8 consecutive row groups materialised as ONE table (8,000 rows): the cost of a bigger chunk
    t = pf.read_row_groups(list(range(100, 108)), columns=["text", "id", "url"])
    print(
        "table of 8 row groups: rows %d, nbytes %.1f MB, RSS %.0f MB, PEAK %.0f MB, pool max %.0f MB"
        % (
            t.num_rows,
            t.nbytes / 1e6,
            rss_mb(),
            peak_mb(),
            pa.default_memory_pool().max_memory() / 1e6,
        )
    )
elif which == "ben":
    for path in ["data/ben_Beng/train/000_00000.parquet"]:
        f, pf, size, ms = open_pq(
            f"{H}/datasets/HuggingFaceFW/fineweb-2/resolve/af9c13333eb981300149d5ca60a8e9d659b276b9/{path}",
            40 * 1024 * 1024,
        )
        md = pf.metadata
        print(
            path,
            "size %.1f MB" % (size / 1e6),
            "footer read %.0f ms, bytes %d, requests %d" % (ms, f.bytes, f.requests),
        )
        print(
            "rows",
            md.num_rows,
            "row groups",
            md.num_row_groups,
            "columns",
            pf.schema_arrow.names,
            "created_by",
            md.created_by,
        )
        rg = [md.row_group(i) for i in range(md.num_row_groups)]
        nr = sorted(g.num_rows for g in rg)
        tb = sorted(g.total_byte_size for g in rg)
        print(
            "rows per group min %d median %d max %d ; uncompressed MB min %.1f median %.1f max %.1f"
            % (
                nr[0],
                nr[len(nr) // 2],
                nr[-1],
                tb[0] / 1e6,
                tb[len(tb) // 2] / 1e6,
                tb[-1] / 1e6,
            )
        )
        comp = lambda g: sum(
            g.column(j).total_compressed_size for j in range(g.num_columns)
        )
        cs = sorted(comp(g) for g in rg)
        print(
            "compressed MB per group min %.1f median %.1f max %.1f"
            % (cs[0] / 1e6, cs[len(cs) // 2] / 1e6, cs[-1] / 1e6)
        )
        i = min(range(len(rg)), key=lambda k: comp(rg[k]))
        if comp(rg[i]) <= 32 * 1024 * 1024:
            b0 = f.bytes
            t0 = time.perf_counter()
            n = 0
            for batch in pf.iter_batches(
                batch_size=1000, row_groups=[i], columns=["text", "id", "url"]
            ):
                n += batch.num_rows
            print(
                "read smallest group %d: rows %d, %.1f MB, %.0f ms, PEAK RSS %.0f MB"
                % (
                    i,
                    n,
                    (f.bytes - b0) / 1e6,
                    (time.perf_counter() - t0) * 1000,
                    peak_mb(),
                )
            )
        else:
            print("smallest group above 32 MB compressed: not read")
