"""Signed CDN addresses and tokens must not reach a log line or an error message, whoever writes it."""

import logging
import traceback

import httpx2
import huggingface_hub
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from huggingface_hub.utils import hf_raise_for_status, http_backoff

from conftest import FakeHub, Resolver
from hubio import egress, redact

SIGNED = "https://us.aws.cdn.hf.co/xet-bridge-us/abc?X-Amz-Signature=SIGNED-SECRET&Expires=1"
FAKE_TOKEN = "hf_" + "NotARealToken" * 2


@pytest.fixture
def default_guard():
    yield
    egress.install_guard()


@pytest.mark.parametrize(
    "text",
    [
        f"HTTP Error 503 thrown while requesting GET {SIGNED}",
        "redirect to /api/resolve-cache/a?signature=SIGNED-SECRET",
        "Illegal header value b'Bearer SIGNED-SECRET\\n'",
        "Authorization: bearer SIGNED-SECRET",
        "token " + FAKE_TOKEN,
    ],
)
def test_redact(text):
    out = redact.redact(text)
    assert "SIGNED-SECRET" not in out
    assert FAKE_TOKEN not in out


def test_redact_leaves_ordinary_text_alone():
    text = "Is this a question? Yes: https://huggingface.co/datasets/a/b (bearer of news)"
    assert redact.redact("Is this a question? see https://huggingface.co/a/b") == (
        "Is this a question? see https://huggingface.co/a/b"
    )
    assert redact.redact(text).startswith("Is this a question? Yes: https://huggingface.co/datasets/a/b")
    assert redact.redact("redis://:password@redis:6379//") == "redis://<redacted>@redis:6379//"


def test_the_library_does_not_log_signed_addresses(default_guard, caplog):
    hub = FakeHub([httpx2.Response(503), httpx2.Response(200)])
    egress.install_guard(transport=hub.transport, resolve=Resolver())
    http_backoff("GET", SIGNED, max_retries=1, base_wait_time=0, max_wait_time=0)
    assert "?<redacted>" in caplog.text  # the library did write its line
    assert "SIGNED-SECRET" not in caplog.text


@pytest.mark.parametrize("name", ["huggingface_hub.file_download", "celery.app.trace", "hubio.tasks", "root"])
def test_no_logger_writes_them(name, caplog):
    logger = logging.getLogger(name)
    logger.error("Error while downloading from %s: %s", SIGNED, ValueError(SIGNED))
    logger.error("mapping %(url)s", {"url": SIGNED})
    try:
        raise ValueError(SIGNED)
    except ValueError:
        logger.exception("failed")
    formatted = caplog.text + "".join(logging.Formatter().format(record) for record in caplog.records)
    assert "ValueError" in formatted
    assert "SIGNED-SECRET" not in formatted


def test_a_library_error_is_raised_again_without_the_address(default_guard):
    hub = FakeHub([httpx2.Response(403)])
    egress.install_guard(transport=hub.transport, resolve=Resolver())
    with pytest.raises(egress.HubCallError) as error:
        with egress.hub_errors():
            hf_raise_for_status(huggingface_hub.get_session().get(SIGNED))
    assert error.value.status == 403
    assert error.value.kind == "HfHubHTTPError"
    text = str(error.value) + repr(error.value) + "".join(traceback.format_exception(error.value))
    assert "SIGNED-SECRET" not in text
    assert error.value.__cause__ is None and error.value.__suppress_context__


def test_hub_errors_keeps_the_guard_errors_and_cuts_long_messages():
    with pytest.raises(egress.EgressRefused):
        with egress.hub_errors():
            raise egress.EgressRefused("refused: host 'evil.test' is not allowed")
    with pytest.raises(egress.HubCallError) as error:
        with egress.hub_errors():
            raise RuntimeError("Bearer SIGNED-SECRET " + "x" * 2000)
    assert error.value.status is None
    assert len(str(error.value)) <= 500
    assert "SIGNED-SECRET" not in str(error.value)


def test_hub_errors_lets_the_time_limit_of_the_job_through():
    with pytest.raises(SoftTimeLimitExceeded):
        with egress.hub_errors():
            raise SoftTimeLimitExceeded()
