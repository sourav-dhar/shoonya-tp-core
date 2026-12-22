import json
import os

import pytest

from hubio import jobs

KEY = "0123456789ab4def8123456789abcdef"
OTHER = "fedcba98765443219876543210fedcba"
GIB = 1024**3


def job_dirs(tmp_path, job_budget=1000, total_budget=1500, min_free=100, free=10_000):
    return jobs.JobDirs(
        tmp_path, job_budget=job_budget, total_budget=total_budget, min_free=min_free, free_bytes=lambda path: free
    )


@pytest.mark.parametrize(
    "key",
    [
        "../x",
        KEY.upper(),
        KEY[:31],
        KEY + "0",
        KEY + "\n",
        "../" + KEY[3:],
        "0123456789ab1def8123456789abcdef",  # not version 4
        "0123456789ab4defc123456789abcdef",  # not an RFC 4122 variant
        "01234567-89ab-4def-8123-456789abcdef",
        "",
        None,
        123,
    ],
)
def test_bad_job_keys_are_refused(tmp_path, key):
    dirs = job_dirs(tmp_path)
    for call in (dirs.path, dirs.create, dirs.remove, lambda k: dirs.write_chunk(k, 0, [])):
        with pytest.raises(jobs.BadJobKey):
            call(key)
    assert list(tmp_path.iterdir()) == []


def test_default_budgets_are_those_of_the_design():
    dirs = jobs.JobDirs()
    assert str(dirs.root) == "/var/lib/shoonya-hub"
    assert (dirs.job_budget, dirs.total_budget, dirs.min_free) == (256 * 1024**2, 2 * GIB, 3 * GIB)


def test_the_root_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_JOBS_DIR", str(tmp_path))
    assert jobs.JobDirs().root == tmp_path


def test_create_makes_the_job_directory_and_can_be_repeated_after_a_restart(tmp_path):
    dirs = job_dirs(tmp_path)
    assert dirs.create(KEY) == tmp_path / KEY
    dirs.write_chunk(KEY, 0, [{"a": 1}])
    assert dirs.create(KEY) == tmp_path / KEY
    assert (tmp_path / KEY / "chunk-0.jsonl").exists()


def test_a_job_directory_that_is_a_link_is_refused(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / KEY).symlink_to(elsewhere)
    dirs = job_dirs(tmp_path / "jobs")
    for call in (dirs.create, lambda k: dirs.write_chunk(k, 0, [{"a": 1}])):
        with pytest.raises(jobs.JobError):
            call(KEY)
    assert list(elsewhere.iterdir()) == []


def test_chunk_is_jsonl_with_one_object_per_newline(tmp_path):
    dirs = job_dirs(tmp_path)
    dirs.create(KEY)
    rows = [{"text": "বাংলা\u2028line\u2029para\x85next\nnewline"}, {"text": "Kokborok", "n": 2}]
    path = dirs.write_chunk(KEY, 3, rows)
    assert path == tmp_path / KEY / "chunk-3.jsonl"
    text = path.read_bytes().decode("utf-8")
    assert "বাংলা" in text
    assert text.endswith("\n")
    lines = text.splitlines()  # splits on U+2028 and friends too: they must be escaped
    assert [json.loads(line) for line in lines] == rows


@pytest.mark.parametrize("rows", [[{"a": float("nan")}], [{"a": 1}, {"a": object()}], [{"a": "\ud800"}], ["text"]])
def test_a_chunk_that_cannot_be_written_leaves_nothing(tmp_path, rows):
    dirs = job_dirs(tmp_path)
    dirs.create(KEY)
    dirs.write_chunk(KEY, 0, [{"a": 0}])
    with pytest.raises((TypeError, ValueError)):
        dirs.write_chunk(KEY, 0, rows)
    assert [p.name for p in (tmp_path / KEY).iterdir()] == ["chunk-0.jsonl"]
    assert (tmp_path / KEY / "chunk-0.jsonl").read_text() == '{"a": 0}\n'


def test_the_chunk_appears_only_when_complete(tmp_path, monkeypatch):
    dirs = job_dirs(tmp_path)
    dirs.create(KEY)

    def crash(source, target):
        assert os.path.dirname(source) == str(tmp_path / KEY)  # same file system, so the rename is atomic
        assert not os.path.exists(target)
        raise OSError("crash before the rename")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        dirs.write_chunk(KEY, 0, [{"a": 1}])
    assert list((tmp_path / KEY).iterdir()) == []


@pytest.mark.parametrize("number", [-1, "0", 1.0, True])
def test_bad_chunk_numbers_are_refused(tmp_path, number):
    dirs = job_dirs(tmp_path)
    dirs.create(KEY)
    with pytest.raises(ValueError):
        dirs.write_chunk(KEY, number, [{"a": 1}])


def test_a_chunk_holds_at_most_500_rows(tmp_path):
    dirs = job_dirs(tmp_path, job_budget=10**6, total_budget=10**6, free=10**7)
    dirs.create(KEY)
    dirs.write_chunk(KEY, 0, [{}] * 500)
    with pytest.raises(ValueError):
        dirs.write_chunk(KEY, 1, [{}] * 501)


def row(size):
    """A row whose line in the chunk file is exactly `size` bytes."""
    return {"t": "x" * (size - len('{"t": ""}\n'))}


def test_the_budget_of_one_job(tmp_path):
    dirs = job_dirs(tmp_path, job_budget=1000)
    dirs.create(KEY)
    dirs.write_chunk(KEY, 0, [row(600)])
    with pytest.raises(jobs.BudgetExceeded):
        dirs.write_chunk(KEY, 1, [row(401)])
    assert [p.name for p in (tmp_path / KEY).iterdir()] == ["chunk-0.jsonl"]
    dirs.write_chunk(KEY, 1, [row(400)])


def test_writing_a_chunk_again_after_a_restart_does_not_count_twice(tmp_path):
    dirs = job_dirs(tmp_path, job_budget=1000)
    dirs.create(KEY)
    dirs.write_chunk(KEY, 0, [row(900)])
    dirs.write_chunk(KEY, 0, [row(950)])


def test_the_budget_of_all_jobs_together(tmp_path):
    dirs = job_dirs(tmp_path, job_budget=1000, total_budget=1500)
    dirs.create(KEY)
    dirs.write_chunk(KEY, 0, [row(1000)])
    dirs.create(OTHER)
    with pytest.raises(jobs.BudgetExceeded):
        dirs.write_chunk(OTHER, 0, [row(501)])
    dirs.write_chunk(OTHER, 0, [row(500)])
    with pytest.raises(jobs.BudgetExceeded):
        dirs.create("0123456789ab4def8123456789abcde0")  # no room left for another job
    dirs.remove(KEY)
    dirs.create("0123456789ab4def8123456789abcde0")


def test_no_job_starts_and_no_chunk_is_written_on_a_nearly_full_disk(tmp_path):
    with pytest.raises(jobs.NotEnoughDisk):
        job_dirs(tmp_path, min_free=100, free=99).create(KEY)
    assert list(tmp_path.iterdir()) == []
    job_dirs(tmp_path, min_free=100, free=100).create(KEY)
    with pytest.raises(jobs.NotEnoughDisk):
        job_dirs(tmp_path, min_free=100, free=150).write_chunk(KEY, 0, [row(51)])
    job_dirs(tmp_path, min_free=100, free=150).write_chunk(KEY, 0, [row(50)])


def test_remove_deletes_the_job_and_can_be_repeated(tmp_path):
    dirs = job_dirs(tmp_path)
    dirs.create(KEY)
    dirs.write_chunk(KEY, 0, [{"a": 1}])
    dirs.create(OTHER)
    dirs.remove(KEY)
    dirs.remove(KEY)
    assert [p.name for p in tmp_path.iterdir()] == [OTHER]


def test_the_cancel_flag(redis_fake):
    flag = jobs.CancelFlag(redis_fake)
    assert flag.is_set(KEY) is False
    redis_fake.set(f"hubjob:{KEY}:cancel", "1")
    assert flag.is_set(KEY) is True
    assert flag.is_set(OTHER) is False
    with pytest.raises(jobs.BadJobKey):
        flag.is_set("*")
