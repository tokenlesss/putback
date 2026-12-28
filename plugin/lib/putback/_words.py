"""Say what happened in plain words."""

from __future__ import annotations

import difflib
import errno
import io
import os
import re
import shlex
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

from . import _files

if TYPE_CHECKING:
    from ._run import Change, Result, Run

_ORDER = ("deleted", "emptied", "changed", "moved", "new", "mode")
_LABEL = {"mode": "access"}
_BIG = 2_000_000
_UNSEEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]")


def say(text: str) -> None:
    """Print to stderr, also when the terminal can't show every letter."""
    out = sys.stderr
    if out is None:
        return
    code = getattr(out, "encoding", None) or "utf-8"
    text = plain(text) if out.isatty() else text
    print(text.encode(code, "backslashreplace").decode(code), file=out, flush=True)


def size(n: float) -> str:
    if n < 1000:
        return f"{n:.0f} byte{'' if n == 1 else 's'}"
    for unit in ("KB", "MB", "GB"):
        n /= 1000
        if n < 1000 or unit == "GB":
            return f"{n:.1f} {unit}".replace(".0 ", " ")
    return ""


def count(n: int, what: str = "file") -> str:
    return f"{n:,} {what}{'' if n == 1 else 's'}"


def shown(name: str) -> str:
    """A name can hold a new line, codes that a terminal obeys, or signs that turn the text around it. Those are written out."""
    return _UNSEEN.sub(_written_out, name)


def plain(text: str) -> str:
    """The same for a whole text, which can have lines and tabs."""
    return _UNSEEN.sub(lambda sign: sign.group() if sign.group() in "\n\t" or text.startswith("\r\n", sign.start()) else _written_out(sign), text)


def _written_out(sign: re.Match) -> str:
    return sign.group().encode("unicode_escape").decode()


def names(paths, limit: int = 5) -> str:
    paths = list(dict.fromkeys(shown(p) or "the folder itself" for p in paths))
    return ", ".join(paths[:limit]) + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def folder(path) -> str:
    return f"{shown(path.name or str(path))}/"


CHAT = ""  # As a plugin, putback is only there in the chat. Its commands start with this then.


def command(rest: str) -> str:
    """How to call putback, in a way that works when a person copies it."""
    if CHAT:
        return CHAT + (rest or "show")
    return f"{_program()} {rest}".strip()


def _program() -> str:
    if shutil.which("putback"):
        return "putback"
    # It is in an environment that isn't switched on, for example. The bare name doesn't work then, and a Mac has no "python".
    import sysconfig

    name = "putback.exe" if os.name == "nt" else "putback"
    schemes = (None, sysconfig.get_preferred_scheme("user")) if sys.version_info >= (3, 10) else (None,)
    for scheme in schemes:
        script = Path(sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts"), name)
        if script.is_file():
            short = Path.home() / ".local/bin" / name  # Where uv and pipx put a link to it.
            if way := _callable(short if short.exists() and short.samefile(script) else script):
                return way
    return f"{(sys.executable and _callable(Path(sys.executable))) or 'python'} -m putback"


def _callable(program: Path) -> str:
    """Windows has no way to start a program with a space in its path that works in both of its shells."""
    way = typed(program)
    return "" if os.name == "nt" and (way == "FILE" or way.startswith('"')) else way


def typed(path: Path) -> str:
    """The whole path of something, as part of a command, and short if it is in the person's own folder."""
    home, way = Path.home(), quoted(str(path))
    if os.name != "nt" and way == str(path) and home in path.parents:
        return f"~/{path.relative_to(home)}"
    return way


def quoted(path: str, windows: bool = os.name == "nt") -> str:
    """A path as part of a command that a person or an agent will copy. Whatever a file is called, that must not run anything else."""
    path = f"./{path}" if path.startswith("-") else path
    if windows:  # The two shells there have no way in common to write these.
        if re.search(r'[$`%"\u201c-\u201e]', path) or _UNSEEN.search(path):
            return "FILE"
        return path if re.fullmatch(r"[\w+=:./\\-]+", path) else f'"{path}"'
    if _UNSEEN.search(path):
        path = path.replace("\\", r"\\").replace("'", r"\'")
        return "$'" + _UNSEEN.sub(lambda sign: "".join(f"\\x{byte:02x}" for byte in os.fsencode(sign.group())), path) + "'"
    if re.fullmatch(r"[\w@%+:,./-]+", path):
        return path
    return shlex.quote(path) if re.search(r'["$`\\!]', path) else f'"{path}"'


def which(run: Run) -> str:
    """The prompt that a run was for. Nothing for a run without one."""
    label = shown(run._data.get("label") or "")
    return f"run {run.id}: {label}" if label else ""


def about(run: Run) -> str:
    """A run, so that a person knows which one is meant."""
    when = time.localtime(run._data["started"] / 1e9)
    day = "" if time.strftime("%Y%m%d", when) == time.strftime("%Y%m%d") else time.strftime("%b %d ", when)
    label = shown(run._data.get("label") or "")
    label = f', "{label}"' if label else ""
    return f"run {run.id} ({day}{time.strftime('%H:%M', when)}{label})"


def whose(labels) -> str:
    """Why a change is left alone that can be the work of another chat."""
    known = [f'"{shown(label)}"' for label in labels if label]
    return "may be another chat's work, " + (known[0] if known else "at the same time")


def problem(err: OSError) -> str:
    if err.errno in (errno.ENOTEMPTY, errno.EEXIST) or getattr(err, "winerror", None) == 145:
        return "it has other files in it now"
    if isinstance(err, PermissionError):
        return "not allowed to change it, or another program has it open"
    if isinstance(err, NotADirectoryError):
        return str(err)
    return (err.strerror or str(err)).lower()


def git_folder(path: str) -> str | None:
    """The .git/ folder a path is in, if it is in one."""
    parts = path.split("/")
    return "/".join(parts[: parts.index(".git") + 1]) + "/" if ".git" in parts else None


def changes(raw: dict) -> list[Change]:
    """One Change for each file or link, and for a folder only when that is all there is to say."""
    from ._run import Change

    found, gone, new = [], {}, {}
    parents = {p.rpartition("/")[0] for p in raw}
    for path, (old, now) in raw.items():
        if (old or now)["k"] == "d" and (now or old)["k"] == "d":
            if old and now:
                found.append(Change("mode", path))
            elif path not in parents:
                found.append(Change("new" if now else "deleted", path))
        elif old is None or now is None:
            (new if now else gone)[path] = now or old
        elif old["k"] != now["k"] or old.get("to") != now.get("to") or old.get("sha") != now.get("sha"):
            emptied = now["k"] == old["k"] == "f" and now["size"] == 0
            found.append(Change("emptied" if emptied else "changed", path))
        else:
            found.append(Change("mode", path))
    by_sha: dict[str, list[str]] = {}
    for path, e in gone.items():
        if e["k"] == "f" and e["size"] and not git_folder(path):
            by_sha.setdefault(e["sha"], []).append(path)
    for path, e in new.items():
        options = None if git_folder(path) else by_sha.get(e.get("sha"))
        if options:
            name = path.rpartition("/")[2]
            old_path = next((p for p in options if p.rpartition("/")[2] == name), options[0])
            options.remove(old_path)
            del gone[old_path]
            found.append(Change("moved", path, old_path))
        else:
            found.append(Change("new", path))
    found += [Change("deleted", path) for path in gone]
    return sorted(found, key=lambda c: (_ORDER.index(c.kind), c.path))


def report(run: Run, raw: dict, everything: bool = False) -> str:
    where = folder(run.folder)
    items = changes(raw)
    undone = run._data["undone"].keys()
    total = count(len({git_folder(c.path) or c.path for c in items}), "change")
    if run.running:
        head = f"putback  run {run.id} on {where} hasn't ended. It is still going, or it was cut off."
        if items:
            head += f" {total} so far:"
    elif not items:
        head = f"putback  nothing changed in {where}"
    else:
        head = f"putback  {total} in {where}  ({which(run) or f'run {run.id}'})"
    rows = [(_LABEL.get(c.kind, c.kind), _place(c, raw), _detail(run, c, raw), {c.path, c.old_path or c.path} <= undone) for c in items] if everything else []
    if not everything:
        rows = _grouped(run, items, raw, undone)
    limit = len(rows) if everything else 30
    wide = min(max((len(r[1]) for r in rows[:limit]), default=0), 44)
    lines, gone = [head], "  (taken away)"
    if rows:
        lines.append("")
    for kind, path, detail, back in rows[:limit]:
        lines.append(f"  {kind:<8}  {path:<{wide}}  {detail}{(gone if kind == 'new' else '  (put back)') if back and not run.undone else ''}".rstrip())
    if len(rows) > limit:
        lines.append(f"  and {len(rows) - limit} more: {command('show --all')}")
    lines += _notes(run)
    if items:
        lines += ["", *_hints(run, items)]
    return "\n".join(lines)


def _place(c: Change, raw: dict) -> str:
    old, new = raw[c.path]
    path = shown(c.path) + ("/" if (new or old)["k"] == "d" else "")
    return f"{shown(c.old_path)} -> {path}" if c.old_path else path


def _grouped(run: Run, items: list[Change], raw: dict, undone) -> list[tuple]:
    """The same changes with whole new or deleted folders, big moves and Git's own files as one row each."""
    whole = {"new": set(), "deleted": set()}
    for path, (old, new) in raw.items():
        if (old is None or old["k"] != "d") and new and new["k"] == "d":
            whole["new"].add(path)
        elif old and old["k"] == "d" and (new is None or new["k"] != "d"):
            whole["deleted"].add(path)
    groups: dict[tuple, list[Change]] = {}
    for c in items:
        parts = c.path.split("/")
        key = (c.kind, c.path)
        if git_folder(c.path):
            key = ("git", git_folder(c.path)[:-1])
        elif c.kind in whole:
            tops = ("/".join(parts[:i]) for i in range(1, len(parts)))
            key = (c.kind, next((t for t in tops if t in whole[c.kind]), c.path))
        elif c.kind == "moved":
            key = ("moved", c.old_path.rpartition("/")[0], c.path.rpartition("/")[0])
        groups.setdefault(key, []).append(c)
    rows = []
    for key, group in groups.items():
        back = {p for c in group for p in (c.path, c.old_path or c.path)} <= undone
        if key[0] == "git":
            kind = "new" if key[1] in whole["new"] else "deleted" if key[1] in whole["deleted"] else "changed"
            rows.append((kind, shown(key[1]) + "/", f"Git's own records, {count(len(group))}", back))
        elif len(group) == 1 or (key[0] == "moved" and len(group) < 4):
            for c in group:
                rows.append((_LABEL.get(c.kind, c.kind), _place(c, raw), _detail(run, c, raw), {c.path, c.old_path or c.path} <= undone))
        elif key[0] == "moved":
            rows.append(("moved", f"{shown(key[1]) or '.'}/ -> {shown(key[2]) or '.'}/", count(len(group)), back))
        else:
            side = 0 if key[0] == "deleted" else 1
            total = sum(raw[c.path][side].get("size", 0) for c in group)
            rows.append((key[0], shown(key[1]) + "/", f"{count(len(group))}, {size(total)}", back))
    order = {_LABEL.get(k, k): i for i, k in enumerate(_ORDER)}
    return sorted(rows, key=lambda r: (order[r[0]], r[1]))


def _notes(run: Run) -> list[str]:
    lines = []
    raw, back = run._data["changes"], run._data["undone"].keys()
    guarded = [c.old_path or c.path for c in changes(raw) if run._is_protected(c.path) or run._is_protected(c.old_path or c.path)]
    put_back = [p for p in guarded if p in back]
    if run._data.get("late"):
        what = "The agent went on after this prompt had ended" if run._data.get("went_on") else "This run was cut off"
        lines.append(f"  {what}, so edits of your own from just after it may be in here too.")
        if put_back != guarded:
            lines.append(f"  Protected, but not put back, since that edit may be yours: {names(p for p in guarded if p not in back)}")
    elif put_back:
        kept, made = back_or_gone(run, put_back)
        lines += [f"  Put back, because it is protected: {names(kept)}"] if kept else []
        lines += [f"  Taken away, because it is protected: {names(made)}"] if made else []
    there = [p for p in guarded if p not in back and p not in run._data.get("stuck", {})]
    if there and not run._data.get("late"):
        lines.append(f"  Protected, but the agent's version is there now: {names(there)}")
    for path, why in run._data.get("stuck", {}).items():
        lines.append(f"  Protected, but it couldn't be put back: {shown(path)} ({why})")
    shared = {p: list(by.values()) for p, by in run._data.get("shared", {}).items() if p not in back}
    if shared:
        lines.append(f"  Another chat was at work here too, so this may be its work: {names(dict.fromkeys(git_folder(p) or p for p in shared))}")
    left_out = [p.rpartition("/")[2] + "/" if p.rpartition("/")[2] in _files.REBUILT else p for p in run._data["skipped"]]
    if left_out:
        lines.append(f"  Not covered: {names(left_out)}")
    if run._data["unreadable"]:
        lines.append(f"  Couldn't read, so not covered: {names(run._data['unreadable'])}")
    if run._data.get("lost"):
        lines.append(f"  Gone now, and there is no copy to put back: {names(run._data['lost'])}")
    return ["", *lines] if lines else []


def back_or_gone(run: Run, paths: list[str]) -> tuple[list[str], list[str]]:
    """The ones that undo put back, and the ones that it took away, because the agent had made them."""
    made = [p for p in paths if run._data["changes"][p][0] is None]
    return [p for p in paths if p not in made], made


def _hints(run: Run, items: list[Change]) -> list[str]:
    from ._run import find

    here = find()
    this = "" if here is not None and here.id == run.id else f" --run {run.id}"
    if run.running:
        return [f"To put everything back:  {command('undo --force' + this)}"]
    mine = [p for p in run._data["undone"] if not run._is_protected(p)]
    if run.undone and not mine:
        one = items[0].old_path or items[0].path
        return [f"To bring back the agent's version:  {command(f'redo {quoted(one)}{this}')}"]
    if run.undone:
        return [f"This run is undone. To bring its changes back:  {command('redo' + this)}"]
    undone = run._data["undone"]
    example = next((c.path for c in items if c.path not in undone and not git_folder(c.path)), items[0].path)
    example = quoted(example)
    force = " --force" if run._data.get("late") or run._data.get("shared", {}).keys() - undone.keys() else ""
    lines = [f"Put it all back:   {command('undo' + this + force)}"]
    if len(items) > 1:
        lines.append(f"Only one of them:  {command(f'undo {example}{this}{force}')}")
    if mine:
        lines.append(f"Bring back again:  {command('redo' + this)}")
    return [*lines, f"See the edits:     {command('diff' + this)}"]


def _contents(run: Run, path: str, raw: dict) -> tuple[bytes | None, bytes | None]:
    """A file's text before and after the run. None for what is missing, too big, or has been changed again since."""
    old, new = raw[path]
    before = after = None
    try:
        if old and old["k"] == "f" and old["size"] <= _BIG:
            before = run._blob(old).read_bytes()
        if new and new["k"] == "f" and new["size"] <= _BIG:
            kept = run._data["undone"].get(path)
            source = run._place / "after" / kept["blob"] if kept and "blob" in kept else run.folder / path
            if _files.digest(source, path) == new["sha"]:
                after = source.read_bytes()
    except OSError:
        pass
    return before, after


def _is_there(run: Run, path: str, new: dict) -> bool:
    return path in run._data["undone"] or _files.matches(run.folder, path, _files.look(run.folder, path), new)


def _text(data: bytes | None) -> list[str] | None:
    if data is None or b"\0" in data:
        return None
    try:
        return io.StringIO(data.decode("utf-8"), newline="\n").readlines()  # splitlines() also splits at signs that don't end a line.
    except UnicodeDecodeError:
        return None


def _detail(run: Run, c: Change, raw: dict) -> str:
    old, new = raw[c.path]
    if c.kind == "moved":
        return ""
    if c.kind == "mode":
        return f"permissions {old['mode']:o} -> {new['mode']:o}"
    one = new or old
    if old and new and old["k"] != new["k"]:
        kinds = {"f": "a file", "d": "a folder", "l": "a link"}
        return f"was {kinds[old['k']]}, now {kinds[new['k']]}"
    if one["k"] == "d":
        return "empty folder"
    if one["k"] == "l":
        return f"link to {shown(one['to'])}"
    before, after = (_text(data) for data in _contents(run, c.path, raw))
    if c.kind == "emptied":
        return f"had {count(len(before), 'line') if before is not None else size(old['size'])}, now empty"
    if c.kind == "changed":
        if before is None or after is None:
            again = "" if _is_there(run, c.path, new) else ", and changed again since"
            return f"{size(old['size'])} -> {size(new['size'])}{again}"
        a, b = Counter(before), Counter(after)
        plus, minus = sum((b - a).values()), sum((a - b).values())
        return f"+{plus:,} -{minus:,} lines" if plus or minus else "same lines in another order"
    lines = before if c.kind == "deleted" else after
    return size(one["size"]) if lines is None else count(len(lines), "line")


def diff(run: Run, raw: dict, paths) -> str:
    parts = []
    git = False
    moved = {p: c for c in changes(raw) if c.kind == "moved" for p in (c.path, c.old_path)}
    for path in paths:
        old, new = raw[path]
        if git_folder(path):
            git = True
            continue
        if path in moved:
            if path == moved[path].path:
                parts.append(f"{shown(moved[path].old_path)} moved to {shown(path)}\n")
            continue
        if "f" not in ((old or {}).get("k"), (new or {}).get("k")) or (old and new and old.get("sha") == new.get("sha")):
            continue
        contents = _contents(run, path, raw)
        before, after = (_text(data) if data is not None else ([] if side is None or side["k"] != "f" else None) for data, side in zip(contents, (old, new)))
        if before is None or after is None:
            parts.append(f"{shown(path)}: not shown (not text, very big, or changed again since)\n")
            continue
        lines = difflib.unified_diff(before, after, f"before/{shown(path)}" if old else "nothing", f"after/{shown(path)}" if new else "nothing")
        parts.append("".join(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n" for line in lines))
    if git:
        parts.append("Git's own records also changed. They aren't text, so they aren't shown.\n")
    return "\n".join(p for p in parts if p).rstrip("\n") or "No text changed."


def result(r: Result) -> str:
    lines = []
    if r.note:
        lines.append(f"putback  {r.note}")
    elif r.done:
        back = [p for p in r.done if p not in r.removed]
        did = [f"put back {names(back)}"] if back else []
        did += [f"took away {names(r.removed)}"] if r.removed else []
        lines.append(
            f"putback  {' and '.join(did) if r.verb == 'undo' else f'redid the changes to {names(r.done)}'} in {r.folder}{f'  ({r.about})' if r.about else ''}"
        )
    else:
        lines.append("putback  put nothing back." if r.verb == "undo" else "putback  redid nothing.")
    if r.left_alone:
        lines += ["", "Left alone:"]
        left = [(shown(path), why) for path, why in r.left_alone.items()]
        width = min(max(len(path) for path, _ in left), 44)
        lines += [f"  {path:<{width}}  {why}" for path, why in left[:20]]
        if len(left) > 20:
            lines.append(f"  and {len(left) - 20} more")
        if r.verb == "undo" and any(why.startswith("changed after") for why in r.left_alone.values()):
            lines.append(f"To put those back too, losing the later edits:  {command('undo --force')}")
        elif r.verb == "undo" and any(why.startswith("may be") for why in r.left_alone.values()):
            one = quoted(next(path for path, why in r.left_alone.items() if why.startswith("may be")))
            lines.append(f"To put one of them back anyway:  {command(f'undo {one} --force')}")
    if r.done and not r.note and r.verb == "undo":
        lines += ["", f"Changed your mind?  {command('redo')}"]
    return "\n".join(lines)
