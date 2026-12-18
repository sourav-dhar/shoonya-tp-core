"""DELIBERATELY TRIPS the dataset viewer's rate limit (bursts until the first HTTP 429, then polls). Do not re-run casually:
it is the measurement of where the limit is (card P0-2), and repeating it only loads a public service.
"""

import os
import json, random, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget

V = "https://datasets-server.huggingface.co"
DS, CFG, SPLIT, N = "HuggingFaceFW/fineweb-2", "ben_Beng", "train", 15185742


def run(label, pause, calls, seed):
    rng = random.Random(seed)
    log = []
    first429 = None
    for i in range(calls):
        off = rng.randrange(0, N - 100)
        r = hubget.get(
            f"{V}/rows?dataset={DS}&config={CFG}&split={SPLIT}&offset={off}&length=100",
            max_bytes=4 * 1024 * 1024,
        )
        log.append(r["status"])
        if r["status"] == 429 and first429 is None:
            first429 = (
                i,
                hubget.kept(r["headers"]),
                {
                    k: v
                    for k, v in r["headers"].items()
                    if k
                    in (
                        "retry-after",
                        "x-cache",
                        "cache-control",
                        "server",
                        "content-type",
                        "via",
                    )
                },
                r["body"][:80],
            )
        time.sleep(pause)
    print(
        label,
        "pause",
        pause,
        "statuses:",
        "".join("." if s == 200 else "X" for s in log),
        "ok",
        log.count(200),
        "429",
        log.count(429),
        "other",
        [s for s in log if s not in (200, 429)],
    )
    print("   first 429:", first429)


print("cool-down 90 s first")
time.sleep(90)
run("A", 0.5, 40, 1)
print("cool-down 90 s")
time.sleep(90)
run("B", 2.0, 30, 2)
print("cool-down 120 s")
time.sleep(120)
run("C", 4.0, 20, 3)
print("downloaded", hubget.downloaded())
