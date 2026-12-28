"""One setup for all projects, next to a project that has its own."""

import json
import os
import random
import shlex
import stat
import subprocess
import sys
import time

import pytest
from conftest import make, picture, put
from test_opencode import AROUND, needs_node, run_node
from test_prompts import event

import putback
from putback import __main__, _hook, _run

GLOBAL = {
    "claude": ".claude/settings.json",
    "codex": ".codex/hooks.json",
    "copilot": ".copilot/settings.json",
    "gemini": ".gemini/settings.json",
    "opencode": "opencode/plugins/putback.js",
}


@pytest.fixture
def user(tmp_path):
    return tmp_path / "user"


def file_of(agent, user, tmp_path):
    return (tmp_path / "config" if agent == "opencode" else user) / GLOBAL[agent]


def cli(capsys, *args):
    code = __main__.main(list(args))
    return code, "".join(capsys.readouterr())


def ask(everywhere, text="do it", name="UserPromptSubmit", session="s1", **more):
    return _hook.handle(event(name, session, prompt=text, **more), everywhere=everywhere).get("systemMessage", "")


def stop(everywhere, name="Stop", **more):
    return _hook.handle(event(name, **more), everywhere=everywhere).get("systemMessage", "")


def runs():
    return [(r._data["label"], "all" if r._data["everywhere"] else "own", r.running, sorted(c.path for c in r.changes)) for r in putback.runs()]


@pytest.mark.parametrize("agent", _hook.AGENTS)
def test_set_up_once_for_all_projects(folder, home, user, tmp_path, agent, capsys):
    code, said = cli(capsys, "setup", agent, "--everywhere", "--protect", ".env", "--skip", "data")
    file = file_of(agent, user, tmp_path)
    assert (code, str(file) in said, "every project on this computer" in said) == (0, True, True)
    text = file.read_text(encoding="utf-8")
    assert all(part in text for part in ("--everywhere", "--protect=.env", "--skip=data", "--max-gb=0.5"))
    assert not (folder / _hook._FILES[agent]).exists()
    assert list((home / "runs").iterdir()) == []  # The first copy was only to try it.
    assert _hook.which(None, folder, remove=True, everywhere=True) == [agent]
    # Here, in the project, there is nothing to remove. It says what there is.
    code, said = cli(capsys, "setup", agent, "--remove")
    assert "isn't set up" in said and f"setup {agent} --everywhere --remove" in said
    assert "setup --everywhere --remove" in cli(capsys, "setup", "--remove")[1]
    code, said = cli(capsys, "setup", "--everywhere", "--remove")
    assert (code, file.exists(), "any more" in said) == (0, False, True)
    assert "for all projects" in cli(capsys, "setup", "--everywhere", "--remove")[1]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such permissions")
def test_other_settings_and_their_permissions_stay(folder, user, capsys):
    file = user / ".claude/settings.json"
    make(user, {".claude/settings.json": json.dumps({"env": {"KEY": "secret"}, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}})})
    before = json.loads(file.read_text())
    file.chmod(0o600)
    cli(capsys, "setup", "claude", "--everywhere")
    cli(capsys, "setup", "claude", "--everywhere")  # Twice is the same as once.
    now = json.loads(file.read_text())
    assert (now["env"], len(now["hooks"]["Stop"]), stat.S_IMODE(file.stat().st_mode)) == (before["env"], 2, 0o600)
    cli(capsys, "setup", "claude", "--everywhere", "--remove")
    assert (json.loads(file.read_text()), stat.S_IMODE(file.stat().st_mode)) == (before, 0o600)


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a folder that can't be written to")
def test_settings_that_cannot_be_written(folder, user, capsys):
    make(user, {".claude/settings.json": "{}"})
    (user / ".claude").chmod(0o500)
    code, said = cli(capsys, "setup", "claude", "--everywhere")
    (user / ".claude").chmod(0o700)
    assert code == 1
    assert "can't write" in said


def test_a_linked_settings_file_stays_a_link(folder, user, tmp_path, capsys):
    make(tmp_path, {"dotfiles/claude.json": "{}"})
    (user / ".claude").mkdir()
    try:
        (user / ".claude/settings.json").symlink_to(tmp_path / "dotfiles/claude.json")
    except OSError:
        pytest.skip("no links here")
    cli(capsys, "setup", "claude", "--everywhere")
    assert "--everywhere" in (tmp_path / "dotfiles/claude.json").read_text()
    cli(capsys, "setup", "claude", "--everywhere", "--remove")
    assert (user / ".claude/settings.json").is_symlink()
    assert json.loads((tmp_path / "dotfiles/claude.json").read_text()) == {}


def test_it_says_when_it_depends_on_a_folder_somebody_can_delete(folder, monkeypatch, capsys):
    monkeypatch.setattr(_hook.sys, "base_prefix", "/usr")
    for prefix, said in (
        ("/work/shop/.venv", True),
        ("/home/x/.local/pipx/venvs/putback", False),
        ("/home/x/.local/share/uv/tools/putback", False),
        ("/usr", False),
    ):
        monkeypatch.setattr(_hook.sys, "prefix", prefix)
        assert ("If you ever delete that folder" in cli(capsys, "setup", "claude", "--everywhere")[1]) == said
        assert "If you ever delete that folder" not in cli(capsys, "setup", "claude")[1]


@pytest.mark.parametrize("command", [[], ["undo"], ["diff"]])
def test_before_the_first_prompt_it_says_that_it_is_ready(folder, user, command, capsys, monkeypatch):
    assert "There is no undo point for notes/ yet" in cli(capsys, *command)[1]
    make(folder, {".claude/settings.local.json": json.dumps({"permissions": {"allow": ["Bash(putback hook)"]}})})
    assert "There is no undo point for notes/ yet" in cli(capsys, *command)[1]  # That is only a permission.
    _hook.setup("claude", folder)
    code, said = cli(capsys, *command)
    assert (code, "It is set up for Claude Code, but no prompt in notes/ has changed a file yet" in said) == (1, True)
    monkeypatch.chdir(folder / "old")
    assert "It is set up for Claude Code" in cli(capsys, *command)[1]
    _hook.remove("claude", folder)
    _hook.setup("claude", everywhere=True)
    _hook.setup("codex", everywhere=True)
    assert "Claude Code and Codex, but no prompt in old/" in (said := cli(capsys, *command)[1])
    assert "/hooks" in said
    (user / ".claude/settings.json").write_text("{ broken")
    assert "It is set up for Codex" in cli(capsys, *command)[1]
    monkeypatch.chdir(user)
    assert "Go to the folder of a project first" in cli(capsys, *command)[1]


def test_it_sets_up_every_agent_it_finds(folder, user, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(_hook.shutil, "which", lambda name: name if name in ("claude", "gemini") else None)
    code, said = cli(capsys, "setup", "--everywhere")
    assert (code, "Claude Code" in said, "Gemini CLI" in said) == (0, True, True)
    assert [a for a in GLOBAL if file_of(a, user, tmp_path).exists()] == ["claude", "gemini"]


def test_what_does_not_go_together(folder, capsys):
    assert "leave --folder out" in cli(capsys, "setup", "claude", "--everywhere", "--folder", str(folder / "old"))[1]
    assert "a name that counts in every project" in cli(capsys, "setup", "claude", "--everywhere", "--protect", str(folder / "plan.md"))[1]


def test_every_prompt_in_every_folder(folder, tmp_path, monkeypatch):
    other = tmp_path / "work" / "other"
    make(other, {"a.txt": "a\n"})
    for root, name in ((folder, "plan.md"), (other, "a.txt")):
        monkeypatch.chdir(root)
        start = picture(root)
        assert ask(True, session=str(root)) == ""
        put(root / name, "agent")
        stop(True, session=str(root))
        assert runs() == [("do it", "all", False, [name])]
        putback.undo()
        assert picture(root) == start


def test_a_protected_name_guards_the_files_that_were_there(folder):
    """In a new project the agent may have to make an .env. One that was there is somebody's."""
    how = {"protect": [".env"], "everywhere": True}
    _hook.handle(event("UserPromptSubmit", prompt="Start a project"), **how)
    put(folder / ".env", "KEY=\n")
    assert _hook.handle(event("Stop"), **how) == {}
    assert (folder / ".env").read_text() == "KEY=\n"
    put(folder / ".env", "KEY=secret\n")
    _hook.handle(event("UserPromptSubmit", prompt="Go on"), **how)
    put(folder / ".env", "KEY=\n")
    assert "put back .env: protected" in _hook.handle(event("Stop"), **how)["systemMessage"]
    assert (folder / ".env").read_text() == "KEY=secret\n"
    told = _hook.handle(event("UserPromptSubmit", prompt="And more"), **how)["hookSpecificOutput"]["additionalContext"]
    assert "protected by putback" in told


def test_the_agent_undoes_something_and_goes_on(folder):
    ask(True)
    put(folder / "plan.md", "wrong")
    putback.undo(force=True)  # During the prompt.
    put(folder / "plan.md", "right")
    stop(True)
    assert runs()[0] == ("do it", "all", False, ["plan.md"])
    putback.undo()
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


# A folder that is not one to cover


FROM = {
    "claude": {},
    "codex": {"turn_id": "1"},
    "copilot": {"timestamp": 1},
    "gemini": {"timestamp": 1},
    "opencode": {"agent": "opencode"},
}


@pytest.mark.parametrize("agent", _hook.AGENTS)
def test_the_home_folder_is_left_out_and_it_says_so_once(folder, home, user, agent):
    _hook.setup(agent, everywhere=True)  # For Codex and Gemini, this file is also what a project in the home folder would have.
    begins, ends = ("BeforeAgent", "AfterAgent") if agent == "gemini" else ("UserPromptSubmit", "Stop")
    more = FROM[agent] | {"cwd": str(user)}
    locks = set((home / "locks").iterdir())
    stop(True, "SessionStart", source="startup", **more)
    said = ask(True, name=begins, **more)
    assert "no undo points in this chat" in said
    assert "home folder" in said
    assert f"Open {_hook.AGENTS[agent]} in the folder of a project" in said
    put(user / "notes.txt", "agent")
    assert (stop(True, ends, **more), ask(True, name=begins, **more), stop(True, "SessionEnd", **more)) == ("", "", "")
    assert "no undo points" in ask(True, name=begins, session="another chat", **more)
    assert list((home / "runs").iterdir()) == []
    assert set((home / "locks").iterdir()) == locks  # Every project in it would have to wait for that one.


def test_a_folder_with_too_many_files(folder, monkeypatch):
    monkeypatch.setattr(_run, "_EVERYWHERE_MOST", 20)
    make(folder, {f"many/{i}.txt": "x" for i in range(300)})
    looked, real = [], _run._files.entry
    with monkeypatch.context() as patch:
        patch.setattr(_run._files, "entry", lambda *a: looked.append(a) or real(*a))
        said = ask(True)
    assert len(looked) < 30  # It doesn't look at the rest, which can be a million.
    assert "notes/ holds more than 20 files" in said
    assert "setup claude" in said  # With a setup of its own it works.
    assert ask(True) == ""
    ask(False)
    put(folder / "plan.md", "agent")
    stop(True)
    stop(False)
    assert runs() == [("do it", "own", False, ["plan.md"])]


def test_the_project_has_its_own_setup_where_the_other_one_refuses(folder, monkeypatch):
    """The one for all projects can be the first to hear of the prompt. Then it must not say that there is no undo."""
    _hook.setup("claude", folder)
    monkeypatch.setattr(_run, "_EVERYWHERE_MOST", 1)
    assert ask(True) == ""
    assert "no undo points" in ask(True, turn_id="1", session="codex")  # The setup for Claude Code doesn't count for Codex.


def test_too_much_to_copy(folder, monkeypatch):
    monkeypatch.setattr(_run._files, "can_clone", lambda *_: False)
    with open(folder / "video.mp4", "wb") as file:
        file.truncate(60_000_000)
    said = _hook.handle(event("UserPromptSubmit", prompt="x"), max_gb=0.05, everywhere=True)["systemMessage"]
    assert "holds 60 MB, and the limit is 0.05 GB" in said
    assert "skip=" not in said  # That is for Python programs.


def test_nothing_is_downloaded_from_icloud(folder, monkeypatch):
    real = _run._files.entry
    monkeypatch.setattr(_run._files, "entry", lambda st, path: real(st, path) | ({"cloud": True, "size": 70_000_000} if str(path).endswith("plan.md") else {}))
    said = ask(True)
    assert "70 MB in notes/ is only in iCloud" in said


# Together with a project's own setup


@pytest.mark.parametrize("order", [(True, False), (False, True)])
def test_both_make_one_undo_point(folder, order):
    start = picture(folder)
    for number in (1, 2):
        for everywhere in order:
            ask(everywhere, f"prompt {number}")
        put(folder / "plan.md", f"agent {number}")
        for everywhere in order:
            stop(everywhere)
    assert runs() == [("prompt 2", "own", False, ["plan.md"]), ("prompt 1", "own", False, ["plan.md"])]
    putback.undo(to=putback.runs()[-1].id)  # Without force.
    assert picture(folder) == start


def test_both_count_a_prompt_once(folder, monkeypatch):
    counted = []
    monkeypatch.setattr(_hook._usage, "count", lambda what: counted.append(what))
    for order in ((True, False), (False, True)):
        for everywhere in order:
            ask(everywhere, str(order))
    assert [what for what in counted if "runs" in what] == [{"runs": 1, "claude": 1}] * 2


def test_the_own_setup_is_stopped_during_a_chat(folder):
    ask(False)
    ask(True)
    stop(True)  # The own one doesn't hear this any more.
    assert runs()[0][1:3] == ("own", True)
    ask(True)  # The same words, a while later.
    assert runs()[0][1:3] == ("own", True)
    late = putback.runs()[0]
    late._data["started"] = time.time_ns() - _hook._SAME_PROMPT
    late._write()
    ask(True)
    assert runs()[0][1:3] == ("all", True)


def test_the_same_words_twice_with_a_name_for_each_prompt(folder):
    ask(False, "continue", prompt_id="1")
    ask(True, "continue", prompt_id="1")
    ask(True, "continue", prompt_id="2")
    assert runs()[0][1:3] == ("all", True)


def test_closing_the_agent_ends_what_either_of_them_began(folder):
    ask(False)
    put(folder / "plan.md", "agent")
    stop(True, "SessionEnd")
    assert runs() == [("do it", "own", False, ["plan.md"])]


@pytest.mark.parametrize("seed", range(40))
def test_any_order_with_setups_that_come_and_go(folder, seed):
    """The model in TLA+ says that this holds. Here it is the real code."""
    dice, loaded, start, step = random.Random(seed), {True, False}, picture(folder), 0
    for number in range(6):
        if dice.random() < 0.4:
            loaded = set(dice.choice([(True,), (False,), (True, False)]))
        for everywhere in dice.sample(sorted(loaded), len(loaded)):
            if number == 0:
                stop(everywhere, "SessionStart", source="startup")
            ask(everywhere, f"p{number}", prompt_id=str(number))
        at_work = [r for r in putback.runs() if r.running]
        assert [r._data["label"] for r in at_work] == [f"p{number}"]
        put(folder / "plan.md", f"{number}")
        for everywhere in dice.sample(sorted(loaded), len(loaded)):
            stop(everywhere)
            step += 1
        assert [r for r in putback.runs() if r.running] == []
    assert [r._data["label"] for r in putback.runs()] == [f"p{n}" for n in (5, 4, 3, 2, 1, 0)]
    putback.undo(to=putback.runs()[-1].id)
    assert picture(folder) == start


@pytest.mark.parametrize("agent", ["codex", "opencode"])
def test_in_a_folder_inside_a_project_with_its_own_setup(folder, user, agent):
    """Both have to mean the same folder. And the hooks in the home folder are not those of a project."""
    _hook.setup(agent, everywhere=True)
    more = {"agent": "opencode"} if agent == "opencode" else {"turn_id": "1"}
    inside = {"cwd": str(folder / "old")} | more
    assert _hook._project(event("UserPromptSubmit") | inside) == _run._files.true_path(folder / "old")
    _hook.setup(agent, folder)
    assert _hook._project(event("UserPromptSubmit") | inside) == _run._files.true_path(folder)
    make(user, {"project/a.txt": "a"})
    assert _hook._project(event("UserPromptSubmit") | more | {"cwd": str(user / "project")}) == _run._files.true_path(user / "project")


# What is kept


def test_old_runs_of_all_projects_are_forgotten(folder, home, tmp_path):
    for everywhere in (True, False):
        ask(everywhere, str(everywhere))
        put(folder / "plan.md", str(everywhere))
        stop(everywhere)
    old = time.time_ns() - 31 * _run._DAY
    for run in putback.runs():
        run._data["started"] = old
        run._write()
    (home / "refused").mkdir()
    (home / "refused" / "chat").touch()
    os.utime(home / "refused" / "chat", ns=(old, old))
    (home / "swept").unlink(missing_ok=True)
    _run._sweep()
    assert [label for label, *_ in runs()] == ["False"]  # Of a project somebody chose, the newest 50 stay.
    assert list((home / "refused").iterdir()) == []


# OpenCode


@needs_node
@pytest.mark.parametrize("version", ["1", "2"])
@pytest.mark.parametrize("own", [False, True])
def test_opencode_with_two_projects_open(folder, tmp_path, version, own):
    other = tmp_path / "work" / "other"
    make(other, {"a.txt": "a\n"})
    before = picture(folder), picture(other)
    _hook.setup("opencode", everywhere=True)
    if own:
        _hook.setup("opencode", other)
        assert '"putback"' in (other / _hook._FILES["opencode"]).read_text(encoding="utf-8")
    plugin = _hook._settings("opencode", ".", True)
    there = json.dumps(str(other))
    too = f"all.push(await start({json.dumps(str(other / _hook._FILES['opencode']))}, {there}))" if own else ""
    what = f"""
        all.push(await start(file, {there})); {too}
        const names = [(await load(file)).id, "putback"] // The second is that of a project's own. OpenCode takes only one of two with the same name.
        if (names[0] === names[1]) throw new Error("the same name")
        const there = all.slice(1)
        await prompt("main", "Here"); all[0].starts("main")
        for (const one of there) await one.prompt("other", "There")
        for (const one of there) one.starts("other")
        await wait(100); write("plan.md", "agent"); write({there} + "/a.txt", "agent")
        all[0].ends("main"); for (const one of there) one.ends("other", "succeeded")
        await wait(700); await ended()
    """
    run_node(tmp_path, AROUND + what + "\nawait close()\nprocess.exit(0)\n", plugin, version, folder)
    kinds = {(r.folder.name, r._data["label"], r._data["everywhere"], r.running) for r in putback.runs()}
    assert kinds == {("notes", "Here", True, False), ("other", "There", not own, False)}
    putback.undo(folder=folder)
    putback.undo(folder=other)
    if own:
        _hook.remove("opencode", other)
    assert (picture(folder), picture(other)) == before


def test_the_command_runs_as_the_agent_runs_it(folder, user):
    """From the file, in another program."""
    _hook.setup("claude", everywhere=True)
    hook = json.loads((user / ".claude/settings.json").read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    command = [hook["command"], *hook["args"]] if "args" in hook else shlex.split(hook["command"])
    env = os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run(command, input=json.dumps(event("UserPromptSubmit", prompt="Hi")).encode(), env=env, capture_output=True, check=False)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert runs() == [("Hi", "all", True, [])]
