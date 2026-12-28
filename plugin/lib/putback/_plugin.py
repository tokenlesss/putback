"""putback as a plugin of Claude Code or Codex: nothing to install, and its commands are typed in the chat."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys

from . import _hook, _words
from .__main__ import main

_COMMANDS = ("undo", "redo", "show", "diff", "list", "forget")
_MOST = 9000  # Letters. Claude Code cuts a longer answer off by itself, at 10,000.


def run(argv: list[str]) -> int:
    """`hook` for what the agent calls, or one of the commands."""
    _words.CHAT = "$putback:" if os.environ.get("CODEX_THREAD_ID") else "/putback:"
    if argv[:1] != ["hook"]:
        return main(argv or ["show"])
    raw = sys.stdin.buffer.read()
    try:
        event = dict(json.loads(raw.decode("utf-8", "replace")))
    except ValueError:
        return 0
    if _hook._agent(event) == "codex":
        _words.CHAT = "$putback:"
    given = _hook.typed(event) if event.get("hook_event_name") == "UserPromptSubmit" else ""
    if not given:
        sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
        return main(["hook", "--everywhere", "--plugin", f"--max-gb={_hook._EVERYWHERE_GB:g}"])
    # Refusing the prompt is the way to answer it without the model, so it costs no tokens and no time.
    answer = {"decision": "block", "reason": _do(given, event)}
    if _hook._agent(event) == "claude":
        answer["hookSpecificOutput"] = {"hookEventName": "UserPromptSubmit", "suppressOriginalPrompt": True}
    print(json.dumps(answer))
    return 0


def _do(given: str, event: dict) -> str:
    """Do what was typed, and give back what a terminal would have shown."""
    try:
        words = shlex.split(given)
    except ValueError:  # A quote without its other half.
        words = given.split()
    if words[0] not in _COMMANDS:
        return f"putback  has no command {_words.shown(words[0])} here. These work: {', '.join(_words.CHAT + c for c in _COMMANDS)}"
    os.environ["PUTBACK_CHAT"] = str(event.get("session_id") or "agent")
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        try:
            os.chdir(_hook._project(event))
            main(words)
        except SystemExit:  # It has said what is wrong with the options.
            pass
        except Exception as err:
            print(f"putback  couldn't do that. {type(err).__name__}: {err}")
    text = _words.plain(said.getvalue().strip())
    if len(text) <= _MOST:
        return text
    kept = text[:_MOST].rsplit("\n", 1)[0]
    return f"{kept}\n… and {text.count(chr(10)) - kept.count(chr(10)):,} more lines"
