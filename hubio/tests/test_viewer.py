"""`hubio.inspect` and `hubio.preview` against recorded and made-up answers of the Hub and the dataset viewer.

The recordings (fixtures/2026-12, card P0-2) did not keep the viewer's `x-revision` header, so it is added here; P0-2
found it on every viewer response, equal to the Hub API's `sha`."""

import json
import time
from types import SimpleNamespace

import httpx2
import pytest

from hubio import tasks, viewer
from hubio.app import app
from hubio.egress import HubHttp

from conftest import FakeHub, FakeRedis, Resolver, recorded

JOB_KEY = "0123456789ab4cde8f0123456789abcd"
REPO = "HuggingFaceFW/fineweb-2"
SHA = "af9c13333eb981300149d5ca60a8e9d659b276b9"
OTHER_SHA = "b" * 40


def answer(body, status=200, revision=SHA, headers=None):
    all_headers = {"content-type": "application/json", **(headers or {})}
    if revision:
        all_headers["x-revision"] = revision
    return httpx2.Response(status, headers=all_headers, content=json.dumps(body).encode())


def recording(name, revision=SHA):
    response = recorded(name)
    if revision:
        response.headers["x-revision"] = revision
    return response


class Hub:
    """Answers by path; `answers` maps "info", "splits", "size" and "rows" to a response or a function giving one."""

    def __init__(self, **answers):
        # a dataset the viewer cannot show has its files listed (card P4-4a): none here
        self.answers = {"tree": httpx2.Response(200, content=b"[]"), "is-valid": is_valid(True), **answers}
        self.fake = FakeHub(self._route)
        self.slept = []

    def _route(self, request):
        path = request.url.path
        if "/tree/" in path:
            name = "tree"
        elif path.startswith("/api/datasets/"):
            name = "info"
        else:
            name = path.rsplit("/", 1)[-1]
        response = self.answers[name]
        if callable(response):
            return response()
        return httpx2.Response(response.status_code, headers=response.headers, content=response.content)

    @property
    def paths(self):
        return [(request.url.host, request.url.path) for request in self.fake.requests]

    def http(self):
        return HubHttp(transport=self.fake.transport, resolve=Resolver(), sleep=self.slept.append)


@pytest.fixture(autouse=True)
def flags(monkeypatch):
    """hub-io's Redis, where the cancel flag of a job lies."""
    redis_fake = FakeRedis()
    monkeypatch.setattr(tasks, "redis_client", lambda: redis_fake)
    return redis_fake


@pytest.fixture
def run(monkeypatch):
    """Run a task of hub-io against `hub`; returns what it sent to Django."""

    def run(name, spec, hub):
        sent = []
        monkeypatch.setattr(app, "send_task", lambda task, args, queue: sent.append((task, args, queue)))
        monkeypatch.setattr(tasks, "new_http", hub.http)
        app.tasks[name](spec)
        assert all(queue == "default" for _, _, queue in sent)
        assert sent[0][:2] == ("hub.tasks.heartbeat", [spec["job_id"]])
        assert len(sent) == 2, sent
        task, args, _ = sent[1]
        assert args[0] == spec["job_id"]
        # it goes through JSON on the way
        return task, json.loads(json.dumps(args[1:]))

    return run


def inspect_spec(**changes):
    return dict({"job_id": 7, "job_key": JOB_KEY, "repo_id": REPO}, **changes)


def preview_spec(**changes):
    spec = {
        "job_id": 8,
        "job_key": JOB_KEY,
        "repo_id": REPO,
        "revision_sha": SHA,
        "config": "trp_Latn",
        "split": "train",
    }
    return dict(spec, **changes)


def fineweb():
    return Hub(
        info=recorded("hub_api_dataset__HuggingFaceFW_fineweb-2__main"),
        splits=recording("splits__HuggingFaceFW_fineweb-2__trp_Latn"),
        size=recording("size__HuggingFaceFW_fineweb-2__trp_Latn"),
    )


def info(**changes):
    body = {"sha": SHA, "private": False, "gated": False, "cardData": {"license": "cc-by-4.0"}}
    body.update(changes)
    return answer(body, revision=None)


def splits(*pairs):
    return answer(
        {"splits": [{"dataset": REPO, "config": c, "split": s} for c, s in pairs], "pending": [], "failed": []}
    )


def is_valid(works):
    return answer({"preview": works, "viewer": works, "search": works, "filter": works, "statistics": works})


def size(*rows):
    listed = [{"dataset": REPO, "config": c, "split": s, "num_rows": n} for c, s, n in rows]
    return answer({"size": {"splits": listed}, "partial": False})


# ---- inspect ----


@pytest.mark.parametrize("preview", [False, True])
def test_a_viewer_that_lists_splits_but_cannot_read_rows_has_the_files_listed(run, preview):
    # seen with real datasets (card P7-3, pull request 59): /splits names a split, /rows cannot read one (with
    # `preview` true it answers 501, only /first-rows works), and the raw files were refused because the check said
    # the viewer has the dataset
    tree = [{"type": "file", "path": "data.csv", "size": 10}]
    hub = Hub(
        info=info(),
        splits=splits(("default", "train")),
        size=size(),
        tree=httpx2.Response(200, content=json.dumps(tree).encode()),
        **{"is-valid": answer({"preview": preview, "viewer": False})}
    )
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert (inspect["viewer"], inspect["splits"]) == (False, [])
    assert inspect["files"] == [{"path": "data.csv", "size": 10}]


def test_a_viewer_that_reads_rows_but_has_no_preview_keeps_its_splits(run):
    body = {"preview": False, "viewer": True}
    hub = Hub(info=info(), splits=splits(("d", "train")), size=size(("d", "train", 1)), **{"is-valid": answer(body)})
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert inspect["viewer"] is True


def test_inspect_fineweb2(run):
    hub = fineweb()
    task, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert task == "hub.tasks.inspect_ready"
    assert {k: v for k, v in inspect.items() if k != "splits"} == {
        "revision_sha": SHA,
        "private": False,
        "gated": False,
        "license": "odc-by",
        "viewer": True,
    }
    # the recorded /splits lists the first 20 splits of the dataset; /size knows other ones
    assert len(inspect["splits"]) == 20
    assert inspect["splits"][0] == {"config": "aai_Latn", "split": "test", "num_rows": None}
    assert hub.paths == [
        ("huggingface.co", "/api/datasets/HuggingFaceFW/fineweb-2"),
        ("datasets-server.huggingface.co", "/splits"),
        ("datasets-server.huggingface.co", "/size"),
        ("datasets-server.huggingface.co", "/is-valid"),
    ]
    assert hub.fake.requests[0].url.params.get_list("expand") == ["sha", "private", "gated", "cardData"]
    assert hub.fake.requests[1].url.params["dataset"] == REPO
    assert not any("authorization" in request.headers for request in hub.fake.requests)


def test_inspect_takes_the_row_counts_from_size(run):
    hub = Hub(
        info=info(), splits=splits(("trp_Latn", "train"), ("trp_Latn", "test")), size=size(("trp_Latn", "train", 222))
    )
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert inspect["splits"] == [
        {"config": "trp_Latn", "split": "train", "num_rows": 222},
        {"config": "trp_Latn", "split": "test", "num_rows": None},
    ]


def test_inspect_of_a_revision_asks_for_it(run):
    hub = Hub(info=info(), splits=splits(("d", "train")), size=size(("d", "train", 1)))
    run("hubio.inspect", inspect_spec(revision="refs/pr/1"), hub)
    assert hub.fake.requests[0].url.raw_path.startswith(
        b"/api/datasets/HuggingFaceFW/fineweb-2/revision/refs%2Fpr%2F1?"
    )


def test_a_revision_the_viewer_does_not_serve_has_no_viewer(run):
    hub = Hub(info=info(sha=OTHER_SHA), splits=splits(("d", "train")), size=size(("d", "train", 1)))
    _, (inspect,) = run("hubio.inspect", inspect_spec(revision="old"), hub)
    assert (inspect["revision_sha"], inspect["viewer"], inspect["splits"]) == (OTHER_SHA, False, [])


@pytest.mark.parametrize("changes", [{}, {"revision": "main"}, {"revision": "refs/heads/main"}])
@pytest.mark.parametrize("behind", ["splits", "size"])
@pytest.mark.parametrize("revision", [OTHER_SHA, None])
def test_a_viewer_behind_main_fails_the_job_and_is_not_recorded_as_no_viewer(run, changes, behind, revision):
    answers = {"info": info(), "splits": splits(("d", "train")), "size": size(("d", "train", 1))}
    answers[behind] = answer({"splits": [{"config": "d", "split": "train"}], "size": {"splits": []}}, revision=revision)
    task, (code, _) = run("hubio.inspect", inspect_spec(**changes), Hub(**answers))
    assert (task, code) == ("hub.tasks.job_failed", "viewer_behind")


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_of_the_viewer_for_an_open_dataset_fails_the_job(run, status):
    hub = Hub(info=info(), splits=answer({"error": "no"}, status, revision=None))
    task, (code, _) = run("hubio.inspect", inspect_spec(), hub)
    assert (task, code) == ("hub.tasks.job_failed", "not_accessible")


@pytest.mark.parametrize("changes", [{"gated": "manual"}, {"private": True}])
def test_a_refusal_of_the_viewer_for_a_closed_dataset_is_no_viewer(run, changes):
    hub = Hub(info=info(**changes), splits=answer({"error": "no"}, 401, revision=None))
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert (inspect["viewer"], inspect["splits"]) == (False, [])


def partial_size(partial, *rows):
    listed = [{"dataset": REPO, "config": c, "split": s, "num_rows": n, "estimated_num_rows": e} for c, s, n, e in rows]
    return answer({"size": {"splits": listed}, "partial": partial})


def test_a_partly_converted_split_is_flagged_with_the_estimate(run):
    hub = Hub(
        info=info(),
        splits=splits(("d", "train"), ("d", "test")),
        size=partial_size(True, ("d", "train", 100, 5000), ("d", "test", 7, None)),
    )
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert inspect["splits"] == [
        {"config": "d", "split": "train", "num_rows": 100, "partial": True, "estimated_num_rows": 5000},
        {"config": "d", "split": "test", "num_rows": 7},
    ]


def test_a_partial_size_without_an_estimate_flags_every_split(run):
    hub = Hub(info=info(), splits=splits(("d", "train")), size=partial_size(True, ("d", "train", 100, None)))
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert inspect["splits"] == [{"config": "d", "split": "train", "num_rows": 100, "partial": True}]


def test_inspect_of_a_gated_dataset_without_a_token(run):
    hub = Hub(
        info=recorded("hub_api_dataset__bigcode_the-stack__no_token"),
        splits=recorded("splits__bigcode_the-stack__no_token"),
    )
    task, (inspect,) = run("hubio.inspect", inspect_spec(repo_id="bigcode/the-stack"), hub)
    assert task == "hub.tasks.inspect_ready"
    assert inspect["gated"] is True
    assert inspect["license"] == "other"
    assert (inspect["viewer"], inspect["splits"]) == (False, [])


@pytest.mark.parametrize(
    "card, expected",
    [
        ({}, None),
        (None, None),
        ({"license": ["mit", "cc0-1.0"]}, "mit, cc0-1.0"),
        ({"license": "x" * 300}, "x" * 100),
        ({"license": {"odd": 1}}, None),
        ({"license": "a\x00b\ud800"}, "a�b�"),
    ],
)
def test_the_licence_comes_from_the_card(run, card, expected):
    hub = Hub(info=info(cardData=card), splits=splits(), size=size())
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert inspect["license"] == expected


def test_split_names_the_contract_cannot_hold_are_left_out_and_the_list_is_limited(run):
    many = [("c%d" % i, "train") for i in range(5100)]
    hub = Hub(info=info(), splits=splits(("bad\nname", "train"), ("x" * 201, "train"), *many), size=size())
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert len(inspect["splits"]) == 5000
    assert inspect["splits"][0]["config"] == "c0"


@pytest.mark.parametrize(
    "answers, code",
    [
        ({"info": answer({"error": "Repository not found"}, 401, revision=None)}, "not_accessible"),
        ({"info": answer({"error": "Revision not found"}, 404, revision=None)}, "not_found"),
        ({"info": answer({}, 429, revision=None)}, "rate_limited"),
        ({"info": answer({}, 503, revision=None)}, "unavailable"),
        ({"info": answer({"sha": "main"}, revision=None)}, "bad_response"),
        ({"info": httpx2.Response(200, content=b"<html>")}, "bad_response"),
        ({"info": httpx2.Response(200, content=b"[1]")}, "bad_response"),
        ({"info": info(), "splits": answer({}, 429)}, "rate_limited"),
        ({"info": info(), "splits": answer({}, 503)}, "unavailable"),
        ({"info": info(), "splits": answer({"splits": "no"})}, "bad_response"),
        ({"info": info(), "splits": splits(("d", "train")), "size": answer({}, 502)}, "unavailable"),
    ],
)
def test_inspect_failures(run, answers, code):
    task, (sent_code, message) = run("hubio.inspect", inspect_spec(), Hub(**answers))
    assert (task, sent_code) == ("hub.tasks.job_failed", code)
    assert message and len(message) <= 500
    assert "http" not in message


def test_a_dataset_without_a_viewer_is_still_reported(run):
    hub = Hub(info=info(), splits=answer({"error": "not supported"}, 501))
    _, (inspect,) = run("hubio.inspect", inspect_spec(), hub)
    assert (inspect["viewer"], inspect["splits"]) == (False, [])


def test_a_429_is_tried_again(run):
    pending = [answer({}, 429), splits(("d", "train"))]
    hub = Hub(info=info(), splits=lambda: pending.pop(0), size=size(("d", "train", 1)))
    task, _ = run("hubio.inspect", inspect_spec(), hub)
    assert task == "hub.tasks.inspect_ready"
    assert hub.slept == [10]


# ---- preview ----


def rows(features, *values, revision=SHA):
    described = [{"feature_idx": i, "name": name, "type": kind} for i, (name, kind) in enumerate(features)]
    listed = [{"row_idx": i, "row": row, "truncated_cells": []} for i, row in enumerate(values)]
    return answer({"features": described, "rows": listed, "num_rows_total": len(listed)}, revision=revision)


STRING = {"dtype": "string", "_type": "Value"}


def test_preview_of_the_recording(run):
    hub = Hub(rows=recording("rows__HuggingFaceFW_fineweb-2__trp_Latn_train_0_5"))
    task, (preview,) = run("hubio.preview", preview_spec(), hub)
    assert task == "hub.tasks.preview_ready"
    assert [c["name"] for c in preview["columns"]][:2] == ["text", "id"]
    assert {"name": "language_score", "type": "float64"} in preview["columns"]
    assert len(preview["rows"]) == 5
    assert preview["rows"][0]["language"] == "trp"
    [request] = hub.fake.requests
    assert (request.url.host, request.url.path) == ("datasets-server.huggingface.co", "/rows")
    assert dict(request.url.params) == {
        "dataset": REPO,
        "config": "trp_Latn",
        "split": "train",
        "offset": "0",
        "length": "20",
    }


def test_preview_names_labels_and_flattens_translations(run):
    features = [
        ("translation", {"languages": ["en", "bn"], "_type": "Translation"}),
        ("label", {"names": ["neg", "pos"], "_type": "ClassLabel"}),
    ]
    hub = Hub(rows=rows(features, {"translation": {"en": "water", "bn": "জল"}, "label": 1}))
    _, (preview,) = run("hubio.preview", preview_spec(), hub)
    assert preview == {
        "columns": [
            {"name": "translation_en", "type": "string"},
            {"name": "translation_bn", "type": "string"},
            {"name": "label", "type": "class_label"},
        ],
        "rows": [{"translation_en": "water", "translation_bn": "জল", "label": "pos"}],
    }


def test_preview_cuts_cells_and_limits_rows(run):
    features = [
        ("text", STRING),
        ("list", {"feature": STRING, "_type": "List"}),
        ("t" * 5, {"dtype": "int64", "_type": "Value"}),
    ]
    many = [{"text": "আ" * 20000, "list": ["b" * 5000], "ttttt": i} for i in range(25)]
    _, (preview,) = run("hubio.preview", preview_spec(), Hub(rows=rows(features, *many)))
    assert len(preview["rows"]) == 20
    assert preview["rows"][0]["text"] == "আ" * 1000
    assert len(preview["rows"][0]["list"]) == 1000


def test_hostile_cells_survive_as_text(run):
    features = [
        ("a", STRING),
        ("b", STRING),
        ("big", {"dtype": "int64", "_type": "Value"}),
        ("x", {"dtype": "float64", "_type": "Value"}),
    ]
    row = {"a": "<script>alert(1)</script>", "b": "n\x00ul\ud800", "big": 2**63, "x": float("nan")}
    _, (preview,) = run("hubio.preview", preview_spec(), Hub(rows=rows(features, row)))
    assert preview["rows"] == [{"a": "<script>alert(1)</script>", "b": "n�ul�", "big": str(2**63), "x": None}]


@pytest.mark.parametrize(
    "response, code",
    [
        (recorded("rows__bigcode_the-stack__no_token"), "not_accessible"),
        (rows([("text", STRING)], {"text": "a"}, revision=OTHER_SHA), "source_changed"),
        (rows([("text", STRING)], {"text": "a"}, revision=None), "source_changed"),
        (answer({"error": "not found"}, 404), "viewer_unavailable"),
        (answer({"error": "no parquet"}, 501), "viewer_unavailable"),
        (answer({}, 429), "rate_limited"),
        (answer({}, 503), "unavailable"),
        (answer({"rows": []}), "bad_response"),
        (answer({"features": [{"name": 1}], "rows": []}), "bad_response"),
        (answer({"features": [], "rows": [1]}), "bad_response"),
    ],
)
def test_preview_failures(run, response, code):
    task, (sent_code, _) = run("hubio.preview", preview_spec(), Hub(rows=response))
    assert (task, sent_code) == ("hub.tasks.job_failed", code)


def test_an_answer_over_the_size_limit(run, monkeypatch):
    from hubio import viewer

    monkeypatch.setattr(viewer, "MAX_ROWS_BYTES", 100)
    task, (code, _) = run("hubio.preview", preview_spec(), Hub(rows=rows([("text", STRING)], {"text": "a" * 200})))
    assert (task, code) == ("hub.tasks.job_failed", "too_large")


def test_a_network_failure(run):
    def refuse():
        raise httpx2.ConnectError("no route")

    task, (code, _) = run("hubio.preview", preview_spec(), Hub(rows=refuse))
    assert (task, code) == ("hub.tasks.job_failed", "network")


def test_an_unforeseen_error_is_reported_without_its_text(run, monkeypatch, caplog):
    from hubio import viewer

    def broken(http, spec):
        raise KeyError("https://huggingface.co/x?signature=abc hf_secretsecretsecret")

    monkeypatch.setattr(viewer, "preview", broken)
    task, (code, message) = run("hubio.preview", preview_spec(), Hub())
    assert (task, code) == ("hub.tasks.job_failed", "internal")
    assert "signature" not in message + caplog.text and "hf_" not in message + caplog.text


def test_the_time_limit_is_reported(run, monkeypatch):
    from celery.exceptions import SoftTimeLimitExceeded

    from hubio import viewer

    def slow(http, spec):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(viewer, "preview", slow)
    task, (code, _) = run("hubio.preview", preview_spec(), Hub())
    assert (task, code) == ("hub.tasks.job_failed", "timeout")


@pytest.mark.parametrize(
    "name, spec", [("hubio.inspect", inspect_spec(token="x")), ("hubio.preview", preview_spec(revision_sha="main"))]
)
def test_a_message_the_contract_refuses_does_nothing(monkeypatch, name, spec):
    from hubio import contract

    sent = []
    monkeypatch.setattr(app, "send_task", lambda *args, **kwargs: sent.append(args))
    monkeypatch.setattr(tasks, "new_http", lambda: pytest.fail("no request"))
    with pytest.raises(contract.ContractError):
        app.tasks[name](spec)
    assert sent == []


def test_the_real_client_has_no_token():
    http = tasks.new_http()
    try:
        assert http._token is None
    finally:
        http.close()


# ---- hostile sizes ----


def test_the_answers_are_capped_below_what_the_container_holds():
    from hubio import viewer

    assert viewer.MAX_ROWS_BYTES == 8 * 1024**2
    assert viewer.MAX_JSON_BYTES == 4 * 1024**2


def test_an_answer_of_very_many_tiny_values_is_refused_before_it_is_parsed(run, monkeypatch):
    from hubio import viewer

    content = b'{"features":[],"rows":[' + b"{}," * 1_100_000 + b"{}]}"
    response = httpx2.Response(200, headers={"x-revision": SHA}, content=content)
    monkeypatch.setattr(viewer.json, "loads", lambda *a, **k: pytest.fail("parsed"))
    hub = Hub(rows=response)
    monkeypatch.setattr(tasks, "new_http", hub.http)
    sent = []
    monkeypatch.setattr(app, "send_task", lambda task, args, queue: sent.append((task, args)))
    app.tasks["hubio.preview"](preview_spec())
    monkeypatch.undo()
    assert sent[-1][0] == "hub.tasks.job_failed" and sent[-1][1][1] == "too_large"


def test_a_row_that_would_grow_without_bound_fails_the_preview(run):
    features = [("tags", {"feature": {"names": ["n" * 1_000_000], "_type": "ClassLabel"}, "_type": "List"})]
    task, (code, _) = run("hubio.preview", preview_spec(), Hub(rows=rows(features, {"tags": [0] * 100_000})))
    assert (task, code) == ("hub.tasks.job_failed", "too_large")


def test_a_long_job_keeps_sending_heartbeats(monkeypatch):
    """The Django side takes a job without one for 10 minutes for lost, and a few slow calls can take longer."""
    sent = []
    monkeypatch.setattr(app, "send_task", lambda task, args, queue: sent.append(task))
    monkeypatch.setattr(tasks, "new_http", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(tasks, "HEARTBEAT_SECONDS", 0.01)

    def slow(http, spec):
        deadline = time.monotonic() + 5
        while sent.count("hub.tasks.heartbeat") < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        raise viewer.Failure("unavailable")

    monkeypatch.setattr(viewer, "inspect", slow)
    app.tasks["hubio.inspect"](inspect_spec())
    assert sent.count("hub.tasks.heartbeat") >= 3
    assert sent[-1] == "hub.tasks.job_failed"
    count = len(sent)
    time.sleep(0.1)
    assert len(sent) == count


# ---- the cancel flag (card P4-2b; K-p4-3a-2) ----


CANCEL = f"hubjob:{JOB_KEY}:cancel"


@pytest.mark.parametrize("name, make", [("hubio.inspect", inspect_spec), ("hubio.preview", preview_spec)])
def test_a_check_or_preview_cancelled_while_it_waited_reads_nothing(run, flags, name, make):
    flags.set(CANCEL, "1")
    hub = fineweb()
    task, args = run(name, make(), hub)
    assert (task, args) == ("hub.tasks.job_failed", ["cancelled", viewer.MESSAGES["cancelled"]])
    assert hub.paths == []


def test_an_inspect_stops_between_its_calls(run, flags):
    def cancel_then(response):
        def give():
            flags.set(CANCEL, "1")
            return response

        return give

    hub = fineweb()
    hub.answers["info"] = cancel_then(hub.answers["info"])
    task, args = run("hubio.inspect", inspect_spec(), hub)
    assert task == "hub.tasks.job_failed" and args[0] == "cancelled"
    assert len(hub.paths) == 1
