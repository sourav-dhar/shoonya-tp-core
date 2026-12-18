"""Records a trimmed copy of a public Hub/viewer response in the fixture format of card P0-2."""

import json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hubget

OUT = os.environ.get("FIXTURE_DIR", "/tmp/fixtures")
os.makedirs(OUT, exist_ok=True)


def _trim(obj):
    """rows -> 5, strings -> 2000 characters (recursively)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "rows" and isinstance(v, list):
                out[k] = [_trim(x) for x in v[:5]]
            else:
                out[k] = _trim(v)
        return out
    if isinstance(obj, list):
        return [_trim(x) for x in obj]
    if isinstance(obj, str) and len(obj) > 2000:
        return obj[:2000]
    return obj


def slug(s):
    return re.sub(r"[^A-Za-z0-9._=-]+", "_", s)[:150]


def rec(
    endpoint,
    dataset,
    params,
    url,
    headers=None,
    max_bytes=8 * 1024 * 1024,
    method="GET",
    save=True,
):
    r = hubget.get(url, headers=headers, max_bytes=max_bytes, method=method)
    body = r["body"]
    try:
        parsed = json.loads(body.decode("utf-8"))
        body_out = _trim(parsed)
    except Exception:
        parsed = None
        body_out = body[:400].decode("utf-8", "replace")
    r["json"] = parsed
    if save:
        name = f"{slug(endpoint)}__{slug(dataset)}__{slug(params)}.json"
        with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "status": r["status"],
                    "headers": hubget.kept(r["headers"]),
                    "body": body_out,
                },
                f,
                ensure_ascii=False,
                indent=1,
            )
        r["fixture"] = name
    return r
