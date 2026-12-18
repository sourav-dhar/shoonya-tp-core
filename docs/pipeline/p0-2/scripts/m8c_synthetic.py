# Offline worst-case: a synthetic Parquet file with ONE big row group (no network, nothing downloaded).
import os, random, resource, sys, time
import pyarrow as pa, pyarrow.parquet as pq


def rss_mb():
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS"):
            return int(line.split()[1]) / 1024


def peak_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


mode, mb = sys.argv[1], int(sys.argv[2])
rows = 2000
per = mb * 1024 * 1024 // rows
rng = random.Random(1)
words = [
    "বাংলা",
    "ভাষা",
    "hello",
    "world",
    "Kokborok",
    "a",
    "text",
    "of",
    "the",
    "খবর",
] * 3


def doc():
    s = []
    n = 0
    while n < per:
        w = rng.choice(words)
        s.append(w)
        n += len(w.encode()) + 1
    return " ".join(s)


if mode == "write":
    # write in a separate process so the reader's peak is its own
    docs = [doc() for _ in range(rows)]
    t = pa.table(
        {
            "text": docs,
            "id": [str(i) for i in range(rows)],
            "url": ["https://example.invalid/%d" % i for i in range(rows)],
        }
    )
    pq.write_table(t, f"/o/syn_{mb}.parquet", row_group_size=rows, compression="snappy")
    print(
        "written",
        f"/o/syn_{mb}.parquet",
        os.path.getsize(f"/o/syn_{mb}.parquet") / 1e6,
        "MB compressed; uncompressed text %.0f MB" % (t["text"].nbytes / 1e6),
    )
else:
    pf = pq.ParquetFile(f"/o/syn_{mb}.parquet", buffer_size=0)
    g = pf.metadata.row_group(0)
    print(
        "row group: rows %d, total_byte_size %.0f MB"
        % (g.num_rows, g.total_byte_size / 1e6),
        "rss at start %.0f" % rss_mb(),
    )
    t0 = time.perf_counter()
    n = 0
    if mode == "iter":
        for b in pf.iter_batches(batch_size=1000, columns=["text", "id", "url"]):
            n += b.num_rows
            _ = b.column("text").to_pylist()
    else:
        t = pf.read_row_group(0, columns=["text", "id", "url"])
        n = t.num_rows
        _ = t.column("text").to_pylist()
    print(
        "%s: rows %d in %.0f ms; PEAK RSS %.0f MB"
        % (mode, n, (time.perf_counter() - t0) * 1000, peak_mb())
    )
