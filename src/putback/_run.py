"""One recorded run: what the folder looked like before, what changed, and how to put it back."""

from __future__ import annotations

import atexit
import contextlib
import difflib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import _files, _usage, _words
from ._files import Placer, Scan, under

if TYPE_CHECKING:
    from typing import Self

_DAY = 86_400_000_000_000
KEEP_RUNS = 50  # The newest ones of a folder, however old they are.
KEEP_DAYS = 14  # And the ones that are younger than this, because 50 prompts can be a single day of work.
KEEP_MOST = 1000  # But not more than this many,
KEEP_BYTES = 2_000_000_000  # and not when they hold more than this.
_SHELF_DAYS = 30  # What an undo took away can be the only copy, such as a file that was moved into the folder.
_SPARE_DAYS = 7
_EVERYWHERE_DAYS = 30  # A setup for all projects also makes runs in folders that nobody comes back to.
_EVERYWHERE_MOST = 30_000  # And there nobody chose the folder, so a first prompt must not take a minute, or download files.
_PATIENCE = 50  # Seconds to wait for another putback command. The hooks of the agents stop after 60.
_QUIET = 30 * 60 * 1_000_000_000  # An agent that hasn't written to its log for this long is taken to be gone.
_CHATS = ("PUTBACK_CHAT", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")  # How a command that an agent runs can tell which chat it is in.
_STEP = 2_000_000_000  # The times of files can be this much off: some disks note them in steps of 2 seconds.
_SETTLED = 2_000_000_000  # A file changed less than 2 seconds before the copy could change again without its times showing it.


_held = threading.local()  # The folders that this thread is alone on already.


class PutbackError(Exception):
    """putback can't do this safely. The message says why, and what to do."""


class Refused(PutbackError):
    """A folder that is not one to cover. why: the same in a few words. never: a setup of its own wouldn't help either."""

    def __init__(self, text: str, why: str, never: bool = False):
        super().__init__(text)
        self.why, self.never = why, never


class Busy(PutbackError):
    """Another putback is at work in the same folder, and doesn't get done."""


@dataclass(frozen=True)
class Change:
    """One thing that changed. kind: new, deleted, emptied, changed, moved or mode (only its permissions)."""

    kind: str
    path: str
    old_path: str | None = None


@dataclass
class Result:
    """What an undo or a redo did. Printing it gives the same facts in plain words."""

    verb: str
    folder: str
    done: list[str] = field(default_factory=list)
    left_alone: dict[str, str] = field(default_factory=dict)
    note: str = ""
    removed: list[str] = field(default_factory=list)  # Those of done that an undo took away, since the run had made them.
    about: str = ""  # Which prompt it was, or how many runs.

    def __str__(self) -> str:
        return _words.result(self)


@dataclass
class _Batch:
    """Runs that are undone in one go. as_of: the moment that each path has been taken back to so far.
    span: also the ones among them that were undone before."""

    runs: list[Run] = field(default_factory=list)
    span: list[Run] = field(default_factory=list)
    as_of: dict[str, int] = field(default_factory=dict)


def home() -> Path:
    return _files.true_path(os.environ.get("PUTBACK_HOME") or Path.home() / ".putback")


def _save(path: Path, data: dict) -> None:
    part = path.with_name(path.name + ".part")
    try:
        with _needs_room():
            with open(part, "w", encoding="ascii") as f:
                json.dump(data, f, separators=(",", ":"))
            _files.patiently(os.replace, part, path)
    except PutbackError:
        with contextlib.suppress(OSError):
            part.unlink()
        raise


@contextlib.contextmanager
def _needs_room():
    try:
        yield
    except OSError as err:
        if not _is_full(err):
            raise
        raise PutbackError(f"The disk that holds {home()} is full, so putback can't keep its records. Make some room, then try again.") from err


def _is_full(err: OSError) -> bool:
    return getattr(err, "errno", None) in (errno.ENOSPC, errno.EDQUOT)


@contextlib.contextmanager
def alone(folder: Path):
    """One putback at a time on a folder. Two undos at the same moment would each take away what the other one puts back,
    and the end of one prompt can come together with the start of the next. A lock goes away with its process."""
    mine = _held.__dict__.setdefault("folders", [])
    if folder in mine:
        yield
        return
    store = home()
    place = store / "locks"
    with _needs_room():
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        place.mkdir(mode=0o700, exist_ok=True)
    around = [f for f in reversed(folder.parents) if f not in mine and (place / _key(f)).exists()]
    with contextlib.ExitStack() as files:
        for one in [*around, folder]:  # What happens in a folder around this one has to wait too, or be waited for.
            with _needs_room():
                file = files.enter_context(open(place / _key(one), "a"))
            until = time.monotonic() + _PATIENCE
            while not _lock(file, shared=one != folder):
                if time.monotonic() > until:
                    raise Busy(f"Another putback command is still busy in {one}. Wait until it is done, then try again.")
                time.sleep(0.02)
        mine.append(folder)
        try:
            yield
        finally:
            mine.remove(folder)


def _lock(file, shared: bool) -> bool:
    """Whether it worked. Also when the disk can't lock files at all."""
    try:
        if os.name == "nt":
            import msvcrt

            # Windows can't share a lock. So to share is to lock any one of these bytes, and not to share is to lock all of them.
            os.lseek(file.fileno(), secrets.randbelow(1000) if shared else 0, os.SEEK_SET)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1 if shared else 1000)
        else:
            import fcntl

            fcntl.flock(file, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except OSError as err:
        return err.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK)
    return True


def _load(path: Path) -> dict:
    return json.loads(_files.patiently(path.read_text, encoding="ascii"))


def _same(a: dict | None, b: dict | None) -> bool:
    """Whether two versions of a path are alike in everything that undo restores and compares."""
    return a is b if a is None or b is None else all(a.get(k) == b.get(k) for k in ("k", "mode", "sha", "to"))


def _above(path: str) -> list[str]:
    """The folders a path is in: a/b/c gives a and a/b."""
    return [path[:i] for i, letter in enumerate(path) if letter == "/"]


def _unit(path: str) -> str:
    """Files that only make sense together: everything in a .git folder, and a SQLite database with its side files."""
    parts = path.split("/")
    if ".git" in parts:
        return "/".join(parts[: parts.index(".git") + 1])
    for tail in ("-wal", "-shm", "-journal"):
        path = path.removesuffix(tail)
    return path


class Run:
    """A recorded run. Get one from putback.start() or putback.last()."""

    def __init__(self, place: Path, data: dict):
        self._place = place
        self._data = data
        self._active = False
        self._managed = False
        self._ask = self._undo_on_error = self._quiet = False

    # Recording

    @classmethod
    def begin(cls, folder, skip=(), max_gb=2.0, ask=False, undo_on_error=False, quiet=False, protect=(), **chat) -> Run:
        """chat, when a coding agent's hooks record this run. session: the chat it is one prompt of. label: how that prompt starts.
        asked: which prompt it is. turn: the agent's own name for the piece of work the prompt is part of. log: the file it writes
        the chat to. everywhere: the hooks are there for all projects, so nobody chose this folder."""
        root = _files.true_path(folder)
        _refuse_unsafe(root, home())
        for old in _active.copy():
            if old.folder == root and not old._managed:
                old._end()
        with alone(root), _needs_room():
            return cls._begin(root, skip, max_gb, ask, undo_on_error, quiet, protect, chat)

    @classmethod
    def _begin(cls, root: Path, skip, max_gb, ask, undo_on_error, quiet, protect, chat: dict) -> Run:
        store, session, everywhere = home(), chat.get("session", ""), chat.get("everywhere", False)
        names, guarded = _names(skip, root), _names(protect, root)
        scan = Scan(root, names, most=_EVERYWHERE_MOST if everywhere else None)
        if scan.too_many:
            raise Refused(f"{root} holds more than {_EVERYWHERE_MOST:,} files.", f"{_words.folder(root)} holds more than {_EVERYWHERE_MOST:,} files")
        if "" in scan.unreadable:
            raise PutbackError(f"putback can't read {root}. Check that you are allowed to open it.")
        absent = _check_protected(guarded, scan)
        name = secrets.token_hex(3)
        place = store / "runs" / f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{name}-{_key(root)}"
        blobs = place / "before"
        place.mkdir(parents=True)
        try:
            had = _take_spare(root, blobs) if session else {}
            blobs.mkdir(exist_ok=True)
            files = [(rel, e) for rel, e in scan.entries.items() if e["k"] == "f"]
            for rel, e in files:
                if rel in had and _files.same_stat(had[rel], e):
                    e["blob"] = had.pop(rel)["blob"]
            for old in had.values():
                (blobs / old["blob"]).unlink(missing_ok=True)
            _check_size(root, files, blobs, max_gb, everywhere)
            started = time.time_ns()
            for i, (rel, e) in enumerate([f for f in files if "blob" not in f[1]]):
                blob = f"{name}-{i // 1000}/{i}"
                if i % 1000 == 0:
                    (blobs / blob).parent.mkdir()
                try:
                    scan.entries[rel] = _copy_steady(root / rel, blobs / blob, e)
                except FileNotFoundError:
                    del scan.entries[rel]
                    continue
                except OSError as err:
                    if _is_full(err):
                        raise PutbackError(f"The disk that holds {store} is full, so putback can't keep a safe copy.") from err
                    del scan.entries[rel]
                    scan.unreadable.append(rel)
                    continue
                scan.entries[rel]["blob"] = blob
            _save(place / "before.json", scan.entries)
            data = {
                "id": name,
                "folder": str(root),
                "started_in": os.getcwd(),
                "started": started,
                "state": "running",
                "skip": sorted(names),
                "protect": sorted(guarded),
                "max_gb": max_gb,
                "session": session,
                "label": chat.get("label", ""),
                "asked": chat.get("asked"),
                "turn": chat.get("turn"),
                "log": chat.get("log"),
                "everywhere": everywhere,
                "plugin": chat.get("plugin", False),
                "skipped": scan.skipped,
                "unreadable": scan.unreadable,
                "seen": _files.marks(root, scan.entries),
                "changes": {},
                "undone": {},
            }
            run = cls(place, data)
            run._write()
        except BaseException:
            _delete(place)
            raise
        if session:
            return run
        run._ask, run._undo_on_error, run._quiet = ask, undo_on_error, quiet
        run._active = True
        _active.append(run)
        if scan.unreadable and not quiet:
            _words.say(f"putback  can't cover {_words.names(scan.unreadable)}: not readable. An undo won't put that back.")
        if absent and not quiet:
            _words.say(f"putback  there is no {_words.names(absent)} in {_words.folder(root)} yet. If the agent makes one, it is taken away again.")
        return run

    def __enter__(self) -> Self:
        self._managed = True
        return self

    def __exit__(self, kind, error, trace) -> None:
        failed = kind is not None
        self._managed = False
        self._end(failed)

    async def __aenter__(self) -> Self:
        return self.__enter__()

    async def __aexit__(self, kind, error, trace) -> None:
        self.__exit__(kind, error, trace)

    def finish(self) -> Run:
        """The run is over: work out what changed. Happens by itself at the end of the with block or the program."""
        with self._alone():
            return self._finish()

    @contextlib.contextmanager
    def _alone(self):
        """Nobody else changes this run or its folder now. Another program can have done that since it was read, so it is read again."""
        with alone(self.folder):
            if not self._active:
                if not self._place.exists():  # The folder was renamed since, and this has the new name in it.
                    self._place = next((home() / "runs").glob(f"*-{self.id}-*"), self._place)
                try:
                    self._data = _load(self._place / "run.json")
                except FileNotFoundError:
                    raise PutbackError(f"Run {self.id} isn't saved any more. To see the ones that are: {_words.command('list')}") from None
            yield

    def _finish(self, late: bool = False) -> Run:
        """late: nobody said when the agent stopped, so a person's own edits may be among the changes."""
        if self._active:
            self._active = False
            _active.remove(self)
        if not self.running:
            return self
        changes, uncovered, now = self._compare()
        with contextlib.suppress(OSError, ValueError):
            late = late or _load(self._place / "run.json").get("late", False)
        bare = [p for p in [*self._data["skipped"], *self._data["unreadable"]] if _files.REBUILT.isdisjoint(p.split("/"))]
        self._data["lost"] = [p for p in bare if not os.path.lexists(self.folder / p)]  # No copy was made of these.
        self._data.update(ended=time.time_ns(), changes=changes, unreadable=uncovered, late=late, seen=_files.marks(self.folder, now))
        for old, _ in changes.values():  # Only the old versions of files that changed are needed from here on.
            if old and "blob" in old and (self._place / "before" / old["blob"]).exists():
                kept = self._place / "kept" / old["blob"]
                kept.parent.mkdir(parents=True, exist_ok=True)
                _files.patiently(os.replace, self._place / "before" / old["blob"], kept)
        was = self._data.pop("was", None)
        before = self._data.pop("put_back", {})  # Protected files from before the run was opened again.
        for path in before.keys() - changes.keys():
            changes[path], self._data["undone"][path] = before[path]
        self._look_around(changes, now)
        self._data["state"] = "done" if changes or not self._data["session"] else "nothing"
        self._write()
        if not self._data["session"]:
            self._drop_spare()
        guarded = [] if late else [p for p in changes if self._is_protected(p) and p not in self._data["undone"]]
        if guarded:
            result = self._undo(self._pick(changes, guarded), anybodys=True)
            self._data["stuck"] = result.left_alone
            self._write()
        # "was": what it was before it was opened again, so that nothing is counted twice.
        _usage.count({"changed": bool(changes) and was != "done", "protected": bool(guarded), "unsure": late and bool(changes) and was is None})
        _prune(self.folder)
        return self

    def _look_around(self, changes: dict, now: dict) -> None:
        """Other chats whose agents were at work here too: find the changes that can be theirs, {path: {run: its label}}.
        now: what is in the folder at the end of this run."""
        shared: dict[str, dict[str, str]] = {}
        # What changed while this run and another one were going, for when that one ends: {run: paths}.
        both = self._data["both"] = {}
        # What another chat's run found changed, though it is again as it was at the start of this one.
        same = self._data["same"] = {}
        for other in self._neighbours() if self._data["session"] else ():
            if not self._overlaps(other):
                continue
            if not other.running:
                paths = list(other._as_seen_from(self.folder, dict.fromkeys(other._data.get("both", {}).get(self.id, ()))))
                same |= self._unchanged(other._as_seen_from(self.folder, other._data["changes"]), changes)
            elif not other._at_work():
                continue
            elif other._data["started"] < self._data["started"]:
                paths = left = list(changes)
            else:
                try:
                    then = _load(other._place / "before.json")
                except (OSError, ValueError):
                    then = {}
                then = other._as_seen_from(self.folder, then)
                here = other._as_seen_from(self.folder, self._as_seen_from(other.folder, now))  # Only what both of them cover.
                paths = sorted(p for p in then.keys() | here.keys() if not (p in then and p in now and _files.same_stat(then[p], now[p])))
                # That run began halfway, while this one had put these away for a moment: `git stash`, and then `git stash pop`.
                passing = self._unchanged(paths, changes)
                same |= passing
                left = paths
                with contextlib.suppress(OSError, PutbackError):  # The disk is full, or that run has just ended.
                    if passing:
                        other._start_from(self._as_seen_from(other.folder, passing), self._place / "before")
                    left = [p for p in paths if p not in passing]
            if other.running and left:
                both[other.id] = left
            for path in paths:
                if path in changes:
                    shared.setdefault(path, {})[other.id] = other._data["label"]
        self._data["shared"] = shared

    def _unchanged(self, paths, changes: dict) -> dict:
        """Those of the paths that this run has left as it found them, and how."""
        paths = [p for p in paths if p not in changes and not self._leaves_out(p)]
        before = _load(self._place / "before.json") if paths else {}
        found = {p: before.get(p) for p in paths}
        return {p: old | {"sha": _files.digest(self._blob(old), p)} if old and "blob" in old else old for p, old in found.items()}

    def _neighbours(self) -> list[Run]:
        """Runs that may have been going at the same time as this one, on this folder, one inside it, or one around it."""
        found = []
        for place in (home() / "runs").glob("*"):
            with contextlib.suppress(OSError, ValueError):
                if (place / "before.json").exists() or place.stat().st_mtime_ns > self._data["started"] - _STEP:
                    run = _read(place)
                    if run.folder == self.folder or run.folder in self.folder.parents or self.folder in run.folder.parents:
                        found.append(run)
        return found

    def _overlaps(self, other: Run) -> bool:
        """Whether the two are prompts of different chats, and one began before the other had ended."""
        a, b, never = self._data, other._data, float("inf")
        apart = a["session"] and b["session"] and a["session"] != b["session"]
        return bool(apart) and a["started"] < b.get("ended", never) and b["started"] < a.get("ended", never)

    def _is_around(self, other: Run) -> bool:
        """Whether all of the other run went on inside this one, which has ended, so that what it changed is in this one too."""
        a, b, never = self._data, other._data, float("inf")
        if self.running or a.get("late") or self._overlaps(other) or self.folder not in (other.folder, *other.folder.parents):
            return False
        return a["started"] < b["started"] and b.get("ended", never) <= a.get("ended", 0)

    def _now(self, path: str) -> dict | None:
        now = _files.look(self.folder, path)
        return now and now | ({"sha": _files.digest(self.folder / path, path)} if now["k"] == "f" else {})

    def _at_work(self) -> bool:
        """Whether the agent of a run that hasn't ended is likely to be at work still, and wasn't cut off without a word."""
        now, began = time.time_ns(), self._data["started"]
        try:
            return now - max(began, os.stat(self._data.get("log")).st_mtime_ns) < _QUIET
        except (OSError, TypeError):  # Copilot CLI doesn't say where its log is. A long prompt is likelier than one cut off without a word.
            return now - began < 6 * _QUIET

    def _reopen(self, sure: bool) -> bool:
        """The agent went on after this run had ended. Count that too, unless nothing happened or the run was undone.
        sure: the agent was at work the whole time, so nobody else's edits can be among the changes."""
        if self.running or self._data.get("undone_at") or not (self._place / "before.json").exists():
            return False
        had, undone = self._data["changes"], self._data["undone"]
        now, _, _ = self._compare()
        if now.keys() == had.keys() - undone.keys() and all(_same(now[p][1], had[p][1]) for p in now):
            return False
        self._data["put_back"] = {p: [had[p], undone[p]] for p in undone}
        if not sure and not self._data["late"]:  # Claude Code answers a command that a person types with ! in front, for example.
            self._data["went_on"] = True
        self._data.update(was=self._data["state"], state="running", changes={}, undone={}, late=self._data["late"] or not sure)
        return True

    def _drop_spare(self) -> None:
        """Delete the copy of what didn't change. Between two prompts it is kept, so that the next one starts fast."""
        (self._place / "before.json").unlink(missing_ok=True)  # First, since it says that the copy is complete.
        shutil.rmtree(self._place / "before", ignore_errors=True)

    def _is_protected(self, path: str) -> bool:
        names, was = self._data.get("protect", []), self._data["changes"].get(path, [{}])[0]
        if was is None and self._data.get("everywhere"):  # In a new project, the agent may well have to make an .env.
            return False
        return under(path, names) or not set(names).isdisjoint(path.split("/"))

    def _blob(self, old: dict) -> Path:
        """Where the version from before the run is kept."""
        kept = self._place / "kept" / old["blob"]
        return kept if kept.exists() else self._place / "before" / old["blob"]

    def _end(self, failed: bool = False) -> None:
        """Finish, tell the person, and undo if they asked for that."""
        if not self._active:
            return
        self.finish()
        if not self._quiet:
            _words.say(self.report())
        if not self._data["changes"]:
            return
        if failed and self._undo_on_error:
            result = self.undo()
            if not self._quiet:
                _words.say(f"The run failed, so putback undid it.\n{result}")
        elif self._ask:
            _ask(self)

    def _compare(self) -> tuple[dict, list[str], dict]:
        """Every path that differs from before, as {path: [before, after]}. Files get a sha, so later edits can be told apart.
        Also what could not be covered, and everything that is there now."""
        before = _load(self._place / "before.json")
        root, data = self.folder, self._data
        if root.is_symlink() or (os.path.lexists(root) and not root.is_dir()):
            raise PutbackError(f"{root} is not a folder any more. Move what is there now out of the way, then try again.")
        scan = Scan(root, frozenset(data["skip"]), frozenset(data["skipped"]), known=before)
        hidden = sorted(set(scan.unreadable) | set(data["unreadable"]))
        blind = [*hidden, *scan.skipped]
        changes: dict[str, list] = {}
        for rel in sorted(before.keys() | scan.entries.keys()):
            old, new = before.get(rel), scan.entries.get(rel)
            # What can't be seen now isn't deleted, and what couldn't be seen before isn't new.
            if (new is None and under(rel, blind)) or under(rel, data["unreadable"]):
                continue
            if old and new and _files.same_stat(old, new) and max(old.get("mtime", 0), old.get("ctime", 0)) < data["started"] - _SETTLED:
                continue
            try:
                if new and new["k"] == "f":
                    new["sha"] = _files.digest(root / rel, rel)
            except OSError:
                if not old or old["k"] != "f" or old["mode"] == new["mode"]:
                    hidden.append(rel)
                    continue
                new["sha"] = _files.UNREADABLE
            if old and old["k"] == "f":
                old["sha"] = _files.digest(self._blob(old), rel)
            if old and new and _same(old, new):
                continue
            changes[rel] = [old, new]
        return changes, hidden, scan.entries

    def _write(self) -> None:
        _save(self._place / "run.json", self._data)

    # Reading

    @property
    def id(self) -> str:
        return self._data["id"]

    @property
    def folder(self) -> Path:
        return Path(self._data["folder"])

    @property
    def running(self) -> bool:
        """True until the run has ended. Stays True when the program was killed."""
        return self._data["state"] == "running"

    @property
    def undone(self) -> bool:
        """Whether everything that changed has been put back."""
        return bool(self._data["changes"]) and self._data["changes"].keys() <= self._data["undone"].keys()

    def _raw(self) -> dict[str, list]:
        return self._compare()[0] if self.running else self._data["changes"]

    @property
    def changes(self) -> list[Change]:
        """Everything that changed, one item for each file."""
        return _words.changes(self._raw())

    def report(self, everything: bool = False) -> str:
        """What changed, in plain words. Good to show a person, or to give back to the agent."""
        return _words.report(self, self._raw(), everything)

    def diff(self, *paths: str) -> str:
        """The edits themselves, line by line, for text files."""
        raw = self._raw()
        return _words.diff(self, raw, self._pick(raw, paths) if paths else raw)

    def __repr__(self) -> str:
        return f"<putback run {self.id} on {self.folder}>"

    # Undo and redo

    def undo(self, *paths: str, force: bool = False) -> Result:
        """Put the folder, or only the given files, back to how it was before the run.

        Anything changed after the run is left alone, unless force=True. What undo takes away is kept, and redo() brings it back.
        """
        with self._alone():
            return _counted(self._step_back(paths, force, time.time_ns()), paths, forced=force)

    def _step_back(self, paths, force: bool, stamp: int, batch: _Batch | None = None) -> Result:
        """stamp: the same for all runs that are undone in one go, so that redo brings them back in one go."""
        if not force:
            self._check_there("undo", "\nTo make it again, with only the files that this run changed, use force=True, or --force on the command line.")
            self._check_sure()
        going_on = self.running and not self._active
        self._finish(late=going_on)
        changes = self._data["changes"]
        result = self._undo(self._pick(changes, paths), force, stamp, batch)
        if not changes:
            result.note = "This run changed nothing, so there is nothing to undo."
        elif not result.done and not result.left_alone:
            result.note = "Nothing to do: it was already put back."
        if result.note:
            result.note += _go_further(self)
        if going_on and self._data["session"]:  # The agent may work on after this, and that needs an undo point too.
            again = {k: self._data.get(k) for k in ("skip", "protect", "max_gb", "session", "label", "asked", "turn", "log", "everywhere", "plugin")}
            Run.begin(self.folder, **again)
        return result

    def _check_there(self, verb: str, otherwise: str = "") -> None:
        """Don't make a folder again that a person has moved, with only a few files in it. When the agent deleted it, that is the way back."""
        if not self.running and self._data.get("seen") and not os.path.lexists(self.folder):
            how = _words.command(f"{verb} --run {self.id} --folder FOLDER")
            raise PutbackError(f"{self.folder} is not there any more. If you moved it, say where it is now: {how}{otherwise}")

    def _move_to(self, folder: Path) -> None:
        """The folder of this run has another name now, or another place."""
        old, place = str(self.folder), self._place.with_name("-".join([*self._place.name.split("-")[:3], _key(folder)]))
        _files.patiently(os.rename, self._place, place)
        self._place = place
        self._data["folder"] = str(folder)
        self._data["opened"] = {str(folder) + path.removeprefix(old): mode for path, mode in self._data.get("opened", {}).items()}
        self._write()

    def _check_sure(self) -> None:
        """Without force, only undo a run when its changes are known to be the agent's."""
        if self.running and not self._active:
            why = "This run hasn't ended: its agent is still going, or it was cut off."
        elif self._data.get("went_on"):
            why = "The agent went on after this prompt had ended, without a new one."
        elif self._data.get("late"):
            why = "This run was cut off, and putback only noticed later."
        else:
            return
        raise PutbackError(
            f"{why} putback can't tell the agent's changes from yours, so look at the changes first. "
            "To put everything back anyway, use force=True, or --force on the command line."
        )

    def _undo(self, picked: list[str], force: bool = False, stamp: int = 0, batch: _Batch | None = None, anybodys: bool = False) -> Result:
        """anybodys: whoever made the changes, they have to go."""
        changes, undone, root, batch = self._data["changes"], self._data["undone"], self.folder, batch or _Batch()
        ids = {run.id for run in batch.runs}
        shared = {} if anybodys else {p: [label for run, label in by.items() if run not in ids] for p, by in self._data.get("shared", {}).items()}
        # When two chats that worked at the same time are both undone, each finds what the other one, or its undo, has left.
        mixed = [run for run in batch.runs if self._overlaps(run)]
        ends = [{p: new for p, (_, new) in run._data["changes"].items()} | run._data.get("same", {}) for run in mixed]
        fine = {p for p in picked if self._data["started"] < batch.as_of.get(p, 0) < self._data["ended"]}
        # What a longer run left as it had found it was only different for a moment. So it has to stay as it is now.
        longer = [run for run in batch.span if run._data["started"] < self._data["started"] and self._data["ended"] < run._data["ended"]]
        around = [run._data.get("same", {}) for run in longer if self._overlaps(run)]
        passing, strange = [p for p in picked if any(p in same for same in around)], []
        for path in passing:
            picked.remove(path)
            now = _files.look(root, path)
            known = [*changes[path], *(end[path] for end in ends if path in end)]
            if path in fine or any(_files.matches(root, path, now, one) for one in known):
                undone.setdefault(path, self._now(path))
            else:
                strange.append(path)
        moves = {}
        for path in picked:
            old, new = changes[path]
            moves[path] = (new, old, self._blob(old) if old and "blob" in old else None)
        result, ready = self._sort_out("undo", moves, force, shared, fine, ends, strange)
        already = {p for p in result.done if p in undone}
        for path in result.done:  # It was already back.
            old = changes[path][0]
            undone.setdefault(path, old and {k: v for k, v in old.items() if k != "blob"})
        # Written down first, so that an undo that is cut off halfway can be run again.
        for path, now in ready.items():
            if self._data.get("halfway") and path in undone and (now is None or now["k"] == "d"):
                continue  # What was there before the undo that was cut off is what counts.
            if now and now["k"] == "f":
                now["blob"] = secrets.token_hex(8)
                try:
                    now["sha"] = _files.digest(root / path, path)
                except OSError:
                    now["sha"] = _files.UNREADABLE
            undone[path] = now
        if stamp and (ready or passing):
            self._data["undone_at"] = stamp
        self._apply(result, moves, ready, self._place / "after")
        for path, now in ready.items():
            if path in result.left_alone and (now is None or _files.look(root, path) is not None):
                undone.pop(path, None)
        self._write()
        self._tell_open_runs({p: now for p, now in ready.items() if p not in result.left_alone})
        batch.as_of |= dict.fromkeys(result.done, self._data["started"])
        result.done = [p for p in result.done if ready and p not in already]
        return self._tidy(result, changes)

    def redo(self, *paths: str) -> Result:
        """Bring back what undo took away. Anything changed since the undo is left alone."""
        with self._alone():
            return _counted(self._bring_back(paths), paths)

    def _bring_back(self, paths) -> Result:
        self._check_there("redo")
        changes, undone = self._data["changes"], self._data["undone"]
        shelf = self._place / "after"
        moves = {}
        guarded = [] if paths else [p for p in undone if self._is_protected(p)]
        for path in self._pick(changes, paths, redo=True):
            if path in guarded:
                continue
            now = undone[path]
            moves[path] = (changes[path][0], now, shelf / now["blob"] if now and "blob" in now else None)
        result, ready = self._sort_out("redo", moves, False)
        self._apply(result, moves, ready, None)
        for path in result.done:
            gone = undone.pop(path, None)
            if gone and "blob" in gone:
                (shelf / gone["blob"]).unlink(missing_ok=True)
        self._write()
        if ready:
            result.done = [p for p in result.done if p in ready]
        was = {p: now and now | {"sha": (changes[p][0] or {}).get("sha")} for p, now in ready.items() if p not in result.left_alone}
        self._tell_open_runs(was)
        if not moves:
            result.note = "There is nothing to redo."
            if guarded:
                result.note += f" To bring back the agent's version of a protected file, name it: {_words.command(f'redo {_words.quoted(guarded[0])}')}"
        return self._tidy(result, changes)

    def _tell_open_runs(self, was: dict) -> None:
        """An undo while an agent is at work isn't that agent's change, so the runs that are open now count from after it.
        So does the last run of a chat, which can be opened again. Also runs on a folder inside this one, or around it."""
        for saved in (home() / "runs").glob("*/before.json") if was else ():
            with contextlib.suppress(OSError, ValueError, PutbackError):
                run = _read(saved.parent)
                # When this run began after that one, what is there now was already there while that one was going.
                if self._data["started"] < run._data["started"]:
                    run._count_from_here(self._as_seen_from(run.folder, was))

    def _as_seen_from(self, folder: Path, was: dict) -> dict:
        """The same paths, by the names they have in a run on another folder. Without those that are not in there."""
        if folder == self.folder:
            return was
        if folder in self.folder.parents:
            here = self.folder.relative_to(folder).as_posix()
            return {f"{here}/{path}": old for path, old in was.items()}
        if self.folder in folder.parents:
            there = folder.relative_to(self.folder).as_posix() + "/"
            return {path.removeprefix(there): old for path, old in was.items() if path.startswith(there)}
        return {}

    def _leaves_out(self, path: str) -> bool:
        data, names = self._data, path.split("/")
        return (
            under(path, [*data["skipped"], *data["unreadable"], *data["skip"]])
            or not set(data["skip"]).isdisjoint(names)
            or not _files.REBUILT.isdisjoint(names[:-1])
        )

    def _count_from_here(self, was: dict) -> None:
        """was: the paths that undo or redo just changed, and what was there before."""
        if not was:
            return
        root = self.folder
        before = _load(self._place / "before.json")
        for path, old in was.items():
            if self._leaves_out(path):
                continue
            mine = before.get(path)
            if mine and "blob" in mine:
                mine = mine | {"sha": _files.digest(self._blob(mine), path)}
            if not _same(mine, old):  # This run changed it too, so what it leaves is a mix.
                if not self.running:
                    self._drop_spare()
                    return
                self._data["late"] = True
                continue
            now = _files.look(root, path)
            before.pop(path, None)
            if now and now["k"] in ("f", "d", "l"):
                before[path] = self._take(now, root / path)
        _save(self._place / "before.json", before)
        self._write()

    def _start_from(self, was: dict, place: Path) -> None:
        """This run began while another chat's agent was halfway. was: how that one had found these paths, and has left them.
        place: where it keeps its copies. The folder itself won't do: this run's agent is at work there."""
        before = _load(self._place / "before.json")
        for path, old in was.items():
            if not self._leaves_out(path):
                before.pop(path, None)
                if old:
                    before[path] = self._take(old, place / old["blob"] if "blob" in old else None)
        _save(self._place / "before.json", before)

    def _take(self, entry: dict, file: Path | None) -> dict:
        """The entry for a file, with a copy of its own. It counts as what was there before this run."""
        if entry["k"] != "f":
            return entry
        blob = self._place / "before" / "undo" / secrets.token_hex(8)
        blob.parent.mkdir(exist_ok=True)
        _files.copy(file, blob)
        return entry | {"blob": f"undo/{blob.name}"}

    @staticmethod
    def _tidy(result: Result, changes: dict) -> Result:
        """Name what a person would name: files, not every folder around them, and .git/ as one thing."""
        done, left = set(result.done), result.left_alone
        shown = [c for c in _words.changes(changes) if {c.path, c.old_path or c.path} <= done]
        result.done = list(dict.fromkeys(_words.git_folder(c.path) or c.old_path or c.path for c in shown))
        result.removed = [c.path for c in shown if c.kind == "new" and c.path in result.done] if result.verb == "undo" else []
        result.left_alone = {}
        for path, why in left.items():
            result.left_alone.setdefault(_words.git_folder(path) or path, why)
        return result

    def _pick(self, changes: dict, paths, redo: bool = False) -> list[str]:
        """The changed paths a person means: the ones named, what is inside them, and what has to go with them."""
        undone = self._data["undone"]
        able = [p for p in changes if p in undone] if redo else list(changes)
        if not paths:
            return able
        picked: set[str] = set()
        for given in paths:
            rel = self._relative(given, changes)
            hits = {p for p in able if under(p, [rel])}
            if not hits:
                why = "has nothing to redo" if redo else "didn't change in this run"
                more = ("" if redo else _changed_in(self, given)) or _near(given, able)
                raise PutbackError(f"{given} {why}. To see what changed: {_words.command('show --all')}{more}")
            picked |= hits
        moved = [{c.path, c.old_path} for c in _words.changes(changes) if c.kind == "moved"]
        before = -1
        while len(picked) != before:  # One of these can bring in more for the others.
            before = len(picked)
            for pair in moved:
                if pair & picked:
                    picked |= pair
            units = {_unit(p) for p in picked}
            picked |= {p for p in changes if _unit(p) in units}
            self._add_renamed_case(changes, able, picked)
        # Folders follow the files in them: one that has to come back comes first, and one that would be left empty goes too.
        around = {above for path in picked for above in _above(path) if above in changes and above not in picked}
        for above in sorted(around, reverse=True):  # The deepest first, since it may be all that is left in the one above.
            was_folder, is_folder = (e is not None and e["k"] == "d" for e in changes[above][:: 1 if redo else -1])
            waiting = any((p in undone) == redo and p not in picked and p.startswith(above + "/") for p in able)
            if (is_folder and not was_folder) or (was_folder and not is_folder and not waiting):
                picked.add(above)
        return [p for p in able if p in picked]

    @staticmethod
    def _add_renamed_case(changes: dict, able: list[str], picked: set[str]) -> None:
        """When Docs became docs, the two can't be there together on many disks, so they and what is in them go together."""
        same: dict[str, list[str]] = {}
        for p in changes:
            same.setdefault(_files.fold(p), []).append(p)
        if len(same) == len(changes):
            return
        todo = list(picked)
        while todo:
            path = todo.pop()
            for one in [path, *_above(path)]:
                for other in same.get(_files.fold(one), ()):
                    if one in changes and (changes[one][0] is None) != (changes[other][0] is None):
                        more = {p for p in able if under(p, [one, other])} - picked
                        picked |= more
                        todo += more

    def _has(self, given: str, still: bool = False) -> bool:
        """Whether a path a person gives changed in this run. still: and hasn't been put back."""
        changes = self._data["changes"]
        rel = self._relative(given, changes)
        return any(under(p, [rel]) and not (still and p in self._data["undone"]) for p in changes)

    def _did(self, given: str) -> str:
        """What happened to a path in this run, in a word or two."""
        rel = self._relative(given, self._data["changes"])
        hits = [c for c in self.changes if under(c.path, [rel]) or (c.old_path and under(c.old_path, [rel]))]
        return hits[0].kind if len(hits) == 1 and rel in (hits[0].path, hits[0].old_path) else _words.count(len(hits), "change")

    def _relative(self, given: str, changes: dict) -> str:
        """Accept a path as the report shows it, relative to where the person is, or absolute."""
        plain = str(given).replace("\\", "/") if os.name == "nt" else str(given)
        plain = plain.rstrip("/").removeprefix("./")
        if any(under(p, [plain]) for p in changes):
            return plain
        with contextlib.suppress(ValueError):
            full = Path(os.path.abspath(Path(given).expanduser()))
            full = _files.true_path(full.parent) / full.name
            return full.relative_to(self.folder).as_posix()
        return plain

    def _sort_out(self, verb: str, moves: dict, force: bool, shared: dict | None = None, fine=(), ends=(), strange=()) -> tuple[Result, dict]:
        """Split the moves into the ones that are safe and the ones to leave alone. Files that belong together stay together.
        shared: the changes that can be another chat's. fine: the paths that can go whatever is there now. ends: what the runs have
        left that are undone together with this one, and that were going at the same time. strange: other paths that nobody can place."""
        shared = shared or {}
        root, result, ready = self.folder, Result(verb, _words.folder(self.folder), about=_words.which(self)), {}
        if root.is_symlink() or (os.path.lexists(root) and not root.is_dir()):
            raise PutbackError(f"{root} is not a folder any more. Move what is there now out of the way, then try again.")
        # An undo or redo was cut off: a folder may not have its permissions yet, and a file may have gone but not come.
        halfway = self._data.get("halfway")
        if halfway:
            self._clean_up(moves)
        result.left_alone = dict.fromkeys(strange, "changed after the run")
        blocked: dict[str, str] = {} if force else {_unit(path): "changed after the run" for path in strange}
        in_the_way: dict[str, str] = {}
        names: dict = {}
        for path, (expected, target, _) in moves.items():
            now = _files.look(root, path, names)
            if now and now["k"] == "other":
                in_the_way[path], now = now["path"], None
            if _files.matches(root, path, now, target):
                result.done.append(path)
            elif shared.get(path) and not force:
                blocked[_unit(path)] = _words.whose(shared[path])
            elif (
                force
                or _files.matches(root, path, now, expected)
                or path in fine
                or any(path in end and _files.matches(root, path, now, end[path]) for end in ends)
                or (halfway and (now is None or now["k"] == "d"))
            ):
                ready[path] = now
            else:
                blocked[_unit(path)] = "changed after the run" if verb == "undo" else "changed after the undo"
        for path in list(ready):  # readme.md can only come back if README.md, the same name on many disks, goes away.
            other = in_the_way.get(path)
            if other and moves[path][1] and not (other in ready and moves[other][1] is None and _unit(other) not in blocked):
                blocked.setdefault(_unit(path), "another file has that name now")
        for path in list(ready):
            if _unit(path) in blocked:
                del ready[path]
        for path in moves:
            if path not in ready and path not in result.done and _unit(path) in blocked:
                result.left_alone[path] = blocked[_unit(path)]
        return result, ready

    @property
    def _temp(self) -> str:
        return f".putback-{self.id}.tmp"

    def _clean_up(self, moves: dict) -> None:
        """After an undo that was cut off: close the read-only folders it opened, and remove the file it was working on."""
        root = self.folder
        for folder in {path.rpartition("/")[0] for path in moves}:
            here = f"{folder}/{self._temp}".lstrip("/")
            if (_files.look(root, here) or {}).get("k") in ("f", "l"):
                os.unlink(root / here)
        for path, mode in self._data.pop("opened", {}).items():
            now = _files.look(root, Path(path).relative_to(root).as_posix()) if Path(path) != root else _files.entry(os.lstat(root), path)
            if now and now["k"] == "d" and now["mode"] == mode | 0o700:
                os.chmod(path, mode)

    def _apply(self, result: Result, moves: dict, ready: dict, shelf: Path | None) -> None:
        """Make the changes: take away first, then folders, then files, then permissions."""

        def attempt(path, step, *args) -> bool:
            if path in result.left_alone:
                return False
            try:
                step(path, *args)
            except OSError as err:
                result.left_alone[path] = _words.problem(err)
                return False
            return True

        def shelved(now):
            return shelf / now["blob"] if shelf and now and "blob" in now else None

        self._data["halfway"] = True
        self._write()
        paths = sorted(ready)
        removed = set()

        def opening(path, mode):
            self._data.setdefault("opened", {})[path] = mode
            self._write()

        with Placer(self.folder, self._temp, opening) as placer:
            for path in reversed(paths):
                now, target = ready[path], moves[path][1]
                makes_way = now and (target is None or (now["k"] != target["k"] and "d" in (now["k"], target["k"])))
                if makes_way and attempt(path, placer.remove, now, shelved(now)):
                    removed.add(path)
            for path in paths:
                target = moves[path][1]
                if target and target["k"] == "d":
                    attempt(path, placer.folder)
            for path in paths:
                target, blob = moves[path][1:]
                if target and target["k"] != "d":
                    now = None if path in removed else ready[path]
                    attempt(path, placer.put, target, blob, now, shelved(now))
            for path in reversed(paths):
                target = moves[path][1]
                if target and target["k"] == "d":
                    attempt(path, placer.mode, target)
        result.done += [p for p in paths if p not in result.left_alone]
        self._data["halfway"] = False
        self._data.pop("opened", None)


_active: list[Run] = []


@atexit.register
def _at_exit() -> None:
    for run in _active.copy():
        try:
            run._end(failed=False)
        except PutbackError as err:
            _words.say(f"putback  {err}")


def _names(given, root: Path) -> frozenset[str]:
    """Names, or paths inside the folder, from what a person passes as skip or protect."""
    names = set()
    for one in [given] if isinstance(given, (str, os.PathLike)) else given:
        path = Path(one)
        if path.is_absolute():
            path = _files.true_path(path.parent) / path.name
            if root not in path.parents:
                raise PutbackError(f"{one} is not inside {root}, the folder that putback covers here.")
            one = path.relative_to(root)
        name = str(one).replace("\\", "/").strip("/").removeprefix("./")
        if name.startswith("../"):
            raise PutbackError(f"{one} is not inside {root}, the folder that putback covers here.")
        if name:
            names.add(name)
    return frozenset(names)


def _check_protected(names: frozenset[str], scan: Scan) -> list[str]:
    """Refuse what can't be protected. Returns the names that aren't there yet."""
    out = [*scan.skipped, *scan.unreadable]
    for name in sorted(names):
        if under(name, out) or any(p.rpartition("/")[2] == name for p in out):
            raise PutbackError(f"putback can't protect {name}: it can't be read, or it is in a folder that is left out.")
    if not names:
        return []
    there = {part for p in scan.entries for part in (p, p.rpartition("/")[2])}
    return sorted(names - there)


def _refuse_unsafe(root: Path, store: Path) -> None:
    if root.is_file():
        raise PutbackError(f"{root} is a file. Give the folder it is in.")
    if not root.is_dir():
        raise PutbackError(f"There is no folder {root}. Make it first, or give the folder your agent works in.")
    user = _files.true_path(Path.home())
    if root == user or root in user.parents:
        why = "it was opened in your home folder" if root == user else f"it was opened in {root}"
        raise Refused(f"{root} is too much to watch. Give the folder your agent works in, such as a project folder.", f"{why}, which is too much to copy", True)
    if store == root or store in root.parents or root in store.parents:
        text = f"putback keeps its copies in {store}, so it can't watch {root}. Set PUTBACK_HOME to a folder somewhere else."
        raise Refused(text, f"putback keeps its copies in {store}", True)


def _check_size(root: Path, files: list, blobs: Path, max_gb: float, everywhere: bool = False) -> None:
    total, where = sum(e["size"] for _, e in files), ""
    to_copy = sum(e["size"] for _, e in files if "blob" not in e)
    if total < 50_000_000:
        return
    biggest = max(files, key=lambda f: -f[1]["size"] if "cloud" in f[1] else f[1]["size"])[0]  # If all are in the cloud, the smallest.
    cloud = [f for f in files if "cloud" in f[1] and "blob" not in f[1]]
    if everywhere and (absent := sum(e["size"] for _, e in cloud)) >= 50_000_000:
        why = f"{_words.size(absent)} in {_words.folder(root)} is only in iCloud, and would have to be downloaded"
        raise Refused(f"{why}.", why)
    if _files.can_clone(root / biggest, blobs):  # Takes no space, but what is only in the cloud is downloaded first.
        files, where = cloud, " that is only in iCloud"
        total = to_copy = sum(e["size"] for _, e in cloud)
        if total < 50_000_000:
            return
    free = shutil.disk_usage(blobs).free
    if total <= max_gb * 1e9 and to_copy < free * 0.9:
        return
    sizes: dict[str, int] = {}
    for rel, e in files:
        sizes[rel.split("/")[0]] = sizes.get(rel.split("/")[0], 0) + e["size"]
    top = [f"{name} ({_words.size(n)})" for name, n in sorted(sizes.items(), key=lambda kv: -kv[1])[:3]]
    why = f"only {_words.size(free)} is free where the copies go" if total <= max_gb * 1e9 else f"the limit is {max_gb:g} GB"
    raise Refused(
        f"{root} holds {_words.size(total)}{where}, and {why}. The biggest parts are {_words.shown(', '.join(top))}. "
        f'Leave parts out with skip=["{top[0].rsplit(" (", 1)[0]}"], or raise max_gb.',
        f"{_words.folder(root)} holds {_words.size(total)}, and {why}",
    )


def _copy_steady(path: Path, blob: Path, seen: dict) -> dict:
    """Copy a file, again if it was changed while it was being copied. Returns what the copy is a copy of."""
    for _ in range(3):
        blob.unlink(missing_ok=True)
        _files.copy(path, blob)
        now = _files.entry(os.lstat(path), str(path))
        if now is None or now["k"] != "f":
            raise FileNotFoundError(path)
        if _files.same_stat(seen, now):
            break
        seen = now
    return seen


def _ask(run: Run) -> None:
    if not _usage._someone_is_there():
        if not run._quiet:
            _words.say("putback  can't ask whether to keep these changes, because nobody can type an answer here. So they stay, and you can still undo them.")
        return
    while True:
        try:
            answer = input("Keep these changes? [y] keep  [n] put everything back  [d] see the edits, or type a file to put back: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if answer.lower() in ("y", "yes", ""):
            return
        if answer.lower() in ("d", "diff"):
            _words.say(run.diff())
            continue
        try:
            _words.say(str(run.undo(*([] if answer.lower() in ("n", "no") else [answer]))))
        except PutbackError as err:
            _words.say(str(err))
            continue
        if run.undone:
            return


# Finding saved runs


def _key(folder: Path) -> str:
    """Ends the name of every run's place, so that the runs of one folder are found without reading all the others."""
    return hashlib.sha256(os.fsencode(folder)).hexdigest()[:10]


def _read(place: Path) -> Run:
    return next((live for live in _active if live._place == place), None) or Run(place, _load(place / "run.json"))


def _all(folder: Path | None = None) -> list[Run]:
    """Everything that is kept, newest first. Or only the runs on exactly this folder."""
    runs = []
    for place in (home() / "runs").glob(f"*-{_key(folder)}" if folder else "*"):
        with contextlib.suppress(OSError, ValueError):
            runs.append(_read(place))
    return sorted(runs, key=lambda r: r._data["started"], reverse=True)


def _done_on(folder: Path) -> list[Run]:
    return [r for r in _all(folder) if r._data["state"] != "nothing"]


def saved(folder=None) -> list[Run]:
    """Every saved run, newest first, or only those that have to do with this folder."""
    runs = _all()
    if folder is not None:
        _follow(_files.true_path(folder or "."), runs)
    runs = [r for r in runs if r._data["state"] != "nothing"]
    return _in_order(runs if folder is None else [r for r in runs if _is_about(r, folder)])


def _in_order(runs: list[Run]) -> list[Run]:
    """The newest first. But a run that went on around others, such as a prompt in which a script made its own, comes before them:
    it ended last, and to undo it is to undo theirs too."""
    ordered: list[Run] = []
    for run in runs:
        at, i = len(ordered), len(ordered)
        while i and ordered[i - 1]._data["started"] <= run._data.get("ended", 0):
            i -= 1
            at = i if run._is_around(ordered[i]) else at
        ordered.insert(at, run)
    return ordered


def _follow(here: Path, runs: list[Run]) -> None:
    """When this folder, or one around it, had another name before, its runs come along."""
    places = {_files.number(p): p for p in (here, *here.parents)}
    by_folder: dict[Path, list[Run]] = {}
    for run in runs:
        if not run._active and not (run.running and run._at_work()):
            by_folder.setdefault(run.folder, []).append(run)
    for old, theirs in by_folder.items():
        now = _files.number(old)
        moved = [r for r in theirs if (seen := r._data.get("seen")) and seen["ino"] != now and _files.is_marked(places.get(seen["ino"], old), seen)]
        if moved:
            new = places[moved[0]._data["seen"]["ino"]]
            for run in moved if now else theirs:  # There can be another folder with the old name now, which has runs too.
                with contextlib.suppress(OSError, PutbackError):
                    run._move_to(new)


def _is_about(run: Run, folder) -> bool:
    """Whether a run was on this folder, on a folder above it, or, when no folder is named, started from here."""
    here = _files.true_path(folder or ".")
    return run.folder == here or run.folder in here.parents or (not folder and Path(run._data["started_in"]) == here)


def find(folder=None, name: str | None = None) -> Run | None:
    """The last run that has to do with this folder. Or the run with this id."""
    runs = saved(folder or "")  # Also when there is a name: this notices that the folder was moved.
    if name:
        return _by_name(name, folder)
    chat = next((os.environ[name] for name in _CHATS if os.environ.get(name)), None)
    if chat:  # An agent runs this command. "The last run" is its own then, and not that of another chat in this folder.
        runs.sort(key=lambda r: r._data["session"] not in ("", chat))
    for run in runs:
        if not _is_idle(run):
            return run
    return runs[0] if runs else None


def _by_name(name: str, folder) -> Run | None:
    run = next((r for r in saved() if r.id.startswith(name)), None)
    if run is None or not folder or _is_about(run, folder):
        return run
    if _files.number(run.folder) is not None:
        raise PutbackError(f"Run {run.id} was on {run.folder}, and that folder is still there.")
    old, new = run.folder, _files.true_path(folder)
    if not new.is_dir():
        raise PutbackError(f"There is no folder {new}.")
    for other in _all():
        if other.folder == old and not other._active:
            other._move_to(new)
    return next(r for r in _all(new) if r.id == run.id)


def _is_idle(run: Run) -> bool:
    """While an agent is at work and has changed nothing yet, "the last run" is the one before."""
    try:
        return run.running and not run._active and not run._raw()
    except (OSError, ValueError):
        return True  # Its copy is damaged, so it is of no use to anybody.


def _no_run(folder, name: str | None) -> PutbackError:
    if name:
        return PutbackError(f"There is no saved run {name}. To see them: {_words.command('list')}")
    from . import _hook  # Which needs this module.

    where = _files.true_path(folder or ".")
    at_home = where == _files.true_path(Path.home())
    ready = "" if at_home else _hook.ready(where)
    said = ready or f"There is no undo point for {'your home folder itself' if at_home else _words.folder(where) + ' yet'}."
    # Most likely the person is in the wrong folder: a new terminal starts in the home folder.
    others = [r.folder for r in _all() if r._data["state"] != "nothing" and r.folder != where and r.folder.is_dir()]
    lines = []
    if others:
        near = next((f for f in others if where in f.parents), others[0])
        if not _words.CHAT:  # A chat stays in the folder where it was opened.
            lines.append((f"There is one for {_words.folder(near)}", f"cd {_words.typed(near)}"))
        if len(set(others)) > 1:
            lines.append(("For every folder", _words.command("list --all")))
    if not ready and not at_home:
        lines += _hook.ways()
    elif at_home and not others:
        said += " Go to the folder of a project first."
    wide = max((len(what) for what, _ in lines), default=0) + 1
    return PutbackError("\n".join([said, *[""] * bool(lines), *(f"{what + ':':<{wide}}  {how}" for what, how in lines)]))


def undo(*paths: str, folder=None, force: bool = False, name: str | None = None, to: str | None = None) -> Result:
    """Undo one run. Or, with to, that run and every one after it, the newest first."""
    with _found(folder, to or name) as first:
        return _undo_to(first, paths, force) if to else first.undo(*paths, force=force)


@contextlib.contextmanager
def _found(folder, name: str | None):
    """The run that a person means, with nobody else at work on its folder."""
    run = find(folder, name)
    while run:
        with alone(run.folder):
            before, run = run, find(folder, name)
            if run and run.folder == before.folder:
                yield run
                return
    raise _no_run(folder, name)


def _undo_to(first: Run, paths, force: bool) -> Result:
    span = [r for r in _done_on(first.folder) if r._data["started"] >= first._data["started"] and not _is_idle(r)]
    runs = [r for r in span if not r.undone]
    for run in [] if force else runs:
        run._check_sure()
    total, stamp, batch = Result("undo", _words.folder(first.folder)), time.time_ns(), _Batch(runs, span)
    for run in runs:
        hit = [p for p in paths if run._has(p)]
        if paths and not hit:
            continue
        result = run._step_back(hit, force, stamp, batch)
        total.done += [p for p in result.done if p not in total.done]
        total.removed = [p for p in total.removed if p not in result.done] + result.removed
        total.left_alone |= result.left_alone
        total.about = f"{len(runs)} runs" if len(runs) > 1 else result.about
    if not total.done and not total.left_alone:
        total.note = "Nothing to do: it was already put back."
    return _counted(total, paths, forced=force, several_runs=len(runs) > 1)


def redo(*paths: str, folder=None, name: str | None = None) -> Result:
    """Reverse the last undo, also when it went back several runs."""
    with _found(folder, name) as first:
        return _redo_last(first, paths, name)


def _redo_last(first: Run, paths, name: str | None) -> Result:
    runs = [r for r in _done_on(first.folder) if r._data["undone"] and r._data.get("undone_at")]
    last = max((r._data["undone_at"] for r in runs), default=0)
    runs = [r for r in runs if r._data["undone_at"] == last and (not paths or any(r._has(p) for p in paths))]
    if name or len(runs) < 2:
        return (first if name or not runs else runs[0]).redo(*paths)
    total = Result("redo", _words.folder(first.folder))
    total.about = f"{len(runs)} runs"
    for run in reversed(runs):  # The oldest first, the way they happened.
        result = run._bring_back([p for p in paths if run._has(p)])
        total.done += [p for p in result.done if p not in total.done]
        total.left_alone |= result.left_alone
    return _counted(total, paths)


def _counted(result: Result, paths, **more: bool) -> Result:
    """Add an undo or a redo to the usage counts, for a person who turned those on."""
    if result.done or result.left_alone:
        _usage.count({result.verb: 1, "some_files": bool(paths), "left_alone": bool(result.left_alone), **more})
    return result


def _go_further(run: Run) -> str:
    """How to undo the run before this one, for a person who wants to go back more than one step."""
    older = [r for r in _done_on(run.folder) if r._data["started"] < run._data["started"] and not r.undone and not r.running and r._data["changes"]]
    return f" To undo the one before it, {_words.about(older[0])}: {_words.command(f'undo --run {older[0].id}')}" if older else ""


def _changed_in(run: Run, given: str) -> str:
    """Which other run changed this file, when the one that was asked about didn't."""
    for other in _done_on(run.folder):
        if other._place != run._place and not other.running and other._has(given, still=True):
            return f"\nIt changed in {_words.about(other)}: {_words.command(f'undo {_words.quoted(given)} --run {other.id}')}"
    return ""


def _near(given: str, paths: list[str]) -> str:
    """The changed file that was probably meant: written a little differently, or without all of its name."""
    asked = _last(given)
    names = {path: _last(path) for path in paths}
    near = [path for path, name in names.items() if name == asked] or [path for path, name in names.items() if len(asked) > 2 and asked in name]
    if not near:
        close = difflib.get_close_matches(asked, names.values(), n=1, cutoff=0.75)
        near = [path for path, name in names.items() if name in close]
    return f"\nDid you mean {_words.shown(near[0])}?" if len(near) == 1 else ""


def _last(path: str) -> str:
    return re.split(r"[/\\]", str(path).rstrip("/\\"))[-1].casefold()


def _prune(folder: Path) -> None:
    """Delete the runs of this folder that nobody is likely to need any more, the oldest ones first."""
    now, held = time.time_ns(), 0
    for i, run in enumerate(r for r in _done_on(folder) if not r._active):
        data = run._data
        held += sum(old["size"] for old, _ in data["changes"].values() if old and "blob" in old)
        age = now - data.get("ended", data["started"])
        if i < KEEP_RUNS or (run.running and age < _SPARE_DAYS * _DAY):
            continue
        if not run.running and age < KEEP_DAYS * _DAY and i < KEEP_MOST and held <= KEEP_BYTES:
            continue
        if any(gone and "blob" in gone for gone in data["undone"].values()) and now - data.get("undone_at", data["started"]) < _SHELF_DAYS * _DAY:
            continue
        _delete(run._place)
    _sweep()


def _sweep() -> None:
    """Once a day, for every folder: delete the copies that no next prompt came back for, and starts that were killed."""
    stamp = home() / "swept"
    with contextlib.suppress(FileNotFoundError):
        if time.time_ns() - stamp.stat().st_mtime_ns < _DAY:
            return
    stamp.touch()
    old, forgotten = (time.time_ns() - days * _DAY for days in (_SPARE_DAYS, _EVERYWHERE_DAYS))
    runs = _all()
    for run in runs:
        if run.running or run._data["started"] > old:
            continue
        if run._data["state"] == "nothing" or (run._data.get("everywhere") and max(run._data["started"], run._data.get("undone_at") or 0) < forgotten):
            _delete(run._place)
        elif (run._place / "before").exists():
            run._drop_spare()
    known = {run._place for run in runs}
    for place in (home() / "runs").glob("*"):  # A start that was killed before it was done.
        with contextlib.suppress(OSError):
            if place not in known and not (place / "run.json").exists() and place.stat().st_mtime_ns < old:
                _delete(place)
    for told in (home() / "refused").glob("*"):
        with contextlib.suppress(OSError):
            if told.stat().st_mtime_ns < old:
                told.unlink()


def _take_spare(root: Path, blobs: Path) -> dict:
    """The copy of the folder that the last prompt left behind, moved to blobs. Returns the files in it that can still be trusted."""
    had: dict = {}
    for run in _all(root):
        spare = run._place / "before"
        if run.running or not spare.exists():
            continue
        if not had and (run._place / "before.json").exists():
            with contextlib.suppress(OSError, ValueError):
                entries = _load(run._place / "before.json")
                (run._place / "before.json").unlink()
                os.rename(spare, blobs)
                there = {f"{d.name}/{b.name}" for d in blobs.iterdir() for b in d.iterdir()}
                settled = run._data["started"] - _SETTLED
                had = {p: e for p, e in entries.items() if e.get("blob") in there and max(e["mtime"], e["ctime"]) < settled}
                for name in there - {e["blob"] for e in had.values()}:
                    (blobs / name).unlink()
        if run._data["state"] == "nothing" and not run._data.get("both"):
            _delete(run._place)
        else:
            run._drop_spare()
    return had


def _delete(place: Path) -> None:
    if place.parent == home() / "runs":
        shutil.rmtree(place, ignore_errors=True)
