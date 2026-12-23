"""The push of a built export (card P5-3a): Parquet, one private repository, one commit, a tag. The Hub is made up
(`fake_hub_repos.py`); `huggingface_hub` itself runs unchanged behind the egress guard. Every token here is made up."""

import hashlib
import json
import logging
import os
import time

import httpx2
import pyarrow.parquet as pq
import pytest

from hubio import contract, egress, export, jobs, tasks

from conftest import Resolver
from fake_hub_repos import STORAGE, FakeHubRepos, Repo

TOKEN = "made-up-write-token-for-tests"
NAMESPACE = "test-space"
REPO = f"{NAMESPACE}/keep-or-drop"
KEY = "0123456789ab4cde8f0123456789abcd"
JOB_ID = 7

FORM = {
    "format": 1,
    "schema_version": 2,
    "title": "Keep or drop",
    "instructions": "",
    "fields": [
        {"name": "text", "title": "Document", "type": "long_text", "primary": True},
        {"name": "score", "title": "Score", "type": "metadata"},
        {"name": "mixed", "title": "Mixed", "type": "metadata"},
        {"name": "flag", "title": "Flag", "type": "metadata"},
    ],
    "questions": [
        {"name": "decision", "type": "single_choice"},
        {"name": "reasons", "type": "multi_choice"},
        {"name": "quality", "type": "rating"},
        {"name": "count", "type": "number", "integer": True},
        {"name": "share", "type": "number", "integer": False},
        {"name": "comment", "type": "text"},
        {"name": "places", "type": "span_labels", "target": "text"},
    ],
}


def row(number, **changes):
    text = f"ত্রিপুরা document {number} near Udaipur 🙂"
    value = {
        "record_id": f"r_{number:032d}",
        "language": "Kokborok",
        "schema_version": 2,
        "stage": "annotated",
        "fields": {"text": text, "score": number, "mixed": "three" if number % 2 else 3, "flag": bool(number % 2)},
        "answers": {
            "decision": "keep",
            "reasons": ["a", "b"] if number % 2 else None,
            "quality": 4,
            "count": number,
            "share": 0.5 if number % 2 else 1,
            "comment": None if number % 2 else "line one\nline two\u2028three",
            "places": [{"start": 0, "end": 8, "text": text[0:8], "labels": ["place", "town"]}] if number % 2 else None,
        },
        "source": {"kind": "hf", "repo_id": "HuggingFaceFW/fineweb-2", "revision": "c" * 40, "config": "trp_Latn",
                   "split": "train", "row_index": number, "license": "odc-by"},
    }
    if number % 3 == 0:
        value["shown_fields"] = {"text": "shown " + text}
    value.update(changes)
    return value


class Push:
    """A built export in a job folder, the made-up Hub, and what hub-io sends back."""

    def __init__(self, monkeypatch, root):
        self.root, self.sent = root, []
        self.dirs = jobs.JobDirs(root, min_free=0)
        self.hub = FakeHubRepos(TOKEN)
        monkeypatch.setenv("HUB_WRITE_TOKEN", f" {TOKEN}\n")
        monkeypatch.setenv("HUB_EXPORT_NAMESPACES", f"other-space, {NAMESPACE}")
        monkeypatch.delenv("HUB_READ_TOKEN", raising=False)
        monkeypatch.setattr(tasks, "send_back", self.send)
        monkeypatch.setattr(tasks, "new_job_dirs", lambda: self.dirs)
        egress.install_guard(transport=self.hub.transport, resolve=Resolver())
        self.files([row(0), row(1), row(2)])

    def send(self, name, args):
        contract.validate(name, args)
        self.sent.append((name, args))

    @property
    def folder(self):
        return self.root / KEY

    def files(self, rows, form=FORM, readme="---\nlicense: cc-by-4.0\n---\n\n# Keep or drop\n"):
        self.folder.mkdir(parents=True, exist_ok=True)
        self.rows = rows
        content = {
            "rows.jsonl": "".join(json.dumps(each, ensure_ascii=False) + "\n" for each in rows),
            "schema.json": json.dumps(form, ensure_ascii=False, indent=2) + "\n",
            "export_manifest.json": json.dumps({"format": 1, "rows": len(rows)}, indent=2) + "\n",
            "README.md": readme,
        }
        self.spec_files = {}
        for name, text in content.items():
            data = text.encode("utf-8")
            (self.folder / name).write_bytes(data)
            self.spec_files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    def spec(self, **changes):
        spec = {"job_id": JOB_ID, "job_key": KEY, "repo_id": REPO, "version": 1, "attempt": 1, "community": False,
                "not_after": int(time.time()) + 600, "files": self.spec_files}
        spec.update(changes)
        return spec

    def __call__(self, **changes):
        self.sent.clear()
        tasks.push(self.spec(**changes))
        # a sign of life when it starts, then one answer
        assert self.sent[0] == ("hub.tasks.export_heartbeat", [JOB_ID]), self.sent
        answers = [each for each in self.sent if each[0] != "hub.tasks.export_heartbeat"]
        assert len(answers) == 1 and self.sent[-1] == answers[0], self.sent
        return answers[0]

    def done(self, **changes):
        name, args = self(**changes)
        assert name == "hub.tasks.export_pushed", (name, args)
        assert args[0] == JOB_ID
        return args[1]

    def failed(self, **changes):
        name, args = self(**changes)
        assert name == "hub.tasks.export_failed", (name, args)
        assert args[:2] == [JOB_ID, changes.get("attempt", 1)]
        return args[2], args[3]

    def earlier(self, version):
        """A version whose push never answered, as Django names it: by its number and the manifest it wrote."""
        data = (self.folder / "export_manifest.json").read_bytes()
        return {"version": version, "manifest_blob": hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()}

    def repo(self):
        return self.hub.repo(REPO)

    def table(self):
        import pyarrow as pa

        tables = [pq.read_table(pa.BufferReader(self.repo().files[path])) for path in self.repo().data_files()]
        return pa.concat_tables(tables)


@pytest.fixture
def push(monkeypatch, tmp_path):
    yield Push(monkeypatch, tmp_path)
    egress.install_guard()


# ---- the push ----


def test_a_new_private_repository_one_commit_and_a_tag(push):
    result = push.done()
    repo = push.repo()
    assert repo.private and repo.gated is False
    assert result["tag"] == "shoonya-export-1" and result["commit_sha"] == repo.sha == repo.tags["shoonya-export-1"]
    assert [commit["title"] for commit in repo.commits] == ["Shoonya export 1", "initial commit"]
    assert sorted(repo.files) == [".gitattributes", "README.md", "data/train-00000-of-00001.parquet",
                                  "export_manifest.json", "schema.json"]
    for entry in result["files"]:
        data = repo.files[entry["path"]]
        assert (entry["sha256"], entry["bytes"]) == (hashlib.sha256(data).hexdigest(), len(data))
    assert {entry["path"] for entry in result["files"]} == set(repo.files) - {".gitattributes"}
    assert push.hub.made("commit") == 1 and push.hub.made("upload") == 1
    create = next(r for r in push.hub.requests if r.url.path == "/api/repos/create")
    assert json.loads(create.content)["visibility"] == "private"
    commit = next(r for r in push.hub.requests if "/commit/" in r.url.path)
    assert json.loads(commit.content.splitlines()[0])["value"]["parentCommit"] == repo.commits[1]["id"]
    # what was made for the upload is gone, what Django wrote is as it was
    assert sorted(os.listdir(push.folder)) == ["README.md", "export_manifest.json", "rows.jsonl", "schema.json"]


def test_the_token_goes_to_the_hub_only(push):
    push.done()
    to_hub = [r for r in push.hub.requests if r.url.host == "huggingface.co"]
    to_storage = [r for r in push.hub.requests if r.url.host == STORAGE]
    assert to_storage and not any("authorization" in r.headers for r in to_storage)
    assert to_hub and all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in to_hub)


def test_storage_is_reachable_by_put_during_an_upload_only():
    url, put = httpx2.URL(f"https://{STORAGE}/lfs.huggingface.co/x"), Resolver()
    with pytest.raises(egress.EgressRefused):
        egress.check_url(url, put, method="PUT")
    with egress.uploads():
        egress.check_url(url, put, method="PUT")
        for method in ("GET", "POST", "DELETE", "HEAD"):
            with pytest.raises(egress.EgressRefused):
                egress.check_url(url, put, method=method)
        with pytest.raises(egress.EgressRefused):
            egress.check_url(httpx2.URL("https://evil.s3.us-east-1.amazonaws.com/x"), put, method="PUT")
    with pytest.raises(egress.EgressRefused):
        egress.check_url(url, put, method="PUT")


def test_parquet_round_trip_equals_jsonl(push):
    rows = [row(number) for number in range(12)]
    rows[0].update(annotated_by="annotator_01", reviewed_by=None, super_checked_by=None)
    for other in rows[1:]:
        other.update(annotated_by=None, reviewed_by="annotator_02", super_checked_by=None)
    push.files(rows)
    push.done()
    read = push.table().to_pylist()
    assert len(read) == len(rows)
    for wrote, got in zip(rows, read):
        for name in ("record_id", "language", "schema_version", "stage", "annotated_by", "reviewed_by",
                     "super_checked_by"):
            assert got[name] == wrote[name], name
        assert got["fields"]["text"] == wrote["fields"]["text"]
        assert got["fields"]["score"] == wrote["fields"]["score"]
        assert got["fields"]["flag"] is wrote["fields"]["flag"]
        # a column that holds numbers and text is text
        assert got["fields"]["mixed"] == str(wrote["fields"]["mixed"])
        assert got["answers"] == wrote["answers"]
        assert got["shown_fields"] == wrote.get("shown_fields")
        assert got["source"] == wrote["source"]
    import pyarrow as pa

    schema = push.table().schema
    assert schema.field("schema_version").type == pa.int32()
    answers = schema.field("answers").type
    assert answers.field("reasons").type == pa.list_(pa.string())
    assert answers.field("count").type == pa.int64() and answers.field("share").type == pa.float64()
    mark = answers.field("places").type.value_type
    assert [(f.name, f.type) for f in mark] == [
        ("start", pa.int32()), ("end", pa.int32()), ("text", pa.string()), ("labels", pa.list_(pa.string()))]


def test_columns_nobody_filled_and_a_row_without_source_values(push):
    empty = row(1, fields={"text": None, "score": None, "mixed": None, "flag": None},
                answers={question["name"]: None for question in FORM["questions"]},
                source={"kind": "upload", "license": None})
    push.files([empty])
    push.done()
    (got,) = push.table().to_pylist()
    assert got["answers"] == empty["answers"] and got["fields"] == empty["fields"]
    assert got["source"] == empty["source"] and "shown_fields" not in got and "annotated_by" not in got


def test_an_integer_question_with_an_older_fraction_stays_a_number(push):
    one = row(1)
    one["answers"]["count"] = 2.5
    push.files([row(0), one])
    push.done()
    assert [each["answers"]["count"] for each in push.table().to_pylist()] == [0.0, 2.5]


def test_shards_respect_the_size_limit(push, monkeypatch):
    monkeypatch.setattr(export, "ROW_GROUP_ROWS", 10)
    monkeypatch.setattr(export, "MAX_SHARD_BYTES", 25_000)
    push.files([row(number) for number in range(200)])
    push.done()
    names = push.repo().data_files()
    count = len(names)
    assert count > 2 and names == [f"data/train-{n:05d}-of-{count:05d}.parquet" for n in range(count)]
    assert all(len(push.repo().files[name]) <= 25_000 for name in names)
    assert [each["record_id"] for each in push.table().to_pylist()] == [each["record_id"] for each in push.rows]
    assert push.hub.made("commit") == 1


def test_a_row_group_is_bounded_in_rows_and_bytes(push, monkeypatch):
    import pyarrow as pa

    monkeypatch.setattr(export, "ROW_GROUP_ROWS", 4)
    push.files([row(number) for number in range(10)])
    push.done()
    data = push.repo().files["data/train-00000-of-00001.parquet"]
    metadata = pq.ParquetFile(pa.BufferReader(data)).metadata
    assert [metadata.row_group(n).num_rows for n in range(metadata.num_row_groups)] == [4, 4, 2]
    monkeypatch.setattr(export, "ROW_GROUP_BYTES", 1)
    push.files([row(number) for number in range(3)], readme="# again\n")
    push.done(version=2, parent=push.repo().sha)
    data = push.repo().files["data/train-00000-of-00001.parquet"]
    assert pq.ParquetFile(pa.BufferReader(data)).metadata.num_row_groups == 3


def test_a_second_version_is_one_commit_that_takes_the_old_data_files_away(push, monkeypatch):
    monkeypatch.setattr(export, "ROW_GROUP_ROWS", 5)
    monkeypatch.setattr(export, "MAX_SHARD_BYTES", 20_000)
    push.files([row(number) for number in range(100)])
    first = push.done()
    assert len(push.repo().data_files()) > 1
    push.repo().files["NOTES.md"] = b"the owner's own file"
    monkeypatch.setattr(export, "MAX_SHARD_BYTES", 256 * 1024**2)
    push.files([row(1)])
    second = push.done(version=2, parent=first["commit_sha"])
    repo = push.repo()
    assert repo.data_files() == ["data/train-00000-of-00001.parquet"] and repo.files["NOTES.md"]
    assert [commit["title"] for commit in repo.commits] == ["Shoonya export 2", "Shoonya export 1", "initial commit"]
    assert repo.tags == {"shoonya-export-1": first["commit_sha"], "shoonya-export-2": second["commit_sha"]}


# ---- what is refused ----


def nothing_written(push):
    return not any(push.hub.made(call) for call in ("create", "settings", "upload", "commit", "tag"))


@pytest.mark.parametrize("repo_id", ["someone-else/keep-or-drop", "Test-Space/keep-or-drop"])
def test_a_namespace_outside_the_allow_list_is_refused(push, repo_id):
    assert push.failed(repo_id=repo_id) == ("namespace_refused", False)
    assert push.hub.requests == []


def test_without_namespaces_nothing_is_pushed(push, monkeypatch):
    monkeypatch.setenv("HUB_EXPORT_NAMESPACES", "")
    assert push.failed() == ("namespace_refused", False)
    assert push.hub.requests == []


def test_without_a_write_token_nothing_is_pushed_and_the_read_token_is_not_used(push, monkeypatch):
    monkeypatch.delenv("HUB_WRITE_TOKEN")
    monkeypatch.setenv("HUB_READ_TOKEN", TOKEN)
    assert push.failed() == ("no_token", False)
    assert push.hub.requests == []


@pytest.mark.parametrize("gated", [False, "manual"])
def test_an_existing_public_repository_is_refused(push, gated):
    push.hub.repos[REPO] = Repo(REPO, private=False, gated=gated)
    assert push.failed() == ("repo_public", False)
    assert nothing_written(push)
    assert push.repo().private is False and push.repo().gated == gated


def test_a_private_repository_with_files_of_someone_else_is_refused(push):
    push.hub.repos[REPO] = Repo(REPO, files={"data.csv": b"a,b\n"})
    assert push.failed() == ("repo_not_ours", False)
    assert nothing_written(push)


def test_an_empty_private_repository_is_used(push):
    push.hub.repos[REPO] = Repo(REPO)
    push.done()
    assert push.hub.made("create") == 0


def test_a_repository_that_was_moved_elsewhere_is_refused(push):
    push.hub.repos[REPO] = Repo("other-space/renamed")
    assert push.failed() == ("repo_not_ours", False)
    assert nothing_written(push)


def test_a_repository_we_may_not_see_is_refused(push):
    push.hub.hooks["create"] = lambda request: httpx2.Response(409, content=b'{"error": "exists"}')
    assert push.failed() == ("repo_not_ours", False)
    assert push.hub.made("commit") == 0


def test_a_repository_changed_by_someone_else_is_not_overwritten(push):
    first = push.done()
    repo = push.repo()
    repo.files["README.md"] = b"changed by hand"
    repo.commit("edit")
    push.files([row(5)])
    assert push.failed(version=2, parent=first["commit_sha"]) == ("repo_changed", False)
    assert repo.files["README.md"] == b"changed by hand" and push.hub.made("commit") == 1


def test_a_repository_that_was_deleted_and_made_again_is_fresh(push):
    push.done(version=3, parent="a" * 40)
    assert push.repo().tags == {"shoonya-export-3": push.repo().sha}


def test_a_head_left_by_an_unconfirmed_push_of_ours_is_accepted(push):
    push.done()
    first = push.earlier(1)
    push.files([row(9)])
    push.done(version=2, unconfirmed=[first])
    assert push.repo().tags["shoonya-export-2"] == push.repo().sha


def test_a_change_between_the_check_and_the_commit_is_refused_by_the_parent_commit(push):
    first = push.done()
    repo = push.repo()
    push.files([row(5)])
    push.hub.hooks["preupload"] = lambda request: repo.commit("meanwhile")
    assert push.failed(version=2, parent=first["commit_sha"]) == ("repo_changed", False)
    assert repo.commits[0]["title"] == "meanwhile" and "shoonya-export-2" not in repo.tags


def test_an_old_message_is_not_pushed(push):
    assert push.failed(not_after=int(time.time()) - 1) == ("expired", False)
    assert push.hub.made("commit") == 0 and push.hub.made("upload") == 0


@pytest.mark.parametrize("name", ["rows.jsonl", "schema.json", "export_manifest.json", "README.md"])
@pytest.mark.parametrize("how", ["changed", "gone", "link", "pipe"])
def test_files_that_are_not_the_ones_django_made_are_refused(push, tmp_path, name, how):
    path = push.folder / name
    data = path.read_bytes()
    path.unlink()
    if how == "changed":
        path.write_bytes(data[:-2] + b"!\n")
    elif how == "link":
        (tmp_path / "outside").write_bytes(data)
        path.symlink_to(tmp_path / "outside")
    elif how == "pipe":
        os.mkfifo(path)
    assert push.failed() == ("files_changed", False)
    assert push.hub.requests == []


def test_a_row_the_table_cannot_hold_fails_before_the_hub(push):
    push.files([{"record_id": "r_1"}])
    assert push.failed() == ("bad_rows", False)
    assert push.hub.requests == []


# ---- community texts ----


def test_a_community_export_is_private_and_gated_before_any_data(push):
    seen = []
    push.hub.hooks["commit"] = lambda request: seen.append((push.repo().private, push.repo().gated))
    push.done(community=True)
    assert seen == [(True, "manual")] and push.repo().gated == "manual"
    assert push.hub.calls.index("settings") < push.hub.calls.index("upload")
    # the next version finds the gate on and leaves it
    push.files([row(8)])
    push.done(community=True, version=2, parent=push.repo().sha)
    assert push.hub.made("settings") == 1


def test_a_gate_the_hub_does_not_turn_on_stops_the_push(push):
    push.hub.hooks["settings"] = lambda request: httpx2.Response(200, json={})
    assert push.failed(community=True) == ("gate_failed", False)
    assert push.hub.made("commit") == 0 and push.hub.made("upload") == 0


def test_a_gate_the_hub_refuses_stops_the_push(push):
    push.hub.hooks["settings"] = lambda request: httpx2.Response(400, json={"error": "private repos cannot be gated"})
    assert push.failed(community=True) == ("gate_failed", False)
    assert push.hub.made("commit") == 0


def test_a_repository_that_turned_public_during_the_upload_gets_nothing(push):
    push.hub.hooks["upload"] = lambda request: setattr(push.repo(), "private", False)
    assert push.failed() == ("repo_public", False)
    assert push.hub.made("commit") == 0


# ---- again, after something went wrong ----


def test_a_push_whose_answer_was_lost_is_not_committed_twice(push):
    first = push.done()
    again = push.done(not_after=0)  # also when the message has grown old: it is on the Hub
    assert again == first and push.hub.made("commit") == 1 and push.hub.made("tag") == 1


def test_a_tag_that_failed_is_reported_as_on_the_hub_and_made_at_the_next_try(push):
    push.hub.hooks["tag"] = lambda request: httpx2.Response(500, content=b"{}")
    assert push.failed() == ("internal", True)
    assert push.repo().tags == {} and push.hub.made("commit") == 1
    del push.hub.hooks["tag"]
    result = push.done()
    assert push.repo().tags == {"shoonya-export-1": result["commit_sha"]} and push.hub.made("commit") == 1


def test_a_tag_of_that_name_on_another_commit(push):
    push.hub.repos[REPO] = Repo(REPO)
    push.repo().tags["shoonya-export-1"] = "b" * 40
    assert push.failed() == ("tag_taken", True)


def test_a_commit_whose_answer_never_came(push):
    def lost(request):
        raise httpx2.ReadError("connection reset")

    push.hub.hooks["commit"] = lost
    assert push.failed() == ("network", True)


# ---- a commit whose answer was lost, and no tag ----


def lose_the_commit_answer(push):
    """The commit is made; nothing comes back, so no tag is made either."""
    commit = push.hub._commit

    def lost(repo, request):
        commit(repo, request)
        raise httpx2.ReadError("connection reset")

    push.hub._commit = lost
    return commit


@pytest.mark.parametrize("pushed_before", [False, True])
def test_a_new_build_goes_on_top_of_our_own_untagged_commit(push, pushed_before):
    parent = {"parent": push.done()["commit_sha"]} if pushed_before else {}
    push.files([row(4)])
    version = 2 if pushed_before else 1
    commit = lose_the_commit_answer(push)
    assert push.failed(version=version, **parent) == ("network", True)
    push.hub._commit = commit
    lost = push.earlier(version)
    push.files([row(5), row(6)])  # built again: other rows, another manifest
    push.done(version=version + 1, unconfirmed=[lost], **parent)
    assert push.repo().tags[f"shoonya-export-{version + 1}"] == push.repo().sha
    assert push.table().num_rows == 2


@pytest.mark.parametrize("what", ["a commit on top", "another manifest", "not one of ours"])
def test_an_untagged_head_that_is_not_shown_to_be_ours_is_left_alone(push, what):
    commit = lose_the_commit_answer(push)
    assert push.failed() == ("network", True)
    push.hub._commit = commit
    lost = push.earlier(1)
    repo = push.repo()
    if what == "a commit on top":  # the manifest is still ours, the head is not
        repo.files["README.md"] = b"changed by hand"
        repo.commit("edit")
    elif what == "another manifest":
        lost["manifest_blob"] = "d" * 40
    push.files([row(5), row(6)])
    unconfirmed = [] if what == "not one of ours" else [lost]
    head = repo.sha
    assert push.failed(version=2, unconfirmed=unconfirmed) == ("repo_not_ours", False)
    assert repo.sha == head


# ---- an upload address the guard does not know ----


def test_an_upload_host_that_is_not_listed_has_its_own_code_and_is_logged(push, caplog):
    other = "hf-hub-lfs-eu-west-3.s3-accelerate.amazonaws.com"
    batch = push.hub._batch

    def elsewhere(request, repo_id):
        return httpx2.Response(200, content=batch(request, repo_id).content.replace(STORAGE.encode(), other.encode()),
                               headers={"content-type": "application/json"})

    push.hub._batch = elsewhere
    caplog.set_level(logging.WARNING)
    assert push.failed() == ("upload_host", False)
    assert push.hub.made("commit") == 0
    assert other in caplog.text and "signed-secret" not in caplog.text and "X-Amz" not in caplog.text


@pytest.mark.parametrize("host", ["cdn-lfs.hf.co", "us.aws.cdn.hf.co", "cas.huggingface.co"])
def test_only_the_two_hub_hosts_are_written_to(host):
    url, public = httpx2.URL(f"https://{host}/x"), Resolver()
    egress.check_url(url, public, method="GET")
    egress.check_url(url, public, method="HEAD")
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        with pytest.raises(egress.EgressRefused):
            egress.check_url(url, public, method=method)
    with egress.uploads(), pytest.raises(egress.EgressRefused):
        egress.check_url(url, public, method="PUT")
    for hub in egress.TOKEN_HOSTS:
        egress.check_url(httpx2.URL(f"https://{hub}/x"), public, method="POST")


# ---- the gate, when the files are there already ----


def test_the_gate_is_turned_on_again_when_the_files_are_already_there(push):
    push.done(community=True)
    push.repo().gated = False  # switched off on the Hub
    push.done(community=True)
    assert push.repo().gated == "manual" and push.hub.made("commit") == 1


def test_a_gate_that_cannot_be_turned_on_again_is_a_failure_with_the_data_on_the_hub(push):
    push.done(community=True)
    push.repo().gated = False
    push.hub.hooks["settings"] = lambda request: httpx2.Response(200, json={})
    assert push.failed(community=True) == ("gate_failed", True)


# ---- the token ----


def everything(push, caplog):
    written = b"".join(path.read_bytes() for path in push.root.rglob("*") if path.is_file() and not path.is_symlink())
    return " ".join([json.dumps(push.sent), caplog.text, written.decode("utf-8", "replace")])


def echo(status):
    body = json.dumps({"error": f"bad token Bearer {TOKEN} {TOKEN}"}).encode()
    return lambda request: httpx2.Response(status, headers={"x-error-message": f"token {TOKEN}"}, content=body)


def boom(kind):
    def raise_it(request):
        raise kind(f"cannot with Bearer {TOKEN} at https://{STORAGE}/x?X-Amz-Signature=signed-secret")

    return raise_it


@pytest.mark.parametrize("call", ["info", "create", "preupload", "batch", "upload", "commit", "tag"])
@pytest.mark.parametrize("answer", [echo(401), echo(403), echo(400), boom(httpx2.ConnectError), boom(RuntimeError)],
                         ids=["401", "403", "400", "connect", "runtime"])
def test_token_never_in_messages_errors_or_logs(push, caplog, call, answer, monkeypatch):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr("time.sleep", lambda seconds: None)  # the library's retries
    push.hub.hooks[call] = answer
    name, args = push()
    assert name == "hub.tasks.export_failed", (name, args)
    said = everything(push, caplog)
    assert TOKEN not in said and "signed-secret" not in said


def test_a_wrong_token_is_not_accessible(push, monkeypatch):
    monkeypatch.setenv("HUB_WRITE_TOKEN", "made-up-old-token")
    assert push.failed() == ("not_accessible", False)


def test_a_long_upload_keeps_saying_that_it_is_alive(push, monkeypatch):
    """Django takes a queued import for lost when hub-io shows no life for ten minutes."""
    monkeypatch.setattr(tasks, "HEARTBEAT_SECONDS", 0.01)
    push.hub.hooks["upload"] = lambda request: time.sleep(0.2)
    push.done()
    assert push.sent.count(("hub.tasks.export_heartbeat", [JOB_ID])) > 2


def test_the_task_and_its_answers_are_in_the_contract():
    assert "hubio.push" in contract.TO_HUBIO
    assert {"hub.tasks.export_pushed", "hub.tasks.export_failed"} <= set(contract.TO_DJANGO)
    codes = contract.load()["$defs"]["push_failure"]["enum"]
    assert set(export.CODES) == set(codes)
