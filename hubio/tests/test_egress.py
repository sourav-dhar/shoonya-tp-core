import logging

import httpx2
import huggingface_hub
import pytest
from huggingface_hub.utils import _runtime

from conftest import ATTEMPTS, FakeHub, NetworkBlocked, Resolver, recorded
from hubio import egress

TOKEN = "test-token-not-real"


def client(hub, resolve=None, **kwargs):
    return egress.guarded_client(transport=hub.transport, resolve=resolve or Resolver(), **kwargs)


def hub_http(hub, resolve=None, token=None, sleeps=None):
    sleeps = [] if sleeps is None else sleeps
    return egress.HubHttp(transport=hub.transport, resolve=resolve or Resolver(), token=token, sleep=sleeps.append)


def redirect(location, status=302):
    return httpx2.Response(status, headers={"location": location})


def ok(body=b"{}"):
    return httpx2.Response(200, content=body)


@pytest.fixture
def default_guard():
    """Restore the process-wide guard of huggingface_hub after a test replaced it."""
    yield
    egress.install_guard()


# --- which URLs may be reached


@pytest.mark.parametrize(
    "url",
    [
        "https://huggingface.co/api/datasets/a/b",
        "https://HuggingFace.co:443/a",
        "https://datasets-server.huggingface.co/rows?dataset=a%2Fb",
        "https://cdn-lfs.huggingface.co/x",
        "https://us.aws.cdn.hf.co/xet-bridge-us/x",
    ],
)
def test_allowed_hosts_pass(url):
    hub = FakeHub([ok()])
    assert client(hub).get(url).status_code == 200
    assert len(hub.requests) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://huggingface.co/x",
        "https://huggingface.co:8443/x",
        "https://huggingface.co.evil.test/x",
        "https://evilhf.co/x",
        "https://evilhuggingface.co/x",
        "https://hf.co.evil.test/x",
        "https://hf.co/x",
        "https://huggingface.co./x",
        "https://127.0.0.1/x",
        "https://1.1.1.1/x",
        "https://[::1]/x",
        "https://localhost/x",
        "https://huggingface.co@evil.test/x",
        "https://user:password@huggingface.co/x",
        "https://xn--huggingfce-qij.co/x",
        "https://evil.test%2F.huggingface.co/x",
    ],
)
def test_refused_urls_never_reach_the_transport(url):
    hub = FakeHub([ok()])
    with pytest.raises(egress.EgressRefused):
        client(hub).get(url)
    assert hub.requests == []


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.5",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1%eth0",
        "fd00::1",
        "ff02::1",
        "::ffff:10.0.0.5",
        "::ffff:127.0.0.1",
        "64:ff9b::a00:5",
        "2002:a00:5::1",
    ],
)
def test_a_name_that_resolves_to_a_non_public_address_is_refused(address):
    hub = FakeHub([ok()])
    with pytest.raises(egress.EgressRefused):
        client(hub, Resolver({"huggingface.co": [address]})).get("https://huggingface.co/x")
    assert hub.requests == []


def test_one_private_address_among_public_ones_is_refused():
    hub = FakeHub([ok()])
    with pytest.raises(egress.EgressRefused):
        client(hub, Resolver({"huggingface.co": ["1.1.1.1", "10.0.0.5"]})).get("https://huggingface.co/x")
    assert hub.requests == []


@pytest.mark.parametrize("answer", [[], None])
def test_a_name_that_does_not_resolve_is_a_connection_error(answer):
    def resolve(host):
        if answer is None:
            raise OSError("temporary failure in name resolution")
        return answer

    hub = FakeHub([ok()])
    with pytest.raises(httpx2.ConnectError):
        client(hub, resolve).get("https://huggingface.co/x")
    assert hub.requests == []


@pytest.mark.parametrize(
    "location",
    ["https://169.254.169.254/latest/meta-data/", "http://huggingface.co/x", "https://evil.test/x"],
)
def test_a_redirect_to_a_refused_address_is_not_followed(location):
    hub = FakeHub([redirect(location), ok()])
    with pytest.raises(egress.EgressRefused):
        hub_http(hub).get(egress.HUB, ["x"], max_bytes=100)
    assert hub.hosts == ["huggingface.co"]


def test_a_redirect_to_a_name_resolving_to_a_private_address_is_not_followed():
    hub = FakeHub([redirect("https://internal.hf.co/x"), ok()])
    resolve = Resolver({"internal.hf.co": ["10.0.0.5"]})
    with pytest.raises(egress.EgressRefused):
        hub_http(hub, resolve).get(egress.HUB, ["x"], max_bytes=100)
    assert hub.hosts == ["huggingface.co"]


def test_three_redirects_are_followed_and_a_fourth_is_not():
    three = FakeHub([redirect("/a"), redirect("/b", 307), redirect("/c", 301), ok(b"end")])
    assert hub_http(three).get(egress.HUB, ["x"], max_bytes=100).content == b"end"
    assert [r.url.path for r in three.requests] == ["/x", "/a", "/b", "/c"]

    four = FakeHub([redirect("/a"), redirect("/b"), redirect("/c"), redirect("/d"), ok()])
    with pytest.raises(egress.TooManyRedirects):
        hub_http(four).get(egress.HUB, ["x"], max_bytes=100)
    assert len(four.requests) == 4


def test_the_library_client_stops_after_three_redirects_too():
    hub = FakeHub([redirect("/a"), redirect("/b"), redirect("/c"), redirect("/d"), ok()])
    with pytest.raises(httpx2.TooManyRedirects):
        client(hub, follow_redirects=True).get("https://huggingface.co/x")
    assert len(hub.requests) == 4


# --- the token


def test_the_token_goes_to_the_hub_and_not_to_the_cdn_after_a_redirect():
    hub = FakeHub([recorded("resolve_head__trp_Latn_train__"), ok(b"data")])
    response = hub_http(hub, token=TOKEN).get(egress.HUB, ["datasets", "a", "b"], max_bytes=100)
    assert response.content == b"data"
    assert hub.hosts == ["huggingface.co", "us.aws.cdn.hf.co"]
    assert hub.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "authorization" not in hub.requests[1].headers


def test_the_token_goes_to_the_viewer_host_and_to_no_other_subdomain():
    hub = FakeHub([redirect("https://cdn-lfs.huggingface.co/x"), ok()])
    hub_http(hub, token=TOKEN).get(egress.VIEWER, ["rows"], max_bytes=100)
    assert hub.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "authorization" not in hub.requests[1].headers


def test_the_guard_removes_credentials_a_caller_adds_for_another_host():
    hub = FakeHub([ok()])
    client(hub).get(
        "https://us.aws.cdn.hf.co/x",
        headers={"authorization": f"Bearer {TOKEN}", "cookie": "a=b", "proxy-authorization": "Basic x"},
    )
    sent = hub.requests[0].headers
    assert not {"authorization", "cookie", "proxy-authorization"} & set(sent)


# --- size, retries, logs


def test_a_body_over_the_cap_is_cut_and_the_call_fails():
    produced = []

    def chunks():
        for number in range(1000):
            produced.append(number)
            yield b"x" * 65536

    hub = FakeHub([httpx2.Response(200, content=chunks())])
    with pytest.raises(egress.ResponseTooLarge):
        hub_http(hub).get(egress.HUB, ["x"], max_bytes=200_000)
    assert len(produced) < 10


def test_a_declared_length_over_the_cap_is_refused_before_reading():
    produced = []

    def chunks():
        produced.append(1)
        yield b"x"

    hub = FakeHub([httpx2.Response(200, headers={"content-length": "101"}, content=chunks())])
    with pytest.raises(egress.ResponseTooLarge):
        hub_http(hub).get(egress.HUB, ["x"], max_bytes=100)
    assert produced == []


def test_a_body_at_the_cap_is_returned():
    hub = FakeHub([ok(b"x" * 100)])
    assert hub_http(hub).get(egress.HUB, ["x"], max_bytes=100).content == b"x" * 100


def test_a_compressed_body_is_refused():
    def chunks():
        yield b"\x1f\x8b"

    hub = FakeHub([httpx2.Response(200, headers={"content-encoding": "gzip"}, content=chunks())])
    with pytest.raises(egress.EgressError):
        hub_http(hub).get(egress.HUB, ["x"], max_bytes=100)
    assert hub.requests[0].headers["accept-encoding"] == "identity"


def test_retry_waits_as_long_as_the_ratelimit_header_says():
    limited = httpx2.Response(429, headers={"ratelimit": '"api";r=0;t=3'})
    hub, sleeps = FakeHub([limited, ok(b"yes")]), []
    assert hub_http(hub, sleeps=sleeps).get(egress.HUB, ["x"], max_bytes=100).content == b"yes"
    assert sleeps == [3]


def test_a_429_without_the_header_backs_off_long_enough_for_the_viewer():
    hub, sleeps = FakeHub([recorded("rows__HuggingFaceFW_fineweb-2__ben_Beng_429")]), []
    response = hub_http(hub, sleeps=sleeps).get(egress.VIEWER, ["rows"], max_bytes=1_000_000)
    assert response.status == 429
    assert sleeps == [10, 20, 40, 80]
    assert len(hub.requests) == 5


def test_server_errors_are_retried_and_other_errors_are_not():
    hub, sleeps = FakeHub([httpx2.Response(500), httpx2.Response(503), ok()]), []
    assert hub_http(hub, sleeps=sleeps).get(egress.HUB, ["x"], max_bytes=100).status == 200
    assert sleeps == [1, 2]

    refused = FakeHub([httpx2.Response(403), ok()])
    assert hub_http(refused).get(egress.HUB, ["x"], max_bytes=100).status == 403
    assert len(refused.requests) == 1


def test_a_very_long_wait_is_capped():
    limited = httpx2.Response(429, headers={"ratelimit": '"api";r=0;t=86400'})
    hub, sleeps = FakeHub([limited, ok()]), []
    hub_http(hub, sleeps=sleeps).get(egress.HUB, ["x"], max_bytes=100)
    assert sleeps == [300]


def test_query_strings_and_headers_are_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    hub = FakeHub([httpx2.Response(500), redirect("/y?signature=SIGNED-SECRET"), ok()])
    hub_http(hub, token=TOKEN).get(egress.HUB, ["x"], {"dataset": "QUERY-SECRET"}, max_bytes=100)
    client(FakeHub([ok()])).get("https://huggingface.co/x?dataset=QUERY-SECRET")
    for secret in ("QUERY-SECRET", "SIGNED-SECRET", TOKEN, "authorization"):
        assert secret not in caplog.text
    assert "HTTP Request" not in caplog.text  # the HTTP library's own lines are off, not only redacted


def test_errors_do_not_carry_query_strings_or_the_token():
    failures = [
        (FakeHub([redirect("https://evil.test/x?signature=SIGNED-SECRET")]), {}),
        (FakeHub([ok(b"x" * 200)]), {}),
        (FakeHub([redirect("/a?signature=SIGNED-SECRET")]), {}),
    ]
    for hub, query in failures:
        with pytest.raises(egress.EgressError) as error:
            hub_http(hub, token=TOKEN).get(egress.HUB, ["x"], {"q": "QUERY-SECRET"}, max_bytes=100)
        for secret in ("SIGNED-SECRET", "QUERY-SECRET", TOKEN):
            assert secret not in str(error.value)


# --- building URLs from validated parts


def test_build_percent_encodes_every_part():
    url = egress.build(egress.HUB, ["api", "datasets", "a/b", "tree", "refs/convert/parquet", "x?y#z"], {"a": "1&b=2"})
    assert url == (
        "https://huggingface.co/api/datasets/a%2Fb/tree/refs%2Fconvert%2Fparquet/x%3Fy%23z?a=1%26b%3D2"
    )


@pytest.mark.parametrize("parts", [[".."], ["a", "."], [""], ["a", "..", "b"]])
def test_build_refuses_dot_and_empty_parts(parts):
    with pytest.raises(egress.EgressRefused):
        egress.build(egress.HUB, parts)


def test_only_the_two_fixed_bases_are_accepted():
    with pytest.raises(egress.EgressRefused):
        egress.build("https://evil.test", ["x"])


# --- huggingface_hub goes through the same guard


def test_huggingface_hub_uses_the_guard_from_the_start():
    with pytest.raises(egress.EgressRefused):
        huggingface_hub.get_session().get("https://evil.test/x")


def test_huggingface_hub_calls_reach_the_guarded_transport(default_guard):
    hub = FakeHub(lambda request: recorded("hub_api_dataset__HuggingFaceFW_fineweb-2__main"))
    resolve = Resolver()
    egress.install_guard(transport=hub.transport, resolve=resolve)
    info = huggingface_hub.HfApi(token=False).dataset_info("HuggingFaceFW/fineweb-2")
    assert info.id == "HuggingFaceFW/fineweb-2"
    assert hub.hosts == ["huggingface.co"]
    assert resolve.asked == ["huggingface.co"]


def test_huggingface_hub_cannot_be_pointed_at_another_endpoint(default_guard):
    hub = FakeHub([ok()])
    egress.install_guard(transport=hub.transport, resolve=Resolver())
    with pytest.raises(egress.EgressRefused):
        huggingface_hub.HfApi(endpoint="https://evil.test", token=False).dataset_info("a/b")
    assert hub.requests == []


def test_the_async_client_of_huggingface_hub_is_refused():
    with pytest.raises(egress.EgressRefused):
        huggingface_hub.get_async_session()


def test_the_native_xet_transfer_is_off():
    """hf_xet is Rust and opens its own connections: it would not pass the guard."""
    assert huggingface_hub.constants.HF_HUB_DISABLE_XET is True
    assert _runtime.is_xet_available() is False  # what the upload and download paths ask


def test_the_library_sends_no_telemetry_and_no_implicit_token():
    assert huggingface_hub.constants.HF_HUB_DISABLE_TELEMETRY is True
    assert huggingface_hub.constants.HF_HUB_DISABLE_IMPLICIT_TOKEN is True


def test_timeouts_of_the_guarded_client():
    timeout = egress.guarded_client().timeout
    assert (timeout.connect, timeout.read) == (10, 60)


# --- the harness itself


def test_socket_guard_blocks_real_connections():
    import socket

    with pytest.raises(NetworkBlocked):
        socket.create_connection(("huggingface.co", 443))
    with pytest.raises(NetworkBlocked):
        socket.socket().connect(("1.1.1.1", 443))
    with pytest.raises(NetworkBlocked):
        egress.guarded_client().get("https://huggingface.co/x")  # the real transport: stopped at name resolution
    assert ATTEMPTS
    ATTEMPTS.clear()
