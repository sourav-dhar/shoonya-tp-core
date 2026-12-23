"""The server's read token (card P4-4a, owner decision D2): read from the environment at call time, sent only to the
two Hub hosts, never in a message, a log line, an error or a file. Every token here is made up."""

import json
import logging

import httpx2
import pytest

from hubio import egress, tasks

from conftest import Resolver
from fake_hf import CDN, FakeFiles
from test_files import Run, failure, jsonl, some_rows, summary

# neither looks like the other: the redaction of `hf_` words alone must not be what keeps the second one out
TOKENS = ["hf_FAKEfakeFAKEfake", "made-up-read-token-for-tests"]
HUB_HOSTS = {"huggingface.co", "datasets-server.huggingface.co"}


@pytest.fixture
def run(monkeypatch, tmp_path):
    """As in test_files, but with the real `tasks.new_http`: only the transport behind it is made up."""
    real_new_http = tasks.new_http
    made, real_http = Run(monkeypatch, tmp_path), egress.HubHttp

    def http(**kwargs):
        return real_http(transport=made.hub.transport, resolve=Resolver(), sleep=made.clock.sleep, **kwargs)

    monkeypatch.setattr(tasks, "new_http", real_new_http)
    monkeypatch.setattr(egress, "HubHttp", http)
    return made


def everything(run, caplog, tmp_path):
    """All that leaves the job or stays behind it."""
    written = b"".join(path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
    return " ".join([json.dumps(run.sent), json.dumps(run.redis.data), caplog.text, written.decode("utf-8", "replace")])


def echo(token):
    body = json.dumps({"error": f"bad token Bearer {token} {token}"})
    return httpx2.Response(401, headers={"x-error-message": f"token {token}"}, content=body.encode())


@pytest.mark.parametrize("token", TOKENS)
def test_token_only_to_hub_hosts_and_never_in_errors_or_logs(run, monkeypatch, caplog, tmp_path, token):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("HUB_READ_TOKEN", f"  {token}\n")
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(3))}, token=token, private=True)
    assert run.inspect(hub)["files"]
    assert summary(run(hub))["found"] == 3
    sent_to = {request.url.host for request in hub.requests if "authorization" in request.headers}
    assert sent_to and sent_to <= HUB_HOSTS
    cdn = [request for request in hub.requests if request.url.host == CDN]
    assert cdn and not any("authorization" in request.headers for request in cdn)
    assert all(request.headers["authorization"] == f"Bearer {token}" for request in hub.requests
               if request.url.host in HUB_HOSTS)
    # the server says the token back in its error
    hub.on_resolve = lambda name: echo(token)
    assert failure(run(hub, job_key="1123456789ab4cde8f0123456789abcd")) == "not_accessible"

    def broken(name):
        raise httpx2.ConnectError(f"cannot connect with Bearer {token}")

    hub.on_resolve = broken
    assert failure(run(hub, job_key="2123456789ab4cde8f0123456789abcd")) == "network"

    def unforeseen(name):
        raise RuntimeError(f"boom {token}")

    hub.on_resolve = unforeseen
    assert failure(run(hub, job_key="3123456789ab4cde8f0123456789abcd")) == "internal"
    assert token not in everything(run, caplog, tmp_path)


def test_gated_dataset_with_token_works(run, monkeypatch):
    monkeypatch.setenv("HUB_READ_TOKEN", TOKENS[0])
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2))}, token=TOKENS[0], gated=True)
    inspect = run.inspect(hub)
    assert inspect["gated"] is True and inspect["files"] == [{"path": "a.jsonl", "size": len(hub.files["a.jsonl"])}]
    assert summary(run(hub))["found"] == 2
    resolve = next(request for request in hub.requests if "/resolve/" in request.url.path)
    assert resolve.headers["authorization"] == f"Bearer {TOKENS[0]}"


def test_gated_dataset_without_a_token_gives_a_clear_error(run, monkeypatch):
    monkeypatch.delenv("HUB_READ_TOKEN", raising=False)
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2))}, token=TOKENS[0], gated=True)
    assert failure(run(hub)) == "not_accessible"
    assert not any("authorization" in request.headers for request in hub.requests)


@pytest.mark.parametrize("value", [None, "", "  \n"])
def test_everything_anonymous_works_without_a_token(run, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("HUB_READ_TOKEN", raising=False)
    else:
        monkeypatch.setenv("HUB_READ_TOKEN", value)
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2))})
    assert summary(run(hub))["found"] == 2
    assert not any("authorization" in request.headers for request in hub.requests)


def test_a_token_that_cannot_be_one_is_left_unused_and_not_quoted(run, monkeypatch, caplog, tmp_path):
    bad = "made-up token with spaces"
    monkeypatch.setenv("HUB_READ_TOKEN", bad)
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2))})
    assert summary(run(hub))["found"] == 2
    assert not any("authorization" in request.headers for request in hub.requests)
    assert "HUB_READ_TOKEN" in caplog.text
    assert bad not in everything(run, caplog, tmp_path)


def test_the_token_is_read_when_the_job_runs_not_when_the_worker_starts(run, monkeypatch):
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2))})
    for number, token in enumerate(TOKENS):
        monkeypatch.setenv("HUB_READ_TOKEN", token)
        hub.requests.clear()
        run(hub, job_key=f"{number}123456789ab4cde8f0123456789abcd")
        assert hub.requests[0].headers["authorization"] == f"Bearer {token}"
