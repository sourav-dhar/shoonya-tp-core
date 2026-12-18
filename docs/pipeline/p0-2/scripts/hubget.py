"""Anonymous, budgeted HTTP helper for the P0-2 measurements (stdlib only). No token, generic User-Agent."""

import json
import time
import urllib.error
import urllib.request

UA = "hub-spike/0.1 (+anonymous measurement)"
TOTAL_CAP = 300 * 1024 * 1024
RANGE_CAP = 64 * 1024 * 1024
_downloaded = 0
KEEP_HEADERS = (
    "content-type",
    "location",
    "x-repo-commit",
    "x-linked-size",
    "ratelimit",
    "ratelimit-policy",
    "link",
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def downloaded():
    return _downloaded


def get(url, headers=None, max_bytes=8 * 1024 * 1024, method="GET"):
    """Returns dict(status, headers(all, lower-cased), body(bytes), ms). Never follows redirects.
    Stops reading at max_bytes (the connection is then closed)."""
    global _downloaded
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, **(headers or {})}, method=method
    )
    rng = (headers or {}).get("Range", "")
    if rng.startswith("bytes="):
        a, _, b = rng[6:].partition("-")
        if a.isdigit() and b.isdigit() and int(b) - int(a) + 1 > RANGE_CAP:
            raise RuntimeError("refusing a range above 64 MB: " + rng)
    t0 = time.perf_counter()
    try:
        resp = _opener.open(req, timeout=60)
        status = resp.status
    except urllib.error.HTTPError as e:
        resp, status = e, e.code
    body = b"" if method == "HEAD" else resp.read(max_bytes + 1)
    ms = (time.perf_counter() - t0) * 1000
    truncated = len(body) > max_bytes
    body = body[:max_bytes]
    _downloaded += len(body)
    if _downloaded > TOTAL_CAP:
        raise RuntimeError("total download cap reached")
    hdrs = {k.lower(): v for k, v in resp.headers.items()}
    return {
        "status": status,
        "headers": hdrs,
        "body": body,
        "ms": ms,
        "truncated": truncated,
    }


def jget(url, **kw):
    r = get(url, **kw)
    try:
        r["json"] = json.loads(r["body"].decode("utf-8"))
    except Exception:
        r["json"] = None
    return r


def kept(headers):
    return {k: v for k, v in headers.items() if k in KEEP_HEADERS}
