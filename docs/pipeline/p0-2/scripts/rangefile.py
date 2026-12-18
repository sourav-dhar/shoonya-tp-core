"""A read-only file object over HTTP range requests that counts the bytes it transfers (stdlib only).
Refuses a single range above 64 MB and a total above the budget. The signed CDN address is never printed.
"""

import io, urllib.request, urllib.error, time, urllib.parse

UA = "hub-spike/0.1 (+anonymous measurement)"
RANGE_CAP = 64 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_op = urllib.request.build_opener(_NoRedirect)


def resolve(url):
    """Follows the Hub's redirect by hand; returns (final_url, [hosts seen])."""
    hosts = [urllib.parse.urlsplit(url).hostname]
    first = {}
    for _ in range(3):
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        try:
            r = _op.open(req, timeout=60)
            final = {k.lower(): v for k, v in r.headers.items()}
            return (
                url,
                hosts,
                {
                    **final,
                    **{
                        k: v
                        for k, v in first.items()
                        if k in ("x-linked-size", "x-repo-commit")
                    },
                },
            )
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                url = urllib.parse.urljoin(url, e.headers["Location"])
                hosts.append(urllib.parse.urlsplit(url).hostname)
                if not first:
                    first = {k.lower(): v for k, v in e.headers.items()}
                continue
            raise
    return url, hosts, {}


class RangeFile(io.RawIOBase):
    def __init__(self, url, size, budget=250 * 1024 * 1024):
        self.url, self._size, self.pos, self.budget = url, size, 0, budget
        self.requests = 0
        self.bytes = 0
        self.log = []  # (start, length, ms)

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        self.pos = (
            off if whence == 0 else self.pos + off if whence == 1 else self._size + off
        )
        return self.pos

    def size(self):
        return self._size

    def read(self, n=-1):
        if n is None or n < 0:
            n = self._size - self.pos
        n = min(n, self._size - self.pos)
        if n <= 0:
            return b""
        if n > RANGE_CAP:
            raise RuntimeError(f"refusing a range of {n} bytes (cap 64 MB)")
        if self.bytes + n > self.budget:
            raise RuntimeError("byte budget exhausted")
        t0 = time.perf_counter()
        req = urllib.request.Request(
            self.url,
            headers={"User-Agent": UA, "Range": f"bytes={self.pos}-{self.pos + n - 1}"},
        )
        r = _op.open(req, timeout=120)
        data = r.read()
        self.log.append((self.pos, len(data), round((time.perf_counter() - t0) * 1000)))
        self.requests += 1
        self.bytes += len(data)
        self.pos += len(data)
        return data

    def readinto(self, b):
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)
