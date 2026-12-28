"""Where putback adds to the usage counts. How they are kept and sent is in test_usage.py."""

import json
import subprocess
import sys
from collections import Counter

import pytest
from conftest import put
from test_prompts import event, prompt, stop

import putback
from putback import _hook, _usage


@pytest.fixture
def store(tmp_path):
    """The usage counts of a person who said yes."""
    place = tmp_path / "config" / "putback" / "usage"
    place.mkdir(parents=True)
    (place / "agreed").write_text("")
    return place


def counted(store):
    """The counts since the last call."""
    path = store / "counts"
    lines = [json.loads(x)["counts"] for x in path.read_text().splitlines()] if path.exists() else []
    path.unlink(missing_ok=True)
    return dict(sum(map(Counter, lines), Counter()))


def test_every_name_is_counted_where_it_should_be(store, folder):
    seen = set()

    def check(**want):
        got = counted(store)
        assert got == want
        seen.update(got)

    with putback.start(folder, quiet=True):
        check(runs=1)  # Right away, since a program can be killed.
    check()
    with putback.start(folder, protect="todo.txt", quiet=True):
        put(folder / "plan.md", "a private plan")
        put(folder / "todo.txt", "agent")
    check(runs=1, changed=1, protected=1)
    putback.undo("plan.md")
    check(undo=1, some_files=1)
    putback.undo()  # There is nothing left to do.
    check()
    putback.redo()
    check(redo=1)
    put(folder / "plan.md", "mine")
    putback.undo()
    check(undo=1, left_alone=1)
    putback.undo(force=True)
    check(undo=1, forced=1)

    subprocess.run([sys.executable, "-m", "putback", "run", "--", sys.executable, "-c", "open('new.md', 'w')"], cwd=folder, check=True, capture_output=True)
    check(runs=1, run_command=1, changed=1)

    prompt("One")
    check(runs=1, claude=1)
    put(folder / "plan.md", "one")
    stop()
    check(changed=1)
    prompt("Two")
    stop()
    check(runs=1, claude=1)
    put(folder / "todo.txt", "two")  # Another hook made the agent go on.
    stop(stop_hook_active=True)
    check(changed=1)
    put(folder / "todo.txt", "three")
    stop(stop_hook_active=True)
    check()
    putback.undo(to=putback.runs()[1].id)
    check(undo=1, several_runs=1)
    putback.redo()
    check(redo=1)

    _hook.handle(event("UserPromptSubmit", "s2", prompt="x", turn_id="t1"))
    put(folder / "plan.md", "four")
    _hook.handle(event("SessionStart", "s2", source="resume"))
    check(runs=1, codex=1, changed=1, unsure=1)
    for agent, first in (("copilot", "UserPromptSubmit"), ("gemini", "BeforeAgent")):
        _hook.handle(event(first, agent, prompt="x", timestamp="2026-12-24T19:42:25.461Z"))
        check(**{"runs": 1, agent: 1})
    _hook.handle(event("UserPromptSubmit", "s3", prompt="x", agent="opencode"))
    check(runs=1, opencode=1)
    assert seen == set(_usage.COUNTS)


def test_nothing_private_is_counted(store, folder):
    prompt("a private question")
    put(folder / "plan.md", "a private answer")
    stop()
    putback.undo("plan.md")
    text = (store / "counts").read_text()
    assert not any(word in text for word in ("private", "plan", "notes", "s1"))


def test_nothing_is_kept_without_a_yes(folder, tmp_path):
    prompt()
    put(folder / "plan.md", "agent")
    stop()
    putback.undo()
    assert not (tmp_path / "config").exists()


def test_a_coding_agent_sends_only_when_it_starts(folder, monkeypatch):
    sent = []
    monkeypatch.setattr(_usage, "send_if_due", lambda: sent.append(1))
    prompt()
    stop()
    assert not sent
    _hook.handle(event("SessionStart", source="startup"))
    assert sent == [1]
