import os
import json, random, statistics, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget

V = "https://datasets-server.huggingface.co"
DS, CFG, SPLIT = "HuggingFaceFW/fineweb-2", "ben_Beng", "train"
size = hubget.jget(f"{V}/size?dataset={DS}&config={CFG}")
print(
    "size status",
    size["status"],
    json.dumps(size["json"]["size"]["config"] if size["json"] else None)[:300],
)
n = [s for s in size["json"]["size"]["splits"] if s["split"] == SPLIT][0]["num_rows"]
print("train rows", n)
rng = random.Random(20261218)
ms, sizes, codes, errs, ok_ms, ok_sizes = [], [], {}, [], [], []
for i in range(60):
    off = rng.randrange(0, n - 100)
    r = hubget.get(
        f"{V}/rows?dataset={DS}&config={CFG}&split={SPLIT}&offset={off}&length=100",
        max_bytes=16 * 1024 * 1024,
    )
    codes[r["status"]] = codes.get(r["status"], 0) + 1
    ms.append(r["ms"])
    sizes.append(len(r["body"]))
    if r["status"] == 200:
        ok_ms.append(r["ms"])
        ok_sizes.append(len(r["body"]))
    if r["status"] != 200:
        errs.append((off, r["status"], r["body"][:200]))
    if i == 0:
        print(
            "first headers",
            {
                k: v
                for k, v in r["headers"].items()
                if k
                in (
                    "content-type",
                    "cache-control",
                    "x-request-id",
                    "server",
                    "age",
                    "via",
                    "x-cache",
                    "ratelimit",
                    "ratelimit-policy",
                    "retry-after",
                )
            },
        )
    time.sleep(float(__import__("os").environ.get("PAUSE", "0.5")))
ms.sort()
print("codes", codes)
print(
    "ms p50 %.0f p95 %.0f min %.0f max %.0f mean %.0f"
    % (
        statistics.median(ms),
        ms[int(0.95 * len(ms)) - 1],
        ms[0],
        ms[-1],
        statistics.mean(ms),
    )
)
print(
    "bytes per call min %d median %d max %d total %d"
    % (min(sizes), statistics.median(sizes), max(sizes), sum(sizes))
)
print("errors", errs[:5])
print("downloaded total bytes", hubget.downloaded())

ok_ms.sort()
print(
    "200-only: n %d  ms p50 %.0f p95 %.0f min %.0f max %.0f"
    % (
        len(ok_ms),
        statistics.median(ok_ms),
        ok_ms[max(0, int(0.95 * len(ok_ms)) - 1)],
        ok_ms[0],
        ok_ms[-1],
    )
)
print(
    "200-only bytes per call: min %d median %d max %d"
    % (min(ok_sizes), statistics.median(ok_sizes), max(ok_sizes))
)
