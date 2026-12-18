"""Makes the repository copy of the recorded fixtures: web text cut to 160 characters, lists cut to 20 entries
(the cut length is recorded next to the list as `<key>__trimmed_from`). Usage: trim_for_repo.py <in dir> <out dir>
"""

import json, os, sys


def trim(obj, in_rows=False):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, list) and len(v) > 20:
                out[k] = [trim(x, in_rows or k == "rows") for x in v[:20]]
                out[k + "__trimmed_from"] = len(v)
            else:
                out[k] = trim(v, in_rows or k == "rows")
        return out
    if isinstance(obj, list):
        return [trim(x, in_rows) for x in obj]
    if isinstance(obj, str) and in_rows and len(obj) > 160:
        return obj[:160]
    return obj


src, dst = sys.argv[1:3]
os.makedirs(dst, exist_ok=True)
for name in sorted(os.listdir(src)):
    if not name.endswith(".json"):
        continue
    d = json.load(open(os.path.join(src, name), encoding="utf-8"))
    body = d.get("body")
    if isinstance(body, list) and len(body) > 20:
        d["body"] = body[:20]
        d["body_trimmed_from"] = len(body)
    else:
        d["body"] = trim(body)
    with open(os.path.join(dst, name), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
