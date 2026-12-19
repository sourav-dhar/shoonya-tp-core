"""Pack and inspect release archives (run as: python3 -I archive.py pack|inspect ...).

  pack <build-dir> <out.tar.gz>   reproducible tar.gz: sorted ./ paths, owner 0, fixed time and modes, gzip time 0
  inspect <archive>               refuse anything a server must not unpack (exit 1 with the reason on stdout)

Used by package.sh, sign.sh and verify.sh. Standard library only. Member names in messages are shown with
ascii() so that a hostile name cannot forge a log line.
"""
import gzip
import io
import os
import stat
import sys
import tarfile

MTIME = 1767225600  # 2026-01-01T00:00:00Z
DIR_MODE = 0o755
FILE_MODE = 0o644
BAD_NAME = tuple(chr(c) for c in list(range(0, 32)) + [127]) + ("\\",)


def limit(name, default):
    """The environment can only lower a limit (tests do), never raise it; anything not plain ASCII digits is ignored."""
    raw = os.environ.get(name, "")
    return min(int(raw), default) if raw.isascii() and raw.isdigit() else default


class Refused(Exception):
    pass


def shown(name):
    return ascii(name)[:100]


def check_name(name):
    if name == ".":
        return
    if any(c in name for c in BAD_NAME):
        raise Refused("member name has a control character or backslash: " + shown(name))
    parts = name.split("/")
    if parts[0] != "." or len(parts) < 2:
        raise Refused("member path does not start with ./: " + shown(name))
    for part in parts[1:]:
        if part in ("", ".", ".."):
            raise Refused("member path is not clean: " + shown(name))


def pack(build, out):
    entries = []
    for root, dirs, files in os.walk(build, followlinks=False):
        for name in dirs + files:
            full = os.path.join(root, name)
            mode = os.lstat(full).st_mode
            rel = "./" + os.path.relpath(full, build).replace(os.sep, "/")
            if stat.S_ISDIR(mode):
                entries.append((rel, full, True))
            elif stat.S_ISREG(mode):
                entries.append((rel, full, False))
            else:
                raise Refused("not a regular file or directory: " + shown(rel))
    entries.sort(key=lambda e: e[0])
    for rel, _, _ in entries:
        check_name(rel)
    with open(out, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=9, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
                for rel, full, is_dir in entries:
                    info = tarfile.TarInfo(rel)
                    info.mtime = MTIME
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    if is_dir:
                        info.type = tarfile.DIRTYPE
                        info.mode = DIR_MODE
                        tar.addfile(info)
                    else:
                        info.type = tarfile.REGTYPE
                        info.mode = FILE_MODE
                        info.size = os.lstat(full).st_size
                        with open(full, "rb") as handle:
                            tar.addfile(info, handle)


class Counting(io.RawIOBase):
    """The decompressed stream, counting the bytes really produced and stopping at the limit."""

    def __init__(self, handle, max_bytes):
        self.handle, self.max_bytes, self.count = handle, max_bytes, 0

    def readable(self):
        return True

    def read(self, size=-1):
        if size is None or size < 0:
            size = 1 << 20
        data = self.handle.read(min(size, 1 << 20))
        self.count += len(data)
        if self.count > self.max_bytes:
            raise Refused("unpacked size is over the limit of %d bytes" % self.max_bytes)
        return data


def inspect(path):
    max_archive = limit("RELEASE_MAX_ARCHIVE_BYTES", 200_000_000)
    max_unpacked = limit("RELEASE_MAX_UNPACKED_BYTES", 500_000_000)
    max_members = limit("RELEASE_MAX_MEMBERS", 20000)
    size = os.stat(path).st_size
    if size > max_archive:
        raise Refused("archive is over the limit of %d bytes" % max_archive)
    files, dirs = set(), set()
    explicit_dirs = set()
    count = 0
    claimed = 0
    seen_root = False
    try:
        with gzip.open(path, "rb") as gz:
            counting = Counting(gz, max_unpacked)
            with tarfile.open(fileobj=counting, mode="r|", bufsize=512) as tar:
                for member in tar:
                    count += 1
                    if count > max_members:
                        raise Refused("more than %d members" % max_members)
                    name = member.name
                    check_name(name)
                    # PAX records (global ones are copied into every member) can change a member's name, owner or
                    # size for one extractor and not for another; GNU sparse records expand a file. None is ever
                    # produced by `pack`, so none is accepted.
                    if member.pax_headers or member.sparse is not None:
                        raise Refused("member carries PAX or sparse records: " + shown(name))
                    if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                        raise Refused("member is not a regular file or directory: " + shown(name))
                    if member.uid != 0 or member.gid != 0:
                        raise Refused("member is not owned by 0:0: " + shown(name))
                    if member.uname not in ("", "root") or member.gname not in ("", "root"):
                        raise Refused("member names an owner other than root: " + shown(name))
                    if member.mode & 0o7022:
                        raise Refused("member mode is not safe (%s): %s" % (oct(member.mode), shown(name)))
                    claimed += member.size
                    if claimed > max_unpacked:
                        raise Refused("unpacked size is over the limit of %d bytes" % max_unpacked)
                    if name == ".":
                        if not member.isdir() or seen_root:
                            raise Refused("the root entry is not a single directory")
                        seen_root = True
                        continue
                    if name in files or name in explicit_dirs:
                        raise Refused("duplicate member: " + shown(name))
                    parts = name.split("/")
                    for i in range(2, len(parts)):
                        parent = "/".join(parts[:i])
                        if parent in files:
                            raise Refused("a file is used as a directory: " + shown(name))
                        dirs.add(parent)
                    if member.isdir():
                        explicit_dirs.add(name)
                        dirs.add(name)
                    else:
                        if name in dirs:
                            raise Refused("a file replaces a directory: " + shown(name))
                        files.add(name)
            # Read to the end of the gzip stream: its CRC and length are checked, and nothing but NUL padding may
            # follow the tar end marker (no second gzip member, no data a lenient extractor might still unpack).
            while True:
                chunk = counting.read(1 << 16)
                if not chunk:
                    break
                if chunk.strip(b"\0"):
                    raise Refused("data after the end of the tar archive")
    except Refused:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError) as error:
        raise Refused("not a readable gzip tar archive (%s)" % type(error).__name__)
    if "./index.html" not in files:
        raise Refused("no ./index.html")


def main(argv):
    try:
        if len(argv) == 4 and argv[1] == "pack":
            pack(argv[2], argv[3])
        elif len(argv) == 3 and argv[1] == "inspect":
            inspect(argv[2])
        else:
            print("usage: archive.py pack <build-dir> <out.tar.gz> | inspect <archive>", file=sys.stderr)
            return 2
    except Refused as error:
        print(str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
