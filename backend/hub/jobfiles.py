"""The job folders on the volume shared with hub-io: ``<HUB_JOBS_DIR>/<job_key>/chunk-<n>.jsonl`` (card P4-1b).

hub-io is treated as possibly taken over, so anything can be in the volume (hubio/README.md). Here:

* a chunk is opened without following links (the job folder neither), and read only if it is a regular file (no link,
  pipe or device); a pipe is not waited for;
* the size of a file and the length of a line are capped before anything is parsed;
* the path is built from the job's own key and a chunk number, never from a name found in the folder;
* folders are removed without following links, however deep they are.
"""

import errno
import logging
import os
import stat
import uuid

from django.conf import settings

from hub import contract

logger = logging.getLogger(__name__)

#: hub-io writes at most 500 rows a chunk; a chunk of web documents is a few MB
MAX_CHUNK_BYTES = 64 * 1024**2
#: one row; what is stored of it is far smaller (512 KB, dataset.document_records)
MAX_LINE_BYTES = 8 * 1024**2
#: the budget of all job folders together, the same as hub-io's own (hubio/hubio/jobs.py)
VOLUME_BUDGET_BYTES = 2 * 1024**3
#: a walk of the volume stops counting here: a folder of millions of files is over budget whatever their size
MAX_COUNTED_ENTRIES = 100000


class Unreadable(Exception):
    """Something that is not a chunk hub-io may write lies where the chunk should be."""


def _path(name):
    return os.path.join(settings.HUB_JOBS_DIR, name)


def open_chunk(job_key, number):
    """``chunk-<number>.jsonl`` of the job as a binary file, or None when there is none."""
    return open_file(job_key, contract.CHUNK_NAME.format(number=number), MAX_CHUNK_BYTES)


def open_file(job_key, name, max_bytes):
    """A file of the job folder as a binary file, or None when there is none. ``name`` is one of the server's own,
    never one found in the folder."""
    try:
        folder = os.open(_path(job_key), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # O_NONBLOCK: opening a pipe would else wait for someone to write into it
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        finally:
            os.close(folder)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise Unreadable(errno.errorcode.get(error.errno, "OSError")) from None
    info = os.fstat(handle)
    if not stat.S_ISREG(info.st_mode):
        os.close(handle)
        raise Unreadable("not a regular file")
    if info.st_size > max_bytes:
        os.close(handle)
        raise Unreadable("too large")
    return os.fdopen(handle, "rb")


def write_new(job_key, name, data):
    """Write ``name`` into the job folder as a new file: whatever lies there under the name (a link, say) is removed
    first and never written through."""
    folder = os.open(_path(job_key), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.unlink(name, dir_fd=folder)
        except FileNotFoundError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, 0o644, dir_fd=folder), "wb") as handle:
            handle.write(data)
    finally:
        os.close(folder)


def lines(handle):
    """The lines of a chunk that are not empty; None for one that is longer than ``MAX_LINE_BYTES``. Never more than
    ``MAX_CHUNK_BYTES`` are read, also when the file grows while it is read."""
    left = MAX_CHUNK_BYTES
    too_long = False
    while left > 0:
        piece = handle.readline(min(MAX_LINE_BYTES + 1, left))
        if not piece:
            break
        left -= len(piece)
        ends = piece.endswith(b"\n")
        if too_long or len(piece.rstrip(b"\n")) > MAX_LINE_BYTES:
            # the rest of a long line is thrown away
            too_long = not ends
            if ends:
                yield None
            continue
        if piece.strip():
            yield piece
    if too_long:
        yield None


def remove_chunk(job_key, number):
    name = contract.CHUNK_NAME.format(number=number)
    try:
        folder = os.open(_path(job_key), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.unlink(name, dir_fd=folder)
        finally:
            os.close(folder)
    except OSError:
        # not there, or not a file: the clean-up of the folder takes it
        pass


_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _is_folder(name, parent):
    return stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)


def _empty(top):
    """Remove everything in the open folder ``top``. Without recursion and with two folders open at most: what lies two
    levels down is moved up, so a tree of any depth costs neither a deep stack nor a long path."""
    names = os.listdir(top)
    while names:
        name = names.pop()
        if not _is_folder(name, top):
            os.unlink(name, dir_fd=top)
            continue
        folder = os.open(name, _FOLDER, dir_fd=top)
        try:
            for child in os.listdir(folder):
                if _is_folder(child, folder):
                    moved = uuid.uuid4().hex
                    os.rename(child, moved, src_dir_fd=folder, dst_dir_fd=top)
                    names.append(moved)
                else:
                    os.unlink(child, dir_fd=folder)
        finally:
            os.close(folder)
        os.rmdir(name, dir_fd=top)


def remove(name):
    """Remove one entry of the volume, a folder with all it holds. Links are removed, never followed."""
    path = _path(name)
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            os.unlink(path)
            return
        # O_NOFOLLOW: a link that replaced the folder just now is not opened
        top = os.open(path, _FOLDER)
        try:
            _empty(top)
        finally:
            os.close(top)
        os.rmdir(path)
    except FileNotFoundError:
        pass
    except OSError as error:
        # one entry must not stop the others
        logger.error("hub job folder not removed: %s", errno.errorcode.get(error.errno, "OSError"))


def entries():
    """``(name, modification time)`` of every entry of the volume; nothing when there is no volume."""
    try:
        with os.scandir(settings.HUB_JOBS_DIR) as found:
            for entry in found:
                try:
                    yield entry.name, entry.stat(follow_symlinks=False).st_mtime
                except FileNotFoundError:
                    pass
    except FileNotFoundError:
        return


def over_budget():
    """Whether the job folders take more disk than they may. Links are not followed."""
    bytes_left = VOLUME_BUDGET_BYTES
    entries_left = MAX_COUNTED_ENTRIES
    folders = [settings.HUB_JOBS_DIR]
    while folders:
        try:
            with os.scandir(folders.pop()) as found:
                for entry in found:
                    info = entry.stat(follow_symlinks=False)
                    # the blocks, so that empty files and folders are not free
                    bytes_left -= info.st_blocks * 512
                    entries_left -= 1
                    if bytes_left < 0 or entries_left < 0:
                        return True
                    if stat.S_ISDIR(info.st_mode):
                        folders.append(entry.path)
        except OSError as error:
            # a path longer than the system takes: what lies there cannot be measured, and hub-io makes no such tree
            if error.errno == errno.ENAMETOOLONG:
                return True
    return False
