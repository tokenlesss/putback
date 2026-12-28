"""The first minutes with putback: nothing to undo yet, the wrong folder, or a command that isn't on the PATH."""

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from conftest import make, put

import putback
from putback import PutbackError, __main__, _hook, _words

UNIX = os.name != "nt"


@pytest.fixture
def on_path(monkeypatch):
    """Which programs there are."""
    there = set()
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}" if name in there else None)
    return there


def said(capsys, *args):
    __main__.main([*args])
    out = capsys.readouterr()
    return (out.out + out.err).removeprefix("putback  ").rstrip("\n").split("\n")


def start_of(command):
    return subprocess.run([*shlex.split(command, posix=UNIX), "--version"], capture_output=True, text=True, check=False).stdout.strip()


def test_the_name_alone_when_it_is_on_the_path(on_path):
    on_path.add("putback")
    assert _words.command("undo") == "putback undo"


def test_the_whole_path_when_it_is_not(on_path, tmp_path, monkeypatch):
    bin_ = tmp_path / "user" / "env" / "bin"
    monkeypatch.setattr(sysconfig, "get_path", lambda name, scheme=None: str(bin_ if scheme == "user-made-up" else tmp_path / "none"))
    monkeypatch.setattr(sysconfig, "get_preferred_scheme", lambda key: "user-made-up")
    assert start_of(_words.command("")) == putback.__version__  # There is no such program, so it is this Python with -m.
    make(bin_, {"putback": "", "putback.exe": ""})
    assert _words.command("undo") == ("~/env/bin/putback undo" if UNIX else f"{bin_}\\putback.exe undo")


@pytest.mark.skipif(not UNIX, reason="uv makes a copy there, not a link")
def test_the_link_that_uv_makes(on_path, tmp_path, monkeypatch):
    make(tmp_path / "tools", {"putback": ""})
    make(tmp_path / "user/.local/bin", {"putback": "another one"})
    monkeypatch.setattr(sysconfig, "get_path", lambda name, scheme=None: str(tmp_path / "tools"))
    assert _words.command("undo") == f"{tmp_path}/tools/putback undo"
    (tmp_path / "user/.local/bin/putback").unlink()
    (tmp_path / "user/.local/bin/putback").symlink_to(tmp_path / "tools/putback")
    assert _words.command("undo") == "~/.local/bin/putback undo"


@pytest.mark.skipif(UNIX, reason="only Windows can't start a program with a space in its path in all of its shells")
def test_a_space_in_the_path_on_windows(on_path, tmp_path, monkeypatch):
    make(tmp_path / "Jane Doe", {"putback.exe": ""})
    monkeypatch.setattr(sysconfig, "get_path", lambda name, scheme=None: str(tmp_path / "Jane Doe"))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Jane Doe" / "python.exe"))
    assert _words.command("undo") == "python -m putback undo"


@pytest.mark.skipif(not UNIX, reason="Windows has other signs")
def test_a_path_that_a_shell_would_read_as_something_else(on_path, tmp_path, monkeypatch):
    place = tmp_path / "user" / "my $HOME; `x`"
    make(place, {"putback": "#!/bin/sh\necho it was $1\n"})
    (place / "putback").chmod(0o755)
    monkeypatch.setattr(sysconfig, "get_path", lambda name, scheme=None: str(place))
    assert subprocess.run(["sh", "-c", _words.command("undo")], capture_output=True, text=True, check=False).stdout == "it was undo\n"


@pytest.mark.parametrize("command", [[], ["undo"], ["redo"], ["diff"], ["list"]])
def test_nothing_to_undo_yet(folder, capsys, on_path, command):
    on_path |= {"putback", "claude"}
    assert said(capsys, *command) == [
        "There is no undo point for notes/ yet.",
        "",
        "For every prompt in Claude Code:      putback setup claude",
        "For one run of any agent or command:  putback run -- COMMAND",
    ]
    on_path.add("codex")
    assert said(capsys, *command)[2] == "For every prompt in your coding agent:  putback setup"


def test_the_wrong_folder(folder, tmp_path, capsys, on_path, monkeypatch):
    on_path |= {"putback"}
    for name in ("shop", "work/blog"):
        place = tmp_path / name
        make(place, {"a.txt": "1"})
        monkeypatch.chdir(place)
        with putback.start(place, quiet=True):
            put(place / "a.txt", "agent")
    (tmp_path / "work/other").mkdir()
    monkeypatch.chdir(tmp_path / "work/other")
    lines = said(capsys, "undo")
    assert lines[2].split(":  ")[0] == "There is one for blog/"
    assert lines[2].split(":")[1].strip().startswith("cd ")
    assert lines[3].split(":  ")[0] == "For every folder"
    assert lines[3].endswith("  putback list --all")
    if UNIX:
        done = subprocess.run(["sh", "-c", f"{lines[2].split(':  ')[1].strip()} && pwd"], capture_output=True, text=True, check=False)
        assert Path(done.stdout.strip()).samefile(tmp_path / "work/blog")
    shutil.rmtree(tmp_path / "work/blog")
    assert "There is one for shop/" in said(capsys, "undo")[2]
    assert "list --all" not in "".join(said(capsys, "undo"))
    shutil.rmtree(tmp_path / "shop")
    assert "There is one for" not in "".join(said(capsys, "undo"))


def test_one_further_down_is_likelier_than_the_newest(folder, tmp_path, capsys, monkeypatch):
    make(tmp_path / "elsewhere", {"a.txt": "1"})
    for place in (folder, tmp_path / "elsewhere"):
        monkeypatch.chdir(place)
        with putback.start(place, quiet=True):
            put(place / "a.txt", "agent")
    monkeypatch.chdir(folder.parent)
    assert "There is one for notes/" in said(capsys)[2]


def test_a_new_terminal_starts_in_the_home_folder(folder, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path / "user")
    assert said(capsys, "undo") == ["There is no undo point for your home folder itself. Go to the folder of a project first."]
    monkeypatch.chdir(folder)
    with putback.start(folder, quiet=True):
        put(folder / "a.txt", "agent")
    monkeypatch.chdir(tmp_path / "user")
    first, empty, there = said(capsys, "undo")
    assert (first, empty) == ("There is no undo point for your home folder itself.", "")
    assert there.startswith("There is one for notes/:  cd ")


@pytest.mark.parametrize(("place", "how"), [("uv/archive-v0/Ab12", "uv tool"), ("pipx/.cache/ab12", "pipx")])
def test_from_a_temporary_place(folder, monkeypatch, place, how):
    monkeypatch.setattr(sys, "prefix", str(Path("/x", place)))
    with pytest.raises(PutbackError, match=f"do this again: {how} install putback$"):
        _hook.setup("claude", folder)


def test_a_word_for_stopping(capsys):
    with pytest.raises(SystemExit):
        __main__.main(["uninstall"])
    assert "To stop the undo points for your prompts: " in capsys.readouterr().err


def test_the_help_names_every_command_once(capsys):
    with pytest.raises(SystemExit):
        __main__.main(["--help"])
    text = capsys.readouterr().out
    assert text.count("putback forget") == 1
    assert "positional arguments" not in text


def test_async_with(folder, capsys):
    async def go(fail):
        async with putback.start(folder, undo_on_error=fail) as run:
            put(folder / "plan.md", "agent")
            if fail:
                raise ValueError
        return run

    assert [c.path for c in asyncio.run(go(False)).changes] == ["plan.md"]
    putback.undo()
    with pytest.raises(ValueError):
        asyncio.run(go(True))
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_a_file_instead_of_a_folder(folder):
    with pytest.raises(PutbackError, match=r"plan\.md is a file. Give the folder it is in"):
        putback.start("plan.md")
