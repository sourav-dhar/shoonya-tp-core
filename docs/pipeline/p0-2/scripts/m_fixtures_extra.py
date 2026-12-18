import json, os, re, sys, time, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget
from record import rec, OUT, slug

H = "https://huggingface.co"
V = "https://datasets-server.huggingface.co"
FW2 = "HuggingFaceFW/fineweb-2"
SHA = "af9c13333eb981300149d5ca60a8e9d659b276b9"


def save(name, status, headers, body):
    with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
        json.dump(
            {"status": status, "headers": headers, "body": body},
            f,
            ensure_ascii=False,
            indent=1,
        )
    print("saved", name, status, flush=True)


def redact(h):
    h = dict(h)
    if "location" in h:
        u = urllib.parse.urlsplit(h["location"])
        base = f"{u.scheme}://{u.netloc}{u.path}" if u.netloc else u.path
        h["location"] = (
            f"{base}?<query redacted: signed address>" if u.query else h["location"]
        )
    return h


# 1. resolve responses, headers only
for label, url in [
    (
        "trp_Latn_train",
        f"{H}/datasets/{FW2}/resolve/{SHA}/data/trp_Latn/train/000_00000.parquet",
    ),
    ("README", f"{H}/datasets/{FW2}/resolve/{SHA}/README.md"),
    (
        "gated_the-stack_data_file",
        f"{H}/datasets/bigcode/the-stack/resolve/main/data/abap/train-00000-of-00001.parquet",
    ),
]:
    r = hubget.get(url, method="HEAD")
    h = {
        k: v
        for k, v in r["headers"].items()
        if k in hubget.KEEP_HEADERS or k in ("x-error-code", "x-error-message")
    }
    save(f"resolve_head__{slug(label)}__.json", r["status"], redact(h), None)
    time.sleep(0.7)
# 2. a 200 /filter answer
where = urllib.parse.quote('"language_score">0.99')
for i in range(8):
    r = rec(
        "filter",
        FW2,
        "trp_Latn_language_score_gt_0.99_ok",
        f"{V}/filter?dataset={FW2}&config=trp_Latn&split=train&where={where}&offset=0&length=100",
    )
    print("filter try", i + 1, r["status"], flush=True)
    if r["status"] == 200:
        break
    time.sleep(25)
# 3. a 429 from the viewer
import random

rng = random.Random(5)
for i in range(80):
    off = rng.randrange(0, 15000000)
    r = hubget.get(
        f"{V}/rows?dataset={FW2}&config=ben_Beng&split=train&offset={off}&length=100",
        max_bytes=1 << 20,
    )
    if r["status"] == 429:
        save(
            "rows__HuggingFaceFW_fineweb-2__ben_Beng_429.json",
            429,
            hubget.kept(r["headers"]),
            r["body"][:300].decode("utf-8", "replace"),
        )
        break
    time.sleep(0.2)
print("downloaded", hubget.downloaded())
