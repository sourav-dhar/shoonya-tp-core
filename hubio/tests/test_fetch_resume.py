"""`hubio.fetch` against a made-up Hub and viewer (`fake_hf`): chunk files, messages, filters, budgets, errors,
cancel and resume. Every test runs the Celery task; nothing reaches a network."""

import json

import httpx2
import pytest

from hubio import contract, egress, fetch, tasks, viewer
from hubio.app import app
from hubio.egress import HubHttp
from hubio.jobs import JobDirs

from conftest import FakeRedis, Resolver, recorded
from fake_hf import CONFIG, FEATURES, REPO, SHA, SPLIT, FakeHf, answer, default_row, value

JOB_KEY = "0123456789ab4cde8f0123456789abcd"
CANCEL = f"hubjob:{JOB_KEY}:cancel"


class Crash(BaseException):
    """The worker dies: not an Exception, so nothing in hub-io answers for it."""


class Clock:
    def __init__(self):
        self.now, self.slept = 1000.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Run:
    def __init__(self, monkeypatch, tmp_path):
        self.sent, self.redis, self.clock = [], FakeRedis(), Clock()
        self.dirs = JobDirs(root=tmp_path, min_free=0)
        self.hub = None
        self.waits = []
        monkeypatch.setattr(app, "send_task", self._send)
        monkeypatch.setattr(tasks, "redis_client", lambda: self.redis)
        monkeypatch.setattr(tasks, "new_job_dirs", lambda: self.dirs)
        monkeypatch.setattr(
            tasks, "new_http",
            lambda: HubHttp(transport=self.hub.transport, resolve=Resolver(), sleep=self.waits.append),
        )
        monkeypatch.setattr(fetch, "sleep", self.clock.sleep)
        monkeypatch.setattr(fetch, "clock", self.clock)

    def _send(self, name, args, queue):
        assert queue == "default"
        self.sent.append((name, json.loads(json.dumps(list(args)))))

    def __call__(self, hub, **changes):
        """Run the task once; the messages of this run, without heartbeats."""
        self.hub, before = hub, len(self.sent)
        app.tasks["hubio.fetch"](spec(**changes))
        return [message for message in self.sent[before:] if message[0] != "hub.tasks.heartbeat"]

    def files(self):
        return {path.name: path.read_bytes() for path in sorted(self.dirs.path(JOB_KEY).glob("chunk-*"))}

    def rows(self):
        """The rows of all chunk files, in order."""
        directory = self.dirs.path(JOB_KEY)
        names = sorted(directory.glob("chunk-*.jsonl"), key=lambda path: int(path.stem.split("-")[1]))
        return [json.loads(line) for path in names for line in path.read_bytes().split(b"\n") if line]


def run_in(monkeypatch, directory):
    """A second job volume in the same test."""
    directory.mkdir()
    return Run(monkeypatch, directory)


@pytest.fixture
def run(monkeypatch, tmp_path):
    return Run(monkeypatch, tmp_path)


def spec(row_cap=50, mode="head", seed=7, block_size=100, filters=(), mapping=None, **changes):
    made = {
        "job_id": 9,
        "job_key": JOB_KEY,
        "repo_id": REPO,
        "revision_sha": SHA,
        "config": CONFIG,
        "split": SPLIT,
        "mapping": mapping or {"columns": {"text": "text", "url": "source_url"}, "text_column": "text",
                               "external_id_column": "id"},
        "options": {"row_cap": row_cap, "mode": mode, "seed": seed, "block_size": block_size,
                    "filters": list(filters)},
    }
    return dict(made, **changes)


def chunk_messages(messages):
    return [(args[1], args[2]) for name, args in messages if name == "hub.tasks.ingest_chunk"]


def summary(messages):
    name, args = messages[-1]
    assert name == "hub.tasks.fetch_finished", messages[-1]
    return args[1]


def failure(messages):
    name, args = messages[-1]
    assert name == "hub.tasks.job_failed", messages[-1]
    assert args[2] == viewer.MESSAGES[args[1]]
    assert not any(message == "hub.tasks.fetch_finished" for message, _ in messages)
    return args[1]


def indexes(rows):
    return [row["row_index"] for row in rows]


# ---- chunks and messages ----


def test_fetch_writes_chunks_and_messages(run):
    hub = FakeHf(num_rows=222)
    messages = run(hub, row_cap=50, mode="random")
    assert chunk_messages(messages) == [(0, {"rows": 50, "fetched": 50, "filtered_out": 0})]
    assert summary(messages) == {"requested": 50, "found": 50, "chunks": 1}
    rows = run.rows()
    assert len(set(indexes(rows))) == 50
    assert sorted(indexes(rows)) == sorted(i for offset, n in hub.calls for i in range(offset, offset + n))
    first = rows[0]
    row = default_row(first["row_index"])
    assert first["cells"] == {"id": row["id"], "text": row["text"], "url": row["url"]}
    for name, args in messages:
        contract.validate(name, args)
    for each in rows:
        import jsonschema

        jsonschema.Draft202012Validator({"$defs": contract.load()["$defs"], **contract.load()["$defs"]["chunk_row"]}
                                        ).validate(each)


def test_the_same_seed_gives_the_same_rows_and_another_seed_others(run, tmp_path, monkeypatch):
    run(FakeHf(num_rows=5000), mode="spread", block_size=10, row_cap=30)
    first = run.rows()
    assert len(run.hub.calls) == 3 and all(offset % 10 == 0 and n == 10 for offset, n in run.hub.calls)
    again = run_in(monkeypatch, tmp_path / "again")
    again(FakeHf(num_rows=5000), mode="spread", block_size=10, row_cap=30)
    assert again.rows() == first
    other = run_in(monkeypatch, tmp_path / "other")
    other(FakeHf(num_rows=5000), mode="spread", block_size=10, row_cap=30, seed=8)
    assert indexes(other.rows()) != indexes(first)


def test_the_hub_sha_is_read_before_any_row(run):
    hub = FakeHf()
    run(hub, row_cap=5)
    assert hub.paths == [f"/api/datasets/{REPO}", "/size", "/rows"]
    assert hub.calls == [(0, 5)]


def test_the_recorded_rows_of_fineweb2(run):
    """P0-2's recording of `/rows?offset=0&length=5`; its `x-revision` header was not kept."""
    sha = "af9c13333eb981300149d5ca60a8e9d659b276b9"
    response = recorded("rows__HuggingFaceFW_fineweb-2__trp_Latn_train_0_5")
    response.headers["x-revision"] = sha
    hub = FakeHf(num_rows=222, sha=sha, on_rows=lambda offset, length: response)
    messages = run(
        hub, row_cap=5, revision_sha=sha,
        mapping={"columns": {"text": "text", "url": "source_url"}, "text_column": "text", "external_id_column": "id"},
    )
    assert summary(messages) == {"requested": 5, "found": 5, "chunks": 1}
    assert indexes(run.rows()) == [0, 1, 2, 3, 4]
    assert all(row["cells"]["text"] and row["cells"]["id"] for row in run.rows())


def test_chunks_hold_500_rows_and_are_numbered_from_zero(run):
    messages = run(FakeHf(num_rows=3000), row_cap=1200)
    assert [(n, counts["rows"]) for n, counts in chunk_messages(messages)] == [(0, 500), (1, 500), (2, 200)]
    assert summary(messages) == {"requested": 1200, "found": 1200, "chunks": 3}
    assert indexes(run.rows()) == list(range(1200))
    assert sorted(run.files()) == ["chunk-0.jsonl", "chunk-1.jsonl", "chunk-2.jsonl"]


def test_long_runs_of_small_calls_flush_so_that_progress_is_seen(run, monkeypatch):
    monkeypatch.setattr(fetch, "CALLS_PER_CHUNK", 3)
    messages = run(FakeHf(num_rows=100), row_cap=50, mode="spread", block_size=5)
    assert [counts["rows"] for _, counts in chunk_messages(messages)] == [15, 15, 15, 5]


def test_a_chunk_is_cut_before_it_grows_too_large(run, monkeypatch):
    monkeypatch.setattr(fetch, "CHUNK_BYTES", 2000)
    messages = run(FakeHf(num_rows=100), row_cap=40)
    assert len(chunk_messages(messages)) > 2
    assert all(len(data) <= 2000 for data in run.files().values())
    assert indexes(run.rows()) == list(range(40))


def test_calls_are_paced(run):
    run(FakeHf(num_rows=1000), row_cap=300)
    # /size and three /rows: 2.5 s from one viewer call to the next
    assert run.clock.slept == [fetch.PACE_SECONDS] * 3 and fetch.PACE_SECONDS >= 2.5


def test_fewer_rows_than_asked_for(run):
    messages = run(FakeHf(num_rows=7), row_cap=50, mode="random")
    assert summary(messages) == {"requested": 50, "found": 7, "chunks": 1}
    assert sorted(indexes(run.rows())) == list(range(7))


def test_an_empty_split(run):
    messages = run(FakeHf(num_rows=0), row_cap=50)
    assert summary(messages) == {"requested": 50, "found": 0, "chunks": 0}
    assert chunk_messages(messages) == []


def test_a_partial_split_is_sampled_within_what_can_be_read_and_reported(run):
    hub = FakeHf(num_rows=300, partial=True, estimated=10**9)
    messages = run(hub, row_cap=50, mode="random")
    assert summary(messages) == {"requested": 50, "found": 50, "chunks": 1, "partial": True}
    assert max(offset + n for offset, n in hub.calls) <= 300


def test_a_complete_split_beside_one_read_in_part_is_not_reported_as_partial(run):
    """As the real viewer answers for allenai/c4 `en`: `train` is cut, `validation` is complete, and `partial` is true
    for the answer as a whole."""
    messages = run(FakeHf(num_rows=300, cut_elsewhere=10**9), row_cap=50)
    assert summary(messages) == {"requested": 50, "found": 50, "chunks": 1}


def test_a_partial_answer_without_any_estimate_counts_for_the_split(run):
    messages = run(FakeHf(num_rows=300, partial=True), row_cap=50)
    assert summary(messages)["partial"] is True


# ---- filters and the call budget ----


def score(minimum):
    return {"column": "language_score", "op": "min", "value": minimum}


def test_filters_and_call_budget(run, monkeypatch):
    monkeypatch.setattr(fetch, "CALL_BUDGET", 3)
    hub = FakeHf(num_rows=1000)  # one row in ten passes
    messages = run(hub, row_cap=100, filters=[score(0.9)])
    assert len(hub.calls) == 3
    assert chunk_messages(messages) == [(0, {"rows": 30, "fetched": 300, "filtered_out": 270})]
    assert summary(messages) == {"requested": 100, "found": 30, "chunks": 1}
    assert indexes(run.rows()) == list(range(9, 300, 10))


def test_filters_stop_as_soon_as_enough_rows_are_found(run):
    hub = FakeHf(num_rows=1000)
    messages = run(hub, row_cap=15, filters=[score(0.9)])
    assert hub.calls == [(0, 100), (100, 100)]
    assert chunk_messages(messages) == [(0, {"rows": 15, "fetched": 150, "filtered_out": 135})]


def test_nothing_passes_the_filters(run):
    messages = run(FakeHf(num_rows=200), row_cap=10, filters=[score(5)])
    assert chunk_messages(messages) == [(0, {"rows": 0, "fetched": 200, "filtered_out": 200})]
    assert summary(messages) == {"requested": 10, "found": 0, "chunks": 1}
    assert run.files() == {"chunk-0.jsonl": b""}


@pytest.mark.parametrize(
    "op, column, wanted, kept",
    [
        ("min", "number", 2, [2, 3]),
        ("max", "number", 1, [0, 1]),
        ("len_min", "text", 3, [2, 3]),
        ("len_max", "text", 2, [0, 1]),
        ("equals", "text", "xxx", [2]),
        ("equals", "number", 1, [1]),
        ("equals", "kind", "good", [1, 3]),  # a label name
        ("min", "text", 1, []),  # not a number
        ("len_min", "number", 0, []),  # not a text
    ],
)
def test_filter_operations(run, op, column, wanted, kept):
    features = FEATURES + [
        {"name": "number", "type": value("int64")},
        {"name": "kind", "type": {"_type": "ClassLabel", "names": ["bad", "good"]}},
    ]

    def row(index):
        return dict(default_row(index), text="x" * (index + 1), number=index, kind=index % 2)

    run(FakeHf(num_rows=4, row=row, features=features), filters=[{"column": column, "op": op, "value": wanted}])
    assert indexes(run.rows()) == kept


@pytest.mark.parametrize("op, wanted, kept", [("min", 0, [0]), ("max", 0, [1]), ("equals", 5, [])])
def test_a_whole_number_too_large_for_a_float_can_be_filtered(run, op, wanted, kept):
    features = FEATURES + [{"name": "number", "type": value("int64")}]
    hub = FakeHf(
        num_rows=2, features=features,
        row=lambda i: dict(default_row(i), number=10**400 if i == 0 else -(10**400)),
    )
    messages = run(hub, filters=[{"column": "number", "op": op, "value": wanted}])
    assert summary(messages)["found"] == len(kept)
    assert indexes(run.rows()) == kept


def test_flattened_columns_and_label_names_are_mapped(run):
    features = [
        {"name": "translation", "type": {"_type": "Translation", "languages": ["en", "trp"]}},
        {"name": "kind", "type": {"_type": "ClassLabel", "names": ["bad", "good"]}},
        {"name": "tokens", "type": {"_type": "List", "feature": value("string")}},
    ]
    hub = FakeHf(
        num_rows=1, features=features,
        row=lambda i: {"translation": {"en": "hello", "trp": "khulumkha"}, "kind": 1, "tokens": ["a"]},
    )
    columns = {"translation_trp": "text", "translation_en": "english", "kind": "kind", "tokens": "tokens"}
    run(hub, mapping={"columns": columns, "text_column": "translation_trp"})
    assert run.rows() == [
        {"row_index": 0, "cells": {"translation_trp": "khulumkha", "translation_en": "hello", "kind": "good",
                                   "tokens": '["a"]'}}
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"mapping": {"columns": {"body": "text"}, "text_column": "body"}},
        {"mapping": {"columns": {"text": "text"}, "text_column": "text", "external_id_column": "nope"}},
        {"filters": [{"column": "nope", "op": "min", "value": 1}]},
    ],
)
def test_a_column_that_is_not_in_the_dataset_fails_the_job(run, changes):
    assert failure(run(FakeHf(), **changes)) == "bad_mapping"
    assert run.files() == {}


# ---- hostile and large data ----


def test_hostile_cells_survive_as_text(run):
    hostile = '<script>alert(1)</script><img src=x onerror=1> =cmd|" /C calc"!A0 \u2028\x85'

    def row(index):
        return {
            "id": 10**120,
            "text": [hostile, "a\x00b\ud800c", "y" * 200_000, "ok"][index],
            "url": float("nan"),
            "language_score": 1,
        }

    messages = run(FakeHf(num_rows=4, row=row), row_cap=4)
    rows = run.rows()
    assert rows[0]["cells"]["text"] == hostile
    assert rows[1]["cells"]["text"] == "a\ufffdb\ufffdc"
    # over the 100,000 characters Django keeps, so that Django sees it was cut
    assert rows[2]["cells"]["text"] == "y" * 100_001
    assert rows[3]["cells"]["url"] is None
    assert rows[0]["cells"]["id"] == str(10**120)
    assert chunk_messages(messages) == [
        (0, {"rows": 4, "fetched": 4, "filtered_out": 0, "replaced_characters": 2})
    ]
    data = run.files()["chunk-0.jsonl"]
    assert data.count(b"\n") == 4 and len(data.decode("utf-8").splitlines()) == 4


@pytest.mark.parametrize(
    "large",
    [
        {"text": ["a"] * 250_000},  # more values than one row may hold (hubio.columns.RowTooLarge)
        {"text": "," * 150_000, "url": "," * 150_000},  # Django counts commas: over its limit for one line
    ],
)
def test_a_row_django_would_refuse_is_skipped_and_counted(run, large):
    features = FEATURES[:3]

    def row(index):
        return dict({"id": "x", "text": "fine", "url": "u"}, **(large if index == 1 else {}))

    messages = run(FakeHf(num_rows=3, row=row, features=features))
    assert indexes(run.rows()) == [0, 2]
    assert chunk_messages(messages) == [(0, {"rows": 2, "fetched": 3, "filtered_out": 0, "errors": 1})]
    assert summary(messages) == {"requested": 50, "found": 2, "chunks": 1}


def test_a_row_whose_line_is_over_8_mib_is_skipped(run, monkeypatch):
    monkeypatch.setattr(fetch, "MAX_LINE_BYTES", 500)
    hub = FakeHf(num_rows=3, row=lambda i: dict(default_row(i), text="z" * (1000 if i == 1 else 10)))
    messages = run(hub)
    assert indexes(run.rows()) == [0, 2]
    assert chunk_messages(messages)[0][1]["errors"] == 1


def test_a_column_that_is_not_mapped_does_not_count_against_a_row(run):
    features = FEATURES[:2] + [{"name": "blob", "type": {"_type": "List", "feature": value("string")}}]
    hub = FakeHf(num_rows=2, features=features, row=lambda i: {"id": "x", "text": "fine", "blob": ["a"] * 250_000})
    messages = run(hub, mapping={"columns": {"text": "text"}, "text_column": "text"})
    assert summary(messages)["found"] == 2


def test_an_answer_that_is_too_large_is_asked_for_again_in_halves(run, monkeypatch):
    monkeypatch.setattr(fetch, "MAX_RESPONSE_BYTES", 5000)
    hub = FakeHf(num_rows=200, row=lambda i: dict(default_row(i), text="z" * 100))
    messages = run(hub, row_cap=150)
    assert indexes(run.rows()) == list(range(150))
    assert summary(messages)["found"] == 150
    assert hub.calls[:3] == [(0, 100), (0, 50), (0, 25)]


def test_one_row_that_is_too_large_on_its_own_is_skipped(run, monkeypatch):
    monkeypatch.setattr(fetch, "MAX_RESPONSE_BYTES", 5000)
    hub = FakeHf(num_rows=8, row=lambda i: dict(default_row(i), text="z" * (9000 if i == 5 else 10)))
    messages = run(hub)
    assert indexes(run.rows()) == [0, 1, 2, 3, 4, 6, 7]
    assert chunk_messages(messages) == [(0, {"rows": 7, "fetched": 8, "filtered_out": 0, "errors": 1})]


# ---- errors ----


def html(status):
    return httpx2.Response(status, headers={"content-type": "text/html"}, content=b"<html>slow down</html>")


def test_429_then_success_waits(run):
    faults = [html(429), html(429)]
    hub = FakeHf(on_rows=lambda offset, length: faults.pop(0) if faults else None)
    assert summary(run(hub, row_cap=5))["found"] == 5
    assert run.waits == [10, 20]


def test_5xx_budget_exhausted_fails_cleanly_and_keeps_the_rows_read(run):
    hub = FakeHf(num_rows=1000, on_rows=lambda offset, length: html(503) if offset >= 100 else None)
    messages = run(hub, row_cap=300)
    assert failure(messages) == "unavailable"
    assert chunk_messages(messages) == [(0, {"rows": 100, "fetched": 100, "filtered_out": 0})]
    assert run.waits == [1, 2, 4, 8]


def test_a_broken_connection_is_tried_again(run):
    faults = [httpx2.ConnectError("boom"), httpx2.ReadError("boom")]

    def on_rows(offset, length):
        if faults:
            raise faults.pop(0)

    assert summary(run(FakeHf(on_rows=on_rows), row_cap=5))["found"] == 5


def test_a_lost_connection_keeps_the_rows_read(run):
    def on_rows(offset, length):
        if offset >= 100:
            raise httpx2.ConnectError("boom")

    messages = run(FakeHf(num_rows=1000, on_rows=on_rows), row_cap=300)
    assert failure(messages) == "network"
    assert chunk_messages(messages) == [(0, {"rows": 100, "fetched": 100, "filtered_out": 0})]


def test_a_connection_that_stays_broken_fails_the_job(run):
    def on_rows(offset, length):
        raise httpx2.ConnectError("boom")

    hub = FakeHf(on_rows=on_rows)
    assert failure(run(hub)) == "network"
    assert len(hub.calls) == 4


def test_source_changed_between_inspect_and_fetch_fails(run):
    hub = FakeHf(sha="d" * 40)
    assert failure(run(hub)) == "source_changed"
    assert hub.calls == []


def test_an_answer_from_another_commit_fails(run):
    hub = FakeHf(num_rows=1000, on_rows=lambda offset, length: answer({"rows": []}, revision="d" * 40))
    assert failure(run(hub)) == "source_changed"


def test_gated_dataset_without_token_gives_a_clear_error(run):
    assert failure(run(FakeHf(gated=True))) == "not_accessible"
    assert "Private and gated datasets cannot be read yet" in viewer.MESSAGES["not_accessible"]


@pytest.mark.parametrize("kept", [0, 3, 99])
def test_an_answer_with_fewer_rows_than_asked_for_fails(run, kept):
    """Rows left out of an answer would be missing from the sample without a word (review of pull request 44)."""

    def on_rows(offset, length):
        if offset:
            rows = [{"row_idx": i, "row": default_row(i)} for i in range(offset, offset + kept)]
            return answer({"features": FEATURES, "rows": rows})

    messages = run(FakeHf(num_rows=1000, on_rows=on_rows), row_cap=300)
    assert failure(messages) == "bad_response"
    assert chunk_messages(messages) == [(0, {"rows": 100, "fetched": 100, "filtered_out": 0})]


def test_an_answer_with_more_rows_than_asked_for_fails(run):
    rows = [{"row_idx": i, "row": default_row(i)} for i in range(9)]
    hub = FakeHf(on_rows=lambda offset, length: answer({"features": FEATURES, "rows": rows}))
    assert failure(run(hub, row_cap=5)) == "bad_response"


@pytest.mark.parametrize(
    "body",
    [
        {"features": FEATURES, "rows": []},
        {"rows": []},
        {"features": FEATURES, "rows": "no"},
        {"features": FEATURES, "rows": [{"row_idx": 99, "row": {}}]},
        {"features": FEATURES, "rows": [{"row_idx": 0, "row": "no"}]},
        {"features": FEATURES, "rows": ["no"]},
    ],
)
def test_an_answer_that_cannot_be_read_fails(run, body):
    hub = FakeHf(on_rows=lambda offset, length: answer(body))
    assert failure(run(hub, row_cap=1)) == "bad_response"


def test_a_full_disk_fails_the_job(run):
    run.dirs.job_budget = 100
    assert failure(run(FakeHf())) == "storage"


def test_the_time_limit_ends_the_job_with_what_was_found(run, monkeypatch):
    monkeypatch.setattr(fetch, "TIME_BUDGET_SECONDS", 6)
    messages = run(FakeHf(num_rows=10_000), row_cap=1000)
    assert summary(messages) == {"requested": 1000, "found": 300, "chunks": 1}


def test_the_time_budget_and_one_more_page_end_before_the_celery_time_limit():
    assert fetch.TIME_BUDGET_SECONDS + egress.REQUEST_DEADLINE_SECONDS <= app.conf.task_soft_time_limit - 300


def test_one_slow_page_cannot_carry_the_job_past_the_celery_time_limit(run):
    """A page that starts just in time may take its whole deadline, and must not then be tried again."""
    started = run.clock.now

    def on_rows(offset, length):
        if offset == 0:
            run.clock.now += fetch.TIME_BUDGET_SECONDS - 10
        else:
            run.clock.now += egress.REQUEST_DEADLINE_SECONDS
            raise httpx2.ReadError("slow")

    hub = FakeHf(num_rows=1000, on_rows=on_rows)
    assert failure(run(hub, row_cap=300)) == "network"
    assert len(hub.calls) == 2
    assert run.clock.now - started < app.conf.task_soft_time_limit - 300


# ---- cancel ----


def test_cancel_before_the_job_starts(run):
    run.redis.set(CANCEL, "1")
    hub = FakeHf()
    assert failure(run(hub)) == "cancelled"
    assert hub.paths == []


def test_cancel_between_calls(run):
    def on_rows(offset, length):
        run.redis.set(CANCEL, "1")

    hub = FakeHf(num_rows=1000, on_rows=on_rows)
    messages = run(hub, row_cap=500)
    assert failure(messages) == "cancelled"
    assert hub.calls == [(0, 100)]
    assert chunk_messages(messages) == []


# ---- resume ----


def crash_at(offset_at):
    def on_rows(offset, length):
        if offset >= offset_at:
            raise Crash

    return on_rows


def whole_run(monkeypatch, tmp_path, **options):
    reference = run_in(monkeypatch, tmp_path / "whole")
    messages = reference(FakeHf(num_rows=5000), **options)
    return reference.files(), chunk_messages(messages), summary(messages)


@pytest.mark.parametrize(
    "options, chunk_rows, crash_offset, resumed_at",
    [
        ({"row_cap": 2000}, 500, 1200, 1000),
        # every second row passes: the second chunk ends with row 159, in the middle of a call
        ({"row_cap": 150, "filters": [{"column": "language_score", "op": "min", "value": 0.5}],
          "mapping": {"columns": {"text": "text"}, "text_column": "text"}}, 40, 200, 160),
    ],
)
def test_resume_after_crash_continues_without_resending(
    monkeypatch, tmp_path, options, chunk_rows, crash_offset, resumed_at
):
    monkeypatch.setattr(fetch, "MAX_ROWS_PER_CHUNK", chunk_rows)
    files, messages, expected = whole_run(monkeypatch, tmp_path, **options)
    assert len(files) == 4
    run = run_in(monkeypatch, tmp_path / "crashed")
    with pytest.raises(Crash):
        run(FakeHf(num_rows=5000, on_rows=crash_at(crash_offset)), **options)
    before = chunk_messages(run.sent)
    assert [number for number, _ in before] == [0, 1]
    # Django deletes the chunks it has loaded
    for name in run.files():
        (run.dirs.path(JOB_KEY) / name).unlink()

    hub = FakeHf(num_rows=5000)
    after = run(hub, **options)
    assert before + chunk_messages(after) == messages
    assert summary(after) == expected
    assert run.files() == {name: files[name] for name in ("chunk-2.jsonl", "chunk-3.jsonl")}
    # nothing of the first two chunks is asked for again
    assert min(offset for offset, _ in hub.calls) == resumed_at


def test_a_crash_between_a_chunk_and_its_record_writes_and_sends_the_same_chunk_again(run, monkeypatch):
    real, crashes = app.send_task, [1]

    def send(name, args, queue):
        real(name, args, queue)
        if name == "hub.tasks.ingest_chunk" and args[1] == 1 and crashes:
            crashes.pop()
            raise Crash

    monkeypatch.setattr(app, "send_task", send)
    with pytest.raises(Crash):
        run(FakeHf(num_rows=5000), row_cap=1200)
    first = run.files()["chunk-1.jsonl"]
    messages = run(FakeHf(num_rows=5000), row_cap=1200)
    assert [number for number, _ in chunk_messages(messages)] == [1, 2]
    assert run.files()["chunk-1.jsonl"] == first
    assert indexes(run.rows()) == list(range(1200))


def test_the_call_budget_is_not_renewed_by_a_restart(run, monkeypatch):
    monkeypatch.setattr(fetch, "CALL_BUDGET", 8)
    with pytest.raises(Crash):
        run(FakeHf(num_rows=5000, on_rows=crash_at(700)), row_cap=2000)
    hub = FakeHf(num_rows=5000)
    assert summary(run(hub, row_cap=2000))["found"] == 800
    assert len(hub.calls) == 3


@pytest.mark.parametrize("fails", [False, True])
def test_a_message_given_out_again_after_the_end_repeats_the_answer_and_reads_nothing(run, fails):
    first = run(FakeHf(gated=fails), row_cap=5)
    # Django removes the folder of a job that has ended
    run.dirs.remove(JOB_KEY)
    hub = FakeHf()
    again = run(hub, row_cap=5)
    assert hub.paths == []
    assert again == first[-1:]
