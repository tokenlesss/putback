"""An undo point for every prompt, protected files, and going back several runs."""

import errno
import io
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import make, picture, put

import putback
from putback import PutbackError, __main__, _files, _hook, _run, _words


def event(name, session="s1", folder=None, **more):
    return {"session_id": session, "hook_event_name": name, "cwd": str(folder or Path.cwd()), **more}


def prompt(text="do it", session="s1", transcript_path=None, **options):
    return _hook.handle(event("UserPromptSubmit", session, prompt=text, transcript_path=transcript_path), **options)


def stop(name="Stop", session="s1", **more):
    return _hook.handle(event(name, session, **more)).get("systemMessage", "")


def labels():
    return [(r._data["label"], len(r.changes)) for r in putback.runs()]


def cli(capsys, *args):
    code = __main__.main(list(args))
    return code, capsys.readouterr().out


# An undo point for every prompt


def test_each_prompt_can_be_undone(folder):
    start = picture(folder)
    prompt("Write a plan\nwith two parts")
    put(folder / "plan.md", "one")
    assert stop() == ""
    middle = picture(folder)
    prompt("<ide_opened_file>x</ide_opened_file>\n  now   change it ")
    put(folder / "plan.md", "two")
    put(folder / "new.md", "new")
    stop()
    end = picture(folder)
    assert labels() == [("now change it", 2), ("Write a plan", 1)]
    putback.undo()
    assert picture(folder) == middle
    again = putback.undo()
    assert picture(folder) == middle
    older = putback.runs()[1]
    assert f"undo --run {older.id}" in again.note
    assert "Write a plan" in again.note
    older.undo()
    assert picture(folder) == start
    putback.redo()  # Only the last undo.
    assert picture(folder) == middle
    putback.redo()
    assert picture(folder) == end


def test_a_prompt_that_changes_nothing_leaves_no_run(folder):
    prompt("Write")
    put(folder / "plan.md", "one")
    stop()
    prompt("What is this?")
    assert stop() == ""
    assert labels() == [("Write", 1)]


def test_undo_from_inside_the_next_prompt(folder):
    """A person asks the agent itself to undo, so a prompt is open while undo runs."""
    start = picture(folder)
    prompt("Write")
    put(folder / "plan.md", "one")
    put(folder / "todo.txt", "")
    stop()
    prompt("Undo that")
    putback.undo()
    assert picture(folder) == start
    stop()
    assert labels() == [("Write", 2)]  # The undo isn't a change of the second prompt.
    prompt("Undo the undo, and add a file")
    putback.redo()
    put(folder / "extra.md", "x")
    stop()
    assert labels() == [("Undo the undo, and add a file", 1), ("Write", 2)]
    putback.undo()
    assert (folder / "plan.md").read_text() == "one"
    assert not (folder / "extra.md").exists()


def test_undo_in_the_middle_of_a_prompt_needs_force_and_the_rest_is_covered(folder):
    start = picture(folder)
    prompt("Write")
    put(folder / "plan.md", "one")
    with pytest.raises(PutbackError, match="hasn't ended"):
        putback.undo()
    putback.undo(force=True)
    assert picture(folder) == start
    put(folder / "todo.txt", "more")
    stop()
    assert labels() == [("Write", 1), ("Write", 1)]
    putback.undo()
    assert picture(folder) == start


def test_a_message_while_the_agent_is_at_work(folder):
    """Claude Code hands it over at once, without saying that the prompt before it ended."""
    prompt("Write")
    put(folder / "plan.md", "one")
    (folder / "old/k.txt").unlink()
    assert "deleted or emptied old/k.txt" in prompt("Shorter, please")["systemMessage"]
    put(folder / "plan.md", "two")
    stop()
    assert labels() == [("Shorter, please", 1), ("Write", 2)]
    putback.undo(to=putback.runs()[1].id)
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_codex_names_its_turns(folder):
    for turn, late in (("t1", False), ("t2", True)):
        _hook.handle(event("UserPromptSubmit", prompt="x", turn_id="t1"))
        put(folder / "plan.md", turn)
        _hook.handle(event("UserPromptSubmit", prompt="y", turn_id=turn))
        assert putback.runs()[1]._data["late"] == late
        stop()


def test_the_agent_goes_on_because_another_hook_told_it_to(folder):
    start = picture(folder)
    prompt(protect=["data.bin"])
    put(folder / "plan.md", "one")
    put(folder / "data.bin", "agent")
    stop()
    put(folder / "plan.md", "two")
    put(folder / "new.md", "x")
    stop(stop_hook_active=True)
    stop(stop_hook_active=True)
    (run,) = putback.runs()
    assert {c.path for c in run.changes} == {"plan.md", "new.md", "data.bin"}
    run.undo()
    assert picture(folder) == start
    run.redo("data.bin")
    assert (folder / "data.bin").read_bytes() == b"agent"


def test_the_agent_goes_on_after_a_prompt_that_changed_nothing(folder):
    prompt()
    stop()
    put(folder / "plan.md", "agent")
    stop(stop_hook_active=True)
    assert labels() == [("do it", 1)]
    stop("SessionEnd")
    put(folder / "todo.txt", "mine")
    stop("SessionEnd")  # The agent was not at work, so this edit is not its.
    assert labels() == [("do it", 1)]


def test_an_undo_while_the_agent_goes_on_is_not_its_change(folder):
    prompt("One")
    put(folder / "plan.md", "one")
    stop()
    prompt("Two")
    put(folder / "todo.txt", "two")
    stop()
    one = putback.runs()[1]
    one.undo()
    put(folder / "new.md", "x")
    stop(stop_hook_active=True)
    assert labels() == [("Two", 2), ("One", 1)]
    one.redo()
    putback.runs()[0].undo()
    assert (folder / "plan.md").read_text() == "one"


def test_an_undo_in_a_folder_inside_is_not_the_change_of_the_agent_around_it(folder):
    with putback.start(folder / "old", quiet=True):
        put(folder / "old/k.txt", "earlier")
    prompt()
    putback.undo(folder=folder / "old")
    was = picture(folder)
    put(folder / "plan.md", "agent")
    stop()
    assert putback.undo(folder=folder).done == ["plan.md"]
    assert picture(folder) == was


def test_an_undo_in_the_folder_around_is_not_the_change_of_the_agent_inside(folder):
    with putback.start(folder, quiet=True):
        put(folder / "old/k.txt", "earlier")
        put(folder / "plan.md", "earlier")
    with putback.start(folder / "old", quiet=True) as run:
        putback.runs(folder)[0].undo()
        put(folder / "old/new.md", "agent")
    assert run.undo().done == ["new.md"]
    assert (folder / "old/k.txt").read_text() == "keep\n"


def test_an_undo_by_the_agents_own_script_needs_no_force(folder):
    start = picture(folder)
    prompt()
    put(folder / "old/k.txt", "agent")
    for where in (folder, folder / "old"):
        with putback.start(where, quiet=True) as run:
            put(folder / "old/k.txt", "script")
        run.undo()
        assert (folder / "old/k.txt").read_text() == "agent"
    stop()
    ours = next(r for r in putback.runs(folder) if r._data["label"] == "do it")
    assert ours.undo().done == ["old/k.txt"]
    assert picture(folder) == start


def test_an_undo_inside_a_left_out_folder_stays_out(folder):
    (folder / "node_modules/x").mkdir(parents=True)
    with putback.start(folder / "node_modules/x", quiet=True):
        put(folder / "node_modules/x/a.js", "a")
        put(folder / "node_modules/x/b.js", "b")
    prompt()
    putback.undo(folder=folder / "node_modules/x")
    putback.runs(folder / "node_modules/x")[0].redo()
    put(folder / "plan.md", "agent")
    stop()
    assert [c.path for c in putback.runs(folder)[0].changes] == ["plan.md"]


def test_going_on_without_a_word_is_not_sure(folder):
    prompt()
    put(folder / "plan.md", "one")
    stop()
    put(folder / "todo.txt", "whose?")
    stop("Interrupt")
    with pytest.raises(PutbackError, match="went on after this prompt had ended"):
        putback.undo()


@pytest.mark.parametrize("source", ["resume", "compact"])
def test_an_agent_that_was_closed_at_work_and_opened_again(folder, source):
    prompt("Write")
    put(folder / "plan.md", "agent")
    put(folder / "todo.txt", "mine?")
    _hook.handle(event("SessionStart", source=source))
    assert putback.last().running == (source == "compact")
    prompt("Go on")
    stop()
    assert putback.last()._data["late"] == (source == "resume")


def test_a_prompt_nobody_saw_the_end_of_needs_force(folder):
    prompt("Write")
    put(folder / "plan.md", "agent")
    put(folder / "todo.txt", "mine, after the agent was stopped")
    _hook.handle(event("SessionStart", source="resume"))
    prompt("Go on")
    put(folder / "new.md", "x")
    stop()
    putback.undo()
    cut = putback.runs()[1]
    assert "cut off" in cut.report()
    assert f"undo --run {cut.id} --force" in cut.report()
    with pytest.raises(PutbackError, match="cut off"):
        cut.undo()
    with pytest.raises(PutbackError, match="cut off"):
        putback.undo(to=cut.id)
    cut.undo(force=True)
    assert (folder / "todo.txt").read_text() == "x\ny\n"
    cut.redo()
    assert (folder / "todo.txt").read_text() == "mine, after the agent was stopped"
    with pytest.raises(PutbackError, match="cut off"):  # Still not sure, also after undo and redo.
        cut.undo()


@pytest.mark.parametrize("name", ["Stop", "StopFailure", "Interrupt", "SessionEnd"])
def test_every_way_a_prompt_ends(folder, name):
    prompt("Write")
    put(folder / "plan.md", "agent")
    stop(name)
    put(folder / "todo.txt", "mine")
    putback.undo()
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert (folder / "todo.txt").read_text() == "mine"


def test_a_helper_agent_in_the_background_is_covered(folder):
    prompt("Write")
    put(folder / "plan.md", "agent")
    stop(background_tasks=[{"id": "1", "type": "subagent", "status": "running"}])
    put(folder / "helper.md", "from the helper")
    with pytest.raises(PutbackError, match="hasn't ended"):
        putback.undo()
    prompt("<task-notification>done</task-notification>")
    stop(background_tasks=[{"id": "2", "type": "shell", "status": "running"}])  # A server that keeps running doesn't hold it open.
    assert labels() == [("Write", 2)]
    putback.undo()
    assert not (folder / "helper.md").exists()


def test_two_chats_in_one_folder(folder):
    prompt("One", "s1")
    prompt("Two", "s2")
    put(folder / "plan.md", "agent")
    stop(session="s2")
    assert [r.running for r in putback.runs()] == [False, True]
    stop(session="s1")
    assert labels() == [("Two", 1), ("One", 1)]


def test_forcing_an_older_run_makes_the_open_one_unsure(folder):
    prompt("One")
    put(folder / "plan.md", "one")
    stop()
    prompt("Two")
    put(folder / "plan.md", "two")
    putback.runs()[1].undo(force=True)
    stop()
    with pytest.raises(PutbackError, match="cut off"):
        putback.runs()[0].undo()


def test_the_message_after_a_prompt(folder):
    prompt()
    (folder / "old/k.txt").unlink()
    assert stop().startswith("This prompt deleted or emptied old/k.txt. To put it back: ")
    assert stop() == ""
    prompt()
    put(folder / "plan.md", "")
    (folder / "todo.txt").unlink()
    said = stop()
    assert "todo.txt, plan.md. To put them back" in said
    assert said.endswith("here in the chat too, with a ! in front.")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    make(folder, {".gitignore": "dist/\n", "dist/app.1.js": "x"})
    prompt()
    (folder / "dist/app.1.js").unlink()
    assert stop() == ""


def test_the_agent_is_told_what_was_put_back(folder):
    assert prompt() == {}
    put(folder / "plan.md", "agent")
    put(folder / "todo.txt", "agent")
    stop()
    putback.undo("plan.md")
    said = prompt("Go on")["hookSpecificOutput"]
    assert said["hookEventName"] == "UserPromptSubmit"
    assert "undo changes you made" in said["additionalContext"]
    assert "plan.md" in said["additionalContext"]
    assert "todo.txt" not in said["additionalContext"]
    stop()
    assert prompt("Go on") == {}
    stop()
    putback.redo()
    assert "brought back" in prompt("Go on")["hookSpecificOutput"]["additionalContext"]


def test_the_copy_is_used_again(folder, monkeypatch, home):
    old = time.time_ns() - 60_000_000_000
    for path in folder.rglob("*"):
        os.utime(path, ns=(old, old))
    monkeypatch.setattr(_run, "_SETTLED", -(10**12))  # As if everything had been there for a while.
    copied = []
    real = _files.copy
    monkeypatch.setattr(_files, "copy", lambda src, dst: (copied.append(Path(src).name), real(src, dst))[1])
    prompt()
    assert sorted(copied) == ["data.bin", "k.txt", "plan.md", "todo.txt"]
    put(folder / "plan.md", "agent")
    stop()
    copied.clear()
    start = picture(folder)
    prompt()
    assert copied == ["plan.md"]
    put(folder / "todo.txt", "agent, longer")
    (folder / "data.bin").unlink()
    stop()
    putback.undo()
    assert picture(folder) == start
    assert len(list((home / "runs").glob("*/before"))) == 1


def test_a_file_that_was_just_written_is_copied_again(folder):
    prompt()
    stop()
    path = folder / "todo.txt"
    st = path.stat()
    with open(path, "r+") as f:
        f.write("z")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    prompt()
    path.unlink()
    stop()
    putback.undo()
    assert path.read_text() == "z\ny\n"


def test_forget_also_deletes_the_waiting_copy(folder, home, capsys):
    prompt()
    put(folder / "plan.md", "agent")
    stop()
    prompt()
    stop()
    assert len(list((home / "runs").iterdir())) == 2
    assert "Deleted 1 saved run " in cli(capsys, "forget")[1]
    assert list((home / "runs").iterdir()) == []


def test_old_copies_go_away(folder, home, tmp_path):
    prompt()
    put(folder / "plan.md", "agent")
    stop()
    place = next((home / "runs").iterdir())
    (home / "runs" / "19990101-000000-aaaaaa").mkdir()
    os.utime(home / "runs" / "19990101-000000-aaaaaa", (0, 0))
    data = json.loads((place / "run.json").read_text())
    (place / "run.json").write_text(json.dumps(data | {"started": data["started"] - 8 * 86_400_000_000_000}))
    make(tmp_path / "other", {"a": "1"})
    for days in (0.9, 1.1):  # Once a day is enough to look.
        assert (place / "before").exists()
        os.utime(home / "swept", (time.time() - days * 86_400,) * 2)
        with putback.start(tmp_path / "other", quiet=True):
            put(tmp_path / "other" / "a", "2")
    assert not (place / "before").exists()
    assert not (home / "runs" / "19990101-000000-aaaaaa").exists()
    putback.last(folder).undo()
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_an_end_and_a_start_at_the_same_moment(folder):
    for i in range(6):
        prompt(str(i))
        put(folder / "plan.md", f"agent {i}")
        ending = threading.Thread(target=stop, args=("Interrupt",))
        ending.start()
        prompt("next")
        ending.join()
        stop("SessionEnd")
    changed = [r for r in putback.runs() if r._data["label"] != "next"]
    assert len(changed) == 6
    assert all(len(r.changes) == 1 for r in changed)


def test_the_project_stays_the_same_when_the_agent_moves(folder, monkeypatch):
    _hook.setup("codex", folder)
    _hook.handle(event("UserPromptSubmit", folder=folder / "old", prompt="x"))
    put(folder / "plan.md", "agent")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(folder))
    _hook.handle(event("Stop", folder="/"))
    assert putback.last().folder == folder
    assert len(putback.last().changes) == 1


# The hooks themselves


def test_setup_keeps_other_settings_and_can_be_removed(folder, capsys):
    file = folder / ".claude/settings.local.json"
    mine = {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say é"}]}], "Other": []}}
    make(folder, {".claude/settings.local.json": json.dumps(mine)})
    code, out = cli(capsys, "setup", "claude", "--protect", "plan.md", "--skip=old")
    assert code == 0
    assert "Claude Code" in out
    once = file.read_text(encoding="utf-8")
    data = json.loads(once)
    assert data["permissions"] == mine["permissions"]
    assert data["hooks"]["Stop"][0] == mine["hooks"]["Stop"][0]
    assert set(data["hooks"]) == {"Other", "SessionStart", "UserPromptSubmit", "Stop", "StopFailure", "Interrupt", "SessionEnd"}
    hook = data["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    assert ([hook["command"], *hook["args"]] if os.name == "nt" else shlex.split(hook["command"])) == [
        *[sys.executable, "-P", "-m", "putback", "hook"],
        *["--skip=old", "--protect=plan.md"],
    ]
    cli(capsys, "setup", "claude", "--protect", "plan.md", "--skip=old")
    assert file.read_text(encoding="utf-8") == once
    cli(capsys, "setup", "claude", "--remove")
    assert json.loads(file.read_text(encoding="utf-8")) == mine
    assert "isn't set up" in cli(capsys, "setup", "claude", "--remove")[1]


@pytest.mark.skipif(os.name == "nt", reason="needs a small shell program")
def test_an_old_claude_code_is_refused(folder, tmp_path, monkeypatch, capsys):
    monkeypatch.undo()
    monkeypatch.setenv("PUTBACK_HOME", str(tmp_path / "home"))
    program = tmp_path / "bin/claude"
    make(tmp_path, {"bin/claude": "#!/bin/sh\necho '2.1.99 (Claude Code)'\n"})
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(program.parent), prepend=os.pathsep)
    assert __main__.main(["setup", "claude", "--folder", str(folder)]) == 1
    assert "2.1.335 or newer" in capsys.readouterr().err
    put(program, "#!/bin/sh\necho '2.2.0 (Claude Code)'\n")
    assert __main__.main(["setup", "claude", "--folder", str(folder)]) == 0


@pytest.mark.parametrize("agent", list(_hook.AGENTS))
def test_remove_leaves_no_file_behind(folder, capsys, agent):
    start = picture(folder)
    out = cli(capsys, "setup", agent)[1]
    assert _hook.AGENTS[agent] in out
    assert ("add --force" in out) is (agent in ("copilot", "gemini"))
    once = (folder / _hook._FILES[agent]).read_bytes()
    cli(capsys, "setup", agent)
    assert (folder / _hook._FILES[agent]).read_bytes() == once
    cli(capsys, "setup", agent, "--remove")
    assert picture(folder) == start


@pytest.mark.parametrize("text", ["{oops", "[1]", '{"hooks": []}'])
def test_setup_leaves_settings_it_cannot_read_alone(folder, text, capsys):
    make(folder, {".claude/settings.local.json": text})
    assert __main__.main(["setup", "claude"]) == 1
    assert "Fix that file first" in capsys.readouterr().err
    assert (folder / ".claude/settings.local.json").read_text() == text


def test_setup_says_at_once_what_would_not_work(folder, capsys, monkeypatch):
    assert __main__.main(["setup", "claude", "--folder", str(Path.home())]) == 1
    assert __main__.main(["setup", "claude", "--protect", str(folder.parent)]) == 1
    assert "not inside" in capsys.readouterr().err
    assert not (folder / ".claude").exists()
    assert "There is no secret.env here yet" in cli(capsys, "setup", "claude", "--protect", "secret.env")[1]
    monkeypatch.setattr(sys, "prefix", str(folder / "uv/archive-v0/abc"))
    assert __main__.main(["setup", "claude"]) == 1
    assert "Install it, and then do this again" in capsys.readouterr().err


@pytest.fixture
def installed(monkeypatch):
    """Which coding agents are on this computer."""
    there = []
    monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}" if name in there else None)
    return there


def test_setup_finds_the_agent(folder, installed, capsys):
    start = picture(folder)
    assert __main__.main(["setup"]) == 1
    assert "found no coding agent" in capsys.readouterr().err
    installed += ["codex", "claude"]
    assert __main__.main(["setup"]) == 1
    said = capsys.readouterr().err
    assert "There are 2 coding agents" in said
    assert "setup claude" in said
    assert "setup gemini" not in said
    assert picture(folder) == start  # It didn't guess.
    installed.remove("codex")
    assert __main__.main(["setup"]) == 0
    assert "every prompt you give Claude Code" in capsys.readouterr().out


def test_remove_without_a_name_stops_all_of_them(folder, installed, capsys):
    start = picture(folder)
    for agent in ("Claude-Code", "codex", "opencode"):
        assert __main__.main(["setup", agent]) == 0
    capsys.readouterr()
    assert __main__.main(["setup", "--remove"]) == 0
    out = capsys.readouterr().out
    assert [name in out for name in _hook.AGENTS.values()] == [True, True, False, False, True]
    assert picture(folder) == start
    assert __main__.main(["setup", "--remove"]) == 1
    assert "isn't set up for a coding agent" in capsys.readouterr().err


def test_an_agent_it_does_not_know(folder, capsys):
    assert __main__.main(["setup", "cursor"]) == 1
    said = capsys.readouterr().err
    assert "in cursor, only in: claude, codex" in said
    assert "run -- COMMAND" in said


@pytest.mark.parametrize("agent", [a for a in _hook.AGENTS if a != "opencode"])  # That one has test_opencode.py.
def test_the_real_hook_commands(folder, home, agent):
    """Run what setup wrote, the way the agent runs it, in a project whose own files have the names of Python's."""
    make(folder, {"json.py": "raise SystemExit('wrong json')", "putback.py": "raise SystemExit('wrong putback')"})
    _hook.setup(agent, folder, protect=["todo.txt"])
    hooks = json.loads((folder / _hook._FILES[agent]).read_text())["hooks"]
    if agent in ("copilot", "gemini"):
        more_fields = {"timestamp": "2026-12-24T19:42:25.461Z"}
    else:
        more_fields = {"turn_id": "t1"} if agent == "codex" else {}

    def fire(name, **more):
        if agent == "gemini":
            name = {"UserPromptSubmit": "BeforeAgent", "Stop": "AfterAgent"}[name]
        hook = hooks[name][0] if agent == "copilot" else hooks[name][0]["hooks"][0]
        if agent == "copilot":
            command = [hook["exec"], *hook["args"]]
        elif os.name != "nt":
            command = ["bash", "-c", hook["command"]]
        elif agent == "gemini":
            command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", hook["command"]]
        else:
            command = hook["commandWindows"] if agent == "codex" else [hook["command"], *hook["args"]]
        more |= more_fields
        env = os.environ | {"PYTHONPATH": str(Path(putback.__file__).parent.parent)}
        done = subprocess.run(command, input=json.dumps(event(name, **more)).encode(), capture_output=True, cwd=folder, env=env, check=False)
        assert (done.returncode, done.stderr) == (0, b"")
        return json.loads(done.stdout or b"{}")

    start = picture(folder)
    assert fire("UserPromptSubmit", prompt="Fix it, señor 🙂") == {}
    (folder / "plan.md").unlink()
    put(folder / "todo.txt", "agent")
    message = fire("Stop")["message" if agent == "copilot" else "systemMessage"]
    assert "put back todo.txt" in message
    assert "deleted or emptied plan.md" in message
    assert putback.last()._data["label"] == "Fix it, señor 🙂"
    putback.undo()
    assert picture(folder) == start


# Copilot CLI and Gemini CLI


def test_the_hook_for_powershell_is_known_again():
    command = _hook._powershell(["C:\\it's here\\python.exe", "-P", "-m", "putback", "hook", "--skip=a.b c"])
    assert command == "& 'C:\\it''s here\\python.exe' -P -m putback hook '--skip=a.b c'"
    assert _hook._from_putback({"command": command})


def copilot(name, **more):
    return _hook.handle(event(name, timestamp="2026-12-24T19:42:25.461Z", **more))


def gemini(name, **more):
    return copilot({"UserPromptSubmit": "BeforeAgent", "Stop": "AfterAgent"}.get(name, name), **more)


@pytest.mark.parametrize("agent", [copilot, gemini])
def test_a_prompt_stopped_with_esc_is_not_sure(folder, agent):
    """These two don't say so, and a person may edit files before the next prompt."""
    agent("UserPromptSubmit", prompt="One")
    put(folder / "plan.md", "agent")
    put(folder / "todo.txt", "mine, after Esc")
    agent("UserPromptSubmit", prompt="Two")
    agent("Stop")
    with pytest.raises(PutbackError, match="only noticed later"):
        putback.undo()
    agent("UserPromptSubmit", prompt="Three")
    put(folder / "plan.md", "agent again")
    agent("SessionEnd")
    with pytest.raises(PutbackError, match="only noticed later"):
        putback.undo()


def test_the_agent_goes_on_without_a_prompt(folder):
    """Claude Code does that after a command with ! in front. Then it only says when it stops."""
    prompt("One")
    put(folder / "plan.md", "agent")
    stop()
    put(folder / "todo.txt", "in its answer to !ls")
    stop()
    assert labels() == [("One", 2)]
    assert "The agent went on after this prompt had ended, so edits of your own" in putback.last(folder).report()
    with pytest.raises(PutbackError, match="went on after this prompt had ended, without a new one"):
        putback.undo()
    putback.undo(force=True)
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    prompt("Two")
    put(folder / "plan.md", "agent")
    stop()
    putback.undo()  # The next one is sure again.
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


@pytest.mark.parametrize("agent", [copilot, gemini])
def test_the_session_can_start_after_its_first_prompt(folder, agent):
    agent("UserPromptSubmit", prompt="One")
    assert agent("SessionStart", source="new") == {}
    put(folder / "plan.md", "agent")
    agent("Stop")
    agent("SessionEnd")
    putback.undo()
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_copilot_looks_at_the_top_of_a_git_project(folder, capsys):
    (folder / ".git").mkdir()
    assert "in notes/" in cli(capsys, "setup", "copilot", "--folder", "old")[1]
    assert (folder / ".github/copilot/settings.local.json").exists()
    assert "in notes/ is as it was" in cli(capsys, "setup", "copilot", "--folder", "old", "--remove")[1]
    assert not (folder / ".github").exists()


def test_copilot_runs_the_hooks_of_claude_code_too(folder):
    """With both set up, everything is said twice."""
    start = picture(folder)
    for i in range(3):
        for _ in range(2):
            copilot("UserPromptSubmit", prompt=f"Prompt {i}")
        put(folder / "plan.md", f"agent {i}")
        for _ in range(2):
            copilot("Stop")
    assert labels() == [("Prompt 2", 1), ("Prompt 1", 1), ("Prompt 0", 1)]
    putback.undo(to=putback.runs()[2].id)
    assert picture(folder) == start


def test_what_each_agent_is_told(folder, capsys, monkeypatch):
    def answer(name, **more):
        text = json.dumps(event(name, prompt="x", **more))
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text.encode())))
        code, out = cli(capsys, "hook")
        assert code == 0
        return [json.loads(line) for line in out.splitlines()]

    when = {"timestamp": "2026-12-24T19:42:25.461Z"}
    for names, more in ((("UserPromptSubmit", "Stop"), {}), (("BeforeAgent", "AfterAgent"), when), (("UserPromptSubmit", "Stop"), when)):
        first, last = names
        assert answer(first, **more) == []
        (folder / "plan.md").unlink()
        (said,) = answer(last, **more)
        putback.undo()
        (told,) = answer(first, **more)
        assert answer(last, **more) == []
        if more and first == "UserPromptSubmit":
            assert said["type"] == "progress"
            assert "deleted or emptied plan.md" in said["message"]
            assert "plan.md" in told["additionalContext"]
        else:
            assert "deleted or emptied plan.md" in said["systemMessage"]
            assert told["hookSpecificOutput"]["hookEventName"] == first
            assert "plan.md" in told["hookSpecificOutput"]["additionalContext"]


def test_a_hook_never_stops_the_agent(folder, monkeypatch, capsys):
    def answer(text, *options):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text.encode())))
        return cli(capsys, "hook", *options)

    assert answer("not json") == (0, "")
    assert answer("[1]") == (0, "")
    assert answer(json.dumps(event("SomethingNew"))) == (0, "")
    assert answer("{}", "--an-option-from-the-future")[0] == 1  # 2 would refuse the person's prompt.
    code, out = answer(json.dumps(event("UserPromptSubmit", folder=Path.home())))
    assert code == 0
    assert "too much to watch" in json.loads(out)["systemMessage"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="Unix permissions")
def test_undo_in_a_sandbox_says_so_and_touches_nothing(folder, home, capsys):
    prompt()
    put(folder / "plan.md", "agent")
    stop()
    now = picture(folder)
    places = [home, *(p for p in home.rglob("*") if p.is_dir())]
    for place in places:
        place.chmod(0o500)
    try:
        assert __main__.main(["undo"]) == 1
    finally:
        for place in places:
            place.chmod(0o700)
    assert "run this outside it" in capsys.readouterr().err
    assert picture(folder) == now


def test_a_broken_copy_does_not_stop_later_prompts(folder, home):
    prompt("One")
    put(folder / "plan.md", "one")
    next((home / "runs").glob("*/before.json")).write_text("{")
    prompt("From another chat", "s2")
    put(folder / "old/k.txt", "s2")
    stop(session="s2")
    putback.undo(force=True)
    assert (folder / "old/k.txt").read_text() == "keep\n"
    assert "no undo point" in stop()
    prompt("Two")
    put(folder / "todo.txt", "two")
    assert stop() == ""
    putback.undo()
    assert (folder / "todo.txt").read_text() == "x\ny\n"


# Two chats in one folder


def test_undo_leaves_the_work_of_another_chat_alone(folder, capsys):
    prompt("Fix the tests", "s1")
    put(folder / "plan.md", "s1, before s2 began")
    prompt("Write the docs", "s2")
    put(folder / "todo.txt", "s1")
    put(folder / "old/k.txt", "s2")
    stop(session="s1")
    put(folder / "new.md", "s2, after s1 ended")
    stop(session="s2")
    docs, tests = putback.runs()
    assert sorted(docs._data["shared"]) == sorted(tests._data["shared"]) == ["old/k.txt", "todo.txt"]
    result = putback.undo()
    assert result.done == ["new.md"]
    assert sorted(result.left_alone) == ["old/k.txt", "todo.txt"]
    assert "Fix the tests" in result.left_alone["todo.txt"]
    assert "undo old/k.txt --force" in str(result)
    assert (folder / "todo.txt").read_text() == "s1"
    assert "Another chat was at work here too, so this may be its work: old/k.txt, todo.txt" in docs.report()
    assert cli(capsys, "undo", "old/k.txt", "--force")[0] == 0
    assert (folder / "old/k.txt").read_text() == "keep\n"
    result = tests.undo()
    assert "plan.md" in result.done
    assert list(result.left_alone) == ["todo.txt"]  # And old/k.txt is as it was already.


def test_going_back_over_two_chats_undoes_both(folder):
    start = picture(folder)
    prompt("One", "s1")
    put(folder / "plan.md", "1")
    prompt("Two", "s2")
    put(folder / "plan.md", "2")
    put(folder / "new.md", "2")
    stop(session="s2")
    put(folder / "plan.md", "3")
    put(folder / "todo.txt", "3")
    stop(session="s1")
    end = picture(folder)
    two, one = putback.runs()
    result = putback.undo(to=two.id)  # The run that began before it stays, and some of this can be its work.
    assert not result.done
    assert sorted(result.left_alone) == ["new.md", "plan.md"]
    result = putback.undo(to=one.id)
    assert not result.left_alone
    assert picture(folder) == start
    putback.redo()
    assert picture(folder) == end


def test_going_back_spares_an_edit_of_your_own_between_two_chats(folder):
    prompt("One", "s1")
    put(folder / "plan.md", "s1")
    stop(session="s1")
    put(folder / "plan.md", "mine")
    prompt("Two", "s2")
    put(folder / "plan.md", "s2")
    stop(session="s2")
    result = putback.undo(to=putback.runs()[1].id)
    assert (folder / "plan.md").read_text() == "mine"
    assert result.left_alone == {"plan.md": "changed after the run"}


def test_going_back_over_a_file_that_was_only_there_for_a_while(folder):
    start = picture(folder)
    prompt("Long", "s1")
    put(folder / "temp.txt", "s1")
    prompt("Short", "s2")
    (folder / "temp.txt").unlink()
    stop(session="s2")
    put(folder / "plan.md", "s1")
    stop(session="s1")
    end = picture(folder)
    first = putback.runs()[-1].id
    assert not putback.undo(to=first).left_alone
    assert picture(folder) == start
    putback.redo()
    assert picture(folder) == end
    put(folder / "temp.txt", "mine")
    putback.undo(to=first)
    assert (folder / "temp.txt").read_text() == "mine"


def test_two_chats_in_a_folder_and_one_inside_it(folder):
    inside = folder / "old"
    prompt("Around", "s1")
    _hook.handle(event("UserPromptSubmit", "s2", prompt="Inside", cwd=str(inside)))
    put(inside / "k.txt", "s2")
    put(folder / "plan.md", "s1")
    stop(session="s2", cwd=str(inside))
    stop(session="s1")
    around = putback.runs(folder)[0]
    assert around.undo().done == ["plan.md"]
    assert (inside / "k.txt").read_text() == "s2"
    around.redo()
    assert "Around" in putback.runs(inside)[0].undo().left_alone["k.txt"]


@pytest.mark.parametrize("log", [True, False])
def test_chats_after_each_other_have_nothing_to_do_with_each_other(folder, tmp_path, log):
    prompt("One", "s1")
    put(folder / "plan.md", "1")
    stop(session="s1")
    prompt("Two", "s2")
    put(folder / "plan.md", "2")
    stop(session="s2")
    assert not any(r._data["shared"] for r in putback.runs())
    chat = tmp_path / "chat.jsonl"
    put(chat, "{}")
    prompt("Closed without a word", "s3", transcript_path=str(chat) if log else None)  # Copilot CLI doesn't say where its log is.
    for minutes, sure in ((10, False), (40, log), (200, True)):
        long_ago = time.time() - minutes * 60
        os.utime(chat, (long_ago, long_ago))
        run = next(r for r in _run._all() if r.running)
        run._data["started"] = int((long_ago - 60) * 1e9)
        run._write()
        prompt("Four", "s4")
        put(folder / "plan.md", str(minutes))
        stop(session="s4")
        assert bool(putback.last()._data["shared"]) is not sure


def test_an_agent_undoes_its_own_last_prompt(folder, monkeypatch):
    prompt("Mine", "s1")
    put(folder / "plan.md", "s1")
    stop(session="s1")
    prompt("Of another chat", "s2")
    put(folder / "todo.txt", "s2")
    stop(session="s2")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    prompt("Undo that", "s1")
    assert putback.undo().done == ["plan.md"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s3")
    prompt("Undo what the last chat did", "s3")
    assert putback.undo().done == ["todo.txt"]
    with putback.start(folder, quiet=True):
        put(folder / "plan.md", "a program that the agent ran")
    assert putback.undo().done == ["plan.md"]


def test_a_file_that_another_chat_made_for_a_while(folder):
    prompt("Uses a temporary file", "s1")
    put(folder / "temp.txt", "s1")
    prompt("Two", "s2")
    (folder / "temp.txt").unlink()
    assert stop(session="s1") == ""
    prompt("Another one", "s1")  # The first one changed nothing in the end, so nothing is saved for it.
    put(folder / "plan.md", "s2")
    stop(session="s2")
    stop(session="s1")
    two = next(r for r in putback.runs() if r._data["label"] == "Two")
    assert [c.path for c in two.changes] == ["plan.md"]


@pytest.mark.parametrize("deletes", [False, True])
def test_a_prompt_that_began_while_another_chat_had_put_a_file_away(folder, tmp_path, deletes):
    """Such as with `git stash`, and then `git stash pop`."""
    before = picture(folder)
    prompt("Stashes", "s1")
    os.rename(folder / "todo.txt", tmp_path / "stash")
    prompt("Two", "s2")
    os.rename(tmp_path / "stash", folder / "todo.txt")
    put(folder / "new.txt", "s1")
    stop(session="s1")
    put(folder / "two.txt", "s2")
    if deletes:
        (folder / "todo.txt").unlink()
    stop(session="s2")
    two, first = putback.runs()
    assert ("todo.txt" in [c.path for c in two.changes]) == deletes
    after = picture(folder)
    putback.undo(to=first.id)
    assert picture(folder) == before
    putback.redo()
    assert picture(folder) == after
    two.undo("todo.txt" if deletes else "two.txt")
    assert (folder / "todo.txt").exists()


def test_the_other_agent_deletes_the_file_at_that_very_moment(folder, tmp_path, monkeypatch):
    prompt("Stashes", "s1")
    os.rename(folder / "todo.txt", tmp_path / "stash")
    prompt("Two", "s2")
    os.rename(tmp_path / "stash", folder / "todo.txt")
    real = _run.Run._start_from
    monkeypatch.setattr(_run.Run, "_start_from", lambda *given: ((folder / "todo.txt").unlink(), real(*given)))
    stop(session="s1")
    stop(session="s2")
    two = putback.last()
    assert [(c.kind, c.path) for c in two.changes] == [("deleted", "todo.txt")]
    two.undo()
    assert (folder / "todo.txt").read_text() == "x\ny\n"


def test_a_prompt_that_was_over_before_the_file_could_be_judged(folder, tmp_path):
    before = picture(folder)
    prompt("Stashes", "s1")
    os.rename(folder / "todo.txt", tmp_path / "stash")
    prompt("Two", "s2")
    os.rename(tmp_path / "stash", folder / "todo.txt")
    stop(session="s2")
    put(folder / "new.txt", "s1")
    stop(session="s1")
    two, first = putback.runs()
    assert [c.path for c in two.changes] == ["todo.txt"]
    after = picture(folder)
    assert not putback.undo(to=first.id).left_alone
    assert picture(folder) == before
    putback.redo()
    assert picture(folder) == after
    put(folder / "todo.txt", "mine")
    for force in (False, True):
        assert putback.undo(to=first.id, force=force).left_alone == {"todo.txt": "changed after the run"}
        assert (folder / "todo.txt").read_text() == "mine"


def test_a_deleted_file_can_be_the_work_of_another_chat(folder):
    prompt("One", "s1")
    prompt("Two", "s2")
    (folder / "plan.md").unlink()
    said = stop(session="s2")
    assert "This prompt, or another chat in this folder, deleted or emptied plan.md" in said
    assert "undo plan.md --force" in said


def test_protected_files_go_back_whoever_changed_them(folder):
    prompt("One", "s1", protect=["plan.md"])
    prompt("Two", "s2", protect=["plan.md"])
    put(folder / "plan.md", "agent")
    assert "put back plan.md" in stop(session="s2")
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    stop(session="s1")
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_undo_takes_back_the_whole_prompt_also_when_a_script_in_it_made_its_own_run(folder, capsys):
    start = picture(folder)
    prompt("Run my script, then tidy up")
    put(folder / "plan.md", "agent, before the script")
    with putback.start(folder, quiet=True) as script:
        put(folder / "todo.txt", "script")
    assert putback.last().id == script.id  # While the prompt is going on, the script's run is the last one that has ended.
    (folder / "old/k.txt").unlink()
    stop()
    assert [r.id for r in putback.runs()][1] == script.id
    assert "Run my script" in cli(capsys, "list")[1].splitlines()[0]
    whole = f"  (run {putback.last().id}: Run my script, then tidy up)"
    assert str(putback.undo()).splitlines()[0].endswith(whole)
    assert picture(folder) == start
    assert str(putback.redo()).splitlines()[0].endswith(whole)
    assert (folder / "todo.txt").read_text() == "script" and not (folder / "old/k.txt").exists()
    script.undo()
    assert (folder / "todo.txt").read_text() != "script" and (folder / "plan.md").read_text() == "agent, before the script"


def test_a_short_prompt_of_another_chat_stays_the_last_one(folder):
    prompt("Take your time", session="long")
    prompt("Quick", session="short")
    put(folder / "todo.txt", "short")
    stop(session="short")
    put(folder / "plan.md", "long")
    stop(session="long")
    assert [r._data["label"] for r in putback.runs()] == ["Quick", "Take your time"]


def test_runs_around_runs_come_first_and_the_rest_stay_newest_first(folder):
    def run(name, started, ended, where=folder, session="", **more):
        data = {"started": started, "ended": ended, "session": session, "state": "done", "folder": str(where), **more}
        fake = object.__new__(putback.Run)
        fake.__dict__.update(_data=data, _place=Path(name), _active=False, folder=where)
        return fake

    def order(*runs):
        return [r._place.name for r in _run._in_order(sorted(runs, key=lambda r: -r._data["started"]))]

    a, b, c = run("a", 10, 90), run("b", 20, 30), run("c", 40, 50)
    assert order(a, b, c) == ["a", "c", "b"]
    assert order(a, b, c, run("d", 95, 99), run("e", 1, 5)) == ["d", "a", "c", "b", "e"]
    assert order(a, b, run("in b", 22, 25)) == ["a", "b", "in b"]
    assert order(a, run("longer", 40, 95)) == ["longer", "a"]
    assert order(a, run("inside", 40, 50, folder / "old")) == ["a", "inside"]
    assert order(run("inside", 10, 90, folder / "old"), run("around", 40, 50)) == ["around", "inside"]
    assert order(run("late", 10, 90, late=True), b) == ["b", "late"]
    assert order(run("one", 10, 90, session="1"), run("two", 20, 30, session="2"), run("script", 40, 50)) == ["one", "script", "two"]


def test_a_protected_file_that_the_agent_made_is_taken_away(folder):
    prompt(protect=["budget.csv", "plan.md"])
    put(folder / "budget.csv", "agent")
    put(folder / "plan.md", "agent")
    assert stop() == "putback put back plan.md: protected.\nputback took away budget.csv: protected."
    said = putback.last().report()
    assert "Taken away, because it is protected: budget.csv" in said
    assert not (folder / "budget.csv").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows has other permissions")
def test_other_users_of_the_computer_cannot_look_at_the_copies(folder):
    prompt()
    assert _run.home().stat().st_mode & 0o077 == 0


def test_the_disk_fills_up_while_the_agent_works(folder, monkeypatch, capsys):
    prompt()
    (folder / "plan.md").unlink()

    def full(*given, **more):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(_run.json, "dump", full)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event("Stop", "s1")).encode())))
    assert __main__.main(["hook"]) == 0
    assert "putback can't finish this undo point. The disk that holds" in capsys.readouterr().out


ODD_NAMES = [
    *("-rf.txt", "--force", "a b.txt", "it's.txt", 'say "hi".txt', "$HOME.txt", "`id`.txt", "$(id).txt", "*.txt", "a;id.txt", "a&id.txt", "a|id", "~"),
    *("a\nb.txt", "a\tb", "back\\slash's\n.txt", "\x1b[31mred.txt", "\u202egnp.exe", "café.txt", "😀.txt", "!x", "=ls", "#x", " x ", "sub dir/-x/it's $1"),
]


@pytest.mark.skipif(os.name == "nt", reason="Windows doesn't allow most of these names")
@pytest.mark.parametrize("name", ODD_NAMES)
def test_the_command_to_copy_works_whatever_the_file_is_called(folder, name):
    file = folder / name
    file.parent.mkdir(parents=True, exist_ok=True)
    put(file, "x")
    before = picture(folder)
    prompt()
    file.unlink()
    said, hint = stop().split("\n")  # So the name of the file adds no line of its own.
    assert hint == "That works here in the chat too, with a ! in front."
    command = said.split("back: ")[1]
    assert not set(said) & {"\n", "\t", "\x1b", "\u202e"}
    for shell in filter(shutil.which, ("bash", "zsh")):
        done = subprocess.run([shell, "-c", command], capture_output=True, text=True, check=False)
        assert done.stdout.startswith("putback  put back "), (shell, command, done.stdout, done.stderr)
        assert not set(done.stdout.splitlines()[0]) & {"\t", "\x1b", "\u202e"}
        assert picture(folder) == before
        putback.redo()
        assert not file.exists()


def test_the_command_to_copy_on_windows():
    for name, there in {
        "a.txt": "a.txt",
        "sub\\é.txt": "sub\\é.txt",
        "a b.txt": '"a b.txt"',
        "a&calc.txt": '"a&calc.txt"',
        "-x": "./-x",
        "a,b": '"a,b"',
    }.items():
        assert _words.quoted(name, windows=True) == there
    for name in ("$(calc).txt", "`x.txt", "%PATH%.txt", "a\u201d;calc;\u201c.txt"):
        assert _words.quoted(name, windows=True) == "FILE"


def test_a_terminal_does_not_obey_what_is_in_a_file(folder, monkeypatch, capsys):
    prompt("Do \x1b[31mit")
    put(folder / "plan.md", "\x1b]0;title\x07\ttab\r\nover\rwrite\n")
    stop()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    said = "".join(cli(capsys, *args)[1] for args in (["diff"], ["show"], ["list"]))
    assert "\x1b" not in said
    assert "+\\x1b]0;title\\x07\ttab\r\n" in said
    assert "over\\rwrite" in said


# Protected files


def test_a_protected_file_is_put_back(folder, capsys):
    start = picture(folder)
    with putback.start(folder, protect=["plan.md", "old/", "secret.env"]) as run:
        put(folder / "plan.md", "agent")
        put(folder / "secret.env", "agent")
        (folder / "old/k.txt").rename(folder / "k.txt")
        put(folder / "todo.txt", "agent")
    said = capsys.readouterr().err
    assert "there is no secret.env in notes/ yet" in said
    assert "Put back, because it is protected: plan.md, old/k.txt\n" in said
    assert "Taken away, because it is protected: secret.env" in said
    assert {p: v for p, v in picture(folder).items() if p != "todo.txt"} == {p: v for p, v in start.items() if p != "todo.txt"}
    assert (folder / "todo.txt").read_text() == "agent"
    assert not run.undone
    run.undo()
    assert picture(folder) == start
    run.redo()  # A plain redo leaves protected files alone.
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert (folder / "todo.txt").read_text() == "agent"
    run.redo("plan.md")
    assert (folder / "plan.md").read_text() == "agent"


def test_only_a_protected_file_changed(folder, capsys):
    with putback.start(folder, protect="todo.txt") as run:
        put(folder / "todo.txt", "agent")
    assert "redo todo.txt" in capsys.readouterr().err
    assert run.undone
    assert "name it" in run.redo().note
    run.redo("todo.txt")
    assert (folder / "todo.txt").read_text() == "agent"
    assert "the agent's version is there now: todo.txt" in run.report()


def test_what_cannot_be_protected(folder, tmp_path):
    make(folder, {"node_modules/a.js": "1"})
    for bad in ("node_modules", "node_modules/a.js"):
        with pytest.raises(PutbackError, match="can't protect"):
            putback.start(folder, protect=bad)
    with pytest.raises(PutbackError, match="not inside"):
        putback.start(folder, protect=tmp_path / "elsewhere")
    with putback.start(folder, protect=folder / "plan.md", quiet=True) as run:
        put(folder / "plan.md", "agent")
    assert run.undone


def test_a_protected_file_after_a_cut_off_run_stays(folder):
    prompt(protect=["plan.md"])
    put(folder / "plan.md", "maybe mine")
    _hook.handle(event("SessionStart", source="resume"))
    assert (folder / "plan.md").read_text() == "maybe mine"
    assert "Protected, but not put back" in putback.last().report()


def test_the_agent_hears_about_protected_files(folder):
    prompt(protect=["plan.md"])
    put(folder / "plan.md", "agent")
    assert stop() == "putback put back plan.md: protected."
    assert "Don't change them" in prompt(protect=["plan.md"])["hookSpecificOutput"]["additionalContext"]


# Several runs at once


def three_runs(folder):
    pictures = [picture(folder)]
    for i in range(3):
        with putback.start(folder, quiet=True):
            put(folder / "plan.md", f"agent {i}")
            put(folder / f"new{i}.md", "x")
        pictures.append(picture(folder))
    return pictures


def test_going_back_several_runs_and_forward_again(folder, capsys):
    pictures = three_runs(folder)
    ids = [r.id for r in putback.runs()]
    code, out = cli(capsys, "undo", "--to", ids[1])
    assert code == 0
    assert "put back plan.md and took away new2.md, new1.md in notes" in out
    assert picture(folder) == pictures[1]
    assert cli(capsys, "redo")[0] == 0
    assert picture(folder) == pictures[3]
    putback.undo(to=ids[2])
    assert picture(folder) == pictures[0]
    assert "already put back" in putback.undo(to=ids[2]).note
    putback.redo()
    assert picture(folder) == pictures[3]


def test_going_back_spares_later_edits(folder):
    three_runs(folder)
    put(folder / "plan.md", "mine")
    result = putback.undo(to=putback.runs()[2].id)
    assert (folder / "plan.md").read_text() == "mine"
    assert list(result.left_alone) == ["plan.md"]
    assert not list(folder.glob("new*.md"))


def test_one_file_from_several_runs(folder):
    three_runs(folder)
    putback.undo("plan.md", to=putback.runs()[2].id)
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert len(list(folder.glob("new*.md"))) == 3


def test_it_says_which_run_changed_a_file(folder):
    three_runs(folder)
    with pytest.raises(PutbackError, match=f"undo new0.md --run {putback.runs()[2].id}"):
        putback.undo("new0.md")


def test_what_was_not_covered_and_is_gone(folder):
    (folder / "data").mkdir()
    put(folder / "data/big.bin", "x")
    (folder / "node_modules").mkdir()
    prompt(skip=["data"])
    (folder / "data/big.bin").unlink()
    (folder / "data").rmdir()
    (folder / "node_modules").rmdir()  # Tools can build that one again.
    assert stop() == "This prompt deleted data, which putback has no copy of, so it can't put that back."
    prompt(skip=["data"])
    (folder / "data").mkdir()
    put(folder / "plan.md", "agent")
    assert stop() == ""
    with putback.start(folder, skip="data", quiet=True) as run:
        (folder / "data").rmdir()
    assert "Gone now, and there is no copy to put back: data" in run.report()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_deleted_env_file_is_told_though_git_ignores_it(folder):
    subprocess.run(["git", "init", "-q"], check=True)
    put(folder / ".gitignore", ".env*\nbuild\n")
    for name in (".env.local", "build"):
        put(folder / name, "x")
    prompt()
    (folder / "build").unlink()
    (folder / ".env.local").unlink()
    assert stop().startswith("This prompt deleted or emptied .env.local. To put it back:")


def test_the_list(folder, capsys, tmp_path, monkeypatch):
    prompt("Write a plan")
    put(folder / "plan.md", "agent")
    stop()
    out = cli(capsys, "list")[1]
    assert "1 change" in out
    assert out.rstrip().endswith("Write a plan")
    monkeypatch.chdir(tmp_path)
    assert "There is one for notes/:" in cli(capsys, "list")[1]
    assert str(folder) in cli(capsys, "list", "--all")[1]


def test_the_list_of_a_file(folder, capsys):
    prompt("Change it")
    put(folder / "plan.md", "agent")
    stop()
    prompt("Something else")
    put(folder / "todo.txt", "agent")
    put(folder / "old/k.txt", "agent")
    stop()
    prompt("Delete it")
    (folder / "plan.md").unlink()
    stop()
    code, out = cli(capsys, "list", "plan.md")[:2]
    lines = out.splitlines()
    assert code == 0 and len(lines) == 4
    assert " deleted " in lines[0] and lines[0].endswith("Delete it")
    assert " changed " in lines[1] and lines[1].endswith("Change it")
    assert lines[3].endswith("undo plan.md --to ID")
    assert " 1 change " in cli(capsys, "list", "old")[1]
    assert cli(capsys, "list", "new.md")[:2] == (1, "No saved run changed new.md.\n")
    cli(capsys, "undo", "plan.md", "--to", lines[1].split()[0])
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert (folder / "todo.txt").read_text() == "agent"


def test_a_long_list_is_cut(folder, capsys):
    for i in range(23):
        prompt(f"Prompt {i}.")
        put(folder / "plan.md", str(i))
        stop()
    lines = cli(capsys, "list")[1].splitlines()
    assert len(lines) == 21 and lines[0].endswith("Prompt 22.")
    assert lines[-1] == f"And 3 older runs: {_words.command('list --older')}"
    assert len(cli(capsys, "list", "--older")[1].splitlines()) == 23
    assert "And 3 older runs: " + _words.command("list plan.md --older") in cli(capsys, "list", "plan.md")[1]


# Random chats: undo gives back exactly what was there, and without force it never takes away what a person wrote.


def damage(rng, folder, who):
    names = ["plan.md", "todo.txt", "old/k.txt", "a.txt", "sub/b.txt", "sub/deep/c.txt"]
    for _ in range(rng.randint(0, 3)):
        path = folder / rng.choice(names)
        if rng.random() < 0.3 and path.is_file():
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            put(path, f"{who} {rng.random()}")


@pytest.mark.parametrize("seed", range(40))
def test_random_chats(folder, seed, monkeypatch):
    rng = random.Random(seed)
    if seed % 2:
        monkeypatch.setattr(_run, "_SETTLED", -(10**12))
    working = lost = False
    for step in range(25):
        do = rng.choice(["prompt", "agent", "agent", "stop", "lost", "mine", "undo", "undo run", "to", "force", "redo"])
        now = picture(folder)
        if do == "prompt" and not working:
            if lost:
                _hook.handle(event("SessionStart", source="resume"))
            prompt(str(step))
            working, lost = True, False
        elif do == "agent" and working:
            damage(rng, folder, "agent")
        elif do == "stop" and working:
            stop()
            working = False
        elif do == "lost":
            if working and rng.random() < 0.5:
                lost, working = True, False
            elif working:
                prompt(f"{step} on top")
        elif do == "mine" and not working:
            damage(rng, folder, "mine")
        elif do in ("undo", "undo run", "to", "force") and putback.runs():
            run = rng.choice(putback.runs())
            try:
                if do == "undo":
                    result = putback.undo()
                elif do == "force":
                    result = run.undo(force=True)
                else:
                    result = putback.undo(to=run.id) if do == "to" else run.undo()
            except PutbackError:
                assert picture(folder) == now
                continue
            after = picture(folder)
            if do != "force":
                for path, what in now.items():
                    if what[0] == "file" and what[1].startswith(b"mine"):
                        assert after.get(path, [0, 0])[1] == what[1], (path, result)
            if not result.note and result.done:
                putback.redo()
                back = picture(folder)
                assert {p: v for p, v in back.items() if v[0] == "file"} == {p: v for p, v in now.items() if v[0] == "file"}
        elif do == "redo" and putback.runs():
            putback.redo()
    # From here on nobody interferes, so each prompt goes back to exactly where it began.
    stop("SessionEnd")
    pictures = [picture(folder)]
    for i in range(3):
        prompt(f"last {i}")
        damage(rng, folder, "agent")
        put(folder / "always.txt", f"agent {i}")
        stop()
        pictures.append(picture(folder))
    ids = [r.id for r in putback.runs()][:3]
    for i, name in enumerate(ids):
        putback.undo(to=name)
        assert picture(folder) == pictures[2 - i]


# Another program has a file of putback's open, such as a virus scanner, or a second putback. Windows then refuses to replace it.


def test_the_end_of_a_prompt_while_another_program_reads_the_record(folder):
    """On Windows this fails without trying again. Elsewhere it never did."""
    prompt()
    put(folder / "plan.md", "agent")
    record = next(_run.home().glob("runs/*/run.json"))
    with open(record, encoding="utf-8") as reader:
        threading.Timer(0.5, reader.close).start()
        assert stop() == ""
    assert labels() == [("do it", 1)]
    putback.undo()
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_trying_again_ends(folder, monkeypatch):
    monkeypatch.setattr(_files, "_WINDOWS", True)
    tries = []

    def busy(times):
        tries.append(1)
        if len(tries) <= times:
            raise PermissionError(13, "in use")
        return "done"

    assert _files.patiently(busy, 3) == "done"
    with pytest.raises(PermissionError):
        _files.patiently(busy, 10**9, seconds=0.1)
    monkeypatch.setattr(_files, "_WINDOWS", False)
    tries.clear()
    with pytest.raises(PermissionError):
        _files.patiently(busy, 1)
    assert len(tries) == 1


def test_a_record_that_cannot_be_read_is_not_taken_for_a_start_that_was_killed(folder, home):
    prompt()
    put(folder / "plan.md", "agent")
    stop()
    place = next((home / "runs").iterdir())
    record = (place / "run.json").read_bytes()
    (place / "run.json").write_bytes(b"\xff")
    killed = home / "runs" / "20260101-000000-abcdef-0123456789"
    (killed / "before").mkdir(parents=True)
    old = time.time() - 40 * 86400
    for one in (place, killed):
        os.utime(one, (old, old))
    (home / "swept").unlink(missing_ok=True)
    _run._sweep()
    assert (place.exists(), killed.exists()) == (True, False)
    (place / "run.json").write_bytes(record)
    putback.undo()
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
