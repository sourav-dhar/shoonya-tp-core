"""The push of a built export to Hugging Face (card P5-3a; design spec D.2, D.4, D.6; owner decisions D2, D4).

Django (`backend/hub/export_push.py`) has checked that the export may go out and has written into the job folder
`rows.jsonl`, `schema.json`, `export_manifest.json` and `README.md` (the dataset card); the message holds the sha256
and size of each. `push` puts them into the dataset repository:

* only in a namespace of `HUB_EXPORT_NAMESPACES`, only with `HUB_WRITE_TOKEN` (the read token is never used here);
* the rows as Parquet (`data/train-<n>-of-<m>.parquet`), shards of at most 256 MB with row groups of at most 10,000
  rows, the columns typed by `schema.json`; `rows.jsonl` itself is not uploaded;
* a repository that is not there is created **private**. One that is there is written into only when it is private,
  is still under this name, and is ours: empty, or its head is what we last heard of, or a push of ours left it (its
  tag, or, when no tag was made, its commit title together with the manifest it wrote).
  A push never changes visibility; for community texts it turns manual gating on **before** any data goes up;
* **one commit** on top of the head that was checked (`parent_commit`), which also removes the data files of the
  version before, then the tag `shoonya-export-<version>`.

A push that runs again finds its own files at the head and only makes what is still missing.

Every failure is one of `CODES`: nothing the library or the Hub said leaves this module.
"""

import hashlib
import json
import logging
import math
import os
import shutil
import stat
import time

import pyarrow as pa
import pyarrow.parquet as pq
from celery.exceptions import SoftTimeLimitExceeded
from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi

from hubio import egress, jobs

logger = logging.getLogger(__name__)

#: the failures of a push, as `hub-contract.json` lists them; Django has the words for each
CODES = (
    "namespace_refused", "no_token", "files_changed", "bad_rows", "expired", "repo_public", "repo_not_ours",
    "repo_changed", "gate_failed", "not_accessible", "network", "upload_host", "tag_taken", "storage", "timeout",
    "internal",
)

ROWS_FILE, CARD_FILE, MANIFEST_FILE = "rows.jsonl", "README.md", "export_manifest.json"
#: uploaded as they are
PLAIN_FILES = (CARD_FILE, "schema.json", MANIFEST_FILE)
#: the folder the Parquet files are made in, inside the job folder
WORK = "push"

MAX_SHARD_BYTES = 256 * 1024**2
ROW_GROUP_ROWS = 10_000
#: a row group is also closed at this much JSON, so that long documents do not fill the memory
ROW_GROUP_BYTES = 16 * 1024**2
#: what one column of one row group may add to the footer of a shard
FOOTER_BYTES = 512
MAX_LINE_BYTES = 64 * 1024**2
MAX_PLAIN_BYTES = 16 * 1024**2
TAG = "shoonya-export-{}"
TITLE = "Shoonya export {}"


class PushFailed(Exception):
    """`on_hub`: the commit may be in the repository although the push failed."""

    def __init__(self, code, on_hub=False):
        super().__init__(code)
        self.code, self.on_hub = code, on_hub


def namespaces():
    return {name.strip() for name in os.environ.get("HUB_EXPORT_NAMESPACES", "").split(",") if name.strip()}


def write_token():
    try:
        return egress.clean_token(os.environ.get("HUB_WRITE_TOKEN"))
    except egress.EgressRefused:
        logger.warning("HUB_WRITE_TOKEN holds characters a token cannot have")
        return None


# ---- what Django left in the folder ----


def _open(folder, name, expected):
    """The file as a binary stream, or `PushFailed`: no link is followed, a pipe is not waited for, and the size is
    the one Django wrote."""
    try:
        handle = os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise PushFailed("files_changed") from None
    info = os.fstat(handle)
    if not stat.S_ISREG(info.st_mode) or info.st_size != expected["bytes"]:
        os.close(handle)
        raise PushFailed("files_changed")
    return os.fdopen(handle, "rb")


def _plain(folder, name, expected):
    if expected["bytes"] > MAX_PLAIN_BYTES:
        raise PushFailed("files_changed")
    with _open(folder, name, expected) as stream:
        data = stream.read(expected["bytes"] + 1)
    if hashlib.sha256(data).hexdigest() != expected["sha256"]:
        raise PushFailed("files_changed")
    return data


class _Rows:
    """`rows.jsonl`, read line by line; reading it to the end also checks its sha256."""

    def __init__(self, folder, expected):
        self.folder, self.expected = folder, expected

    def __iter__(self):
        digest, left = hashlib.sha256(), self.expected["bytes"]
        with _open(self.folder, ROWS_FILE, self.expected) as stream:
            while left > 0:
                line = stream.readline(min(left, MAX_LINE_BYTES + 1))
                if not line or len(line) > MAX_LINE_BYTES:
                    raise PushFailed("files_changed")
                left -= len(line)
                digest.update(line)
                yield line
        if digest.hexdigest() != self.expected["sha256"]:
            raise PushFailed("files_changed")


# ---- Parquet ----

_SPAN = pa.struct([("start", pa.int32()), ("end", pa.int32()), ("text", pa.string()), ("labels", pa.list_(pa.string()))])
#: what every row's `source` may hold; `file` and any other are typed by what the rows hold
_SOURCE = {"kind": pa.string(), "repo_id": pa.string(), "revision": pa.string(), "config": pa.string(),
           "split": pa.string(), "row_index": pa.int64(), "license": pa.string()}
_PEOPLE = ("annotated_by", "reviewed_by", "super_checked_by")


def _kind(value):
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int" if -(2**63) <= value < 2**63 else "float"
    if isinstance(value, float):
        return "float" if math.isfinite(value) else "string"
    return "string"


def _of_kinds(kinds):
    """The column type for values of these kinds: what holds them all, text when nothing else does."""
    if kinds == {"bool"}:
        return pa.bool_()
    if kinds == {"int"}:
        return pa.int64()
    if kinds and kinds <= {"int", "float"}:
        return pa.float64()
    return pa.string()


class _Columns:
    """What the rows hold, seen in a first pass: which optional columns there are and the types `schema.json` does
    not say."""

    def __init__(self, form):
        self.fields = [field["name"] for field in form["fields"]]
        self.questions = form["questions"]
        self.kinds = {}  # (column, key) to the kinds of its values
        self.shown, self.source, self.people = [], [], []

    def look(self, row):
        for name in self.fields:
            self._see("fields", name, row["fields"].get(name))
        for question in self.questions:
            if question["type"] == "number":
                self._see("answers", question["name"], row["answers"].get(question["name"]))
        for name in row.get("shown_fields") or {}:
            if name not in self.shown:
                self.shown.append(name)
        for name, value in row["source"].items():
            if name not in self.source:
                self.source.append(name)
            self._see("source", name, value)
        for name in _PEOPLE:
            if name in row and name not in self.people:
                self.people.append(name)

    def _see(self, column, key, value):
        if value is not None:
            self.kinds.setdefault((column, key), set()).add(_kind(value))

    def _answer(self, question):
        kind = question["type"]
        if kind == "multi_choice":
            return pa.list_(pa.string())
        if kind == "rating":
            return pa.int64()
        if kind == "number":
            kinds = self.kinds.get(("answers", question["name"]), set())
            # a whole-number question can hold an older answer that is not one
            return pa.int64() if question.get("integer") and kinds <= {"int"} else pa.float64()
        if kind == "span_labels":
            return pa.list_(_SPAN)
        return pa.string()

    def schema(self):
        columns = [("record_id", pa.string()), ("language", pa.string()), ("schema_version", pa.int32()),
                   ("stage", pa.string())]
        groups = [
            ("fields", [(name, _of_kinds(self.kinds.get(("fields", name), set()))) for name in self.fields]),
            ("answers", [(question["name"], self._answer(question)) for question in self.questions]),
            ("shown_fields", [(name, pa.string()) for name in self.shown]),
            ("source", [(name, _SOURCE.get(name) or _of_kinds(self.kinds.get(("source", name), set())))
                        for name in self.source]),
        ]
        # Parquet has no struct without a member
        columns += [(name, pa.struct(members)) for name, members in groups if members]
        columns += [(name, pa.string()) for name in _PEOPLE if name in self.people]
        return pa.schema(columns)


def _as(value, kind):
    """`value` for a column of type `kind`: what is not text in a text column is written as JSON."""
    if value is None or kind != pa.string() or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _table(batch, schema):
    columns = []
    for field in schema:
        values = [row.get(field.name) for row in batch]
        if field.name in ("fields", "answers", "shown_fields", "source"):
            values = [None if value is None else {member.name: _as(value.get(member.name), member.type)
                                                  for member in field.type} for value in values]
        columns.append(pa.array(values, type=field.type))
    return pa.Table.from_arrays(columns, schema=schema)


class _Shards:
    def __init__(self, folder, schema):
        self.folder, self.schema = folder, schema
        self.paths, self.writer, self.groups = [], None, 0
        self.footer = FOOTER_BYTES * sum(max(field.type.num_fields, 1) for field in schema)

    def write(self, batch, size):
        """`size`: the bytes of the batch as JSON, which its compressed Parquet does not exceed; a shard is closed
        before it could grow past the limit, its footer included."""
        if self.writer and self.paths[-1].stat().st_size + size + self.footer * (self.groups + 1) > MAX_SHARD_BYTES:
            self.close()
        if not self.writer:
            self.paths.append(self.folder / f"shard-{len(self.paths)}.parquet")
            self.writer, self.groups = pq.ParquetWriter(self.paths[-1], self.schema, compression="zstd"), 0
        self.writer.write_table(_table(batch, self.schema), row_group_size=len(batch))
        self.groups += 1

    def close(self):
        if self.writer:
            self.writer.close()
            self.writer = None


def to_parquet(folder, files, out):
    """The shards of `rows.jsonl` in `out`: `[(path in the repository, local path)]`."""
    rows = _Rows(folder, files[ROWS_FILE])
    for _ in rows:  # the whole file first: nothing of a changed one is parsed
        pass
    try:
        columns = _Columns(json.loads(_plain(folder, "schema.json", files["schema.json"])))
        for line in rows:
            columns.look(json.loads(line))
        shards = _Shards(out, columns.schema())
        try:
            batch, size = [], 0
            for line in rows:
                batch.append(json.loads(line))
                size += len(line)
                if len(batch) >= ROW_GROUP_ROWS or size >= ROW_GROUP_BYTES:
                    shards.write(batch, size)
                    batch, size = [], 0
            if batch:
                shards.write(batch, size)
        finally:
            shards.close()
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, pa.ArrowException) as error:
        # not its text: it can quote a row
        logger.warning("hub export: the rows do not make a table (%s)", type(error).__name__)
        raise PushFailed("bad_rows") from None
    if not shards.paths:
        raise PushFailed("bad_rows")
    total = len(shards.paths)
    return [(f"data/train-{number:05d}-of-{total:05d}.parquet", path) for number, path in enumerate(shards.paths)]


# ---- the repository ----


class _File:
    """A file of the new version: where it goes, its content (bytes) or the local path of it, and its hashes."""

    def __init__(self, path, content):
        self.path, self.content = path, content
        digest = hashlib.sha256()
        if isinstance(content, bytes):
            self.size = len(content)
            digest.update(content)
            blob = hashlib.sha1(b"blob %d\x00" % self.size + content)
        else:
            self.size = content.stat().st_size
            blob = hashlib.sha1(b"blob %d\x00" % self.size)
            with open(content, "rb") as stream:
                for block in iter(lambda: stream.read(1024**2), b""):
                    digest.update(block)
                    blob.update(block)
        self.sha256, self.blob_id = digest.hexdigest(), blob.hexdigest()

    def is_in(self, sibling):
        if sibling is None:
            return False
        return sibling.lfs.sha256 == self.sha256 if sibling.lfs else sibling.blob_id == self.blob_id

    def operation(self):
        source = self.content if isinstance(self.content, bytes) else str(self.content)
        return CommitOperationAdd(path_in_repo=self.path, path_or_fileobj=source)


def _is_data(path):
    return path.startswith("data/") and path.endswith(".parquet")


class _Repository:
    def __init__(self, api, spec, check):
        self.api, self.spec, self.check = api, spec, check
        self.repo_id = spec["repo_id"]

    def info(self):
        with egress.hub_errors():
            return self.api.repo_info(self.repo_id, repo_type="dataset", files_metadata=True)

    def found(self):
        """What is there, after the repository has been made private and ours to write into if it was not there."""
        try:
            info = self.info()
        except egress.HubCallError as error:
            if error.status != 404 and error.kind != "RepositoryNotFoundError":
                raise
            try:
                with egress.hub_errors():
                    self.api.create_repo(self.repo_id, repo_type="dataset", private=True, exist_ok=False)
            except egress.HubCallError as refused:
                # there is one of this name that we do not see
                raise PushFailed("repo_not_ours") if refused.status == 409 else refused
            info = self.info()
        self.check_private(info)
        return info

    def check_private(self, info):
        # a name the Hub redirects from is a repository that was moved, perhaps into another namespace
        if str(info.id).lower() != self.repo_id.lower() or getattr(info, "disabled", False):
            raise PushFailed("repo_not_ours")
        if info.private is not True:
            raise PushFailed("repo_public")

    def tags(self):
        with egress.hub_errors():
            refs = self.api.list_repo_refs(self.repo_id, repo_type="dataset")
        return {tag.name: tag.target_commit for tag in refs.tags}

    def check_ours(self, info):
        """Raise unless the head may be committed on."""
        parent = self.spec.get("parent")
        if parent and info.sha == parent:
            return
        if {sibling.rfilename for sibling in info.siblings} <= {".gitattributes"}:
            with egress.hub_errors():
                commits = self.api.list_repo_commits(self.repo_id, repo_type="dataset")
            if len(commits) <= 1:  # new, or made again by the owner
                return
        if self.left_by_us(info):
            return
        raise PushFailed("repo_changed" if parent else "repo_not_ours")

    def left_by_us(self, info):
        """Whether the head is the commit of a push of ours that was never answered: it carries that version's tag,
        or, when the tag was never made, that version's commit title and the manifest it sent (both: a commit on top
        keeps the manifest but not the title)."""
        unconfirmed = self.spec.get("unconfirmed", [])
        if not unconfirmed:
            return False
        tags = self.tags()
        if any(tags.get(TAG.format(entry["version"])) == info.sha for entry in unconfirmed):
            return True
        manifest = next((each.blob_id for each in info.siblings if each.rfilename == MANIFEST_FILE), None)
        titles = {TITLE.format(entry["version"]) for entry in unconfirmed if entry["manifest_blob"] == manifest}
        if not titles:
            return False
        with egress.hub_errors():
            commits = self.api.list_repo_commits(self.repo_id, repo_type="dataset")
        return bool(commits) and commits[0].commit_id == info.sha and commits[0].title in titles

    def gate(self, info):
        """Manual approval on a repository that stays private: should someone open it by hand, the texts of the
        community are still given out on request only."""
        if info.gated == "manual":
            return
        try:
            with egress.hub_errors():
                self.api.update_repo_settings(self.repo_id, gated="manual", repo_type="dataset")
        except egress.HubCallError as error:
            raise PushFailed("not_accessible" if error.status in (401, 403) else "gate_failed") from None
        info = self.info()
        self.check_private(info)
        if info.gated != "manual":
            raise PushFailed("gate_failed")

    def gate_what_is_there(self, info):
        """The gate of a version that is in the repository already: a failure leaves the data there."""
        try:
            self.gate(info)
        except (PushFailed, egress.EgressError) as error:
            raise PushFailed(failure(error)[0], on_hub=True) from None

    def commit(self, head, info, files):
        """One commit on `head`; the sha of it."""
        kept = {file.path for file in files}
        operations = [file.operation() for file in files]
        with egress.hub_errors():
            self.api.preupload_lfs_files(
                self.repo_id, operations, repo_type="dataset", num_threads=1, free_memory=False
            )
        # the upload took a while: is it still private, and is this message still wanted?
        self.check_private(self.info())
        self.check()
        if time.time() > self.spec["not_after"]:
            raise PushFailed("expired")
        operations += [CommitOperationDelete(path_in_repo=sibling.rfilename) for sibling in info.siblings
                       if _is_data(sibling.rfilename) and sibling.rfilename not in kept]
        try:
            with egress.hub_errors():
                made = self.api.create_commit(
                    self.repo_id, operations, repo_type="dataset", parent_commit=head, num_threads=1,
                    commit_message=TITLE.format(self.spec["version"]),
                )
        except egress.HubCallError as error:
            if error.status in (409, 412):
                raise PushFailed("repo_changed") from None
            # no answer, or an error of the server: the commit may have been made
            unknown = error.status is None or error.status >= 500
            raise PushFailed(_code(error), on_hub=unknown) from None
        except egress.EgressError as error:
            raise PushFailed(_code(error), on_hub=True) from None
        return made.oid

    def tag(self, commit_sha):
        name = TAG.format(self.spec["version"])
        try:
            found = self.tags().get(name)
            if found is None:
                with egress.hub_errors():
                    self.api.create_tag(self.repo_id, tag=name, revision=commit_sha, repo_type="dataset")
            elif found != commit_sha:
                raise PushFailed("tag_taken", on_hub=True)
        except egress.EgressError as error:
            raise PushFailed(_code(error), on_hub=True) from None
        return name


#: what an exception of the library without an HTTP status is called when no answer came
_NETWORK = frozenset({
    "ConnectError", "ConnectTimeout", "ReadError", "ReadTimeout", "WriteError", "WriteTimeout", "PoolTimeout",
    "RemoteProtocolError", "ProxyError", "NetworkError",
})


def _code(error):
    """The code of a call that failed."""
    if not isinstance(error, egress.HubCallError):
        return "network"  # the guard's own: refused, too large, too slow
    if error.status in (401, 403, 404):
        return "not_accessible"
    return "network" if error.status is None and error.kind in _NETWORK else "internal"


def _publish(spec, token, files, check):
    """Put `files` into the repository: `(commit sha, tag)`."""
    api = HfApi(endpoint=egress.HUB, token=token, library_name="shoonya-hubio")
    repo = _Repository(api, spec, check)
    with egress.uploads() as uploading:
        try:
            info = repo.found()
            there = {sibling.rfilename: sibling for sibling in info.siblings}
            new = {file.path for file in files}
            # the whole version is already at the head: a push that was not heard of
            if all(file.is_in(there.get(file.path)) for file in files) and not any(
                    _is_data(path) and path not in new for path in there):
                commit_sha = info.sha
                if spec["community"]:
                    repo.gate_what_is_there(info)
            else:
                repo.check_ours(info)
                if time.time() > spec["not_after"]:
                    raise PushFailed("expired")
                if spec["community"]:
                    repo.gate(info)
                commit_sha = repo.commit(info.sha, info, files)
            return commit_sha, repo.tag(commit_sha)
        except SoftTimeLimitExceeded:
            raise
        except Exception as error:
            # the library wraps what the guard raised during an upload
            if uploading.refused is None:
                raise
            raise PushFailed("upload_host", on_hub=failure(error)[1]) from None


def push(spec, dirs, check=lambda: None):
    """What `hubio.push` does with a message the contract allows: the result of `export_pushed`, or `PushFailed`."""
    namespace = spec["repo_id"].split("/")[0]
    if namespace not in namespaces():
        raise PushFailed("namespace_refused")
    token = write_token()
    if not token:
        raise PushFailed("no_token")
    folder = dirs.path(spec["job_key"])
    if folder.is_symlink() or not folder.is_dir():
        raise PushFailed("files_changed")
    plain = [_File(name, _plain(folder, name, spec["files"][name])) for name in PLAIN_FILES]
    dirs.create(spec["job_key"])  # there already: this looks at the free disk space
    work = folder / WORK
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(mode=0o750)
    try:
        shards = to_parquet(folder, spec["files"], work)
        files = plain + [_File(path, local) for path, local in shards]
        commit_sha, tag = _publish(spec, token, files, check)
    except egress.HubCallError as error:
        raise PushFailed(_code(error)) from None
    finally:
        shutil.rmtree(work, ignore_errors=True)
    listed = [{"path": file.path, "sha256": file.sha256, "bytes": file.size} for file in files]
    return {"commit_sha": commit_sha, "tag": tag, "files": listed}


def failure(error):
    """`(code, on_hub)` of whatever ended a push."""
    if isinstance(error, PushFailed):
        return error.code, error.on_hub
    if isinstance(error, SoftTimeLimitExceeded):
        # where it was stopped is not known
        return "timeout", True
    if isinstance(error, (jobs.BudgetExceeded, jobs.NotEnoughDisk, OSError)):
        return "storage", False
    if isinstance(error, egress.EgressError):
        return _code(error), False
    return "internal", False
