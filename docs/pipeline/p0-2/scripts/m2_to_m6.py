import json, os, sys, time, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget
from record import rec

V = "https://datasets-server.huggingface.co"
H = "https://huggingface.co"
q = urllib.parse.quote
P = lambda *a: print(*a, flush=True)


def pause():
    time.sleep(1.0)


FW2 = "HuggingFaceFW/fineweb-2"

# ---- M2 revision behaviour ----
P("== M2 revision behaviour")
info = rec("hub_api_dataset", FW2, "main", f"{H}/api/datasets/{FW2}")
pause()
sha1 = info["json"]["sha"]
P("hub sha before:", sha1, "lastModified", info["json"].get("lastModified"))
rows_a = rec(
    "rows",
    FW2,
    "trp_Latn_train_0_5",
    f"{V}/rows?dataset={FW2}&config=trp_Latn&split=train&offset=0&length=5",
)
pause()
P(
    "rows status",
    rows_a["status"],
    "top-level keys",
    list((rows_a["json"] or {}).keys()),
)
P(
    "rows headers (all)",
    {k: v for k, v in rows_a["headers"].items() if k not in ("content-length",)},
)
ids_a = [r["row"].get("id") for r in rows_a["json"]["rows"]]
rows_b = rec(
    "rows",
    FW2,
    "trp_Latn_train_0_5_again",
    f"{V}/rows?dataset={FW2}&config=trp_Latn&split=train&offset=0&length=5",
    save=False,
)
pause()
ids_b = [r["row"].get("id") for r in rows_b["json"]["rows"]]
sha2 = hubget.jget(f"{H}/api/datasets/{FW2}")["json"]["sha"]
pause()
P("ids same twice:", ids_a == ids_b, "hub sha unchanged:", sha1 == sha2)
commits = hubget.jget(f"{H}/api/datasets/{FW2}/commits/main")
pause()
shas = [c["id"] for c in (commits["json"] or [])[:5]]
P("recent commits:", shas, "count returned", len(commits["json"] or []))
for label, rev in [
    ("current sha", sha1),
    ("older sha", shas[-1] if shas else None),
    ("refs/convert/parquet", "refs%2Fconvert%2Fparquet"),
    ("main", "main"),
]:
    if not rev:
        continue
    r = rec(
        "rows_revision",
        FW2,
        f"trp_Latn_{label}",
        f"{V}/rows?dataset={FW2}&config=trp_Latn&split=train&offset=0&length=2&revision={rev}",
        save=(label == "older sha"),
    )
    P(
        f"  rows?revision={label}: status {r['status']} ok-body-keys {list((r['json'] or {}).keys())[:6]} first id {[x['row'].get('id') for x in (r['json'] or {}).get('rows', [])][:1]} err {(r['json'] or {}).get('error')}"
    )
    pause()
# the other three endpoints with a revision param
for ep in ("splits", "info", "size"):
    r = rec(
        ep + "_revision",
        FW2,
        "trp_Latn_older",
        f"{V}/{ep}?dataset={FW2}&config=trp_Latn&revision={shas[-1] if shas else sha1}",
        save=False,
    )
    P(f"  {ep}?revision=<older>: status {r['status']} {str(r['json'])[:160]}")
    pause()
# the viewer's /parquet lists which revision it converted
r = rec("parquet", FW2, "trp_Latn", f"{V}/parquet?dataset={FW2}&config=trp_Latn")
pause()
P(
    "/parquet status",
    r["status"],
    "keys",
    list((r["json"] or {}).keys()),
    "files",
    [
        (f["split"], f["filename"], f["size"])
        for f in (r["json"] or {}).get("parquet_files", [])
    ][:4],
    "partial",
    (r["json"] or {}).get("partial"),
)
P(
    "/parquet url sample:",
    ((r["json"] or {}).get("parquet_files") or [{}])[0].get("url"),
)

# ---- M3 first-rows / info / size / is-valid ----
P("== M3 first-rows, info, size, is-valid")
for ds, cfg, split in [(FW2, "trp_Latn", "train")]:
    for ep, extra in [
        ("first-rows", f"&config={cfg}&split={split}"),
        ("info", f"&config={cfg}"),
        ("size", f"&config={cfg}"),
        ("is-valid", ""),
        ("splits", ""),
    ]:
        r = rec(ep, ds, f"{cfg}", f"{V}/{ep}?dataset={ds}{extra}")
        body = json.dumps(r["json"])[:260] if r["json"] else str(r["body"][:200])
        P(f"  {ep} {ds}/{cfg}: {r['status']} {r['ms']:.0f} ms  {r['fixture']}  {body}")
        pause()
# a small csv/jsonl open licence dataset
cands = ["fka/awesome-chatgpt-prompts", "fka/prompts.chat"]
small = None
for c in cands:
    r = hubget.jget(f"{H}/api/datasets/{c}")
    pause()
    if r["status"] == 200:
        small = c
        card = r["json"]
        break
P(
    "small dataset:",
    small,
    "license tags:",
    [
        t
        for t in (card.get("tags") or [])
        if t.startswith("license") or t.startswith("format")
    ],
    "gated",
    card.get("gated"),
    "sha",
    card.get("sha"),
    "files",
    [s["rfilename"] for s in card.get("siblings", [])][:6],
)
for ep, extra in [
    ("splits", ""),
    ("first-rows", None),
    ("info", None),
    ("size", None),
    ("is-valid", ""),
]:
    base = f"{V}/{ep}?dataset={small}"
    if extra is None:
        sp = hubget.jget(f"{V}/splits?dataset={small}")["json"]["splits"][0]
        pause()
        base += f"&config={sp['config']}" + (
            "&split=" + sp["split"] if ep == "first-rows" else ""
        )
    r = rec(ep, small, "default", base)
    P(
        f"  {ep} {small}: {r['status']} {r['ms']:.0f} ms {r['fixture']} {json.dumps(r['json'])[:240] if r['json'] else str(r['body'][:150])}"
    )
    pause()

# ---- M4 /filter ----
P("== M4 /filter")
where = q('"language_score">0.99')
for cfg in ("trp_Latn", "ben_Beng"):
    for attempt in range(1, 4):
        r = rec(
            "filter",
            FW2,
            f"{cfg}_language_score_gt_0.99_a{attempt}",
            f"{V}/filter?dataset={FW2}&config={cfg}&split=train&where={where}&offset=0&length=100",
            save=(attempt == 1 or r_ok(attempt) if False else True),
        )
        j = r["json"] or {}
        P(
            f"  filter {cfg} attempt {attempt}: {r['status']} {r['ms']:.0f} ms keys {list(j.keys())[:7]} num_rows_total {j.get('num_rows_total')} partial {j.get('partial')} rows {len(j.get('rows', []))} err {str(j.get('error'))[:100]}"
        )
        if r["status"] == 200 and "rows" in j:
            break
        time.sleep(8)
    # truncated cells?
    if j.get("rows"):
        r0 = j["rows"][0]
        P(
            "   truncated cells:",
            r0.get("truncated_cells"),
            "text len",
            len(r0["row"].get("text", "")),
        )

# ---- M5 gated without token ----
P("== M5 gated dataset without token")
for g in ("bigcode/the-stack", "ILSVRC/imagenet-1k"):
    a = rec("hub_api_dataset", g, "no_token", f"{H}/api/datasets/{g}")
    pause()
    P(
        f"  {g} /api/datasets: {a['status']} gated={ (a['json'] or {}).get('gated') } private={(a['json'] or {}).get('private')} sha={(a['json'] or {}).get('sha')} siblings={len((a['json'] or {}).get('siblings', []))} err={str(a['body'][:150]) if not a['json'] else ''}"
    )
    s = rec("splits", g, "no_token", f"{V}/splits?dataset={g}")
    pause()
    P(f"  {g} /splits: {s['status']} {json.dumps(s['json'])[:240]}")
    cfgs = ((s["json"] or {}).get("splits") or [{}])[0]
    rr = rec(
        "rows",
        g,
        "no_token",
        f"{V}/rows?dataset={g}&config={cfgs.get('config', 'default')}&split={cfgs.get('split', 'train')}&offset=0&length=2",
    )
    pause()
    P(f"  {g} /rows: {rr['status']} {json.dumps(rr['json'])[:240]}")
    t = rec("tree", g, "no_token", f"{H}/api/datasets/{g}/tree/main")
    pause()
    P(
        f"  {g} /tree: {t['status']} {json.dumps(t['json'])[:200] if t['json'] else t['body'][:100]}"
    )
    f = hubget.get(f"{H}/datasets/{g}/resolve/main/README.md", method="HEAD")
    pause()
    P(f"  {g} resolve README HEAD: {f['status']} {hubget.kept(f['headers'])}")
P("downloaded so far:", hubget.downloaded())
