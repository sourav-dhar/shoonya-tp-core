import json, os, sys, time, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget
from record import rec

V = "https://datasets-server.huggingface.co"
FW2 = "HuggingFaceFW/fineweb-2"
where = urllib.parse.quote('"language_score">0.99')


def one(cfg, tag, save):
    r = rec(
        "filter",
        FW2,
        f"{cfg}_language_score_gt_0.99_{tag}",
        f"{V}/filter?dataset={FW2}&config={cfg}&split=train&where={where}&offset=0&length=100",
        save=save,
    )
    j = r["json"] or {}
    print(
        f"{time.strftime('%H:%M:%S')} {cfg} {tag}: {r['status']} {r['ms']:.0f} ms keys {list(j.keys())[:6]} num_rows_total {j.get('num_rows_total')} partial {j.get('partial')} rows {len(j.get('rows', []))} err {str(j.get('error'))[:80]}",
        flush=True,
    )
    return r


t0 = time.time()
ok = None
for i in range(1, 9):
    r = one("trp_Latn", f"retry{i}", save=False)
    if r["status"] == 200:
        ok = r
        break
    time.sleep(30)
if ok:
    j = ok["json"]
    r = one("trp_Latn", "ok", save=True)
    print(
        "  trp_Latn truncated_cells in first row:",
        j["rows"][0].get("truncated_cells") if j.get("rows") else None,
        "text length",
        len(j["rows"][0]["row"]["text"]) if j.get("rows") else None,
    )
    # an equals filter on a string column and an OR query, to see where-clause support
    for label, w in [
        ("language_script", "\"language_script\"='Latn'"),
        ("minhash", '"minhash_cluster_size">1'),
    ]:
        rr = rec(
            "filter",
            FW2,
            f"trp_Latn_{label}",
            f"{V}/filter?dataset={FW2}&config=trp_Latn&split=train&where={urllib.parse.quote(w)}&offset=0&length=5",
            save=False,
        )
        print(
            "  where",
            w,
            "->",
            rr["status"],
            (rr["json"] or {}).get("num_rows_total"),
            str((rr["json"] or {}).get("error"))[:100],
            flush=True,
        )
print("ben_Beng after the wait:")
one("ben_Beng", "late", save=True)
print("elapsed s", round(time.time() - t0))
