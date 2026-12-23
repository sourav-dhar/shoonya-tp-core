"""`hubio.files`: the data files of a repository, listed and read at the pinned commit (card P4-4a). Every test runs
against a made-up Hub (`fake_hf.FakeFiles`); nothing reaches a network."""

import gzip
import json

import httpx2
import pytest

from hubio import columns, contract, fetch, files, tasks, viewer
from hubio.app import app
from hubio.egress import HubHttp
from hubio.jobs import JobDirs

from conftest import FakeRedis, Resolver
from fake_hf import CDN, FILES_REPO, SHA, FakeFiles

JOB_KEY = "0123456789ab4cde8f0123456789abcd"
CANCEL = f"hubjob:{JOB_KEY}:cancel"
OTHER_KEY = "1123456789ab4cde8f0123456789abcd"
MIB = 1024**2


def jsonl(*rows):
    return "".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows).encode()


def some_rows(count, start=0):
    return [{"id": f"doc-{n}", "text": f"text {n}", "score": n % 10} for n in range(start, start + count)]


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
        monkeypatch.setattr(app, "send_task", self._send)
        monkeypatch.setattr(tasks, "redis_client", lambda: self.redis)
        monkeypatch.setattr(tasks, "new_job_dirs", lambda: self.dirs)
        monkeypatch.setattr(
            tasks, "new_http",
            lambda: HubHttp(
                transport=self.hub.transport, resolve=Resolver(), sleep=self.clock.sleep, clock=self.clock
            ),
        )
        monkeypatch.setattr(fetch, "sleep", self.clock.sleep)
        monkeypatch.setattr(fetch, "clock", self.clock)

    def _send(self, name, args, queue):
        assert queue == "default"
        self.sent.append((name, json.loads(json.dumps(list(args)))))

    def task(self, name, hub, spec):
        self.hub, before = hub, len(self.sent)
        app.tasks[name](spec)
        return [message for message in self.sent[before:] if message[0] != "hub.tasks.heartbeat"]

    def __call__(self, hub, paths=None, **changes):
        return self.task("hubio.fetch", hub, spec(paths or list(hub.files), **changes))

    def inspect(self, hub):
        messages = self.task("hubio.inspect", hub, {"job_id": 1, "job_key": JOB_KEY, "repo_id": FILES_REPO})
        assert messages[-1][0] == "hub.tasks.inspect_ready", messages[-1]
        return messages[-1][1][1]

    def rows(self):
        directory = self.dirs.path(JOB_KEY)
        names = sorted(directory.glob("chunk-*.jsonl"), key=lambda path: int(path.stem.split("-")[1]))
        return [json.loads(line) for path in names for line in path.read_bytes().split(b"\n") if line]

    def texts(self):
        return [row["cells"]["text"] for row in self.rows()]


@pytest.fixture
def run(monkeypatch, tmp_path):
    return Run(monkeypatch, tmp_path)


def spec(paths, row_cap=50, filters=(), mapping=None, **changes):
    made = {
        "job_id": 9,
        "job_key": JOB_KEY,
        "repo_id": FILES_REPO,
        "revision_sha": SHA,
        "files": paths,
        "mapping": mapping or {"columns": {"text": "text"}, "text_column": "text", "external_id_column": "id"},
        "options": {"row_cap": row_cap, "mode": "head", "seed": 7, "block_size": 100, "filters": list(filters)},
    }
    return dict(made, **changes)


def summary(messages):
    name, args = messages[-1]
    assert name == "hub.tasks.fetch_finished", messages[-1]
    return args[1]


def failure(messages):
    name, args = messages[-1]
    assert name == "hub.tasks.job_failed", messages[-1]
    assert args[2] == viewer.MESSAGES[args[1]]
    return args[1]


def counts(messages):
    total = {}
    for name, args in messages:
        if name == "hub.tasks.ingest_chunk":
            for key, value in args[2].items():
                total[key] = total.get(key, 0) + value
    return total


# ---- the listing ----


def test_tree_listing_paging_and_extension_allow_list(run):
    allowed = ["a.jsonl", "data/b.json", "data/c.csv", "data/d.tsv", "data/e.jsonl.gz", "f.csv.gz"]
    refused = [
        "load.py", "model.pkl", "all.zip", "data/x.arrow", "data/y.parquet.gz", "../x.jsonl", "data/../x.jsonl",
        "./x.jsonl", "/x.jsonl", "data//x.jsonl", "a\\b.jsonl", "bad\nname.jsonl", "x.tar.gz", "x.gz", "README.md",
    ]
    hub = FakeFiles({name: b"x" for name in [*refused, *allowed]}, page_size=4)
    inspect = run.inspect(hub)
    assert inspect["viewer"] is False and inspect["splits"] == []
    assert inspect["files"] == [{"path": name, "size": 1} for name in allowed]
    assert "files_truncated" not in inspect
    contract.validate("hub.tasks.inspect_ready", [1, inspect])
    trees = [request for request in hub.requests if "/tree/" in request.url.path]
    assert len(trees) == 6 and all(request.url.path.endswith(f"/tree/{SHA}") for request in trees)
    assert [request.url.params.get("cursor") for request in trees][1] == "4"


def test_a_next_page_address_on_another_host_is_never_followed(run):
    def evil(request):
        response = hub.handle(request)
        if "/tree/" in request.url.path and not request.url.params.get("cursor"):
            response.headers["link"] = '<https://evil.example/steal?cursor=7>; rel="next"'
        return response

    hub = FakeFiles({"a.jsonl": b"x"})
    fake = httpx2.MockTransport(evil)
    hub_like = type("Hub", (), {"transport": fake})()
    run.inspect(hub_like)
    assert {request.url.host for request in hub.requests} <= {"huggingface.co", "datasets-server.huggingface.co"}


def test_the_listing_is_limited(run, monkeypatch):
    monkeypatch.setattr(files, "MAX_LISTED_FILES", 3)
    hub = FakeFiles({f"{n}.jsonl": b"x" for n in range(9)}, page_size=2)
    inspect = run.inspect(hub)
    assert [entry["path"] for entry in inspect["files"]] == ["0.jsonl", "1.jsonl", "2.jsonl"]
    assert inspect["files_truncated"] is True
    assert len([request for request in hub.requests if "/tree/" in request.url.path]) == 2


# ---- budgets ----


def test_size_budget_checked_before_download(run, monkeypatch):
    monkeypatch.setattr(files, "MAX_DOWNLOAD_BYTES", 1000)
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2)), "b.jsonl": jsonl(*some_rows(2))},
                    sizes={"a.jsonl": 600, "b.jsonl": 600})
    assert failure(run(hub)) == "files_too_large"
    assert hub.resolved == [] and hub.served == []


def test_a_linked_size_over_the_listed_one_is_not_downloaded(run):
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2))})
    hub.on_resolve = lambda name: httpx2.Response(
        302, headers={"location": f"https://{CDN}/blob/0", "x-linked-size": str(10**9)}, content=b""
    )
    assert failure(run(hub)) == "too_large"
    assert hub.served == []


def test_a_body_longer_than_the_listed_size_is_refused(run):
    data = jsonl(*some_rows(3))
    hub = FakeFiles({"a.jsonl": data})
    hub.on_cdn = lambda name: httpx2.Response(200, content=iter([data, data * 5000]))
    assert failure(run(hub)) == "too_large"


def test_a_body_a_little_longer_than_the_listed_size_is_refused_too(run):
    data = jsonl(*some_rows(3))
    hub = FakeFiles({"a.jsonl": data})
    hub.on_cdn = lambda name: httpx2.Response(200, content=iter([data, data]))
    assert failure(run(hub)) == "too_large"


def test_a_body_shorter_than_the_listed_size_is_not_taken_for_the_whole_file(run):
    data = jsonl(*some_rows(3))
    hub = FakeFiles({"a.jsonl": data})
    hub.on_cdn = lambda name: httpx2.Response(200, content=iter([data[: len(data) // 2]]))
    assert failure(run(hub)) == "network"


def test_a_file_that_was_not_listed_is_refused(run):
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(2))})
    assert failure(run(hub, paths=["b.jsonl"])) == "no_such_file"
    assert hub.resolved == []


# ---- jsonl, csv, tsv, json ----


def test_jsonl_and_csv_streaming_caps(run):
    # a 1 GB declared file
    hub = FakeFiles({"a.jsonl": b"{}"}, sizes={"a.jsonl": 1024**3})
    assert failure(run(hub)) == "files_too_large"
    assert hub.resolved == []


def test_a_line_over_the_cap_and_malformed_lines_are_counted_not_fatal(run):
    long_line = json.dumps({"id": "big", "text": "x" * (MIB + 1)})
    good = some_rows(3)
    data = jsonl(good[0], long_line, "{not json", "[1, 2]", "", good[1], good[2])
    messages = run(FakeFiles({"a.jsonl": data}))
    assert summary(messages) == {"requested": 50, "found": 3, "chunks": 1}
    assert counts(messages) == {"rows": 3, "fetched": 6, "filtered_out": 0, "errors": 3}
    assert [(row["file"], row["row_index"]) for row in run.rows()] == [(0, 0), (0, 4), (0, 5)]
    for row in run.rows():
        assert set(row) == {"file", "row_index", "cells"}


def test_a_csv_line_over_the_cap_is_counted(run):
    data = b"id,text\n1,one\n2," + b"x" * (MIB + 1) + b"\n3,three\n4\n5,a,b\n"
    messages = run(FakeFiles({"a.csv": data}))
    assert run.texts() == ["one", "three"]
    assert counts(messages)["errors"] == 3


def test_a_csv_record_that_never_ends_stops_the_file(run):
    data = b'id,text\n1,one\n2,"open' + b"\nmore" * 300_000
    messages = run(FakeFiles({"a.csv": data}))
    assert failure(messages) == "bad_file"
    assert run.texts() == ["one"]  # what was read is kept


def test_a_csv_quote_left_open_at_the_end_is_not_dropped_silently(run):
    assert failure(run(FakeFiles({"a.csv": b'id,text\n1,one\n2,"two\n3,three\n'}))) == "bad_file"


def test_csv_quoting_bom_and_crlf(run):
    data = '\ufeffid,text\r\n1,"two\r\nlines, ""quoted"""\r\n\r\n2,কক\r\n3,"a"b\r\n4,four\r\n'.encode()
    messages = run(FakeFiles({"a.csv": data}))
    assert run.texts() == ['two\r\nlines, "quoted"', "কক", "four"]
    assert [row["cells"]["id"] for row in run.rows()] == ["1", "2", "4"]
    assert counts(messages)["errors"] == 1


def test_a_tsv_takes_quotes_as_they_are(run):
    messages = run(FakeFiles({"a.tsv": b'id\ttext\n1\t"open quote\n2\tplain, with comma\n'}))
    assert run.texts() == ['"open quote', "plain, with comma"]
    assert summary(messages)["found"] == 2


def test_text_that_is_not_utf8_is_counted_not_mangled(run):
    messages = run(FakeFiles({"a.csv": b"id,text\n1,one\n2,caf\xe9\n3,three\n", "b.jsonl": b'{"text":"\xff"}\n'}))
    assert run.texts() == ["one", "three"]
    assert counts(messages)["errors"] == 2


def test_a_json_array_is_read_element_by_element(run):
    data = json.dumps([*some_rows(3), 7, {"id": "n", "text": "last"}], indent=2).encode()
    messages = run(FakeFiles({"a.json": b"\xef\xbb\xbf" + data}))
    assert run.texts() == ["text 0", "text 1", "text 2", "last"]
    assert counts(messages)["errors"] == 1


@pytest.mark.parametrize(
    "data", [b'{"text": "an object"}', b'[{"text": "a"}', b'[{"text": "a"} {"text": "b"}]', b"[{,}]",
             b'[{"text": "a"}] trailing', b"[" * 100_000, b""],
)
def test_a_json_file_that_is_not_an_array_is_refused(run, data):
    assert failure(run(FakeFiles({"a.json": data}))) == "bad_file"


def test_a_json_array_over_its_cap_or_with_an_element_over_the_line_cap_is_refused(run, monkeypatch, tmp_path):
    big = json.dumps([{"text": "x" * (MIB + 1)}]).encode()
    assert failure(run(FakeFiles({"a.json": big}))) == "bad_file"
    monkeypatch.setattr(files, "MAX_JSON_FILE_BYTES", 100)
    hub = FakeFiles({"b.json": json.dumps(some_rows(20)).encode()})
    assert failure(run(hub, job_key="1123456789ab4cde8f0123456789abcd")) == "files_too_large"
    assert hub.resolved == []


def test_nested_values_are_flattened_one_level(run):
    row = {"id": 1, "text": "t", "translation": {"en": "hello", "trp": "khulumkha"}, "tags": ["a", "b"]}
    mapping = {
        "columns": {"translation_trp": "text", "translation_en": "english", "tags": "tags", "translation": "both"},
        "text_column": "translation_trp",
    }
    run(FakeFiles({"a.jsonl": jsonl(row)}), mapping=mapping)
    assert run.rows()[0]["cells"] == {
        "translation_trp": "khulumkha",
        "translation_en": "hello",
        "tags": '["a","b"]',
        "translation": '{"en":"hello","trp":"khulumkha"}',
    }


@pytest.mark.parametrize("name, data", [("a.jsonl", jsonl(*some_rows(200))), ("a.csv", b"id,other\n1,x\n")])
def test_a_mapped_column_no_file_has_fails_the_job(run, name, data):
    mapping = {"columns": {"body": "text"}, "text_column": "body"}
    assert failure(run(FakeFiles({name: data}), mapping=mapping)) == "bad_mapping"
    assert run.rows() == []


def test_the_message_for_a_wrong_column_does_not_ask_for_a_preview_of_files(run):
    # one code for both kinds of import, and an import of files has no preview to run again
    mapping = {"columns": {"body": "text"}, "text_column": "body"}
    messages = run(FakeFiles({"a.csv": b"id,other\n1,x\n"}), mapping=mapping)
    assert "preview" not in messages[-1][1][2].lower()


def test_hostile_cells_survive_as_text(run):
    row = {"id": 10**120, "text": "<script>x</script> a\x00b\ud800c " + "y" * 200_000}
    messages = run(FakeFiles({"a.jsonl": jsonl(row)}))
    cells = run.rows()[0]["cells"]
    assert cells["text"].startswith("<script>x</script> a�b�c ") and len(cells["text"]) == fetch.MAX_CELL_CHARS
    assert cells["id"] == str(10**120)
    assert counts(messages)["replaced_characters"] == 2


# ---- gzip ----


def test_gzip_files_are_read_also_of_several_members(run):
    data = gzip.compress(jsonl(*some_rows(2))) + gzip.compress(jsonl(*some_rows(2, start=2))) + b"\0" * 10
    messages = run(FakeFiles({"a.jsonl.gz": data}))
    assert run.texts() == ["text 0", "text 1", "text 2", "text 3"]
    assert summary(messages)["found"] == 4


def test_gzip_bomb_refused(run, monkeypatch):
    monkeypatch.setattr(files, "MAX_PLAIN_BYTES", 4 * MIB)
    bomb = gzip.compress(b"\n" * (64 * MIB))
    assert len(bomb) < MIB // 8
    assert failure(run(FakeFiles({"a.jsonl.gz": bomb}))) == "files_too_large"


@pytest.mark.parametrize("data", [b"not gzip at all", gzip.compress(jsonl(*some_rows(50)))[:-20]])
def test_a_broken_gzip_file_is_refused(run, data):
    assert failure(run(FakeFiles({"a.jsonl.gz": data}))) == "bad_file"


# ---- the job ----


def test_the_row_cap_filters_and_several_files(run):
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(30)), "b.csv": b"id,text,score\nx,from csv,9\ny,low,1\n",
                     "c.jsonl": jsonl(*some_rows(30))})
    messages = run(hub, row_cap=5, filters=[{"column": "score", "op": "min", "value": 8}],
                   paths=["b.csv", "a.jsonl", "c.jsonl"])
    assert run.texts() == ["from csv", "text 8", "text 9", "text 18", "text 19"]
    assert [(row["file"], row["row_index"]) for row in run.rows()] == [(0, 0), (1, 8), (1, 9), (1, 18), (1, 19)]
    assert summary(messages) == {"requested": 5, "found": 5, "chunks": 1}
    assert "c.jsonl" not in hub.served


def test_downloads_are_pinned_to_the_commit_and_the_signed_address_is_not_told(run, caplog):
    hub = FakeFiles({"data/a b#?.jsonl": jsonl(*some_rows(2))})
    messages = run(hub)
    resolved = [request for request in hub.requests if "/resolve/" in request.url.path]
    assert [request.url.raw_path for request in resolved] == [
        f"/datasets/fake/rawfiles/resolve/{SHA}/data/a%20b%23%3F.jsonl".encode()
    ]
    assert "signed-address-secret" not in json.dumps(run.sent) + caplog.text
    assert summary(messages)["found"] == 2


def test_chunks_of_500_and_resume_after_a_crash(run):
    class Crash(BaseException):
        pass

    contents = {"a.jsonl": jsonl(*some_rows(700)), "b.jsonl": jsonl(*some_rows(600, start=700))}
    hub = FakeFiles(contents)

    def die(name):
        if name == "b.jsonl":
            raise Crash

    hub.on_resolve = die
    with pytest.raises(Crash):
        run(hub, row_cap=1200)
    first = [args[1] for name, args in run.sent if name == "hub.tasks.ingest_chunk"]
    assert first == [0]
    again = FakeFiles(contents)
    messages = run(again, row_cap=1200)
    assert summary(messages) == {"requested": 1200, "found": 1200, "chunks": 3}
    assert run.texts() == [f"text {n}" for n in range(1200)]
    assert [(row["file"], row["row_index"]) for row in run.rows()][699:702] == [(0, 699), (1, 0), (1, 1)]


def test_a_connection_that_drops_is_taken_up_where_it_was(run):
    data = jsonl(*some_rows(20))
    attempts = []

    def flaky(name):
        attempts.append(name)
        if len(attempts) > 1:
            return None

        def body():
            yield data[: len(data) // 2]
            raise httpx2.ReadError("dropped https://cdn?sig=secret")

        return httpx2.Response(200, content=body())

    messages = run(FakeFiles({"a.jsonl": data}, on_cdn=flaky))
    assert summary(messages)["found"] == 20
    assert run.texts() == [f"text {n}" for n in range(20)]
    assert len(attempts) == 2 and fetch.NETWORK_WAITS[0] in run.clock.slept


@pytest.mark.parametrize(
    "status, code", [(401, "not_accessible"), (403, "not_accessible"), (404, "not_found"), (429, "rate_limited"),
                     (500, "unavailable"), (418, "bad_response")],
)
def test_download_failures(run, status, code):
    hub = FakeFiles({"a.jsonl": b"x"})
    hub.on_resolve = lambda name: httpx2.Response(status, content=b"no")
    assert failure(run(hub)) == code


def test_cancel_stops_before_the_next_file(run):
    hub = FakeFiles({"a.jsonl": jsonl(*some_rows(3)), "b.jsonl": jsonl(*some_rows(3))})

    def cancel(name):
        run.redis.set(CANCEL, "1")

    hub.on_cdn = cancel
    assert failure(run(hub)) == "cancelled"
    assert hub.resolved == ["a.jsonl"]


def test_a_fast_file_waits_for_django_to_load_the_chunks(run, monkeypatch):
    run.dirs.job_budget = 100_000
    waited = []

    def sleep(seconds):
        waited.append(seconds)
        for path in run.dirs.path(JOB_KEY).glob("chunk-*"):
            path.unlink()  # Django has loaded it

    monkeypatch.setattr(fetch, "sleep", sleep)
    rows = [{"id": n, "text": "y" * 100} for n in range(3000)]
    messages = run(FakeFiles({"a.jsonl": jsonl(*rows)}), row_cap=3000)
    assert summary(messages)["found"] == 3000 and waited


# ---- stalls a stranger's file could cause ----


def test_a_header_over_1000_columns_is_refused_before_naming(run, monkeypatch):
    """Naming repeated columns takes time that grows with the square of their number (review of pull request 48)."""
    named = []
    monkeypatch.setattr(columns, "_free", lambda name, taken: named.append(name) or name)
    data = b"text," + b"a," * 200_000 + b"a\n1\n"
    assert failure(run(FakeFiles({"a.csv": data}))) == "bad_file"
    assert named == []
    assert failure(run(FakeFiles({"a.tsv": data.replace(b",", b"\t")}), job_key=OTHER_KEY)) == "bad_file"


def test_a_header_of_1000_repeated_columns_is_read(run):
    data = b"text" + b",a" * 999 + b"\nhello" + b",x" * 999 + b"\n"
    mapping = {"columns": {"text": "text", "a_999": "last"}, "text_column": "text"}
    run(FakeFiles({"a.csv": data}), mapping=mapping)
    assert run.rows()[0]["cells"] == {"text": "hello", "a_999": "x"}


def test_naming_columns_looks_at_the_cancel_flag(run, monkeypatch):
    real = columns._free

    def cancel_during_the_header(name, taken):
        run.redis.set(CANCEL, "1")
        return real(name, taken)

    monkeypatch.setattr(columns, "_free", cancel_during_the_header)
    data = b"text" + b",a" * 500 + b"\nhello" + b",x" * 500 + b"\n"
    assert failure(run(FakeFiles({"a.csv": data}))) == "cancelled"
    assert run.rows() == []


def test_a_row_of_very_many_keys_is_not_searched_key_by_key():
    class Unlisted(dict):
        def items(self):
            raise AssertionError("every key of the row was looked at, for every wanted column")

        def __iter__(self):
            raise AssertionError("every key of the row was looked at, for every wanted column")

    row = Unlisted(translation_x={"en_us": "hello"}, meta={"a": 1})
    assert files._found(row, {"translation_x_en_us", "meta_a", "absent_column"}) == {
        "translation_x_en_us": "hello",
        "meta_a": 1,
    }


def test_a_json_element_that_comes_in_tiny_pieces_is_not_parsed_again_for_each(monkeypatch):
    attempts = []

    class Counting(json.JSONDecoder):
        def raw_decode(self, *args):
            attempts.append(1)
            return super().raw_decode(*args)

    monkeypatch.setattr(files.json, "JSONDecoder", Counting)
    data = json.dumps([{"text": "x" * 200_000}]).encode()
    pieces = (data[start : start + 100] for start in range(0, len(data), 100))
    assert [len(row["text"]) for row in files.rows(pieces, "a.json", set(), [10**9], lambda: None)] == [200_000]
    assert len(attempts) < 10


def test_a_gzip_file_of_too_many_members_is_refused(run, monkeypatch):
    monkeypatch.setattr(files, "MAX_GZIP_MEMBERS", 5)
    data = b"".join(gzip.compress(jsonl(row)) for row in some_rows(6))
    assert failure(run(FakeFiles({"a.jsonl.gz": data}))) == "bad_file"
    five = b"".join(gzip.compress(jsonl(row)) for row in some_rows(5))
    assert summary(run(FakeFiles({"a.jsonl.gz": five}), job_key=OTHER_KEY))["found"] == 5


def test_the_cap_of_a_json_file_holds_for_a_gzipped_one(run, monkeypatch):
    monkeypatch.setattr(files, "MAX_JSON_FILE_BYTES", 500)
    data = gzip.compress(json.dumps(some_rows(20)).encode())
    assert len(data) < 500
    assert failure(run(FakeFiles({"a.json.gz": data}))) == "files_too_large"
    # a line format of the same size is under its own cap
    lines = gzip.compress(jsonl(*some_rows(20)))
    assert summary(run(FakeFiles({"a.jsonl.gz": lines}), job_key=OTHER_KEY))["found"] == 20


# ---- waiting for Django ----


def loaded_after(run, monkeypatch, seconds):
    """Django loads the chunks only when hub-io waits, `seconds` after it began to."""
    waited = []

    def sleep(asked):
        waited.append(asked)
        run.clock.now += seconds if asked == files.ROOM_WAIT_SECONDS else asked
        for path in run.dirs.path(JOB_KEY).glob("chunk-*"):
            path.unlink()

    monkeypatch.setattr(fetch, "sleep", sleep)
    return waited


def in_pieces(data, size=4096):
    return lambda name: httpx2.Response(200, content=(data[start : start + size] for start in range(0, len(data), size)))


def test_room_is_waited_for_also_after_a_chunk_closed_by_its_size(run, monkeypatch):
    run.dirs.job_budget = 100_000
    monkeypatch.setattr(fetch, "CHUNK_BYTES", 30_000)
    waited = loaded_after(run, monkeypatch, 2)
    rows = [{"id": n, "text": "y" * 1000} for n in range(400)]
    assert summary(run(FakeFiles({"a.jsonl": jsonl(*rows)}), row_cap=400))["found"] == 400
    assert files.ROOM_WAIT_SECONDS in waited


def test_waiting_for_django_does_not_count_against_the_download_deadline(run, monkeypatch):
    run.dirs.job_budget = 100_000
    waited = loaded_after(run, monkeypatch, 400)
    data = jsonl(*({"id": n, "text": "y" * 100} for n in range(3000)))
    hub = FakeFiles({"a.jsonl": data}, on_cdn=in_pieces(data))
    assert summary(run(hub, row_cap=3000))["found"] == 3000
    assert waited.count(files.ROOM_WAIT_SECONDS) >= 3
    assert hub.served == ["a.jsonl"]  # not downloaded a second time
