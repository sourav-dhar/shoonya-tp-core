"""Findings of the security review of pull request 35: credentials, timeouts, sizes, deadlines, errors."""

import os
import site
import traceback

import httpx2
import huggingface_hub
import pytest

from conftest import FakeHub, Resolver, recorded
from hubio import egress

TOKEN = "test-token-not-real"
MIB = 1024**2


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def client(hub, **kwargs):
    return egress.guarded_client(transport=hub.transport, resolve=Resolver(), **kwargs)


def hub_http(hub, token=None, clock=None):
    clock = clock or Clock()
    return egress.HubHttp(transport=hub.transport, resolve=Resolver(), token=token, sleep=clock.sleep, clock=clock)


def ok(body=b"{}", **kwargs):
    return httpx2.Response(200, content=body, **kwargs)


def stream(size, count, produced=None, tick=None):
    """A body that arrives in `count` pieces, like one from the real transport."""
    for number in range(count):
        if produced is not None:
            produced.append(number)
        if tick:
            tick()
        yield b"x" * size


@pytest.fixture
def default_guard():
    yield
    egress.install_guard()


def library(hub, **kwargs):
    egress.install_guard(transport=hub.transport, resolve=Resolver(), **kwargs)
    return huggingface_hub.get_session()


def shown(error):
    return str(error) + repr(error) + "".join(traceback.format_exception(error))


# --- H1: a credential that the HTTP library would quote in its error message


@pytest.mark.parametrize("header", ["authorization", "cookie", "proxy-authorization"])
@pytest.mark.parametrize(
    "value",
    [
        "Bearer SECRET-VALUE\n",
        "Bearer SECRET-VALUE ",
        " Bearer SECRET-VALUE",
        "Bearer SECRET-VALUE\t",
        "Bearer SECRET-VALUE\r\nx-other: 1",
        "Bearer SECRET-VALUE\x00",
        "Bearer SECRET-VALUE\u00e9",
        "",
    ],
)
def test_an_unclean_credential_is_refused_without_quoting_it(header, value, caplog):
    hub = FakeHub([ok()])
    transport = egress.GuardedTransport(hub.transport, Resolver())
    request = httpx2.Request("GET", "https://huggingface.co/x", headers={header: value.encode("utf-8")})
    with pytest.raises(egress.EgressRefused) as error:
        transport.handle_request(request)
    assert hub.requests == []
    assert "SECRET-VALUE" not in shown(error.value) + caplog.text
    assert header in str(error.value)


def test_a_loaded_token_is_stripped():
    hub = FakeHub([ok()])
    hub_http(hub, token=f"  {TOKEN}\r\n").get(egress.HUB, ["x"], max_bytes=100)
    assert hub.requests[0].headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("token", [None, "", "  \n"])
def test_an_empty_token_sends_no_header(token):
    hub = FakeHub([ok()])
    hub_http(hub, token=token).get(egress.HUB, ["x"], max_bytes=100)
    assert "authorization" not in hub.requests[0].headers


@pytest.mark.parametrize("token", ["SECRET VALUE", "SECRET\nVALUE", "SECRET-VALUE\u00e9"])
def test_a_token_that_cannot_be_a_token_is_refused_when_loaded(token):
    with pytest.raises(egress.EgressRefused) as error:
        hub_http(FakeHub([ok()]), token=token)
    assert "SECRET" not in shown(error.value)


# --- M1: the library asks for no timeout at all


FILLED = {"connect": 10, "read": 60, "write": 60, "pool": 60}


def test_a_request_without_a_timeout_gets_the_guard_timeouts(default_guard):
    hub = FakeHub([ok()])
    library(hub).get("https://huggingface.co/x", timeout=None)
    assert hub.requests[0].extensions["timeout"] == FILLED


def test_a_timeout_the_caller_chose_is_kept():
    hub = FakeHub([ok()])
    client(hub).get("https://huggingface.co/x", timeout=httpx2.Timeout(None, connect=3, read=5))
    assert hub.requests[0].extensions["timeout"] == {"connect": 3, "read": 5, "write": 60, "pool": 60}


# --- M2: size cap and no compression on every path


def test_every_request_asks_for_an_uncompressed_body(default_guard):
    hub = FakeHub([ok()])
    library(hub).get("https://huggingface.co/x", headers={"accept-encoding": "gzip, deflate"})
    assert hub.requests[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "identity, gzip"])
def test_the_library_path_refuses_a_compressed_body(default_guard, encoding):
    produced = []
    hub = FakeHub([httpx2.Response(200, headers={"content-encoding": encoding}, content=stream(10, 3, produced))])
    with pytest.raises(egress.EgressError):
        library(hub).get("https://huggingface.co/x")
    assert produced == []


def test_the_library_path_has_a_size_cap(default_guard):
    assert egress.LIBRARY_MAX_BYTES == 64 * MIB
    produced = []
    hub = FakeHub([httpx2.Response(200, content=stream(MIB, 500, produced))])
    with pytest.raises(egress.ResponseTooLarge):
        library(hub).get("https://huggingface.co/x")
    assert len(produced) == 65


def test_the_cap_holds_for_a_streamed_library_response(default_guard):
    hub = FakeHub([httpx2.Response(200, content=stream(60, 5))])
    with pytest.raises(egress.ResponseTooLarge):
        with library(hub, max_bytes=100).stream("GET", "https://huggingface.co/x") as response:
            list(response.iter_bytes())


def test_a_declared_length_over_the_library_cap_is_refused_before_reading(default_guard):
    produced = []
    hub = FakeHub([httpx2.Response(200, headers={"content-length": "101"}, content=stream(1, 1, produced))])
    with pytest.raises(egress.ResponseTooLarge):
        library(hub, max_bytes=100).get("https://huggingface.co/x")
    assert produced == []


def test_a_head_request_may_describe_a_large_file(default_guard):
    hub = FakeHub([httpx2.Response(200, headers={"content-length": str(10**12)})])
    assert library(hub, max_bytes=100).head("https://huggingface.co/x").status_code == 200


def test_a_hubhttp_caller_sets_its_own_cap(monkeypatch):
    monkeypatch.setattr(egress, "LIBRARY_MAX_BYTES", 10)
    hub = FakeHub([ok(b"x" * 50)])
    assert hub_http(hub).get(egress.HUB, ["x"], max_bytes=100).content == b"x" * 50


# --- M4: a response that trickles


def test_a_trickling_library_response_hits_the_deadline():
    clock, produced = Clock(), []
    body = stream(1, 1000, produced, tick=lambda: clock.sleep(50))
    hub = FakeHub([httpx2.Response(200, content=body)])
    with pytest.raises(egress.DeadlineExceeded):
        client(hub, clock=clock).get("https://huggingface.co/x")
    assert len(produced) <= egress.REQUEST_DEADLINE_SECONDS / 50 + 1


def test_an_answer_that_comes_after_the_deadline_is_refused():
    clock = Clock()

    def late(request):
        clock.now += egress.REQUEST_DEADLINE_SECONDS + 1
        return httpx2.Response(200, content=stream(1, 0))

    with pytest.raises(egress.DeadlineExceeded):
        client(FakeHub(late), clock=clock).get("https://huggingface.co/x")


def test_each_library_request_has_its_own_deadline():
    clock = Clock()
    hub = FakeHub([ok()])
    shared = client(hub, clock=clock)
    shared.get("https://huggingface.co/x")
    clock.now += 10 * egress.REQUEST_DEADLINE_SECONDS
    assert shared.get("https://huggingface.co/x").status_code == 200


def test_one_deadline_covers_the_redirects_of_a_hubhttp_call():
    clock = Clock()

    def slow(request):
        clock.now += 250
        return httpx2.Response(302, headers={"location": "/again"})

    hub = FakeHub(slow)
    with pytest.raises(egress.DeadlineExceeded):
        hub_http(hub, clock=clock).get(egress.HUB, ["x"], max_bytes=100)
    assert len(hub.requests) == 3


def test_hubhttp_does_not_sleep_past_the_deadline():
    clock = Clock()
    hub = FakeHub([httpx2.Response(429, headers={"ratelimit": '"api";r=0;t=300'})])
    assert hub_http(hub, clock=clock).get(egress.HUB, ["x"], max_bytes=100).status == 429
    assert clock.slept == [300]


def test_the_timeouts_never_reach_past_the_deadline():
    clock = Clock()
    answers = [httpx2.Response(302, headers={"location": "/a"}), ok()]

    def slow_first(request):
        if len(answers) == 2:
            clock.now += egress.REQUEST_DEADLINE_SECONDS - 5
        return answers.pop(0)

    hub = FakeHub(slow_first)
    hub_http(hub, clock=clock).get(egress.HUB, ["x"], max_bytes=100)
    assert hub.requests[1].extensions["timeout"] == {"connect": 5, "read": 5, "write": 5, "pool": 5}


# --- Lows: every failure of HubHttp is an EgressError that quotes nothing


@pytest.mark.parametrize(
    "failure",
    [
        httpx2.ConnectError("failed for https://huggingface.co/x?sig=SECRET-VALUE"),
        httpx2.ReadTimeout("SECRET-VALUE"),
        httpx2.RemoteProtocolError("SECRET-VALUE"),
        httpx2.InvalidURL("SECRET-VALUE"),
        ValueError("SECRET-VALUE"),
        UnicodeError("SECRET-VALUE"),
    ],
)
def test_transport_failures_become_egress_errors(failure):
    def fail(request):
        raise failure

    with pytest.raises(egress.RequestFailed) as error:
        hub_http(FakeHub(fail)).get(egress.HUB, ["x"], max_bytes=100)
    assert error.value.kind == type(failure).__name__
    assert "SECRET-VALUE" not in shown(error.value)


@pytest.mark.parametrize(
    "location", ["https://huggingface.co:port/x?sig=SECRET-VALUE", "https://[half/x?sig=SECRET-VALUE"]
)
def test_an_invalid_redirect_address_is_an_egress_error(location):
    hub = FakeHub([httpx2.Response(302, headers={"location": location})])
    with pytest.raises(egress.EgressError) as error:
        hub_http(hub).get(egress.HUB, ["x"], max_bytes=100)
    assert "SECRET-VALUE" not in shown(error.value)


def test_a_part_that_cannot_be_encoded_is_refused():
    with pytest.raises(egress.EgressRefused):
        egress.build(egress.HUB, ["a\ud800"])
    with pytest.raises(egress.EgressRefused):
        egress.build(egress.HUB, ["a"], {"q": "\ud800"})


def test_the_user_site_directory_is_off():
    """HOME is the writable /tmp: without this a file dropped there would be imported at the next start."""
    assert os.environ.get("PYTHONNOUSERSITE") == "1"
    assert site.ENABLE_USER_SITE is False
