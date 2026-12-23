"""The egress guard: every HTTP request of hub-io goes through `GuardedTransport`.

A request is sent only over https on port 443 to huggingface.co, datasets-server.huggingface.co or a subdomain of
.huggingface.co / .hf.co, only when the name resolves to public addresses, and credentials only go to the two Hub
hosts. Every request has timeouts and a deadline, asks for an uncompressed body and reads at most a capped number of
bytes. Redirects are checked hop by hop. It covers our own `HubHttp` and huggingface_hub (`install_guard`).

The name is resolved here and again by the socket layer. A DNS answer that changes between the two cannot do harm
without a certificate for the allowed name: TLS verification stays on.

The one exception is the upload of a push (`uploads()`): while it is open, a `PUT` (never another method) may also
go to the storage the Hub's large file protocol hands out on Amazon S3, without any credential header. Everything else
that is not a `GET` or a `HEAD` goes to the two Hub hosts only.

Neither query strings (signed CDN addresses) nor header values (the token) are put into an exception of this module;
`hubio.redact` removes them from log lines and from the errors of the Hub library (`hub_errors`).
"""

import ipaddress
import logging
import re
import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import quote, urlencode

import httpx2
from celery.exceptions import SoftTimeLimitExceeded
from huggingface_hub import set_async_client_factory, set_client_factory

from hubio.redact import redact

HUB = "https://huggingface.co"
VIEWER = "https://datasets-server.huggingface.co"

TOKEN_HOSTS = frozenset({"huggingface.co", "datasets-server.huggingface.co"})
SUBDOMAINS = (".huggingface.co", ".hf.co")
#: where the Hub tells an LFS client to PUT a file: the two of https://huggingface.co/.well-known/meta.json
#: (lfsDomains) and the transfer-accelerated names of the US bucket. Exact names, no subdomains
UPLOAD_HOSTS = frozenset({
    "s3.us-east-1.amazonaws.com",
    "s3.eu-west-3.amazonaws.com",
    "hf-hub-lfs-us-east-1.s3-accelerate.amazonaws.com",
    "hf-hub-lfs-us-east-1.s3.us-east-1.amazonaws.com",
})
CREDENTIAL_HEADERS = ("authorization", "cookie", "proxy-authorization")
# printable ASCII, no space at either end; an HTTP library quotes a header it refuses in its error message
CLEAN_HEADER = re.compile(rb"[!-~](?:[ -~]*[!-~])?")
CLEAN_TOKEN = re.compile(r"[!-~]+")
HOST_NAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
NAT64 = ipaddress.ip_network("64:ff9b::/96")

MAX_REDIRECTS = 3
MAX_ATTEMPTS = 5
MAX_WAIT_SECONDS = 300
TIMEOUT = httpx2.Timeout(60.0, connect=10.0)
# from the first byte sent to the last byte read, redirects and retries of one call included: a body that trickles
# never trips the read timeout
REQUEST_DEADLINE_SECONDS = 600
# one upload: a shard is at most 256 MB
UPLOAD_DEADLINE_SECONDS = 30 * 60
# for the calls of huggingface_hub; a HubHttp caller states its own cap
LIBRARY_MAX_BYTES = 64 * 1024**2
MAX_ERROR_LENGTH = 500

logger = logging.getLogger(__name__)

# their INFO and DEBUG lines carry whole URLs and headers
for _name in ("httpx2", "httpcore2", "huggingface_hub"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class EgressError(Exception):
    """A request that was not completed. The message never holds a query string or a header value."""


class EgressRefused(EgressError):
    """The guard did not let a request out."""


class ResponseTooLarge(EgressError):
    pass


class TooManyRedirects(EgressError):
    pass


class DeadlineExceeded(EgressError):
    pass


class RequestFailed(EgressError):
    """A network or address failure. `kind` is the name of the original exception; its message is not kept."""

    def __init__(self, kind, host):
        super().__init__(f"{kind}: the request to {host!r} failed")
        self.kind = kind


class HubCallError(EgressError):
    """An error of huggingface_hub with addresses and tokens taken out. `status` is the HTTP status, if any."""

    def __init__(self, kind, status, message):
        super().__init__(f"{kind}: {redact(message)}"[:MAX_ERROR_LENGTH])
        self.kind = kind
        self.status = status


@contextmanager
def hub_errors():
    """Every task wraps its calls of huggingface_hub in this: the library's exceptions quote URLs and headers."""
    failure = None
    try:
        yield
    except (EgressError, SoftTimeLimitExceeded):
        raise
    except Exception as error:
        response = getattr(error, "response", None)
        failure = HubCallError(type(error).__name__, getattr(response, "status_code", None), str(error))
    if failure:
        raise failure from None


def clean_token(token):
    """A token as it may be sent: stripped, or None when there is none. Call it where a token is loaded."""
    token = (token or "").strip()
    if token and not CLEAN_TOKEN.fullmatch(token):
        raise EgressRefused("refused: the token holds characters a token cannot have")
    return token or None


def resolve_addresses(host):
    return [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def is_public(address):
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6:
        # an IPv4 address carried inside an IPv6 one (mapped, 6to4, NAT64) is judged as that IPv4 address
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        ip = embedded or ip
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


class Uploads:
    """What happened while `uploads()` was open."""

    #: the host an upload was refused for, if one was
    refused = None


#: the open `uploads()`, or None. Not a context variable: the library may upload from a thread of its own, and the
#: worker runs one job at a time
_uploading = None


@contextmanager
def uploads():
    """While this is open, files may be PUT to `UPLOAD_HOSTS`. Only the push of an export opens it."""
    global _uploading
    before, _uploading = _uploading, Uploads()
    try:
        yield _uploading
    finally:
        _uploading = before


def _is_upload(url, method):
    return _uploading is not None and method == "PUT" and url.host in UPLOAD_HOSTS


def _allowed(url, host, method):
    if method in ("GET", "HEAD"):
        return host in TOKEN_HOSTS or host.endswith(SUBDOMAINS)
    return host in TOKEN_HOSTS or _is_upload(url, method)


def check_url(url, resolve=resolve_addresses, method="GET"):
    """Raise unless `url` (an httpx2.URL) may be requested."""
    host = url.raw_host.decode("ascii", "replace")
    if url.scheme != "https":
        raise EgressRefused(f"refused: only https is allowed (host {host!r})")
    if url.port not in (None, 443):
        raise EgressRefused(f"refused: only port 443 is allowed (host {host!r})")
    if url.userinfo:
        raise EgressRefused(f"refused: a user name in the address (host {host!r})")
    if not HOST_NAME.fullmatch(host) or not _allowed(url, host, method):
        if _uploading is not None and method not in ("GET", "HEAD"):
            # the host alone: the address holds a signature
            _uploading.refused = host
            logger.warning("upload refused: %s to host %r is not allowed", method, host)
        raise EgressRefused(f"refused: host {host!r} is not allowed")
    try:
        addresses = resolve(host)
    except (OSError, ValueError):
        addresses = []
    if not addresses:
        raise httpx2.ConnectError(f"the name {host!r} did not resolve")
    if not all(is_public(address) for address in addresses):
        raise EgressRefused(f"refused: {host!r} resolves to an address that is not public")


class _LimitedStream(httpx2.SyncByteStream):
    """A response body that fails once it is longer than the cap or later than the deadline."""

    def __init__(self, stream, max_bytes, deadline, clock, waited):
        self._waited = waited  # [seconds added to the deadline], or None
        self._stream = stream
        self._max_bytes = max_bytes
        self._deadline = deadline
        self._clock = clock

    def __iter__(self):
        received = 0
        for chunk in self._stream:
            received += len(chunk)
            if received > self._max_bytes:
                raise ResponseTooLarge(f"the response is larger than {self._max_bytes} bytes")
            if self._clock() > self._deadline + (self._waited[0] if self._waited else 0):
                raise DeadlineExceeded("the response took too long")
            yield chunk

    def close(self):
        self._stream.close()


class GuardedTransport(httpx2.BaseTransport):
    """Checks every request (redirect hops included) before handing it to the real transport, and limits what comes
    back. A request may carry `hub_max_bytes` and `hub_deadline` in its extensions (HubHttp does)."""

    def __init__(self, transport=None, resolve=None, max_bytes=None, clock=time.monotonic):
        self._transport = transport or httpx2.HTTPTransport(trust_env=False)
        self._resolve = resolve or resolve_addresses
        self._max_bytes = max_bytes
        self._clock = clock

    def handle_request(self, request):
        check_url(request.url, self._resolve, request.method)
        if request.url.host not in TOKEN_HOSTS:
            for header in CREDENTIAL_HEADERS:
                request.headers.pop(header, None)
        for name, value in request.headers.raw:
            header = name.decode("ascii", "replace").lower()
            if header in CREDENTIAL_HEADERS and not CLEAN_HEADER.fullmatch(value):
                raise EgressRefused(f"refused: the {header} header is not clean printable ASCII")
        # identity: the cap then counts the bytes that are really received (no decompression bomb)
        request.headers["accept-encoding"] = "identity"
        deadline = self._set_time_limits(request)
        max_bytes = request.extensions.get("hub_max_bytes", self._max_bytes)
        if max_bytes is None:
            max_bytes = LIBRARY_MAX_BYTES

        response = self._transport.handle_request(request)
        try:
            self._check_response(request, response, max_bytes, deadline)
        except EgressError:
            response.close()
            raise
        return httpx2.Response(
            response.status_code,
            headers=response.headers,
            stream=_LimitedStream(
                response.stream, max_bytes, deadline, self._clock, request.extensions.get("hub_waited")
            ),
            extensions=response.extensions,
        )

    def _set_time_limits(self, request):
        """Fill in the timeouts a caller left out (huggingface_hub passes None) and keep them inside the deadline."""
        now = self._clock()
        # kept on the request: the redirect hops that a client builds from it share the one deadline
        limit = UPLOAD_DEADLINE_SECONDS if _is_upload(request.url, request.method) else REQUEST_DEADLINE_SECONDS
        deadline = request.extensions.setdefault("hub_deadline", now + limit)
        remaining = deadline - now
        if remaining <= 0:
            raise DeadlineExceeded("the request took too long")
        chosen = request.extensions.get("timeout") or {}
        request.extensions["timeout"] = {
            name: min(default if chosen.get(name) is None else chosen[name], remaining)
            for name, default in TIMEOUT.as_dict().items()
        }
        return deadline

    def _check_response(self, request, response, max_bytes, deadline):
        if self._clock() > deadline:
            raise DeadlineExceeded("the response took too long")
        if request.method == "HEAD":  # no body; the headers describe the file
            return
        if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            raise EgressError("refused: a compressed body although none was asked for")
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise ResponseTooLarge(f"the response is larger than {max_bytes} bytes")

    def close(self):
        self._transport.close()


def guarded_client(transport=None, resolve=None, follow_redirects=False, max_bytes=None, clock=time.monotonic):
    """An httpx2.Client behind the guard. `trust_env=False`: no proxy or netrc from the environment."""
    return httpx2.Client(
        transport=GuardedTransport(transport, resolve, max_bytes, clock),
        follow_redirects=follow_redirects,
        max_redirects=MAX_REDIRECTS,
        timeout=TIMEOUT,
        trust_env=False,
    )


def _no_async_client():
    raise EgressRefused("refused: hub-io has no guarded asynchronous client")


def install_guard(transport=None, resolve=None, max_bytes=None):
    """Make huggingface_hub send everything through the guard (its client-factory hook)."""
    set_client_factory(lambda: guarded_client(transport, resolve, follow_redirects=True, max_bytes=max_bytes))
    set_async_client_factory(_no_async_client)


def build(base, path_parts, query=None):
    """A URL on one of the two fixed bases, from parts that are percent-encoded one by one."""
    if base not in (HUB, VIEWER):
        raise EgressRefused("refused: unknown base address")
    if any(part in ("", ".", "..") for part in path_parts):
        raise EgressRefused("refused: an empty or dot path segment")
    try:
        url = "/".join([base] + [quote(part, safe="") for part in path_parts])
        if query:
            url += "?" + urlencode(query, quote_via=quote)
    except (TypeError, ValueError):  # UnicodeError is a ValueError: a lone surrogate
        url = None
    if url is None:
        raise EgressRefused("refused: a part of the address cannot be encoded")
    return url


def retry_wait(status, headers, attempt):
    """Seconds to wait before attempt `attempt + 1` (the first attempt is 1).

    The Hub says in `RateLimit: "api";r=0;t=3` how long its window still lasts. The dataset viewer answers 429 with
    an HTML page and no such header and recovers in about a minute (card P0-2), hence the longer steps for 429.
    """
    reset = re.search(r"\bt=(\d+)", headers.get("ratelimit", "")) if status == 429 else None
    if reset:
        wait = int(reset.group(1))
    else:
        wait = (10 if status == 429 else 1) * 2 ** (attempt - 1)
    return min(wait, MAX_WAIT_SECONDS)


@dataclass
class HubResponse:
    status: int
    headers: httpx2.Headers
    content: bytes


@dataclass
class HubStream:
    """A response whose body is read piece by piece. `blocks` raises EgressError only."""

    status: int
    headers: httpx2.Headers
    blocks: object
    waited: list

    def allow(self, seconds):
        """The caller did not read for this long, of its own accord: it does not count against the deadline."""
        self.waited[0] += seconds


#: the pieces a streamed body is read in
STREAM_BLOCK = 64 * 1024


class HubHttp:
    """GET requests of hub-io's own code to the Hub and the dataset viewer."""

    def __init__(self, transport=None, resolve=None, token=None, sleep=time.sleep, clock=time.monotonic):
        self._token = clean_token(token)
        self._client = guarded_client(transport, resolve, clock=clock)
        self._sleep = sleep
        self._clock = clock

    def get(self, base, path_parts, query=None, *, max_bytes):
        """The final response, whatever its status, with a body of at most `max_bytes`.

        Redirects are followed here (at most MAX_REDIRECTS); 429 and 5xx are tried again (MAX_ATTEMPTS in all);
        all of it within one deadline. Every failure is an EgressError.
        """
        url = build(base, path_parts, query)
        failure = None
        try:
            response = self._open(httpx2.URL(url), max_bytes)
            try:
                return HubResponse(response.status_code, response.headers, response.read())
            finally:
                response.close()
        except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as error:
            failure = RequestFailed(type(error).__name__, httpx2.URL(base).host)
        raise failure from None

    @contextmanager
    def stream(self, base, path_parts, *, size, part=None):
        """The final response of a download of a file of `size` bytes, as a `HubStream`: redirects, retries and the
        deadline as in `get`. A file the Hub says is larger (`x-linked-size`) is not asked for, and a body that is
        longer is cut off with ResponseTooLarge.

        With `part`, `(first byte, bytes)`, only that range of the file is asked for, and the body is that long. The
        caller checks that the answer is that range (status 206 and `content-range`)."""
        url, host = build(base, path_parts), httpx2.URL(base).host
        headers, expected = {}, size
        if part:
            first, expected = part
            if not (0 <= first and 0 < expected and first + expected <= size):
                raise EgressRefused("refused: a range outside the file")
            headers = {"range": f"bytes={first}-{first + expected - 1}"}
        response = failure = None
        waited = [0.0]
        try:
            # the floor: the body of a redirect or of an error can be longer than a tiny file
            response = self._open(
                httpx2.URL(url), max(expected, STREAM_BLOCK), file_size=size, waited=waited, extra=headers
            )
        except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as error:
            failure = RequestFailed(type(error).__name__, host)
        if failure:
            raise failure from None
        try:
            yield HubStream(response.status_code, response.headers, self._blocks(response, expected, host), waited)
        finally:
            response.close()

    @staticmethod
    def _blocks(response, size, host):
        received, failure = 0, None
        try:
            for block in response.iter_bytes(STREAM_BLOCK):
                received += len(block)
                if received > size:
                    raise ResponseTooLarge(f"the response is larger than {size} bytes")
                yield block
        except (httpx2.HTTPError, ValueError) as error:
            failure = RequestFailed(type(error).__name__, host)
        if failure:
            raise failure from None
        if received < size:  # a connection that ended early must not pass for the whole file
            raise RequestFailed("ShortBody", host)

    def _open(self, url, max_bytes, file_size=None, waited=None, extra=None):
        """The final response with its body not yet read. The caller closes it."""
        deadline = self._clock() + REQUEST_DEADLINE_SECONDS
        redirects, attempt = 0, 1
        while True:
            headers = {"authorization": f"Bearer {self._token}"} if self._token and url.host in TOKEN_HOSTS else {}
            request = self._client.build_request("GET", url, headers={**headers, **(extra or {})})
            request.extensions.update(hub_max_bytes=max_bytes, hub_deadline=deadline, hub_waited=waited)
            response = self._client.send(request, stream=True)
            keep = False
            try:
                status = response.status_code
                linked = response.headers.get("x-linked-size", "")
                if file_size is not None and linked.isdigit() and int(linked) > file_size:
                    raise ResponseTooLarge(f"the file is larger than {file_size} bytes")
                if response.has_redirect_location:
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        raise TooManyRedirects(f"more than {MAX_REDIRECTS} redirects (host {url.host!r})")
                    url = url.join(response.headers["location"])
                    continue
                if (status == 429 or status >= 500) and attempt < MAX_ATTEMPTS:
                    wait = retry_wait(status, response.headers, attempt)
                    if wait < deadline - self._clock():
                        response.close()  # do not hold the connection while waiting
                        self._sleep(wait)
                        attempt += 1
                        continue
                keep = True
                return response
            finally:
                if not keep:
                    response.close()

    def close(self):
        self._client.close()
