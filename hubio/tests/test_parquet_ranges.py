"""`hubio.parquet`: Parquet files of a repository, read by byte ranges (card P4-4b). Every file is made here, the Hub
is made up (`fake_hf.FakeFiles`), and the reading runs in the real child process."""

import datetime
import decimal
import io
import json
import os
import struct
import sys

import httpx2
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hubio import columns, contract, egress, fetch, files, parquet, sampling, viewer
from hubio.app import app
from hubio.egress import HubHttp

from conftest import Resolver
from fake_hf import CDN, FILES_REPO, SHA, FakeFiles
from test_files import CANCEL, JOB_KEY, OTHER_KEY, Run, counts, failure, jsonl, some_rows, spec, summary

MIB = 1024**2


@pytest.fixture
def run(monkeypatch, tmp_path):
    return Run(monkeypatch, tmp_path)


def made(table, row_group_size=100, **options):
    out = io.BytesIO()
    pq.write_table(table, out, row_group_size=row_group_size, **options)
    return out.getvalue()


def texts(count, start=0):
    return pa.table({
        "id": [f"doc-{n}" for n in range(start, start + count)],
        "text": [f"text {n}" for n in range(start, start + count)],
        "score": pa.array([n % 10 for n in range(start, start + count)], pa.int64()),
    })


def chunks_of(data, group, column):
    """`(first byte, bytes)` of one column chunk."""
    meta = pq.ParquetFile(io.BytesIO(data)).metadata.row_group(group).column(column)
    start = meta.data_page_offset
    if meta.has_dictionary_page:
        start = min(start, meta.dictionary_page_offset)
    return start, meta.total_compressed_size


def footer_start(data):
    return len(data) - 8 - struct.unpack("<I", data[-8:-4])[0]


def options(mode="head", row_cap=50, seed=7, block_size=100, filters=()):
    return {"row_cap": row_cap, "mode": mode, "seed": seed, "block_size": block_size, "filters": list(filters)}


def indices(run):
    return [row["row_index"] for row in run.rows()]


# ---- only the bytes that are needed ----


def test_parquet_row_groups_by_ranges(run):
    """Five row groups of 100 rows with a large column nobody mapped: only the footer and the chunks of the mapped
    columns in the first two groups are asked for."""
    table = texts(500).append_column("unused", pa.array([os.urandom(2000).hex() for _ in range(500)]))
    data = made(table, compression="none", use_dictionary=False)
    hub = FakeFiles({"data/a.parquet": data})
    messages = run(hub, row_cap=150)
    assert summary(messages) == {"requested": 150, "found": 150, "chunks": 1}
    assert run.texts() == [f"text {n}" for n in range(150)]
    assert [(row["file"], row["row_index"]) for row in run.rows()] == [(0, n) for n in range(150)]
    assert run.rows()[3]["cells"] == {"text": "text 3", "id": "doc-3"}

    wanted = [chunks_of(data, group, column) for group in (0, 1) for column in (0, 1)]
    asked = [(first, length) for _, first, length in hub.ranges]
    for first, length in asked:
        inside = [first >= start and first + length <= start + size for start, size in wanted]
        assert first >= len(data) - 64 * 1024 or first >= footer_start(data) or any(inside), (first, length)
    assert all(chunk in asked for chunk in wanted)
    assert sum(length for _, length in asked) < len(data) // 4
    # every download is a range of the pinned commit
    cdn = [request for request in hub.requests if request.url.host == CDN]
    assert all(request.headers["range"].startswith("bytes=") for request in cdn)
    assert all(f"/resolve/{SHA}/" in request.url.path for request in hub.requests if "/resolve/" in request.url.path)


def test_inspect_lists_parquet_files(run):
    hub = FakeFiles({"data/a.parquet": b"x", "b.parquet.gz": b"x", "c.PARQUET": b"x"})
    inspect = run.inspect(hub)
    assert [entry["path"] for entry in inspect["files"]] == ["data/a.parquet"]
    contract.validate("hub.tasks.inspect_ready", [1, inspect])


def test_a_file_larger_than_the_download_budget_is_read_by_ranges(run, monkeypatch):
    table = texts(2000).append_column("unused", pa.array([os.urandom(1000).hex() for _ in range(2000)]))
    data = made(table, compression="none", use_dictionary=False)
    monkeypatch.setattr(files, "MAX_DOWNLOAD_BYTES", len(data) // 4)
    assert summary(run(FakeFiles({"a.parquet": data}), row_cap=100))["found"] == 100


def test_the_job_ends_normally_when_the_download_budget_is_spent(run, monkeypatch):
    table = texts(2000).set_column(1, "text", pa.array([os.urandom(200).hex() for _ in range(2000)]))
    data = made(table, compression="none", use_dictionary=False)
    monkeypatch.setattr(files, "MAX_DOWNLOAD_BYTES", len(data) // 2)
    hub = FakeFiles({"a.parquet": data})
    done = summary(run(hub, row_cap=2000))
    assert 0 < done["found"] < 2000 and done["found"] == len(run.rows())
    assert sum(length for _, _, length in hub.ranges) <= len(data) // 2


def test_the_range_budget_ends_the_job_normally(run, monkeypatch):
    monkeypatch.setattr(parquet, "MAX_RANGE_REQUESTS", 8)
    hub = FakeFiles({"a.parquet": made(texts(2000))})
    assert 0 < summary(run(hub, row_cap=2000))["found"] < 2000
    assert len(hub.ranges) <= 8


# ---- budgets of a hostile file ----


def test_row_group_over_budget_refused(run, monkeypatch):
    data = made(texts(500), compression="none", use_dictionary=False)
    monkeypatch.setattr(parquet, "MAX_ROW_GROUP_BYTES", 1000)
    hub = FakeFiles({"a.parquet": data})
    assert failure(run(hub)) == "parquet_too_large"
    assert all(first >= footer_start(data) or first >= len(data) - 64 * 1024 for _, first, _ in hub.ranges)


def test_a_column_nobody_mapped_does_not_count_against_the_row_group(run, monkeypatch):
    table = texts(100).append_column("unused", pa.array(["y" * 1000] * 100))
    monkeypatch.setattr(parquet, "MAX_ROW_GROUP_BYTES", 20_000)
    assert summary(run(FakeFiles({"a.parquet": made(table, compression="none", use_dictionary=False)})))["found"] == 50


def test_a_row_group_of_very_many_values_is_refused(run, monkeypatch):
    """Run-length encoding: millions of values in a few bytes."""
    table = pa.table({"text": pa.repeat("x", 2_000_000), "n": pa.repeat(1, 2_000_000)})
    data = made(table, row_group_size=2_000_000)
    assert len(data) < 100_000
    monkeypatch.setattr(parquet, "MAX_ROW_GROUP_VALUES", 1_000_000)
    mapping = {"columns": {"text": "text", "n": "n"}, "text_column": "text"}
    assert failure(run(FakeFiles({"a.parquet": data}), mapping=mapping)) == "parquet_too_large"


def test_a_decompression_bomb_stops_at_the_memory_limit_of_the_reader(run):
    """One 8 MiB string that every row refers to: small as stored and as the footer says, gigabytes when read. The
    reader is a process of its own with a hard memory limit; the worker lives on."""
    table = pa.table({"text": pa.DictionaryArray.from_arrays(
        pa.array([0] * 2000, pa.int32()), pa.array(["x" * (8 * MIB)])
    )})
    data = made(table, row_group_size=2000, compression="zstd", store_schema=False, dictionary_pagesize_limit=32 * MIB)
    assert len(data) < MIB
    mapping = {"columns": {"text": "text"}, "text_column": "text"}
    assert failure(run(FakeFiles({"a.parquet": data}), mapping=mapping)) == "parquet_too_large"
    # and the next job runs
    assert summary(run(FakeFiles({"b.parquet": made(texts(5))}), job_key=OTHER_KEY))["found"] == 5


def test_the_memory_limit_is_on_the_reader_itself(run, monkeypatch):
    """Not only the container's: a file that is fine otherwise fails under a smaller limit."""
    table = pa.table({"text": [os.urandom(20_000).hex() for _ in range(1000)]})
    data = made(table, row_group_size=1000, compression="none", use_dictionary=False)
    mapping = {"columns": {"text": "text"}, "text_column": "text"}
    assert summary(run(FakeFiles({"a.parquet": data}), mapping=mapping))["found"] == 50
    monkeypatch.setattr(parquet, "CHILD_MEMORY_BYTES", 60 * MIB)
    assert failure(run(FakeFiles({"a.parquet": data}), mapping=mapping, job_key=OTHER_KEY)) == "parquet_too_large"


def test_a_footer_over_budget_is_refused_before_it_is_read(run, monkeypatch):
    data = made(texts(1000), row_group_size=1)
    monkeypatch.setattr(parquet, "MAX_FOOTER_BYTES", 10_000)
    hub = FakeFiles({"a.parquet": data})
    assert failure(run(hub)) == "parquet_too_large"
    assert sum(length for _, _, length in hub.ranges) <= 16


def test_too_many_columns_are_refused(run):
    table = pa.table({"text": ["a"], **{f"c{n}": [1] for n in range(parquet.MAX_COLUMNS)}})
    mapping = {"columns": {"text": "text"}, "text_column": "text"}
    assert failure(run(FakeFiles({"a.parquet": made(table)}), mapping=mapping)) == "parquet_too_large"


def test_a_deeply_nested_type_is_refused(run):
    kind, value = pa.int64(), 1
    for _ in range(300):
        kind, value = pa.struct([("a", kind)]), {"a": value}
    table = pa.table({"text": ["a"], "deep": pa.array([value], kind)})
    mapping = {"columns": {"text": "text", "deep": "deep"}, "text_column": "text"}
    data = made(table, store_schema=False)
    assert failure(run(FakeFiles({"a.parquet": data}), mapping=mapping)) in ("bad_file", "parquet_too_large")


GOOD = made(texts(20))


def footer_of(data, footer):
    return data[: footer_start(data)] + footer + struct.pack("<I", len(footer)) + b"PAR1"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"PAR1",
        b"not a parquet file at all, only some text",
        GOOD[:-1],
        GOOD[: len(GOOD) // 2],
        GOOD[:-8] + struct.pack("<I", 2**32 - 1) + b"PAR1",
        GOOD[:-8] + struct.pack("<I", len(GOOD)) + b"PAR1",
        GOOD[:-4] + b"PARE",
        footer_of(GOOD, b"\xff" * 500),
        footer_of(GOOD, os.urandom(500)),
        footer_of(GOOD, b""),
    ],
    ids=["empty", "magic only", "text", "cut by a byte", "cut in half", "footer 4 GiB", "footer past the start",
         "encrypted", "footer of ones", "random footer", "empty footer"],
)
def test_a_broken_footer_is_refused(run, data):
    assert failure(run(FakeFiles({"a.parquet": data}))) in ("bad_file", "parquet_too_large")
    assert run.rows() == []


@pytest.mark.parametrize("seed", range(20))
def test_damaged_bytes_never_break_the_worker(run, seed):
    import random

    rng = random.Random(seed)
    data = bytearray(GOOD)
    for _ in range(1 + seed % 5):
        data[rng.randrange(4, len(data) - 4)] = rng.randrange(256)
    name, args = run(FakeFiles({"a.parquet": bytes(data)}))[-1]
    assert name in ("hub.tasks.fetch_finished", "hub.tasks.job_failed"), (name, args)
    if name == "hub.tasks.job_failed":
        assert args[1] in ("bad_file", "parquet_too_large", "bad_mapping")


# ---- the reader process ----


def stand_in(monkeypatch, code):
    monkeypatch.setattr(parquet, "child_command", lambda: [sys.executable, "-c", code])


@pytest.mark.parametrize(
    "code, expected",
    [
        ("import os, signal; os.kill(os.getpid(), signal.SIGSEGV)", "bad_file"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "parquet_too_large"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGABRT)", "parquet_too_large"),
        ("print('not a message')", "bad_file"),
        ("print('[1, 2]')", "bad_file"),
        ("print('{\"read\": [0, 10000000000]}')", "bad_file"),
        ("print('{\"read\": [-5, 3]}')", "bad_file"),
        ("print('{\"error\": \"made_up_code\"}')", "bad_file"),
        ("import sys; sys.stdout.write('x' * 20_000_000)", "bad_file"),
    ],
)
def test_a_reader_that_dies_or_misbehaves_fails_the_job(run, monkeypatch, code, expected):
    stand_in(monkeypatch, code)
    hub = FakeFiles({"a.parquet": GOOD})
    assert failure(run(hub)) == expected
    assert hub.ranges == []


def test_a_reader_that_hangs_is_stopped(run, monkeypatch):
    stand_in(monkeypatch, "import time; time.sleep(600)")
    monkeypatch.setattr(parquet, "CHILD_SILENCE_SECONDS", 1)
    assert failure(run(FakeFiles({"a.parquet": GOOD}))) == "bad_file"


def test_cancel_stops_a_reader_that_is_silent(run, monkeypatch):
    stand_in(monkeypatch, "import time; time.sleep(600)")
    real = parquet.child_command

    def cancel_then_start():
        run.redis.set(CANCEL, "1")
        return real()

    monkeypatch.setattr(parquet, "child_command", cancel_then_start)
    assert failure(run(FakeFiles({"a.parquet": GOOD}))) == "cancelled"


def test_cancel_stops_between_two_ranges(run):
    hub = FakeFiles({"a.parquet": made(texts(2000))})

    def cancel(name, first, length):
        if len(hub.ranges) == 4:
            run.redis.set(CANCEL, "1")

    hub.on_range = cancel
    assert failure(run(hub, row_cap=2000)) == "cancelled"
    assert len(hub.ranges) == 4


def test_the_reader_has_no_token_and_no_broker(monkeypatch):
    monkeypatch.setenv("HUB_READ_TOKEN", "made-up-token")
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://:made-up-password@hubredis")
    assert not {"HUB_READ_TOKEN", "CELERY_BROKER_URL"} & set(parquet.child_env())
    assert "made-up" not in json.dumps(parquet.child_env())


# ---- ranges on the wire ----


def test_a_server_that_ignores_the_range_is_refused(run):
    hub = FakeFiles({"a.parquet": GOOD}, on_range=lambda name, first, length: httpx2.Response(200, content=GOOD))
    assert failure(run(hub)) == "bad_response"


@pytest.mark.parametrize("header", ["bytes 0-7/1", "bytes */100", "", "elephants"])
def test_another_range_than_the_one_asked_for_is_refused(run, header):
    hub = FakeFiles(
        {"a.parquet": GOOD},
        on_range=lambda name, first, length: httpx2.Response(
            206, headers={"content-range": header}, content=GOOD[first : first + length]
        ),
    )
    assert failure(run(hub)) == "bad_response"


@pytest.mark.parametrize("change", [lambda body: body[:-1], lambda body: body + b"x" * 100_000])
def test_a_range_of_another_length_is_refused(run, change):
    hub = FakeFiles({"a.parquet": GOOD})
    hub.on_range = lambda name, first, length: httpx2.Response(
        206,
        headers={"content-range": f"bytes {first}-{first + length - 1}/{len(GOOD)}"},
        content=iter([change(GOOD[first : first + length])]),
    )
    assert failure(run(hub)) in ("network", "too_large")


@pytest.mark.parametrize("status, code", [(401, "not_accessible"), (404, "not_found"), (500, "unavailable")])
def test_a_range_that_fails(run, status, code):
    hub = FakeFiles({"a.parquet": GOOD}, on_range=lambda name, first, length: httpx2.Response(status, content=b"no"))
    assert failure(run(hub)) == code


def test_a_dropped_connection_is_taken_up_where_it_was(run):
    data = made(texts(1000))
    hub = FakeFiles({"a.parquet": data})
    dropped = []

    def flaky(name, first, length):
        if len(hub.ranges) == 9 and not dropped:
            dropped.append(1)

            def body():
                yield data[first : first + 1]
                raise httpx2.ReadError("dropped https://cdn?sig=secret")

            return httpx2.Response(
                206, headers={"content-range": f"bytes {first}-{first + length - 1}/{len(data)}"}, content=body()
            )

    hub.on_range = flaky
    assert summary(run(hub, row_cap=1000))["found"] == 1000
    assert dropped and indices(run) == list(range(1000))


def test_token_on_ranges_goes_to_the_hub_only(run, monkeypatch):
    token = "made-up-read-token-for-tests"
    hub = FakeFiles({"a.parquet": GOOD}, token=token)
    monkeypatch.setattr(
        "hubio.tasks.new_http",
        lambda: HubHttp(transport=hub.transport, resolve=Resolver(), sleep=run.clock.sleep, token=token),
    )
    assert summary(run(hub))["found"] == 20
    assert all("authorization" not in request.headers for request in hub.requests if request.url.host == CDN)
    assert all("authorization" in request.headers for request in hub.requests if request.url.host != CDN)
    assert token not in json.dumps([run.sent, run.redis.data])


# ---- rows ----


def test_types_nested_values_and_bad_cells(run):
    table = pa.table({
        "text": pa.array(["a", "b", None]),
        "translation": pa.array([{"en": "hello", "trp": "khulumkha"}, {"en": "x", "trp": None}, None]),
        "tags": pa.array([["a", "b"], [], None]),
        "when": pa.array([datetime.datetime(2026, 1, 2, 3, 4, 5), None, None], pa.timestamp("us")),
        "money": pa.array([decimal.Decimal("1.50"), None, None]),
        "score": pa.array([float("nan"), float("inf"), 0.5]),
        "raw": pa.array(["কক".encode(), b"\xff\xfe", b""], pa.binary()),
    })
    mapping = {
        "columns": {
            "text": "text", "translation_trp": "trp", "translation": "both", "tags": "tags", "when": "when",
            "money": "money", "score": "score", "raw": "raw",
        },
        "text_column": "text",
    }
    messages = run(FakeFiles({"a.parquet": made(table)}), mapping=mapping)
    assert run.rows()[0]["cells"] == {
        "text": "a", "translation_trp": "khulumkha", "translation": '{"en":"hello","trp":"khulumkha"}',
        "tags": '["a","b"]', "when": "2026-01-02 03:04:05", "money": "1.50", "score": None, "raw": "কক",
    }
    # bytes that are no text: the row is left out and counted
    assert [row["row_index"] for row in run.rows()] == [0, 2]
    assert counts(messages)["errors"] == 1


def test_label_numbers_become_their_names(run):
    """As `datasets` writes a ClassLabel: the number in the column, the names in the metadata of the file."""
    features = {"info": {"features": {
        "text": {"dtype": "string", "_type": "Value"},
        "kind": {"names": ["bad", "good"], "_type": "ClassLabel"},
        "kinds": {"feature": {"names": ["bad", "good"], "_type": "ClassLabel"}, "_type": "Sequence"},
    }}}
    table = pa.table({"text": ["a", "b", "c"], "kind": [1, -1, 7], "kinds": [[0, 1], [], [1]]})
    table = table.replace_schema_metadata({"huggingface": json.dumps(features)})
    mapping = {"columns": {"text": "text", "kind": "kind", "kinds": "kinds"}, "text_column": "text"}
    run(FakeFiles({"a.parquet": made(table)}), mapping=mapping)
    assert [(row["cells"]["kind"], row["cells"]["kinds"]) for row in run.rows()] == [
        ("good", '["bad","good"]'), (None, "[]"), (7, '["good"]'),
    ]


@pytest.mark.parametrize(
    "metadata", ["not json", "[1]", '{"info": {"features": {"text": {"_type": 3}, "kind": []}}}', "[" * 100_000]
)
def test_odd_metadata_is_passed_over(run, metadata):
    table = pa.table({"text": ["a"], "kind": [1]}).replace_schema_metadata({"huggingface": metadata})
    mapping = {"columns": {"text": "text", "kind": "kind"}, "text_column": "text"}
    run(FakeFiles({"a.parquet": made(table)}), mapping=mapping)
    assert run.rows()[0]["cells"] == {"text": "a", "kind": 1}


def test_a_mapped_column_the_file_does_not_have(run):
    mapping = {"columns": {"body": "text"}, "text_column": "body"}
    hub = FakeFiles({"a.parquet": GOOD})
    assert failure(run(hub, mapping=mapping)) == "bad_mapping"
    assert run.rows() == []


def test_filters_read_typed_values_and_the_cap_holds(run):
    hub = FakeFiles({"a.parquet": made(texts(300))})
    messages = run(hub, row_cap=4, filters=[{"column": "score", "op": "min", "value": 8}])
    assert indices(run) == [8, 9, 18, 19]
    assert counts(messages)["filtered_out"] == 16


def test_hostile_text_and_a_row_over_the_line_cap(run):
    table = pa.table({"text": ["<script>x</script> a\x00b " + "y" * 200_000, "z" * (9 * MIB), "ok"]})
    mapping = {"columns": {"text": "text"}, "text_column": "text"}
    messages = run(FakeFiles({"a.parquet": made(table, row_group_size=1)}), mapping=mapping)
    assert run.texts()[0].startswith("<script>x</script> a�b ") and len(run.texts()[0]) == fetch.MAX_CELL_CHARS
    assert run.texts()[1] == "ok" and counts(messages)["errors"] == 1


def test_a_row_of_very_many_values_is_left_out(run):
    """Parsed by the worker, millions of values would take far more room than their line."""
    table = pa.table({"text": ["a", "b"], "many": pa.array([[0] * 300_000, [1]])})
    mapping = {"columns": {"text": "text", "many": "many"}, "text_column": "text"}
    messages = run(FakeFiles({"a.parquet": made(table)}), mapping=mapping)
    assert run.texts() == ["b"] and counts(messages)["errors"] == 1


def test_many_rows_picked_out_of_one_large_row_group(run):
    hub = FakeFiles({"a.parquet": made(texts(100_000), row_group_size=100_000)})
    chosen = options(mode="random", row_cap=3000)
    assert summary(run(hub, options=chosen))["found"] == 3000
    assert indices(run) == planned(100_000, mode="random", row_cap=3000)


def test_a_job_begun_before_this_card_goes_on(run):
    run.dirs.create(JOB_KEY)
    run.dirs.write_state(JOB_KEY, "plan", {"sizes": [len(jsonl(*some_rows(3)))]})
    run.dirs.write_state(JOB_KEY, "progress", {"next_call": 0, "next_row": 1, "chunks": 1, "found": 1})
    assert summary(run(FakeFiles({"a.jsonl": jsonl(*some_rows(3))})))["found"] == 3


def test_parquet_and_text_files_in_one_import(run):
    hub = FakeFiles({"a.parquet": made(texts(3)), "b.jsonl": jsonl(*some_rows(2, start=3))})
    assert summary(run(hub))["found"] == 5
    assert [(row["file"], row["row_index"]) for row in run.rows()] == [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1)]
    assert run.texts() == [f"text {n}" for n in range(5)]


def test_resume_after_a_crash_skips_the_groups_that_are_done(run):
    class Crash(BaseException):
        pass

    contents = {"a.parquet": made(texts(700), compression="none"), "b.parquet": made(texts(600, start=700))}

    def die(name, first, length):
        if name == "b.parquet":
            raise Crash

    with pytest.raises(Crash):
        run(FakeFiles(contents, on_range=die), row_cap=1200)
    again = FakeFiles(contents)
    assert summary(run(again, row_cap=1200)) == {"requested": 1200, "found": 1200, "chunks": 3}
    assert run.texts() == [f"text {n}" for n in range(1200)]
    first_group = chunks_of(contents["a.parquet"], 0, 0)
    assert ("a.parquet", *first_group) not in again.ranges


# ---- row groups chosen by the sampling plan ----


def planned(num_rows, **chosen):
    calls = sampling.plan(options(**chosen), num_rows, parquet.MAX_PLANNED_CALLS)
    return sorted(row for offset, length in calls for row in range(offset, offset + length))


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_rows_are_those_of_the_sampling_plan(run, mode):
    hub = FakeFiles({"a.parquet": made(texts(600)), "b.parquet": made(texts(400, start=600))})
    chosen = options(mode=mode, row_cap=60, block_size=20)
    messages = run(hub, options=chosen)
    assert summary(messages)["found"] == 60
    got = [row["row_index"] + (600 if row["file"] else 0) for row in run.rows()]
    assert sorted(got) == planned(1000, mode=mode, row_cap=60, block_size=20)
    assert run.texts() == [f"text {n}" for n in got]


def test_spread_reads_only_the_row_groups_of_its_blocks(run):
    data = made(texts(5000), compression="none", use_dictionary=False)
    hub = FakeFiles({"a.parquet": data})
    run(hub, options=options(mode="spread", row_cap=200, block_size=100))
    groups = {row // 100 for row in planned(5000, mode="spread", row_cap=200, block_size=100)}
    wanted = {chunks_of(data, group, column) for group in groups for column in (0, 1)}
    read = {(first, length) for _, first, length in hub.ranges if first < footer_start(data) - 64 * 1024}
    assert read == {chunk for chunk in wanted if chunk[0] < footer_start(data) - 64 * 1024}
    # the footer is fetched once for the count of rows and the reading
    assert [(first, length) for _, first, length in hub.ranges].count((len(data) - 8, 8)) == 1


def test_spread_with_a_filter_goes_on_and_resumes(run, monkeypatch):
    contents = {"a.parquet": made(texts(3000))}
    chosen = options(mode="spread", row_cap=50, block_size=10, filters=[{"column": "score", "op": "min", "value": 8}])
    assert summary(run(FakeFiles(contents), options=chosen))["found"] == 50
    first = indices(run)
    assert len(set(first)) == 50 and all(n % 10 >= 8 for n in first) and max(first) > 1000

    class Crash(BaseException):
        pass

    monkeypatch.setattr(files, "ROWS_LOOKED_PER_CHUNK", 30)

    def die(name, first, length):
        if sum(1 for *_, size in hub.ranges) == 9:
            raise Crash

    hub = FakeFiles(contents, on_range=die)
    with pytest.raises(Crash):
        run(hub, options=chosen, job_key=OTHER_KEY)
    run(FakeFiles(contents), options=chosen, job_key=OTHER_KEY)
    directory = run.dirs.path(OTHER_KEY)
    again = [json.loads(line)["row_index"] for path in sorted(directory.glob("chunk-*.jsonl"),
             key=lambda p: int(p.stem.split("-")[1])) for line in path.read_bytes().split(b"\n") if line]
    assert again == first


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_a_filtered_sample_reads_each_row_group_once(run, mode):
    """A filter that drops most rows must not have the same row groups downloaded again and again."""
    hub = FakeFiles({"a.parquet": made(texts(10_000))})
    chosen = options(mode=mode, row_cap=1500, block_size=10, filters=[{"column": "score", "op": "min", "value": 8}])
    assert summary(run(hub, options=chosen))["found"] == 1500
    assert len(hub.ranges) == len(set(hub.ranges))
    got = indices(run)
    assert len(set(got)) == 1500 and all(n % 10 >= 8 for n in got)
    # the row groups come in random order, so stopping at the cap does not favour the start of the file
    assert min(got) < 1000 and max(got) > 9000


def test_a_filtered_sample_takes_rows_of_every_file(run):
    hub = FakeFiles({"a.parquet": made(texts(2000)), "b.parquet": made(texts(2000, start=2000))})
    chosen = options(mode="spread", row_cap=400, block_size=100, filters=[{"column": "score", "op": "min", "value": 8}])
    assert summary(run(hub, options=chosen))["found"] == 400
    assert {row["file"] for row in run.rows()} == {0, 1}


@pytest.mark.parametrize("mode", ["head", "spread"])
def test_drops_far_apart_do_not_fail_the_job(run, mode):
    data = made(texts(5000))
    hub = FakeFiles({"a.parquet": data})

    def flaky(name, first, length):
        if len(hub.ranges) % 20 == 10 and first + length < footer_start(data):

            def body():
                yield data[first : first + 1]
                raise httpx2.ReadError("dropped")

            return httpx2.Response(
                206, headers={"content-range": f"bytes {first}-{first + length - 1}/{len(data)}"}, content=body()
            )

    hub.on_range = flaky
    assert summary(run(hub, row_cap=5000, options=options(mode=mode, row_cap=5000)))["found"] == 5000
    assert sorted(indices(run)) == list(range(5000))


def test_a_range_that_always_drops_fails_the_job(run):
    data = made(texts(1000))

    def broken(name, first, length):
        if first + length < footer_start(data) and first > len(data) // 3:
            return httpx2.Response(
                206, headers={"content-range": f"bytes {first}-{first + length - 1}/{len(data)}"}, content=iter([b"x"])
            )

    assert failure(run(FakeFiles({"a.parquet": data}, on_range=broken), row_cap=1000)) == "network"


def test_the_label_names_of_a_row_share_one_budget(run, monkeypatch):
    """As for the viewer: else a row of many label columns grows by the whole budget in each of them."""
    names = ["n" * 100]
    feature = {"feature": {"names": names, "_type": "ClassLabel"}, "_type": "Sequence"}
    table = pa.table({"text": ["a", "b"], "one": [[0] * 30, []], "two": [[0] * 30, []]})
    table = table.replace_schema_metadata(
        {"huggingface": json.dumps({"info": {"features": {"one": feature, "two": feature}}})}
    )
    monkeypatch.setattr(columns, "MAX_ROW_CHARS", 5000)
    mapping = {"columns": {"text": "text", "one": "one", "two": "two"}, "text_column": "text"}
    messages = run(FakeFiles({"a.parquet": made(table)}), mapping=mapping)
    assert run.texts() == ["b"] and counts(messages)["errors"] == 1


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_other_formats_are_read_from_their_start_only(run, mode):
    hub = FakeFiles({"a.parquet": GOOD, "b.jsonl": jsonl(*some_rows(3))})
    assert failure(run(hub, options=options(mode=mode))) == "internal"
    assert hub.resolved == []


# ---- a filtered sample takes its rows from all over (second review of pull request 54) ----


SCORE = [{"column": "score", "op": "min", "value": 8}]  # keeps 2 rows in 10


def where(run, key=JOB_KEY):
    paths = sorted(run.dirs.path(key).glob("chunk-*.jsonl"), key=lambda path: int(path.stem.split("-")[1]))
    rows = [json.loads(line) for path in paths for line in path.read_bytes().split(b"\n") if line]
    return [(row["file"], row["row_index"]) for row in rows]


def counted(run):
    """The counts of the chunks, each chunk once (one that is sent again replaces itself)."""
    chunks = {args[1]: args[2] for name, args in run.sent if name == "hub.tasks.ingest_chunk"}
    total = {}
    for message in chunks.values():
        for key, value in message.items():
            total[key] = total.get(key, 0) + value
    return total


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_one_row_group_is_sampled_all_over_and_by_the_seed(run, mode):
    """Not its first matching rows, which would be `head` whatever the seed."""
    data = made(texts(10_000), row_group_size=10_000)
    taken = {}
    for seed, key in ((1, JOB_KEY), (99, OTHER_KEY)):
        chosen = options(mode=mode, row_cap=100, seed=seed, filters=SCORE)
        assert summary(run(FakeFiles({"a.parquet": data}), options=chosen, job_key=key))["found"] == 100
        got = [index for _, index in where(run, key)]
        assert len(set(got)) == 100 and all(index % 10 >= 8 for index in got)
        assert min(got) < 1000 and max(got) > 9000
        taken[seed] = set(got)
    assert len(taken[1] & taken[99]) < 50


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_two_files_of_one_group_both_give_rows(run, mode):
    hub = FakeFiles({
        "a.parquet": made(texts(5000), row_group_size=5000),
        "b.parquet": made(texts(5000, start=5000), row_group_size=5000),
    })
    assert summary(run(hub, options=options(mode=mode, row_cap=200, filters=SCORE)))["found"] == 200
    got = where(run)
    assert [number for number, _ in got].count(0) == 100 and [number for number, _ in got].count(1) == 100
    for number in (0, 1):
        assert max(index for file, index in got if file == number) > 4000


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_no_row_group_fills_the_cap_when_others_have_rows(run, mode):
    hub = FakeFiles({"a.parquet": made(texts(100_000), row_group_size=1000)})
    assert summary(run(hub, options=options(mode=mode, row_cap=500, filters=SCORE)))["found"] == 500
    groups = [index // 1000 for _, index in where(run)]
    assert len(set(groups)) >= files.SPREAD_GROUPS and max(map(groups.count, set(groups))) <= 25


def uneven():
    """20 row groups of 500 rows; only the first and, a little, the others have rows the filter keeps."""
    scores = [9 if n < 500 or n % 500 < 3 else 0 for n in range(10_000)]
    table = texts(10_000).set_column(2, "score", pa.array(scores, pa.int64()))
    return made(table, row_group_size=500)


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_the_cap_is_reached_when_one_row_group_has_most_of_the_rows(run, mode):
    """A second look at the groups that have more: only then is a group downloaded again."""
    messages = run(FakeFiles({"a.parquet": uneven()}), options=options(mode=mode, row_cap=300, filters=SCORE))
    assert summary(messages)["found"] == 300
    got = [index for _, index in where(run)]
    assert len(set(got)) == 300 and sum(1 for index in got if index >= 500) == 19 * 3
    assert counts(messages)["fetched"] == 10_000 and counts(messages)["filtered_out"] == 10_000 - 500 - 57


@pytest.mark.parametrize("mode", ["spread", "random"])
def test_fewer_rows_than_the_cap_are_all_taken(run, mode):
    messages = run(FakeFiles({"a.parquet": uneven()}), options=options(mode=mode, row_cap=2000, filters=SCORE))
    assert summary(messages)["found"] == 557 and len(set(where(run))) == 557
    assert counts(messages)["fetched"] == 10_000


def test_the_rows_held_back_are_bounded_and_the_cap_still_reached(run, monkeypatch):
    monkeypatch.setattr(files, "HELD_BYTES", 2000)
    real, most = files.FileFetch._choose, []

    def choose(self, *args):
        picked = real(self, *args)
        most.append(sum(len(entry[2]) for entry in picked[0]))
        return picked

    monkeypatch.setattr(files.FileFetch, "_choose", choose)
    hub = FakeFiles({"a.parquet": made(texts(2000), row_group_size=2000)})
    assert summary(run(hub, options=options(mode="spread", row_cap=200, filters=SCORE)))["found"] == 200
    assert len(set(where(run))) == 200 and max(most) <= 2000 and len(most) > 1


@pytest.mark.parametrize("crash_at", [1, 2, 9, 20, 29, 40])
def test_a_filtered_sample_resumes_to_the_same_rows_and_counts(run, monkeypatch, crash_at):
    """Killed between a chunk and the note of it, in the first look at a group and in the second."""

    class Crash(BaseException):
        pass

    monkeypatch.setattr(fetch, "MAX_ROWS_PER_CHUNK", 7)
    data = uneven()
    chosen = options(mode="spread", row_cap=300, filters=SCORE)
    assert summary(run(FakeFiles({"a.parquet": data}), options=chosen))["found"] == 300
    whole, totals = where(run), counted(run)
    del run.sent[:]
    real = run._send

    def die(name, args, queue):
        real(name, args, queue)
        if name == "hub.tasks.ingest_chunk" and args[1] == crash_at:
            raise Crash

    monkeypatch.setattr(app, "send_task", die)
    with pytest.raises(Crash):
        run(FakeFiles({"a.parquet": data}), options=chosen, job_key=OTHER_KEY)
    monkeypatch.setattr(app, "send_task", real)
    assert summary(run(FakeFiles({"a.parquet": data}), options=chosen, job_key=OTHER_KEY))["found"] == 300
    assert where(run, OTHER_KEY) == whole and counted(run) == totals
