"""The egress guard: every HTTP request of hub-io goes through `GuardedTransport`.

A request is sent only over https on port 443 to huggingface.co, datasets-server.huggingface.co or a subdomain of
.huggingface.co / .hf.co, only when the name resolves to public addresses, and credentials only go to the two Hub
hosts. Redirects are checked hop by hop. It covers our own `HubHttp` and huggingface_hub (`install_guard`).

The name is resolved here and again by the socket layer. A DNS answer that changes between the two cannot do harm
without a certificate for the allowed name: TLS verification stays on.

Neither query strings (signed CDN addresses) nor headers (the token) are logged or put into an exception.
"""

import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass
from urllib.parse import quote, urlencode

import httpx2
from huggingface_hub import set_async_client_factory, set_client_factory

HUB = "https://huggingface.co"
VIEWER = "https://datasets-server.huggingface.co"

TOKEN_HOSTS = frozenset({"huggingface.co", "datasets-server.huggingface.co"})
SUBDOMAINS = (".huggingface.co", ".hf.co")
CREDENTIAL_HEADERS = ("authorization", "cookie", "proxy-authorization")
HOST_NAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
NAT64 = ipaddress.ip_network("64:ff9b::/96")

MAX_REDIRECTS = 3
MAX_ATTEMPTS = 5
MAX_WAIT_SECONDS = 300
TIMEOUT = httpx2.Timeout(60.0, connect=10.0)

# their INFO and DEBUG lines carry whole URLs and headers
for _name in ("httpx2", "httpcore2", "huggingface_hub"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class EgressError(Exception):
    """A request that was not completed. The message never holds a query string or a header."""


class EgressRefused(EgressError):
    """The guard did not let a request out."""


class ResponseTooLarge(EgressError):
    pass


class TooManyRedirects(EgressError):
    pass


def resolve_addresses(host):
    return [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        # an IPv4 address carried inside an IPv6 one (mapped, 6to4, NAT64) is judged as that IPv4 address
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        ip = embedded or ip
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def check_url(url, resolve=resolve_addresses):
    """Raise unless `url` (an httpx2.URL) may be requested."""
    host = url.raw_host.decode("ascii", "replace")
    if url.scheme != "https":
        raise EgressRefused(f"refused: only https is allowed (host {host!r})")
    if url.port not in (None, 443):
        raise EgressRefused(f"refused: only port 443 is allowed (host {host!r})")
    if url.userinfo:
        raise EgressRefused(f"refused: a user name in the address (host {host!r})")
    if not HOST_NAME.fullmatch(host) or not (host in TOKEN_HOSTS or host.endswith(SUBDOMAINS)):
        raise EgressRefused(f"refused: host {host!r} is not allowed")
    try:
        addresses = resolve(host)
    except OSError:
        addresses = []
    if not addresses:
        raise httpx2.ConnectError(f"the name {host!r} did not resolve")
    if not all(is_public(address) for address in addresses):
        raise EgressRefused(f"refused: {host!r} resolves to an address that is not public")


class GuardedTransport(httpx2.BaseTransport):
    """Checks every request (redirect hops included) before handing it to the real transport."""

    def __init__(self, transport=None, resolve=None):
        self._transport = transport or httpx2.HTTPTransport(trust_env=False)
        self._resolve = resolve or resolve_addresses

    def handle_request(self, request):
        check_url(request.url, self._resolve)
        if request.url.host not in TOKEN_HOSTS:
            for header in CREDENTIAL_HEADERS:
                request.headers.pop(header, None)
        return self._transport.handle_request(request)

    def close(self):
        self._transport.close()


def guarded_client(transport=None, resolve=None, follow_redirects=False):
    """An httpx2.Client behind the guard. `trust_env=False`: no proxy or netrc from the environment."""
    return httpx2.Client(
        transport=GuardedTransport(transport, resolve),
        follow_redirects=follow_redirects,
        max_redirects=MAX_REDIRECTS,
        timeout=TIMEOUT,
        trust_env=False,
    )


def _no_async_client():
    raise EgressRefused("refused: hub-io has no guarded asynchronous client")


def install_guard(transport=None, resolve=None):
    """Make huggingface_hub send everything through the guard (its client-factory hook)."""
    set_client_factory(lambda: guarded_client(transport, resolve, follow_redirects=True))
    set_async_client_factory(_no_async_client)


def build(base, path_parts, query=None):
    """A URL on one of the two fixed bases, from parts that are percent-encoded one by one."""
    if base not in (HUB, VIEWER):
        raise EgressRefused("refused: unknown base address")
    encoded = []
    for part in path_parts:
        if part in ("", ".", ".."):
            raise EgressRefused("refused: an empty or dot path segment")
        encoded.append(quote(part, safe=""))
    url = f"{base}/{'/'.join(encoded)}"
    if query:
        url += "?" + urlencode(query, quote_via=quote)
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


def _read_capped(response, max_bytes):
    if response.headers.get("content-encoding", "identity") != "identity":
        raise EgressError("refused: a compressed body although none was asked for")
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > max_bytes:
        raise ResponseTooLarge(f"the response is larger than {max_bytes} bytes")
    content = bytearray()
    for chunk in response.iter_bytes():
        content += chunk
        if len(content) > max_bytes:
            raise ResponseTooLarge(f"the response is larger than {max_bytes} bytes")
    return bytes(content)


class HubHttp:
    """GET requests of hub-io's own code to the Hub and the dataset viewer."""

    def __init__(self, transport=None, resolve=None, token=None, sleep=time.sleep):
        self._client = guarded_client(transport, resolve)
        self._token = token
        self._sleep = sleep

    def get(self, base, path_parts, query=None, *, max_bytes):
        """The final response, whatever its status, with a body of at most `max_bytes`.

        Redirects are followed here (at most MAX_REDIRECTS); 429 and 5xx are tried again (MAX_ATTEMPTS in all).
        """
        url = httpx2.URL(build(base, path_parts, query))
        redirects, attempt = 0, 1
        while True:
            # identity: the cap then counts the bytes that are really received (no decompression bomb)
            headers = {"accept-encoding": "identity"}
            if self._token and url.host in TOKEN_HOSTS:
                headers["authorization"] = f"Bearer {self._token}"
            response = self._client.send(self._client.build_request("GET", url, headers=headers), stream=True)
            try:
                status = response.status_code
                if response.has_redirect_location:
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        raise TooManyRedirects(f"more than {MAX_REDIRECTS} redirects (host {url.host!r})")
                    url = url.join(response.headers["location"])
                    continue
                if (status == 429 or status >= 500) and attempt < MAX_ATTEMPTS:
                    response.close()  # do not hold the connection while waiting
                    self._sleep(retry_wait(status, response.headers, attempt))
                    attempt += 1
                    continue
                return HubResponse(status, response.headers, _read_capped(response, max_bytes))
            finally:
                response.close()

    def close(self):
        self._client.close()
