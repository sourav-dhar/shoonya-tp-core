"""Job directories on the volume hub-io shares with the Django worker: `<HUB_JOBS_DIR>/<job_key>/chunk-<n>.jsonl`,
within disk budgets, plus the plan and progress of a fetch and the cancel flag. Rows travel in these files, never
through Redis."""

import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from hubio import contract

MIB = 1024**2
GIB = 1024**3
DEFAULT_ROOT = "/var/lib/shoonya-hub"
# a uuid4 as 32 hex digits: it becomes a directory name and a part of a Redis key
JOB_KEY = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


class JobError(Exception):
    pass


class BadJobKey(JobError, ValueError):
    pass


class BudgetExceeded(JobError):
    pass


class NotEnoughDisk(JobError):
    pass


def check_key(job_key):
    if not isinstance(job_key, str) or not JOB_KEY.fullmatch(job_key):
        raise BadJobKey("the job key is not a uuid4 in 32 hex digits")
    return job_key


def _size(path):
    """Bytes of the files under `path`. Links are not followed."""
    total = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    total += _size(entry.path)
                else:
                    total += entry.stat(follow_symlinks=False).st_size
    except FileNotFoundError:
        pass
    return total


def _free_bytes(path):
    return shutil.disk_usage(path).free


def line(row):
    if not isinstance(row, dict):
        raise TypeError("a row must be an object")
    line = json.dumps(row, ensure_ascii=False, allow_nan=False)
    # JSON allows these raw inside a string, but str.splitlines() on the reading side would cut the line there
    for character in ("\x85", "\u2028", "\u2029"):
        line = line.replace(character, f"\\u{ord(character):04x}")
    return line + "\n"


class JobDirs:
    def __init__(
        self,
        root=None,
        job_budget=256 * MIB,
        total_budget=2 * GIB,
        min_free=3 * GIB,
        free_bytes=_free_bytes,
    ):
        self.root = Path(root or os.environ.get("HUB_JOBS_DIR", DEFAULT_ROOT))
        self.job_budget = job_budget
        self.total_budget = total_budget
        self.min_free = min_free
        self._free_bytes = free_bytes

    def path(self, job_key):
        return self.root / check_key(job_key)

    def _directory(self, job_key):
        path = self.path(job_key)
        if path.is_symlink():
            raise JobError("the job directory is a link")
        return path

    def create(self, job_key):
        """Make the directory of a job that is about to start (or start again)."""
        path = self._directory(job_key)
        if self._free_bytes(self.root) < self.min_free:
            raise NotEnoughDisk("too little free disk space to start a job")
        if not path.exists() and _size(self.root) >= self.total_budget:
            raise BudgetExceeded("the disk budget of all jobs is used up")
        path.mkdir(mode=0o750, exist_ok=True)
        return path

    def used(self, job_key):
        """Bytes the folder of the job holds."""
        return _size(self._directory(job_key))

    def write_chunk(self, job_key, number, rows):
        """Write `chunk-<number>.jsonl` in one step: the file is complete or absent."""
        directory = self._directory(job_key)
        if type(number) is not int or number < 0:
            raise ValueError("the chunk number must be a non-negative integer")
        if len(rows) > contract.MAX_ROWS_PER_CHUNK:
            raise ValueError(f"a chunk holds at most {contract.MAX_ROWS_PER_CHUNK} rows")
        data = "".join(line(row) for row in rows).encode("utf-8")
        target = directory / contract.CHUNK_NAME.format(number=number)
        replaced = target.stat().st_size if target.exists() else 0
        if _size(directory) - replaced + len(data) > self.job_budget:
            raise BudgetExceeded("the disk budget of this job is used up")
        if _size(self.root) - replaced + len(data) > self.total_budget:
            raise BudgetExceeded("the disk budget of all jobs is used up")
        if self._free_bytes(self.root) - len(data) < self.min_free:
            raise NotEnoughDisk("too little free disk space")
        self._replace(directory, target, data)
        return target

    def write_state(self, job_key, name, state):
        """Write `<name>.json` of the job (the plan and the progress of a fetch) in one step."""
        directory = self._directory(job_key)
        self._replace(directory, directory / f"{name}.json", json.dumps(state).encode("utf-8"))

    def read_state(self, job_key, name):
        """What `write_state` saved, or None when there is nothing."""
        try:
            return json.loads((self._directory(job_key) / f"{name}.json").read_bytes())
        except FileNotFoundError:
            return None

    @staticmethod
    def _replace(directory, target, data):
        handle, temporary = tempfile.mkstemp(dir=directory, prefix=".tmp-")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def remove(self, job_key):
        path = self._directory(job_key)
        if path.exists():
            shutil.rmtree(path)


class CancelFlag:
    """Django sets `hubjob:<job_key>:cancel`; hub-io looks between two steps of a job."""

    def __init__(self, redis_client):
        self._redis = redis_client

    def is_set(self, job_key):
        return bool(self._redis.exists(contract.REDIS_KEYS["cancel"].format(job_key=check_key(job_key))))
