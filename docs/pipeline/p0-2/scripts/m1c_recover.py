"""DELIBERATELY TRIPS the dataset viewer's rate limit (bursts until the first HTTP 429, then polls). Do not re-run casually:
it is the measurement of where the limit is (card P0-2), and repeating it only loads a public service.
"""

import os
import random, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget

V = "https://datasets-server.huggingface.co"
DS, CFG, SPLIT, N = "HuggingFaceFW/fineweb-2", "ben_Beng", "train", 15185742
rng = random.Random(99)


def call(length=100):
    off = rng.randrange(0, N - length)
    return hubget.get(
        f"{V}/rows?dataset={DS}&config={CFG}&split={SPLIT}&offset={off}&length={length}",
        max_bytes=4 << 20,
    )


print("cool-down 120 s", flush=True)
time.sleep(120)
t0 = time.time()
first429 = None
n = 0
while time.time() - t0 < 240:
    r = call()
    n += 1
    if r["status"] == 429:
        first429 = (n, round(time.time() - t0))
        break
    time.sleep(0.2)
print(
    "burst with 0.2 s pause (each call ~0.8-1.3 s): calls before first 429:",
    n - 1 if first429 else n,
    "at second",
    first429[1] if first429 else None,
    flush=True,
)
if first429:
    t1 = time.time()
    calls429 = 1
    while time.time() - t1 < 300:
        time.sleep(5)
        r = call(length=1)
        if r["status"] == 200:
            print(
                "recovered after %.0f s (%d polls at 5 s)"
                % (time.time() - t1, calls429),
                flush=True,
            )
            break
        calls429 += 1
    else:
        print("still 429 after 300 s", flush=True)
print("downloaded", hubget.downloaded())
