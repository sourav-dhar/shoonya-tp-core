import json, os, sys, time, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget
from record import rec

H = "https://huggingface.co"
V = "https://datasets-server.huggingface.co"
P = lambda *a: print(*a, flush=True)
FW2 = "HuggingFaceFW/fineweb-2"
SHA = "af9c13333eb981300149d5ca60a8e9d659b276b9"


def pause():
    time.sleep(0.7)


P("== M2b: is the viewer's revision parameter honoured? (a sha that does not exist)")
for rev in ("0000000000000000000000000000000000000000", "no-such-branch"):
    r = hubget.get(
        f"{V}/rows?dataset={FW2}&config=trp_Latn&split=train&offset=0&length=1&revision={rev}",
        max_bytes=1 << 20,
    )
    pause()
    P(
        f"  revision={rev}: {r['status']} x-revision={r['headers'].get('x-revision')} body={r['body'][:120]!r}"
    )
r = hubget.get(
    f"{V}/rows?dataset={FW2}&config=trp_Latn&split=train&offset=0&length=1",
    max_bytes=1 << 20,
)
P("  no revision param: x-revision", r["headers"].get("x-revision"))
pause()
for ep in ("splits", "info", "size", "first-rows", "is-valid", "parquet"):
    extra = (
        "&config=trp_Latn&split=train"
        if ep == "first-rows"
        else "&config=trp_Latn" if ep in ("info", "size", "parquet") else ""
    )
    r = hubget.get(f"{V}/{ep}?dataset={FW2}{extra}", max_bytes=1 << 20)
    P(f"  x-revision on /{ep}: {r['headers'].get('x-revision')}")
    pause()

P("== M6 tree listing")


def tree(label, path, recursive=True, limit=None, maxpages=6):
    url = f"{H}/api/datasets/{FW2}/tree/{SHA}/{path}" + (
        "?recursive=true" if recursive else ""
    )
    if limit:
        url += ("&" if "?" in url else "?") + f"limit={limit}"
    pages = 0
    entries = []
    first = None
    while url and pages < maxpages:
        r = rec("tree", FW2, f"{label}_p{pages}", url, save=(pages == 0))
        pause()
        if pages == 0:
            first = r
        j = r["json"] or []
        entries += j
        link = r["headers"].get("link")
        pages += 1
        url = None
        if link and 'rel="next"' in link:
            url = link.split(">")[0].lstrip("<")
        P(
            f"   page {pages}: status {r['status']} {len(j)} entries, link header: {link[:90] + '...' if link else None}"
        )
    sizes = [e.get("size", 0) for e in entries if e["type"] == "file"]
    P(
        f"  {label}: {len(entries)} entries in {pages} page(s); files {len(sizes)}; total {sum(sizes)/1e6:.1f} MB"
    )
    if entries:
        e0 = next((e for e in entries if e["type"] == "file"), entries[0])
        P(
            "   entry fields:",
            sorted(e0.keys()),
            "| lfs:",
            e0.get("lfs"),
            "| xetHash:",
            e0.get("xetHash"),
        )
    return entries


tree("data_trp_Latn_recursive", "data/trp_Latn")
tree("data_ben_Beng_recursive", "data/ben_Beng")
big = tree("data_recursive_top", "data", maxpages=3)
tree("data_top_not_recursive", "data", recursive=False, maxpages=2)

P("== M10 redirect hosts of /resolve/")
targets = [
    (
        "fineweb-2 trp_Latn train",
        f"{H}/datasets/{FW2}/resolve/{SHA}/data/trp_Latn/train/000_00000.parquet",
    ),
    (
        "fineweb sample shard (main)",
        f"{H}/datasets/HuggingFaceFW/fineweb/resolve/main/sample/10BT/000_00000.parquet",
    ),
    ("fka/prompts.chat csv", f"{H}/datasets/fka/prompts.chat/resolve/main/prompts.csv"),
    (
        "viewer parquet conversion",
        f"{H}/datasets/{FW2}/resolve/refs%2Fconvert%2Fparquet/trp_Latn/train/0000.parquet",
    ),
    ("README (small non-LFS)", f"{H}/datasets/{FW2}/resolve/{SHA}/README.md"),
    (
        "gated data file, no token",
        f"{H}/datasets/bigcode/the-stack/resolve/main/data/abap/train-00000-of-00001.parquet",
    ),
    (
        "gated imagenet file, no token",
        f"{H}/datasets/ILSVRC/imagenet-1k/resolve/main/data/val_images.tar.gz",
    ),
]
hosts = set()
for label, url in targets:
    cur = url
    chain = []
    for _ in range(4):
        r = hubget.get(cur, method="HEAD")
        pause()
        host = urllib.parse.urlsplit(cur).hostname
        chain.append((host, r["status"]))
        loc = r["headers"].get("location")
        if r["status"] in (301, 302, 307, 308) and loc:
            cur = urllib.parse.urljoin(cur, loc)
            hosts.add(urllib.parse.urlsplit(cur).hostname)
            continue
        extra = {
            k: v
            for k, v in r["headers"].items()
            if k
            in (
                "x-linked-size",
                "x-repo-commit",
                "content-length",
                "content-type",
                "ratelimit",
                "ratelimit-policy",
                "x-error-code",
                "x-error-message",
            )
        }
        break
    P(f"  {label}: {chain}  {extra}")
P("distinct redirect target hosts:", sorted(hosts))
P("downloaded", hubget.downloaded())
