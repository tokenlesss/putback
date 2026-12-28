"""An undo point for every prompt: what the coding agents call when a prompt starts and when the agent stops."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import _files, _run, _usage, _words
from ._run import PutbackError, Run

AGENTS = {"claude": "Claude Code", "codex": "Codex", "copilot": "Copilot CLI", "gemini": "Gemini CLI", "opencode": "OpenCode"}
_FILES = {
    "claude": ".claude/settings.local.json",
    "codex": ".codex/hooks.json",
    "copilot": ".github/copilot/settings.local.json",
    "gemini": ".gemini/settings.json",
    "opencode": ".opencode/plugins/putback.js",
}
_ENDS = {
    "claude": ("Stop", "StopFailure", "Interrupt", "SessionEnd"),
    "codex": ("Stop", "Interrupt", "SessionEnd"),
    "copilot": ("Stop", "SessionEnd"),
    "gemini": ("AfterAgent", "SessionEnd"),
}
_GEMINI = {"BeforeAgent": "UserPromptSubmit", "AfterAgent": "Stop"}  # Its own names for the same moments.
_NO_INTERRUPT = {"copilot", "gemini"}  # They don't tell a hook that a person stopped them with Esc.
_BUSY = {"subagent", "workflow"}  # Work that goes on after the agent has answered, and that ends with a prompt of its own.
_MARK = "putback hook"
_OLDEST_CLAUDE = (2, 1, 335)
_EVERYWHERE_GB = 0.5  # Where a copy takes real space, all projects together would need too much of it.
_PLUGIN, _ALL, _ONE = 1, 2, 3  # The plugin, the setup for all projects, and a project's own. The higher one goes first.
_SAME_PROMPT = 180 * 1_000_000_000  # Two setups hear of a prompt at the same moment. But one can take 2 minutes for its copy.


def handle(event: dict, skip=(), protect=(), max_gb: float = 2.0, everywhere: bool = False, plugin: bool = False) -> dict:
    """Do what one hook event asks for. Returns the answer for the agent: nothing, or a message.

    A project can have a setup of its own while there is one for all projects too, and the plugin. Then the agent calls
    them all, in any order. The one that counts for more projects leaves a prompt to the other when that has made its
    undo point already, the plugin leaves it to both, and each of them ends only its own.
    """
    given, session, agent = event.get("hook_event_name"), str(event.get("session_id") or "agent"), _agent(event)
    name = _GEMINI.get(given, given)
    root = _project(event)
    if name == "UserPromptSubmit" and typed(event):  # The plugin answers it, and the agent never gets to work on it.
        return {}
    level = _PLUGIN if plugin else _ALL if everywhere else _ONE
    if everywhere and name != "SessionStart":
        if _refused(session, root).exists():
            return {}
        if name == "UserPromptSubmit":
            try:
                _run._refuse_unsafe(root, _run.home())  # Before the lock, which everything inside this folder would have to wait for.
                return _prompt(event, root, skip, protect, max_gb, level)
            except (_run.Refused, _run.Busy) as err:
                # Then the project's own setup deals with it. In the home folder, that same file is the one for all projects.
                own = not getattr(err, "never", False) and any(_has_ours(a, root / _FILES[a]) for a in {agent, "claude" if agent == "copilot" else agent})
                if own:
                    return {}
                if isinstance(err, _run.Busy):
                    raise
                return _message([_refuse(session, root, agent, err)])
    if name == "UserPromptSubmit":
        return _prompt(event, root, skip, protect, max_gb, level)
    if name == "SessionStart" and event.get("source") != "compact":  # What was open when the agent was closed.
        _usage.send_if_due()  # Not at a prompt: this can take 2 seconds.
        # Copilot can say this after the first prompt, and then the open run is that prompt's.
        if agent in _NO_INTERRUPT or not _open(session, root):
            return {}
        with _run.alone(root):
            return _message([_close(run, late=True) for run in _open(session, root)])
    if name in _ENDS["claude"]:  # It has all of them.
        busy = name == "Stop" and any(t.get("type") in _BUSY for t in event.get("background_tasks") or [] if isinstance(t, dict))
        with _run.alone(root):
            said = []
            for run in [] if busy else _to_end(event, name, session, root, level):
                run._data["ending"] = True
                run._write()
                said.append(_close(run, late=name == "SessionEnd" and agent in _NO_INTERRUPT))
        return _message(said) if name in ("Stop", "Interrupt") else {}
    return {}


def _prompt(event: dict, root: Path, skip, protect, max_gb: float, level: int) -> dict:
    """Make the undo point of a prompt."""
    session, agent, turn = str(event.get("session_id") or "agent"), _agent(event), event.get("turn_id")
    asked = str(event.get("prompt_id") or turn or hashlib.sha256(str(event.get("prompt")).encode("utf-8", "replace")).hexdigest()[:16])
    with _run.alone(root):
        still, now = _open(session, root), time.time_ns()
        both = [r for r in still if _level(r) != level and r._data.get("asked") == asked and now - r._data["started"] < _SAME_PROMPT]
        if any(_level(r) > level for r in both):
            return {}
        told, said = _news(session, root), []
        for run in still:
            # A message can come while the agent is at work, and then the run before it ends here. But when the agent
            # had stopped, and that was not heard or not dealt with, a person may have edited files since.
            heard = agent not in _NO_INTERRUPT and run._data.get("turn") == turn and not run._data.get("ending", False)
            said.append(_close(run, late=not heard))
        chat = {"session": session, "label": _label(event.get("prompt")), "asked": asked, "turn": turn, "log": event.get("transcript_path")}
        Run.begin(root, skip, max_gb, protect=protect, everywhere=level < _ONE, plugin=level == _PLUGIN, **chat)
        if not both:
            _usage.count({"runs": 1, agent: 1})
    answer = {"hookSpecificOutput": {"hookEventName": event["hook_event_name"], "additionalContext": told}} if told else {}
    return answer | _message(said)


def _refused(session: str, root: Path) -> Path:
    """Is there when this chat was told that it gets no undo points."""
    return _run.home() / "refused" / f"{_run._key(root)}-{hashlib.sha256(session.encode('utf-8', 'replace')).hexdigest()[:10]}"


def _refuse(session: str, root: Path, agent: str, err: _run.Refused) -> str:
    """Say it once per chat, and don't look through a folder that is too big at every prompt."""
    note = _refused(session, root)
    _run.home().mkdir(mode=0o700, parents=True, exist_ok=True)
    note.parent.mkdir(mode=0o700, exist_ok=True)
    note.touch()
    how = f"To have them here anyway, run this in that folder: {_words.command(f'setup {agent}')}"
    if _words.CHAT:
        how = f"To have them here anyway, install putback by itself (uv tool install putback) and run this in that folder: putback setup {agent}"
    if err.never:
        how = f"Open {AGENTS[agent]} in the folder of a project to have them."
    return f"putback makes no undo points in this chat: {err.why}. {how}"


def _agent(event: dict) -> str:
    """Which agent sent this. Copilot also runs the hooks that are meant for Claude Code, so the setup can't tell."""
    if event.get("agent") == "opencode":  # Its events come from _opencode.js.
        return "opencode"
    if event.get("hook_event_name") in _GEMINI:
        return "gemini"
    if "timestamp" in event:  # Gemini has it too. At the start and the end of a session the two are treated the same.
        return "copilot"
    return "codex" if event.get("turn_id") else "claude"


def lines(event: dict, answer: dict) -> list[str]:
    """The answer the way the agent reads it. Copilot shows a person only what looks like progress."""
    if _agent(event) != "copilot":
        return [json.dumps(answer)] if answer else []
    said, told = answer.get("systemMessage"), answer.get("hookSpecificOutput", {}).get("additionalContext")
    parts = [{"type": "progress", "message": said} if said else None, {"additionalContext": told} if told else None]
    return [json.dumps(p) for p in parts if p]


def _message(said: list[str]) -> dict:
    message = "\n".join(s for s in said if s)
    return {"systemMessage": message} if message else {}


def _close(run: Run, late: bool = False) -> str:
    try:
        return _worth_saying(run._finish(late))
    except (OSError, ValueError) as err:
        run._data["state"] = "nothing"  # Or this would stand in the way of every later prompt.
        run._write()
        return f"putback couldn't work out what the prompt before this changed, so it has no undo point. {type(err).__name__}: {err}"


def _project(event: dict) -> Path:
    """The folder the agent was opened in. It stays the same when the agent moves into a folder inside it."""
    if _agent(event) == "opencode":  # The plugin knows where it is. But the one for all projects doesn't know of a project's own.
        here = _files.true_path(event["cwd"])
        return next((p for p in (here, *here.parents) if _is_ours(p / _FILES["opencode"])), here)
    if os.environ.get("CLAUDE_PROJECT_DIR"):
        return _files.true_path(os.environ["CLAUDE_PROJECT_DIR"])
    here, user = _files.true_path(event.get("cwd") or "."), _files.true_path(Path.home())  # The home folder has the hooks for all projects.
    return next((p for p in (here, *here.parents) if p != user and _is_ours(p / _FILES["codex"])), here)


def _is_ours(file: Path) -> bool:
    try:
        return "putback" in file.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False


def _open(session: str, root: Path) -> list[Run]:
    return [r for r in _run._all(root) if r.running and r._data.get("session") == session]


def typed(event: dict) -> str:
    """The command, when the prompt is one of the plugin's own, such as /putback:undo. An editor can put its own lines before it."""
    lines = str(event.get("prompt") or "").strip().splitlines()
    return lines[-1].strip()[1:].removeprefix("putback:").strip() if lines and re.match(r"\s*[/$]putback:\w", lines[-1]) else ""


def _level(run: Run) -> int:
    """Which setup made it."""
    return _PLUGIN if run._data.get("plugin") else _ALL if run._data.get("everywhere") else _ONE


def _to_end(event: dict, name: str, session: str, root: Path, level: int) -> list[Run]:
    """The runs that are over now that the agent has stopped."""
    still = _open(session, root)
    if name == "SessionEnd":
        return still
    if still:
        return [r for r in still if _level(r) == level]
    # It had ended before: the agent went on without a new prompt, for example because another hook told it to. The last
    # run then has to cover that too.
    last = next((r for r in _run._all(root) if r._data.get("session") == session), None)
    if last is None or _level(last) != level or not last._reopen(sure=bool(event.get("stop_hook_active"))):
        return []
    return [last]


def _label(prompt) -> str:
    """How the prompt starts, to tell the runs apart by."""
    lines = (" ".join(line.split()) for line in str(prompt or "").splitlines())
    first = next((line for line in lines if line and not line.startswith("<")), "")
    return first if len(first) <= 50 else first[:49].rstrip() + "…"


def _worth_saying(run: Run) -> str:
    """Most prompts need no message. Files that are gone, and protected files, do."""
    said = []
    changes = _words.changes(run._data["changes"])
    back = run._data["undone"].keys()
    guarded = [c.old_path or c.path for c in changes if (c.old_path or c.path) in back]
    if guarded:
        kept, made = _words.back_or_gone(run, guarded)
        said += [f"putback put back {_words.names(kept)}: protected."] if kept else []
        said += [f"putback took away {_words.names(made)}: protected."] if made else []
    for path, why in run._data.get("stuck", {}).items():
        said.append(f"putback couldn't put back {_words.shown(path)}, which is protected: {why}.")
    lost = [c.path for c in changes if c.kind in ("deleted", "emptied") and c.path not in back and not _words.git_folder(c.path)]
    lost, shared = _not_ignored(run.folder, lost), run._data.get("shared", {})
    for paths, other in (([p for p in lost if p not in shared], ""), ([p for p in lost if p in shared], " --force")):
        if paths:
            one = _words.quoted(paths[0]) if len(paths) == 1 else ""
            who = "This prompt, or another chat in this folder," if other else "This prompt"
            how = _words.command(f"undo {one}".rstrip() + other)
            said.append(f"{who} deleted or emptied {_words.names(paths)}. To put {'it' if one else 'them'} back: {how}")
    if lost and not _words.CHAT:
        said.append("That works here in the chat too, with a ! in front.")
    gone = _not_ignored(run.folder, run._data.get("lost", []))
    if gone:
        said.append(f"This prompt deleted {_words.names(gone)}, which putback has no copy of, so it can't put that back.")
    return "\n".join(said)


def _not_ignored(root: Path, paths: list[str]) -> list[str]:
    """Without what Git ignores, such as build output, which comes and goes all the time. But .env is ignored and matters."""
    if not paths or not (root / ".git").exists():
        return paths
    try:
        asked = "\0".join(paths).encode("utf-8", "surrogateescape")
        done = subprocess.run(["git", "-C", str(root), "check-ignore", "-z", "--stdin"], input=asked, capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return paths
    ignored = set(done.stdout.decode("utf-8", "surrogateescape").split("\0"))
    return [p for p in paths if p not in ignored or p.split("/")[-1].startswith(".env")]


def _news(session: str, root: Path) -> str:
    """What the agent has to know: which of its changes were put back since it last looked, and which came back."""
    gone, again, guarded = [], [], []
    for run in _run._done_on(root):
        if run._data.get("session") != session or run.running:
            continue
        now, told = set(run._data["undone"]), set(run._data.get("told", []))
        if now == told:
            continue
        for c in _words.changes(run._data["changes"]):
            path = _words.git_folder(c.path) or c.old_path or c.path
            if c.path in now - told:
                (guarded if run._is_protected(c.path) or run._is_protected(path) else gone).append(path)
            elif c.path in told - now:
                again.append(path)
        run._data["told"] = sorted(now)
        run._write()
    said = []
    if gone:
        said.append(f"The person used putback to undo changes you made, so these are back to how they were before: {_words.names(gone, 30)}.")
    if again:
        said.append(f"The person brought back changes of yours that were undone earlier: {_words.names(again, 30)}.")
    if guarded:
        said.append(f"These are protected by putback, so your changes to them were put back: {_words.names(guarded, 30)}. Don't change them.")
    return "\n".join(said)


# Setting it up


def _settings(agent: str, folder, everywhere: bool) -> Path:
    """The file that the agent reads its hooks from: those for this folder, or those for all projects."""
    if not everywhere:
        return _root(agent, folder) / _FILES[agent]
    at = {
        "claude": ("CLAUDE_CONFIG_DIR", ".claude", "settings.json"),
        "codex": ("CODEX_HOME", ".codex", "hooks.json"),
        "copilot": ("COPILOT_HOME", ".copilot", "settings.json"),
        "gemini": ("GEMINI_CLI_HOME", "", ".gemini/settings.json"),
        "opencode": ("XDG_CONFIG_HOME", ".config", "opencode/plugins/putback.js"),
    }
    variable, usual, file = at[agent]
    return Path(os.environ.get(variable) or Path.home() / usual) / file


def _there(agent: str, folder, everywhere: bool) -> str:
    return "every project on this computer" if everywhere else _words.folder(_root(agent, folder))


def which(agent: str | None, folder=".", remove: bool = False, everywhere: bool = False) -> list[str]:
    """The agent that was named. Or else the one on this computer, and with remove, those that are set up."""
    if agent:
        name = re.split(r"[\s_-]", agent.strip().lower())[0]  # Also "Claude" and "claude-code".
        if name in AGENTS:
            return [name]
        run = _words.command("run -- COMMAND")
        raise PutbackError(f"It can't make an undo point for every prompt in {agent}, only in: {', '.join(AGENTS)}. But it works with every command: {run}")
    if remove:
        found = [a for a in AGENTS if _is_set_up(a, folder, everywhere)]
        if not found:
            where = "for all projects" if everywhere else f"in {_words.folder(_files.true_path(folder))}"
            other = next((a for a in AGENTS if not everywhere and _is_set_up(a, folder, True)), None)
            raise PutbackError(f"It isn't set up for a coding agent {where}.{_stop_everywhere() if other else ''}")
        return found
    found = [a for a in AGENTS if shutil.which(a)]
    if len(found) == 1 or (found and everywhere):
        return found
    ways = "\n".join(f"  {_words.command(f'setup {a}' + everywhere * ' --everywhere')}" for a in found or AGENTS)
    if found:
        raise PutbackError(f"There are {len(found)} coding agents on this computer. Run the line for the one you use here:\n{ways}")
    raise PutbackError(f"It found no coding agent on this computer. If you have one of these, run its line:\n{ways}")


def _stop_everywhere(agent: str = "") -> str:
    return f" But it is set up for all projects. To stop that: {_words.command(' '.join(['setup', *agent.split(), '--everywhere --remove']))}"


def _is_set_up(agent: str, folder, everywhere: bool = False) -> bool:
    return _is_in(agent, _settings(agent, folder, everywhere))


def _is_in(agent: str, file: Path) -> bool:
    if agent == "opencode":
        return _plugin(file) is not None
    settings = _read(file)
    return _without_ours(json.loads(json.dumps(settings))) != settings


def _has_ours(agent: str, file: Path) -> bool:
    """The same, for a question on the side: a file that can't be read is no reason to stop."""
    with contextlib.suppress(PutbackError):
        return _is_in(agent, file)
    return False


def ways() -> list[tuple[str, str]]:
    """How to get an undo point, for somebody who has none: what it is for, and the command."""
    found = [a for a in AGENTS if shutil.which(a)]
    who = AGENTS[found[0]] if len(found) == 1 else "your coding agent"
    setup = _words.command("setup " + found[0] if len(found) == 1 else "setup")
    return [(f"For every prompt in {who}", setup), ("For one run of any agent or command", _words.command("run -- COMMAND"))]


def ready(here: Path) -> str:
    """What to say when there is no run here, but it is set up: that is no mistake of the person."""
    if _words.CHAT:
        return f"No prompt in {_words.folder(here)} has changed a file yet."
    around = [p for p in (here, *here.parents) if p != _files.true_path(Path.home())]
    found = [a for a in AGENTS if any(_has_ours(a, p / _FILES[a]) for p in around) or _has_ours(a, _settings(a, here, True))]
    if not found:
        return ""
    who = " and ".join(AGENTS[a] for a in found) if len(found) < 3 else f"{len(found)} coding agents"
    trust = " In Codex, type /hooks and trust the ones from putback." if "codex" in found else ""
    return f"It is set up for {who}, but no prompt in {_words.folder(here)} has changed a file yet. If one did, close the agent and open it again.{trust}"


def setup(agent: str, folder=".", skip=(), protect=(), max_gb: float | None = None, everywhere: bool = False) -> str:
    """Add the hooks to the agent's settings, for this folder or for all projects, after a first copy shows that it works."""
    place = Path(sys.prefix).parts
    if any(part.startswith("archive-v") for part in place) or ".cache" in place:  # uvx, or pipx run.
        how = "pipx install putback" if "pipx" in place else "uv tool install putback"
        raise PutbackError(f"putback is running from a temporary place, so the agent could not find it later. Install it, and then do this again: {how}")
    if agent == "claude":
        _check_version()
    if everywhere:
        for name in [*skip, *protect]:
            if Path(name).is_absolute():
                raise PutbackError(f"With --everywhere, give a name that counts in every project, such as .env, and not {name}.")
        max_gb = _EVERYWHERE_GB if max_gb is None else max_gb
        with tempfile.TemporaryDirectory() as empty:
            names, guarded = _try(_files.true_path(empty), skip, protect, max_gb, keep=False)
    else:
        max_gb = 2.0 if max_gb is None else max_gb
        names, guarded = _try(_root(agent, folder), skip, protect, max_gb)
    options = [f"--skip={n}" for n in names] + [f"--protect={n}" for n in guarded] + ([f"--max-gb={max_gb:g}"] if max_gb != 2 else [])
    options += ["--everywhere"] if everywhere else []
    file = _settings(agent, folder, everywhere)
    if agent == "opencode":
        _plugin(file)
        code = Path(__file__).with_name("_opencode.js").read_text(encoding="utf-8")
        _write(file, code.replace("const command = []", f"const command = {json.dumps(_program(options))}", 1))
    else:
        settings = _without_ours(_read(file))
        hooks = settings.setdefault("hooks", {})
        for event in ("SessionStart", "BeforeAgent" if agent == "gemini" else "UserPromptSubmit", *_ENDS[agent]):
            hook = _hook(agent, event, options)
            hooks.setdefault(event, []).append(hook if agent == "copilot" else {"hooks": [hook]})
        _write(file, settings)
    lines = [f"putback  every prompt you give {AGENTS[agent]} in {_there(agent, folder, everywhere)} now gets its own undo point."]
    if agent == "codex":
        lines.append("Codex runs new hooks only after you have looked at them: start codex, type /hooks, and trust the ones from putback.")
    else:
        lines.append(f"Start {AGENTS[agent]} again if it is open.{' It runs hooks only in folders you trust.' if agent in _NO_INTERRUPT else ''}")
    lines += [
        "",
        f"Undo the last prompt:   {_words.command('undo')}{'   (in the folder of that project)' if everywhere else ''}",
        f"Or in the chat itself:  !{_words.command('undo')}",
        f"See the prompts:        {_words.command('list')}",
        f"Go back several:        {_words.command('undo --to ID')}",
        f"Stop this:              {_words.command(f'setup {agent}' + everywhere * ' --everywhere' + ' --remove')}",
        "",
        f"{'It is' if agent == 'opencode' else 'The hooks are'} in {_words.shown(str(file)) if everywhere else _FILES[agent]}, for this computer only."
        + ("" if everywhere else " So keep that file out of Git."),
    ]
    if everywhere:
        lines.append(f"It leaves out your home folder and very big folders (over {_run._EVERYWHERE_MOST:,} files), and says so in the chat when it does.")
        place = Path(sys.prefix)
        if sys.prefix != sys.base_prefix and not {"pipx", "uv"} & set(place.parts):  # Those keep a program apart from any project.
            lines.append(f"It uses the putback in {_words.shown(str(place))}. If you ever delete that folder, install putback again and repeat this.")
    if agent in _NO_INTERRUPT:
        lines.append(f"{AGENTS[agent]} doesn't say when you stop it with Esc. To undo a prompt you stopped, add --force.")
    root = _root(agent, folder)
    absent = [] if everywhere else sorted(n for n in guarded if not (root / n).exists() and not any(root.rglob(n)))
    if absent:
        lines.append(f"There is no {_words.names(absent)} here yet. If the agent makes one, it is taken away again.")
    return "\n".join(lines)


def _try(root: Path, skip, protect, max_gb: float, keep: bool = True) -> tuple[list[str], list[str]]:
    """Make a first copy, so that a problem shows now and not at a prompt. Returns the names to leave out and to protect.
    keep: the first prompt can start with that copy."""
    names, guarded = sorted(_run._names(skip, root)), sorted(_run._names(protect, root))
    with _run.alone(root):
        run = Run.begin(root, names, max_gb, protect=guarded, session="setup")._finish()
        if run._data["changes"] or not keep:
            _run._delete(run._place)
    return names, guarded


def _root(agent: str, folder) -> Path:
    here = _files.true_path(folder)
    if agent == "copilot":  # It only looks for hooks at the top of a Git project, wherever it was started.
        return next((p for p in (here, *here.parents) if (p / ".git").exists()), here)
    return here


def _check_version() -> None:
    """Older versions of Claude Code don't tell a hook that a person pressed Esc."""
    program = shutil.which("claude")
    if program is None:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        found = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=20, check=False).stdout
        numbers = re.match(r"(\d+)\.(\d+)\.(\d+)", found)
        if numbers and tuple(map(int, numbers.groups())) < _OLDEST_CLAUDE:
            raise PutbackError(f"This needs Claude Code {'.'.join(map(str, _OLDEST_CLAUDE))} or newer. Update it first: claude update")


def remove(agent: str, folder=".", everywhere: bool = False) -> str:
    file, there = _settings(agent, folder, everywhere), _there(agent, folder, everywhere)
    before = _plugin(file) if agent == "opencode" else _read(file)
    after = None if agent == "opencode" else _without_ours(json.loads(json.dumps(before)))
    if after == before:
        other = not everywhere and _is_set_up(agent, folder, True)
        return f"putback  isn't set up for {AGENTS[agent]} in {there}{f'.{_stop_everywhere(agent)}' if other else ''}"
    if after or file.is_symlink():
        _write(file, after or {})
    else:
        file.unlink()
        with contextlib.suppress(OSError):  # Only folders that are empty now.
            for around in list(file.parents)[: 0 if everywhere else len(Path(_FILES[agent]).parents) - 1]:
                around.rmdir()
    done = f"{AGENTS[agent]} in {there} is as it was."
    if everywhere:
        done = f"isn't set up for all your {AGENTS[agent]} projects any more. A project with a setup of its own keeps that."
    return f"putback  {done} The undo points so far are still there: {_words.command('list')}"


def _plugin(file: Path) -> str | None:
    """The plugin for OpenCode, if it is there."""
    try:
        code = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        code = ""
    if _MARK not in code:
        raise PutbackError(f"{file} is not from putback, so it left that file alone. Give it another name first.")
    return code


def _program(options: list[str]) -> list[str]:
    # -P: the project's own files must not be taken for Python's, whatever they are called.
    return [sys.executable, "-P", "-m", "putback", "hook", *options]


def _hook(agent: str, event: str, options: list[str]) -> dict:
    program = _program(options)
    seconds = {"UserPromptSubmit": 120, "BeforeAgent": 120, "SessionEnd": 3, "Interrupt": 3 if agent == "codex" else 30}.get(event, 60)
    if agent == "copilot":
        return {"type": "command", "exec": program[0], "args": program[1:], "timeoutSec": seconds}
    if agent == "gemini":  # In milliseconds, and with PowerShell on Windows.
        command = _powershell(program) if os.name == "nt" else shlex.join(program)
        return {"type": "command", "name": "putback", "command": command, "timeout": seconds * 1000}
    if agent == "claude" and os.name == "nt":
        return {"type": "command", "command": program[0], "args": program[1:], "timeout": seconds}
    # Copilot runs Claude Code's hooks too, but without "args". So this is one line, and then it works in both.
    hook = {"type": "command", "command": shlex.join(program), "timeout": seconds}
    if os.name == "nt":
        hook["commandWindows"] = subprocess.list2cmdline(program)
    return hook


def _powershell(program: list[str]) -> str:
    """Plain words stay as they are, so that _from_putback finds its mark."""
    return "& " + " ".join(part if re.fullmatch(r"[A-Za-z-]+", part) else "'" + part.replace("'", "''") + "'" for part in program)


def _read(file: Path) -> dict:
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig") or "{}")
        if isinstance(data, dict) and isinstance(data.get("hooks", {}), dict):
            return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    raise PutbackError(f"putback can't read {file} as settings, so it left it alone. Fix that file first.")


def _write(file: Path, data: dict | str) -> None:
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        real = file.resolve()
        part = real.with_name(real.name + ".putback")
        part.unlink(missing_ok=True)
        if real.exists():
            part.touch(mode=0o600)  # It can hold keys that others must not read.
        part.write_text(data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if real.exists():
            shutil.copymode(real, part)
        _files.patiently(os.replace, part, real)
    except OSError as err:
        raise PutbackError(f"putback can't write {file}: {err.strerror or err}.") from err


def _without_ours(settings: dict) -> dict:
    hooks = settings.get("hooks", {})
    for event, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            if _from_putback(group):
                continue
            entries = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(entries, list) and any(_from_putback(h) for h in entries):
                rest = [h for h in entries if not _from_putback(h)]
                if rest:
                    kept.append(group | {"hooks": rest})
            else:
                kept.append(group)
        if kept:
            hooks[event] = kept
        elif groups:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)
    return settings


def _from_putback(hook) -> bool:
    return isinstance(hook, dict) and _MARK in " ".join([str(hook.get("command", "")), *map(str, hook.get("args") or [])])
