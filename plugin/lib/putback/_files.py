"""Look at a folder, keep copies of its files, and put files in place. Nothing here follows a link."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import shutil
import stat
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # Python 3.9, the one that comes with a Mac, doesn't have it.
    from typing import Self

# Folders that tools rebuild by themselves. They are big, so they are left out, and every report says so.
REBUILT = frozenset({"node_modules", ".venv", "venv", "__pycache__", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache"})
# Files the system writes into folders on its own.
_JUNK = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
UNREADABLE = "unreadable"  # Stands in for the sha of a file whose permissions don't let us read it.
_WINDOWS = os.name == "nt"


def patiently(action: Callable, *args, seconds: float = 2, **more):
    """Windows refuses to replace a file that another program has open, and sometimes to read one that is being replaced. That
    program can be a virus scanner, or a second putback that looks through the runs. So try again for a moment."""
    until = time.monotonic() + seconds
    while True:
        try:
            return action(*args, **more)
        except PermissionError:
            if not _WINDOWS or time.monotonic() > until:
                raise
            time.sleep(0.02)


def entry(st: os.stat_result, path: str) -> dict | None:
    """What a file, folder or link looks like, as plain data. None for anything else, such as a socket."""
    if stat.S_ISLNK(st.st_mode):
        return {"k": "l", "to": os.readlink(path)}
    own = {} if _WINDOWS else {"own": [st.st_uid, st.st_gid]}
    if stat.S_ISDIR(st.st_mode):
        return {"k": "d", "mode": stat.S_IMODE(st.st_mode), **own}
    if stat.S_ISREG(st.st_mode):
        if getattr(st, "st_flags", 0) & 0x40000000:  # SF_DATALESS: on a Mac, the contents are only in iCloud.
            own["cloud"] = True
        times = {"mtime": st.st_mtime_ns, "ctime": st.st_ctime_ns, "ino": st.st_ino}
        return {"k": "f", "size": st.st_size, "mode": stat.S_IMODE(st.st_mode), **times, **own}
    return None


class Junk:
    """Whether a name is one of the files that the system writes into the folders of this disk on its own."""

    def __init__(self, root: Path):
        self._tags = False  # Whether a Mac keeps the tags of photo.jpg in a file ._photo.jpg here, as it does on USB sticks.
        if sys.platform == "darwin":
            with contextlib.suppress(OSError):
                self._tags = os.pathconf(root, 26) < 32  # _PC_XATTR_SIZE_BITS: 56 on the Mac's own disks, 31 on exFAT and FAT.

    def __contains__(self, name: str) -> bool:
        return name in _JUNK or (self._tags and name.startswith("._"))


def true_path(folder) -> Path:
    """The one full path of a folder. A Mac opens Notes as notes too, and then a run would be saved under another name."""
    full = Path(folder).expanduser().resolve()
    if sys.platform == "darwin":
        import fcntl

        for there in (full, *full.parents):  # What is gone keeps the name that was given.
            with contextlib.suppress(OSError):
                fd = os.open(there, getattr(os, "O_EVTONLY", 0x8000))  # Its name is new in Python 3.10.
                try:
                    name = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0]
                finally:
                    os.close(fd)
                return Path(os.fsdecode(name)) / full.relative_to(there)
    return full


def marks(root: Path, entries: dict) -> dict | None:
    """What tells a folder apart from every other one after it was renamed: its own number on the disk, and that of a few files in it."""
    own = number(root)
    if own is None:
        return None
    files = sorted((p for p, e in entries.items() if e["k"] == "f"), key=lambda p: (p.count("/"), p))[:10]
    return {"ino": own, "files": {p: entries[p]["ino"] for p in files}}


def is_marked(root: Path, seen: dict | None) -> bool:
    """Whether this is the folder that marks were taken of. The number alone isn't enough: a disk gives it out again."""
    if not seen or number(root) != seen["ino"]:
        return False
    return any(number(root / path) == ino for path, ino in seen["files"].items())


def number(path: Path) -> int | None:
    try:
        return os.lstat(path).st_ino
    except OSError:
        return None


class Scan:
    """Everything inside a folder: `entries` by relative path, and what could not be covered."""

    def __init__(self, root: Path, skip: frozenset[str] = frozenset(), exact: frozenset[str] = frozenset(), known: dict | None = None, most: int | None = None):
        """skip: names or relative paths to leave out. exact: relative paths only. known: what a first scan found. most: stop when there are more."""
        self.entries: dict[str, dict] = {}
        self.skipped: list[str] = []
        self.unreadable: list[str] = []
        self.too_many = False
        if not os.path.lexists(root):
            return
        device, junk = os.lstat(root).st_dev, Junk(root)
        todo = [""]
        while todo:
            folder = todo.pop()
            try:
                with os.scandir(root / folder) as found:
                    items = sorted(found, key=lambda item: item.name)
            except OSError:
                self.unreadable.append(folder)
                continue
            for item in items:
                if most is not None and len(self.entries) > most:
                    self.too_many = True
                    return
                if item.name in junk:
                    continue
                rel = f"{folder}/{item.name}" if folder else item.name
                try:
                    st = os.lstat(item.path)
                    seen = entry(st, item.path)
                except FileNotFoundError:
                    continue
                except OSError:
                    self.unreadable.append(rel)
                    continue
                if seen is None:
                    self.unreadable.append(rel)
                elif rel in exact or rel in skip or item.name in skip or (seen["k"] == "d" and self._leave_out(item, rel, st, device, known)):
                    self.skipped.append(rel)
                else:
                    self.entries[rel] = seen
                    if seen["k"] == "d":
                        todo.append(rel)

    @staticmethod
    def _leave_out(item, rel, st, device, known) -> bool:
        if item.name in REBUILT or st.st_dev != device or getattr(item, "is_junction", bool)():
            return True
        # A virtual environment under another name. One that was a normal folder when the run began stays covered.
        return not (known is not None and rel in known) and os.path.lexists(os.path.join(item.path, "pyvenv.cfg"))


def under(path: str, folders) -> bool:
    """Whether path is one of the folders, or inside one."""
    return any(f == "" or path == f or path.startswith(f + "/") for f in folders)


def look(root: Path, rel: str, names: dict | None = None) -> dict | None:
    """What is at root/rel now. None if there is nothing, or if a folder on the way is now a link or a file.

    Many disks take readme.md and README.md for the same name. When a file with the other name is there, this gives
    {"k": "other", "path": the name it has}. names: listings to reuse, for a caller that looks at many paths at once.
    """
    names = {} if names is None else names
    here, parts = str(root), rel.split("/")
    try:
        for i, part in enumerate(parts):
            path = os.path.join(here, part)
            st = os.lstat(path)
            if here not in names:
                names[here] = frozenset(os.listdir(here))
            last = i == len(parts) - 1
            if part not in names[here]:
                actual = next((n for n in names[here] if fold(n) == fold(part)), None) if last else None
                return {"k": "other", "path": "/".join([*parts[:-1], actual])} if actual else None
            if last:
                return entry(st, path) or {"k": "?"}
            if not stat.S_ISDIR(st.st_mode):
                return None
            here = path
    except (FileNotFoundError, NotADirectoryError):
        return None
    except PermissionError:
        return {"k": "?"}
    return None


def fold(path: str) -> str:
    """The same text for every path that a disk without upper and lower case takes for the same one."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", path).casefold())


def _is_git_index(rel: str) -> bool:
    parts = rel.split("/")
    return parts[-1] == "index" and ".git" in parts


def digest(path, rel: str) -> str:
    """The sha of a file's contents. rel: the name it has in the folder. Raises OSError if it can't be read."""
    with open(path, "rb") as f:
        if _is_git_index(rel):
            data = f.read()
            return hashlib.sha256(_index_meaning(data) or data).hexdigest()
        digest = hashlib.sha256()
        while block := f.read(1 << 20):
            digest.update(block)
        return digest.hexdigest()


def _index_meaning(data: bytes) -> bytes | None:
    """What a Git index says, without the times of files and the caches in it, which a plain `git status` can rewrite.
    None if it is of a kind that this doesn't know, and then every byte counts."""
    kind = int.from_bytes(data[4:8], "big")
    if data[:4] != b"DIRC" or kind not in (2, 3, 4):
        return None
    said, at, end = [], 12, len(data) - 20
    try:
        for _ in range(int.from_bytes(data[8:12], "big")):
            # 24 bytes of times and places, mode, 12 bytes of owner and size, sha, flags (one of them: 2 bytes more), name.
            name = at + (64 if data[at + 60] & 0x40 else 62)
            if kind == 4:  # First a number: how much of the name before this one to drop.
                while data[name] & 0x80:
                    name += 1
                name += 1
            stop = data.index(0, name, end)
            said += (data[at + 24 : at + 28], data[at + 40 : stop + 1])
            at = stop + 1 if kind == 4 else at + (stop - at) // 8 * 8 + 8
        while at < end:
            size = 8 + int.from_bytes(data[at + 4 : at + 8], "big")
            if data[at : at + 4] not in (b"TREE", b"UNTR", b"FSMN", b"EOIE", b"IEOT"):
                said.append(data[at : at + size])
            at += size
    except (ValueError, IndexError):
        return None
    return b"".join(said) if at == end else None


def same_stat(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("k", "size", "mode", "mtime", "ctime", "ino", "to"))


def matches(root: Path, rel: str, now: dict | None, want: dict | None) -> bool:
    """Whether what is there now is what `want` describes. `want` needs a sha when it is a file."""
    if now is None or want is None:
        return now is want
    if now["k"] != want["k"] or now.get("to") != want.get("to") or now.get("mode") != want.get("mode"):
        return False
    if now["k"] != "f":
        return True
    if now["size"] != want["size"] and not _is_git_index(rel):
        return False
    if want["sha"] == UNREADABLE:
        return same_stat(now, want)
    try:
        return digest(root / rel, rel) == want["sha"]
    except OSError:
        return False


# Copying. A clone shares its data with the original until one of them changes, so it is instant and takes no space.


def _mac_clone(src: str, dst: str) -> None:
    if _libc.clonefile(os.fsencode(src), os.fsencode(dst), 1 | 2):  # don't follow links, don't copy the owner
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), src)


def _linux_clone(src: str, dst: str) -> None:
    import fcntl

    try:
        with open(src, "rb") as a, open(dst, "wb") as b:
            fcntl.ioctl(b.fileno(), 0x40049409, a.fileno())  # FICLONE
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(dst)
        raise


_clone = None
if sys.platform == "darwin":
    with contextlib.suppress(Exception):
        _libc = ctypes.CDLL(None, use_errno=True)
        _libc.clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
        _libc.listxattr.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int)
        _libc.getxattr.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int)
        _libc.setxattr.argtypes = _libc.getxattr.argtypes
        _libc.listxattr.restype = _libc.getxattr.restype = ctypes.c_ssize_t
        _clone = _mac_clone
elif sys.platform == "linux":
    _clone = _linux_clone


def can_clone(src, folder: Path) -> bool:
    if _clone is None:
        return False
    probe = str(folder / f"probe-{uuid.uuid4().hex}")
    try:
        _clone(str(src), probe)
    except OSError:
        return False
    os.unlink(probe)
    return True


def _copy_tags(src: str, dst: str) -> None:
    """Copy what is attached to a file, such as its tags in the Finder, or on Linux who else may open it. As far as the disk can."""
    if sys.platform == "linux":
        with contextlib.suppress(OSError):
            for name in os.listxattr(src, follow_symlinks=False):
                if name.startswith(("user.", "system.posix_acl_")):
                    with contextlib.suppress(OSError):
                        os.setxattr(dst, name, os.getxattr(src, name, follow_symlinks=False), follow_symlinks=False)
    elif _clone is not None:  # A Mac. Python has no functions for this there.
        a, b, nofollow = os.fsencode(src), os.fsencode(dst), 1
        names = ctypes.create_string_buffer(max(_libc.listxattr(a, None, 0, nofollow), 0))
        size = _libc.listxattr(a, names, len(names), nofollow) if len(names) else 0
        for name in names.raw[: max(size, 0)].split(b"\0"):
            if name and name != b"com.apple.provenance":  # The system adds that one to every file.
                value = ctypes.create_string_buffer(max(_libc.getxattr(a, name, None, 0, 0, nofollow), 0))
                if _libc.getxattr(a, name, value, len(value), 0, nofollow) == len(value):
                    _libc.setxattr(b, name, value, len(value), 0, nofollow)


def copy(src, dst) -> None:
    """Copy one file's contents and tags to a new place, as a clone where the disk can do that."""
    src, dst = str(src), str(dst)
    if _clone is not None:
        try:
            _clone(src, dst)
        except (FileNotFoundError, PermissionError):
            raise
        except OSError:
            pass
        else:
            if sys.platform == "darwin":
                st = os.lstat(dst)
                if getattr(st, "st_flags", 0):
                    os.chflags(dst, 0)
                if st.st_mode & 0o600 != 0o600:
                    os.chmod(dst, 0o600)
            else:
                _copy_tags(src, dst)
            return
    shutil.copyfile(src, dst, follow_symlinks=False)
    _copy_tags(src, dst)


class Placer:
    """Puts files, folders and links in place inside root. Each file goes from its old version to its new one in one step."""

    def __init__(self, root: Path, temp: str, opening: Callable[[str, int], None]):
        """temp: the name of a file while it is being put together.
        opening: told the path and the permissions of each read-only folder before it is opened to work in.
        """
        self.root = root
        self._temp = temp
        self._opening = opening
        self._opened: dict[str, int] = {}
        self._junk = Junk(root)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_) -> None:
        for path, mode in sorted(self._opened.items(), reverse=True):
            with contextlib.suppress(OSError):
                os.chmod(path, mode)

    def _open_parent(self, rel: str) -> str:
        """The folder rel sits in, made if it is missing, and writable. Refuses to go through a link."""
        here = str(self.root)
        for part in ["", *rel.split("/")[:-1]]:
            here = os.path.join(here, part) if part else here
            try:
                st = os.lstat(here)
            except FileNotFoundError:
                os.mkdir(here)
                continue
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(f"{part or self.root.name} is not a folder any more")
            if not _WINDOWS and st.st_mode & 0o300 != 0o300:
                if here not in self._opened:
                    self._opened[here] = stat.S_IMODE(st.st_mode)
                    self._opening(here, self._opened[here])
                os.chmod(here, st.st_mode | 0o700)
        return here

    def remove(self, rel: str, now: dict, keep_as: Path | None) -> None:
        """Take away what is at rel, keeping it at keep_as if it is a file. A folder has to be empty."""
        path = os.path.join(self._open_parent(rel), rel.rsplit("/", 1)[-1])
        if now["k"] == "d":
            if not _WINDOWS and now["mode"] & 0o700 != 0o700:
                os.chmod(path, 0o700)
            left = os.listdir(path)
            if all(name in self._junk for name in left):
                for name in left:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(os.path.join(path, name))
            os.rmdir(path)
            self._opened.pop(path, None)  # Something else may take its place, with its own permissions.
            return
        if now["k"] == "f" and keep_as is not None and not keep_as.exists():
            _keep(path, keep_as)
        if _WINDOWS and now["k"] == "f":
            os.chmod(path, stat.S_IWRITE)
        os.unlink(path)

    def folder(self, rel: str) -> None:
        path = os.path.join(self._open_parent(rel), rel.rsplit("/", 1)[-1])
        if not os.path.isdir(path):
            os.mkdir(path)

    def mode(self, rel: str, want: dict) -> None:
        path = str(self.root / rel)
        self._opened.pop(path, None)
        self._own(path, want)
        os.chmod(path, want["mode"])

    @staticmethod
    def _own(path: str, want: dict) -> None:
        """Give it the owner and group it had, as far as that is allowed. An agent in a container is often the administrator."""
        own, st = want.get("own"), os.lstat(path)
        if own and own != [st.st_uid, st.st_gid]:
            try:
                os.chown(path, *own, follow_symlinks=False)
            except OSError:
                with contextlib.suppress(OSError):
                    os.chown(path, -1, own[1], follow_symlinks=False)

    def put(self, rel: str, want: dict, blob: Path | None, now: dict | None, keep_as: Path | None) -> None:
        """Place a file or a link at rel, first keeping the file that is there now."""
        parent = self._open_parent(rel)
        path = os.path.join(parent, rel.rsplit("/", 1)[-1])
        if now is not None and now["k"] == "f" and keep_as is not None and not keep_as.exists():
            _keep(path, keep_as)
        temp = os.path.join(parent, self._temp)
        try:
            if want["k"] == "l":
                os.symlink(want["to"], temp)
            else:
                copy(blob, temp)
                os.utime(temp, ns=(want["mtime"], want["mtime"]))
                self._own(temp, want)
                os.chmod(temp, want["mode"])
            if _WINDOWS and now is not None and now["k"] == "f":
                os.chmod(path, stat.S_IWRITE)
            patiently(os.replace, temp, path, seconds=0.3)  # Not long, since a person can have many of them open.
        except BaseException:
            with contextlib.suppress(OSError):
                if _WINDOWS:
                    os.chmod(temp, stat.S_IWRITE)
                os.unlink(temp)
            raise


def _keep(path: str, keep_as: Path) -> None:
    """Copy a file onto the shelf. It only gets its final name when it is complete."""
    keep_as.parent.mkdir(parents=True, exist_ok=True)
    part = keep_as.with_name(keep_as.name + ".part")
    part.unlink(missing_ok=True)
    try:
        copy(path, part)
    except PermissionError:
        os.chmod(path, 0o600)
        copy(path, part)
    patiently(os.replace, part, keep_as)
