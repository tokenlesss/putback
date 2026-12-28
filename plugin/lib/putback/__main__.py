"""The putback command."""

from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import shutil
import signal
import subprocess
import sys
import time

from . import PutbackError, __version__, _hook, _run, _usage, _words, start

HELP = """\
putback run -- COMMAND   let any agent or command work here, then show what it changed
putback                  show what the last run changed
putback undo             put everything back
putback undo FILE        put one file or folder back
putback redo             bring back what undo took away
putback diff [FILE]      show the edits line by line
putback list [FILE]      show the saved runs of this folder, or those that changed a file
putback undo --to ID     go back to how it was before that run
putback setup            an undo point for every prompt in your coding agent (claude, codex, copilot, gemini or opencode)
putback setup --everywhere   the same, for all your projects at once
putback forget           delete the saved copies for this folder
putback usage            see or change whether putback counts which features you use (off unless you turn it on)
putback COMMAND --help   what else a command can do
"""


_NEWEST = 20


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        """Only what is wrong. Python's own way would print the whole help before it."""
        more = _words.command(f"{self.prog.removeprefix('putback').strip()} --help".strip())
        self.exit(2, f"putback  can't do that: {message}\nTo see how it works: {more}\n")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = _Parser(prog="putback", usage=HELP, add_help=True)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", prog="putback", help=argparse.SUPPRESS)  # They are all in HELP.
    which = argparse.ArgumentParser(add_help=False)
    which.add_argument("--run", metavar="ID", help="a run from `putback list`, instead of the last one")
    which.add_argument("--folder", help="the folder of that run (default: this one). Or where it is now, if you moved it")
    show = commands.add_parser("show", parents=[which], help="show what a run changed")
    show.add_argument("--all", action="store_true", help="list every file")
    undo = commands.add_parser("undo", parents=[which], help="put files back")
    undo.add_argument("paths", nargs="*")
    undo.add_argument("--to", metavar="ID", help="undo that run and every run after it")
    undo.add_argument("--force", action="store_true", help="also put back files that were changed after the run")
    redo = commands.add_parser("redo", parents=[which], help="bring back what undo took away")
    redo.add_argument("paths", nargs="*")
    diff = commands.add_parser("diff", parents=[which], help="show the edits")
    diff.add_argument("paths", nargs="*")
    listing = commands.add_parser("list", help="show the saved runs")
    listing.add_argument("file", nargs="?", help="only the runs that changed this file or folder")
    listing.add_argument("--all", action="store_true", help="of every folder, not only this one")
    listing.add_argument("--older", action="store_true", help=f"all of them, not only the newest {_NEWEST}")
    forget = commands.add_parser("forget", help="delete saved copies")
    forget.add_argument("--all", action="store_true", help="for every folder, not only this one")
    usage = commands.add_parser("usage", help="usage counts, off unless you turn them on")
    usage.add_argument("state", nargs="*", metavar="on|off")
    cover = argparse.ArgumentParser(add_help=False)
    cover.add_argument("--skip", action="append", default=[], metavar="NAME", help="a folder or file to leave out")
    cover.add_argument("--protect", action="append", default=[], metavar="NAME", help="a file or folder to always put back at the end")
    cover.add_argument("--max-gb", type=float, help="the most disk space the copy may need (default: 2)")
    where = argparse.ArgumentParser(add_help=False)
    where.add_argument("--folder", default=".", help="the folder to cover (default: this one)")
    setup = commands.add_parser("setup", parents=[cover, where], help="make an undo point for every prompt you give a coding agent")
    setup.add_argument("agent", nargs="?", help=f"{', '.join(_hook.AGENTS)} (default: the one on this computer)")
    setup.add_argument("--everywhere", action="store_true", help="in all your projects, not only in this folder")
    setup.add_argument("--remove", action="store_true", help="stop doing that")
    hook = commands.add_parser("hook", parents=[cover])  # What the agent calls. It reads the event from stdin.
    hook.add_argument("--everywhere", action="store_true")
    hook.add_argument("--plugin", action="store_true")
    run = commands.add_parser("run", parents=[cover, where], help="run a command and record what it changes")
    run.add_argument("--ask", action="store_true", help="ask at the end whether to keep the changes")
    run.add_argument("--undo-on-error", action="store_true", help="put everything back if the command fails")
    run.add_argument("cmd", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    if argv[:1] == ["help"]:
        argv = ["--help"]
    try:
        if argv and not argv[0].startswith("-") and argv[0] not in commands.choices:
            parser.error(_no_command(argv[0], list(commands.choices)))
        if argv and argv[0] in commands.choices:
            parser.prog = f"putback {argv[0]}"  # For what error() points to.
        args = parser.parse_args(argv)
    except SystemExit as end:
        # To a coding agent, 2 from a hook means: refuse the person's prompt.
        if end.code == 2 and argv[:1] == ["hook"]:
            return 1
        raise
    try:
        return _do(args)
    except PutbackError as err:
        _words.say(f"putback  {err}")
        return 1
    except PermissionError as err:
        store = str(_run.home())
        if not str(err.filename).startswith(store):
            raise
        _words.say(f"putback  isn't allowed to write in {store}, where it keeps its copies. If you are in a sandbox, run this outside it.")
        return 1


def _no_command(word: str, commands: list[str]) -> str:
    if word.lower() in _hook.AGENTS:
        return f"it doesn't know what to do with {word}. An undo point for every prompt you give it: {_words.command(f'setup {word.lower()}')}"
    if word.lower() in ("uninstall", "remove", "stop", "off", "disable"):
        return f"it has no command called {word}. To stop the undo points for your prompts: {_words.command('setup --remove')}"
    near = difflib.get_close_matches(word.lower(), [c for c in commands if c != "hook"], n=1)
    return f"it has no command called {_words.shown(word)}." + (f" Did you mean this? {_words.command(near[0])}" if near else "")


def _do(args) -> int:
    if args.command in ("run", "hook") and args.max_gb is None:  # For setup it depends.
        args.max_gb = 2.0
    if args.command == "run":
        return _run_command(args)
    if args.command == "list":
        return _list(args.file, args.all, args.older)
    if args.command == "forget":
        return _forget(args.all)
    if args.command == "hook":
        return _answer(args)
    if args.command == "usage":
        return _usage.command(args.state)
    if args.command == "setup":
        if args.everywhere and args.folder != ".":
            raise PutbackError("--everywhere is for every folder, so leave --folder out, or --everywhere.")
        for i, agent in enumerate(_hook.which(args.agent, args.folder, args.remove, args.everywhere)):
            if args.remove:
                _print(_hook.remove(agent, args.folder, args.everywhere))
            else:
                _print("\n" * (i > 0) + _hook.setup(agent, args.folder, args.skip, args.protect, args.max_gb, args.everywhere))
        return 0
    name = getattr(args, "run", None)
    if args.command == "undo":
        result = _run.undo(*args.paths, folder=args.folder, force=args.force, name=name, to=args.to)
    elif args.command == "redo":
        result = _run.redo(*args.paths, folder=args.folder, name=name)
    else:
        folder = getattr(args, "folder", None)
        run = _run.find(folder, name)
        if run is None:
            raise _run._no_run(folder, name)
        _print(run.diff(*args.paths) if args.command == "diff" else run.report(everything=getattr(args, "all", False)))
        return 0
    _print(str(result))
    return 1 if result.left_alone else 0


def _answer(args) -> int:
    """Answer a hook event. A problem here is told to the person, and never stops the agent."""
    event = {}
    try:
        event = dict(json.loads(sys.stdin.buffer.read().decode("utf-8", "replace")))
        answer = _hook.handle(event, args.skip, args.protect, args.max_gb, args.everywhere, args.plugin)
    except Exception as err:
        answer = {}
        if event.get("hook_event_name") in ("UserPromptSubmit", "Stop", "BeforeAgent", "AfterAgent"):
            why = str(err) if isinstance(err, PutbackError) else f"{type(err).__name__}: {err}"
            what = "finish this undo point" if event["hook_event_name"] in ("Stop", "AfterAgent") else "make an undo point here"
            answer = {"systemMessage": f"putback can't {what}. {why}"}
    for line in _hook.lines(event, answer):
        print(line)
    return 0


def _print(text: str) -> None:
    code = sys.stdout.encoding or "utf-8"
    if sys.stdout.isatty():  # The edits can hold codes that a terminal obeys.
        text = _words.plain(text)
    with contextlib.suppress(BrokenPipeError):
        print(text.encode(code, "backslashreplace").decode(code), flush=True)


def _run_command(args) -> int:
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        raise PutbackError("Say what to run, for example: putback run -- python my_agent.py")
    program = shutil.which(cmd[0])
    if program is None:
        raise PutbackError(f"There is no command called {cmd[0]}.")
    recording = start(args.folder, skip=args.skip, ask=args.ask, undo_on_error=args.undo_on_error, max_gb=args.max_gb, protect=args.protect)
    _usage.count({"run_command": 1})
    child = subprocess.Popen([program, *cmd[1:]])
    with contextlib.suppress(ValueError, OSError):  # Being told to stop still has to end with a finished record.
        signal.signal(signal.SIGTERM, lambda *_: child.terminate())
    while True:
        try:
            code = child.wait()
            break
        except KeyboardInterrupt:
            continue  # The command gets Ctrl-C too, and decides what to do with it.
    recording._end(failed=code != 0)
    return code if code >= 0 else 128 - code


def _list(file: str | None, everything: bool, older: bool) -> int:
    runs = _run.saved(None if everything else "")
    if file and runs:
        runs = [run for run in runs if run._has(file)]
        if not runs:
            _print(f"No saved run changed {_words.shown(file)}.")
            return 1
    elif not runs:
        _print("There are no undo points." if everything else str(_run._no_run(None, None)))
    shown = runs if older else runs[:_NEWEST]
    for run in shown:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(run._data["started"] / 1e9))
        state = "not ended" if run.running else "undone" if run.undone else run._did(file) if file else _words.count(len(run.changes), "change")
        about = [_words.shown(str(run.folder))] if everything else []
        _print(f"{run.id}  {when}  {state:<12}  {'  '.join([*about, _words.shown(run._data.get('label') or '')])}".rstrip())
    if len(shown) < len(runs):
        again = " ".join(["list", *([_words.quoted(file)] if file else []), *(["--all"] if everything else []), "--older"])
        _print(f"And {_words.count(len(runs) - len(shown), 'older run')}: {_words.command(again)}")
    if file:
        _print(f"\nPut it back to how it was before one of them:  {_words.command(f'undo {_words.quoted(file)} --to ID')}")
    return 0


def _forget(everything: bool) -> int:
    here = _run.find()
    ours = [r for r in _run._all() if everything or (here is not None and r.folder == here.folder)]
    gone = [r for r in ours if r._data["state"] != "nothing"]
    for run in ours:
        _run._delete(run._place)
    where = "all folders" if everything else str(here.folder) if here else "this folder"
    _print(f"Deleted {_words.count(len(gone), 'saved run')} for {where}. Your own files are untouched, but those runs can't be undone any more.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
