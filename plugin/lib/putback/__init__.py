"""Let an AI agent work on your files, see what it changed, and take it all back.

import putback

with putback.start("my_folder"):
    run_my_agent()

putback.undo()
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from . import _run, _usage
from ._run import Change, PutbackError, Result, Run

__all__ = ["Change", "PutbackError", "Result", "Run", "last", "redo", "runs", "start", "undo"]
__version__ = "0.1.0"


def start(
    folder: str | Path = ".",
    *,
    skip: str | Iterable[str] = (),
    protect: str | Iterable[str] = (),
    ask: bool = False,
    undo_on_error: bool = False,
    max_gb: float = 2.0,
    quiet: bool = False,
) -> Run:
    """Keep a safe copy of a folder, then let the agent work. Ends with the `with` block, or with the program.

    folder: where the agent works. Everything in it is covered, except folders that tools rebuild, such as node_modules and .venv.
    skip: more folders or files to leave out, by name or by path inside the folder.
    protect: files or folders the agent has to leave alone. If it changes one anyway, it is put back at the end.
    ask: at the end, show the changes and ask whether to keep them. Only asks when a person is at the terminal.
    undo_on_error: if the `with` block fails, put everything back.
    max_gb: stop with an error, before the agent starts, if the copy would need more disk space than this.
    quiet: don't print what changed at the end.
    """
    _usage.send_if_due()
    run = _run.Run.begin(folder, skip, max_gb, ask, undo_on_error, quiet, protect)
    _usage.count({"runs": 1})
    return run


def last(folder: str | Path | None = None) -> Run | None:
    """The last recorded run on this folder, or None. It has .changes, .report(), .diff(), .undo() and .redo()."""
    return _run.find(folder)


def runs(folder: str | Path | None = None) -> list[Run]:
    """Every saved run on this folder, the last one first."""
    return _run.saved(folder or "")


def undo(*paths: str, folder: str | Path | None = None, force: bool = False, to: str | None = None) -> Result:
    """Undo the last run, or only the given files. Leaves alone what you changed after it, unless force=True.

    to: the id of an earlier run, to undo that one and everything after it.
    """
    return _run.undo(*paths, folder=folder, force=force, to=to)


def redo(*paths: str, folder: str | Path | None = None) -> Result:
    """Bring back what the last undo took away."""
    return _run.redo(*paths, folder=folder)
