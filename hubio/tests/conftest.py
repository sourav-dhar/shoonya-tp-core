"""Test harness of hub-io. No test may touch the network.

Two layers: the socket functions below raise (and the test fails even when the code under test swallows the error),
and CI runs the whole suite in a container with `--network none`, which also covers code that does not use Python's
socket module (Rust or C extensions).
"""

import json
import socket
from pathlib import Path

import httpx2
import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "2026-12"
PUBLIC_ADDRESS = "1.1.1.1"


class NetworkBlocked(RuntimeError):
    pass


ATTEMPTS = []


def _blocked(name):
    def refuse(*args, **kwargs):
        ATTEMPTS.append(name)
        raise NetworkBlocked(f"a test tried to use the network ({name})")

    return refuse


for _name in ("connect", "connect_ex", "sendto"):
    setattr(socket.socket, _name, _blocked(f"socket.{_name}"))
for _name in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex"):
    setattr(socket, _name, _blocked(_name))


@pytest.fixture(autouse=True)
def network_attempts():
    ATTEMPTS.clear()
    yield ATTEMPTS
    assert not ATTEMPTS, f"the test used the network: {ATTEMPTS}"


def recorded(name):
    """A recorded Hub response (fixtures/2026-12/<name>.json) as an httpx2.Response."""
    data = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    body = data.get("body", "")
    content = body if isinstance(body, str) else json.dumps(body)
    headers = {k: v for k, v in data["headers"].items() if k.lower() not in ("content-length", "content-encoding")}
    return httpx2.Response(data["status"], headers=headers, content=content.encode("utf-8"))


class FakeHub:
    """A fake transport for httpx2: answers from `routes` and keeps every request that reached it.

    `routes` is a function request -> Response, or a list of Responses used in order (the last one repeats).
    """

    def __init__(self, routes):
        self.requests = []
        self._routes = routes
        self.transport = httpx2.MockTransport(self._handle)

    def _handle(self, request):
        self.requests.append(request)
        if callable(self._routes):
            return self._routes(request)
        return self._routes[min(len(self.requests), len(self._routes)) - 1]

    @property
    def hosts(self):
        return [request.url.host for request in self.requests]


class Resolver:
    """A fake name resolver: every name is public unless `names` says otherwise."""

    def __init__(self, names=None):
        self.names = names or {}
        self.asked = []

    def __call__(self, host):
        self.asked.append(host)
        return self.names.get(host, [PUBLIC_ADDRESS])


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.expiry = {}

    def set(self, key, value, ex=None):
        self.data[key] = value
        self.expiry[key] = ex

    def get(self, key):
        return self.data.get(key)

    def exists(self, key):
        return 1 if key in self.data else 0

    def delete(self, key):
        self.data.pop(key, None)


@pytest.fixture
def resolver():
    return Resolver()


@pytest.fixture
def redis_fake():
    return FakeRedis()
