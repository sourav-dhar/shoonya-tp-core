import copy

import jsonschema
import pytest

from hubio import contract

KEY = "0123456789ab4def8123456789abcdef"
SHA = "a" * 40
INSPECT = {"job_id": 1, "job_key": KEY, "repo_id": "HuggingFaceFW/fineweb-2"}
PREVIEW = {**INSPECT, "revision_sha": SHA, "config": "trp_Latn", "split": "train"}
FETCH = {
    **PREVIEW,
    "mapping": {"columns": {"text": "text", "url": "source_url"}, "text_column": "text", "external_id_column": "id"},
    "options": {
        "row_cap": 1000,
        "mode": "spread",
        "seed": 7,
        "block_size": 100,
        "filters": [{"column": "language_score", "op": "min", "value": 0.9}],
    },
}

GOOD = {
    "hubio.ping": [],
    "hubio.inspect": [INSPECT],
    "hubio.preview": [PREVIEW],
    "hubio.fetch": [FETCH],
    "hub.tasks.inspect_ready": [
        1,
        {
            "revision_sha": SHA,
            "private": False,
            "gated": False,
            "license": "odc-by",
            "viewer": True,
            "splits": [{"config": "trp_Latn", "split": "train", "num_rows": 222}],
        },
    ],
    "hub.tasks.preview_ready": [
        1,
        {"columns": [{"name": "text", "type": "string"}], "rows": [{"text": "a", "n": 1, "x": None, "b": True}]},
    ],
    "hub.tasks.ingest_chunk": [1, 0, {"rows": 500, "fetched": 600, "filtered_out": 100}],
    "hub.tasks.fetch_finished": [1, {"requested": 1000, "found": 40, "chunks": 1}],
    "hub.tasks.job_failed": [1, "source_changed", "The dataset changed."],
    "hub.tasks.heartbeat": [1],
    "hubio.push": [
        {
            "job_id": 1,
            "job_key": KEY,
            "repo_id": "test-space/keep-or-drop",
            "version": 2,
            "attempt": 3,
            "community": True,
            "parent": SHA,
            "unconfirmed": [{"version": 1, "manifest_blob": SHA}],
            "not_after": 1_800_000_000,
            "files": {
                name: {"sha256": "b" * 64, "bytes": 3}
                for name in ("rows.jsonl", "schema.json", "export_manifest.json", "README.md")
            },
        }
    ],
    "hub.tasks.export_pushed": [
        1,
        {
            "commit_sha": SHA,
            "tag": "shoonya-export-2",
            "files": [{"path": "data/train-00000-of-00001.parquet", "sha256": "b" * 64, "bytes": 3}],
        },
    ],
    "hub.tasks.export_failed": [1, 3, "repo_public", False],
    "hub.tasks.export_heartbeat": [1],
    "hubio.set_visibility": [
        {
            "publication_id": 1,
            "repo_id": "test-space/keep-or-drop",
            "version": 2,
            "commit_sha": SHA,
            "visibility": "gated",
            "community": True,
            "sources": [{"repo_id": "HuggingFaceFW/fineweb-2", "license": "odc-by"}, {"repo_id": "a/b", "license": None}],
            "not_after": 1_800_000_000,
        }
    ],
    "hub.tasks.visibility_changed": [1],
    "hub.tasks.visibility_failed": [1, "source_changed", False],
}


def changed(value, path, new):
    value = copy.deepcopy(value)
    target = value
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = new
    return value


BAD = [
    ("hubio.ping", [1]),
    ("hubio.inspect", []),
    ("hubio.inspect", [INSPECT, INSPECT]),
    ("hubio.inspect", [changed(INSPECT, ["token"], "x")]),
    ("hubio.inspect", [changed(INSPECT, ["url"], "https://evil.test")]),
    ("hubio.inspect", [changed(INSPECT, ["job_id"], 0)]),
    ("hubio.inspect", [changed(INSPECT, ["job_key"], "../x")]),
    ("hubio.inspect", [changed(INSPECT, ["job_key"], KEY + "\n")]),
    ("hubio.inspect", [changed(INSPECT, ["repo_id"], "../x")]),
    ("hubio.inspect", [changed(INSPECT, ["repo_id"], "a/b/c")]),
    ("hubio.inspect", [changed(INSPECT, ["repo_id"], "https://evil.test/a")]),
    ("hubio.inspect", [changed(INSPECT, ["repo_id"], "a/b\n")]),
    ("hubio.inspect", [changed(INSPECT, ["repo_id"], "a/" + "b" * 97)]),
    ("hubio.inspect", [changed(INSPECT, ["revision"], "a/../b")]),
    ("hubio.inspect", [changed(INSPECT, ["revision"], "main?x=1")]),
    ("hubio.preview", [INSPECT]),
    ("hubio.preview", [changed(PREVIEW, ["revision_sha"], "main")]),
    ("hubio.preview", [changed(PREVIEW, ["config"], "a\x00b")]),
    ("hubio.fetch", [PREVIEW]),
    ("hubio.fetch", [changed(FETCH, ["options", "row_cap"], 20001)]),
    ("hubio.fetch", [changed(FETCH, ["options", "mode"], "all")]),
    ("hubio.fetch", [changed(FETCH, ["options", "filters"], [FETCH["options"]["filters"][0]] * 11)]),
    ("hubio.fetch", [changed(FETCH, ["options", "filters", 0, "op"], "regex")]),
    ("hubio.fetch", [changed(FETCH, ["mapping", "columns", "text"], "Text Key")]),
    ("hubio.fetch", [changed(FETCH, ["mapping", "columns"], {})]),
    ("hub.tasks.preview_ready", [1, {"columns": [], "rows": [{"text": "x" * 1001}]}]),
    ("hub.tasks.preview_ready", [1, {"columns": [], "rows": [{}] * 21}]),
    ("hub.tasks.preview_ready", [1, {"columns": [], "rows": [{"nested": {"a": 1}}]}]),
    ("hub.tasks.ingest_chunk", [1, -1, {"rows": 1, "fetched": 1, "filtered_out": 0}]),
    ("hub.tasks.ingest_chunk", [1, 0, {"rows": 501, "fetched": 501, "filtered_out": 0}]),
    ("hub.tasks.job_failed", [1, "Bad Code", "m"]),
    ("hub.tasks.job_failed", [1, "code", "m" * 501]),
    ("hub.tasks.heartbeat", [True]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["token"], "x")]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["visibility"], "public")]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["version"], 0)]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["files"], {})]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["files", "../x"], {"sha256": "b" * 64, "bytes": 3})]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["files", "rows.jsonl", "sha256"], "b" * 63)]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["parent"], "main")]),
    ("hub.tasks.export_pushed", [1, changed(GOOD["hub.tasks.export_pushed"][1], ["tag"], "v1")]),
    ("hub.tasks.export_pushed", [1, changed(GOOD["hub.tasks.export_pushed"][1], ["files", 0, "path"], "../x")]),
    ("hub.tasks.export_failed", [1, 1, "anything_else", False]),
    ("hub.tasks.export_failed", [1, 1, "network", 1]),
    ("hub.tasks.export_failed", [1, "network", False]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["unconfirmed"], [1])]),
    ("hubio.push", [changed(GOOD["hubio.push"][0], ["attempt"], 0)]),
]


@pytest.mark.parametrize(
    "field, value",
    [
        ("config", "trp_Latn"),
        ("config", "20220301.en"),
        ("config", "sample-10BT"),
        ("config", "en-fr"),
        ("split", "train"),
        ("split", "validation.1"),
    ],
)
def test_real_config_and_split_names_pass(field, value):
    contract.validate("hubio.preview", [changed(PREVIEW, [field], value)])


@pytest.mark.parametrize("revision", ["main", "v1.0", "refs/convert/parquet", "refs/pr/1", SHA])
def test_real_revisions_pass(revision):
    contract.validate("hubio.inspect", [changed(INSPECT, ["revision"], revision)])


@pytest.mark.parametrize(
    "field, value",
    [
        ("config", "a/b"),
        ("config", "a\\b"),
        ("config", ".."),
        ("config", "."),
        ("config", "a b"),
        ("config", "a?x=1"),
        ("config", "a#b"),
        ("config", "a%2Fb"),
        ("config", "-a"),
        ("config", "x" * 201),
        ("split", "a/b"),
        ("split", ".."),
        ("split", "train-1"),
        ("split", "train."),
        ("split", "train\n"),
        ("split", "x" * 101),
    ],
)
def test_odd_config_and_split_names_are_refused(field, value):
    with pytest.raises(contract.ContractError):
        contract.validate("hubio.preview", [changed(PREVIEW, [field], value)])


@pytest.mark.parametrize(
    "revision", ["/main", "main/", "a//b", "-x", ".git", "a/.b", "..", "a..b", "a b", "a%2e", "x" * 101, ""]
)
def test_odd_revisions_are_refused(revision):
    with pytest.raises(contract.ContractError):
        contract.validate("hubio.inspect", [changed(INSPECT, ["revision"], revision)])


@pytest.mark.parametrize("path, value", [
    (["visibility"], "private"), (["visibility"], "protected"), (["token"], "x"), (["commit_sha"], "main"),
    (["sources", 0, "repo_id"], "../x"), (["sources"], [{"repo_id": "a/b"}]), (["publication_id"], 0),
    (["repo_id"], "keep-or-drop"),
])
def test_publications_that_are_refused(path, value):
    with pytest.raises(contract.ContractError):
        contract.validate("hubio.set_visibility", [changed(GOOD["hubio.set_visibility"][0], path, value)])


def test_the_contract_parses_and_has_a_version():
    data = contract.load()
    assert data["version"] == contract.VERSION == 7
    assert data["queues"] == {"to_hubio": "hubio", "to_django": "default"}
    assert data["redis_keys"] == {"heartbeat": "hubio:heartbeat", "cancel": "hubjob:{job_key}:cancel"}
    assert data["job_files"]["chunk"] == "chunk-{number}.jsonl"
    assert data["job_files"]["max_rows_per_chunk"] == 500


@pytest.mark.parametrize(
    "name, args",
    [
        ("hub.tasks.ingest_chunk", [1, 0, {"rows": 1, "fetched": 2, "filtered_out": 0, "errors": 1,
                                           "replaced_characters": 3}]),
        ("hub.tasks.fetch_finished", [1, {"requested": 5, "found": 5, "chunks": 1, "partial": True}]),
    ],
)
def test_the_counts_added_by_version_3(name, args):
    contract.validate(name, args)


FILES_FETCH = {
    **{key: value for key, value in FETCH.items() if key not in ("config", "split")},
    "files": ["data/train.jsonl", "b.csv.gz"],
}
FILES_INSPECT = changed(GOOD["hub.tasks.inspect_ready"][1], ["viewer"], False)


def test_the_messages_added_by_version_4():
    contract.validate("hubio.fetch", [FILES_FETCH])
    listed = dict(FILES_INSPECT, files=[{"path": "data/train.jsonl", "size": 3}], files_truncated=True)
    contract.validate("hub.tasks.inspect_ready", [1, listed])
    contract.validate("hubio.fetch", [changed(FILES_FETCH, ["files"], ["a b/কক#?.tsv.gz", "x..y.json"])])


@pytest.mark.parametrize(
    "path",
    ["../x.jsonl", "a/../x.jsonl", "./x.jsonl", "a/./x.jsonl", "/x.jsonl", "a//x.jsonl", "a\\b.jsonl", "a\nb.jsonl",
     "x.py", "x.pkl", "x.zip", "x.arrow", "x.parquet.gz", "x.PARQUET", "x.jsonl\n", "x.gz", "", "x" * 300 + ".jsonl", 3],
)
def test_file_paths_that_are_refused(path):
    with pytest.raises(contract.ContractError):
        contract.validate("hubio.fetch", [changed(FILES_FETCH, ["files"], [path])])


def test_the_paths_added_by_version_5():
    contract.validate("hubio.fetch", [changed(FILES_FETCH, ["files"], ["data/train-00000-of-00002.parquet"])])


def test_a_fetch_needs_a_split_or_files():
    for spec in (changed(FILES_FETCH, ["files"], []), changed(FILES_FETCH, ["files"], ["a.json"] * 51),
                 {key: value for key, value in FILES_FETCH.items() if key != "files"}):
        with pytest.raises(contract.ContractError):
            contract.validate("hubio.fetch", [spec])


def test_task_names_in_both_directions():
    data = contract.load()
    assert sorted(data["to_hubio"]) == [
        "hubio.fetch", "hubio.inspect", "hubio.ping", "hubio.preview", "hubio.push", "hubio.set_visibility",
    ]
    assert sorted(data["to_django"]) == sorted(name for name in GOOD if name.startswith("hub.tasks."))


def test_every_argument_schema_is_a_valid_json_schema():
    data = contract.load()
    for direction in ("to_hubio", "to_django"):
        for task in data[direction].values():
            for argument in task["args"]:
                jsonschema.Draft202012Validator.check_schema({"$defs": data["$defs"], **argument["schema"]})


@pytest.mark.parametrize("name", sorted(GOOD))
def test_an_accepted_message_of_every_task(name):
    contract.validate(name, GOOD[name])


@pytest.mark.parametrize("name, args", BAD)
def test_refused_messages(name, args):
    with pytest.raises(contract.ContractError):
        contract.validate(name, args)


def test_an_unknown_task_is_refused():
    with pytest.raises(contract.ContractError):
        contract.validate("hubio.shell", [])


def test_the_error_names_the_place_but_not_the_value():
    with pytest.raises(contract.ContractError) as error:
        contract.validate("hubio.inspect", [changed(INSPECT, ["repo_id"], "SECRET-VALUE")])
    assert "repo_id" in str(error.value)
    assert "SECRET-VALUE" not in str(error.value)
