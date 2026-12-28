"""putback as a plugin of Claude Code and Codex."""

import json
import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import make, picture, put
from test_prompts import event

import putback
from putback import _hook, _plugin, _run, _words

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin"
needs_sh = pytest.mark.skipif(os.name == "nt", reason="On Windows, it depends on Git Bash")
SETUPS = {"own": {}, "all": {"everywhere": True}, "plugin": {"everywhere": True, "plugin": True}}


@pytest.fixture(autouse=True)
def in_the_chat(monkeypatch):
    monkeypatch.setattr(_words, "CHAT", "")


def ask(setup, text, name="UserPromptSubmit", **more):
    return _hook.handle(event(name, prompt=text, **more), **SETUPS[setup])


def call(folder, *args, path=None, **more):
    """The way the agent calls it. An event if there is one, or else a command."""
    given = json.dumps(event(args[1], cwd=str(folder)) | more) if len(args) > 1 else ""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "PYTHON"))} | {"CLAUDE_PROJECT_DIR": str(folder)}
    env["PATH"] = path or os.pathsep.join([str(Path(sys.executable).parent), env["PATH"]])
    done = subprocess.run(
        [str(PLUGIN / "scripts" / "putback.sh"), args[0]], input=given, env=env, cwd=folder, capture_output=True, text=True, timeout=60, check=False
    )
    assert (done.returncode, done.stderr) == (0, "")
    return json.loads(done.stdout) if done.stdout.startswith("{") else done.stdout


# What is in it


def test_the_plugin_has_this_very_putback():
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import plugin
    finally:
        sys.path.remove(str(ROOT / "tools"))
    for name in plugin.FILES:
        assert (plugin.TO / name).read_bytes() == (plugin.FROM / name).read_bytes(), "Run this: python tools/plugin.py"
    assert {f.name for f in plugin.TO.glob("*.py")} == {*plugin.FILES, "_usage.py"}
    for file in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        assert json.loads((PLUGIN / file).read_text(encoding="utf-8"))["version"] == putback.__version__


def test_nothing_in_it_can_use_the_network():
    """The README promises that. subprocess is only for asking Git and Claude Code something."""
    for file in PLUGIN.rglob("*.py"):
        code = file.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import|from) (urllib|http|socket|ssl|ftplib|smtplib|asyncio)", code, re.MULTILINE), file


def test_every_command_is_there_and_works_with_the_same_words():
    assert {p.parent.name for p in PLUGIN.glob("skills/*/SKILL.md")} == set(_plugin._COMMANDS)
    for file in PLUGIN.glob("skills/*/SKILL.md"):
        assert f"name: {file.parent.name}\n" in file.read_text(encoding="utf-8")
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert set(re.findall(r"`/putback:(\w+)", readme)) == set(_plugin._COMMANDS)


# Typed in the chat


@pytest.mark.parametrize(
    ("prompt", "command"),
    [
        ("/putback:undo", "undo"),
        ("  /putback:undo plan.md  ", "undo plan.md"),
        ("$putback:list", "list"),
        ("<ide_opened_file>notes.md</ide_opened_file>\n/putback:undo --to c41b07", "undo --to c41b07"),
        ("What does /putback:undo do?", ""),
        ("/putback:undo\nand then fix the tests", ""),
        ("undo that", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_what_counts_as_a_command(prompt, command):
    assert _hook.typed({"prompt": prompt}) == command


@needs_sh
def test_a_prompt_and_its_undo_as_the_agent_calls_it(folder):
    before = picture(folder)
    assert call(folder, "start", "SessionStart", source="startup") == ""
    assert call(folder, "hook", "UserPromptSubmit", prompt="Tidy up") == ""
    (folder / "plan.md").unlink()
    put(folder / "new.txt", "agent")
    assert call(folder, "hook", "Stop")["systemMessage"].endswith("To put it back: /putback:undo plan.md")
    said = call(folder, "hook", "UserPromptSubmit", prompt="/putback:undo")
    assert said["decision"] == "block" and "put back plan.md and took away new.txt" in said["reason"] and "/putback:redo" in said["reason"]
    assert picture(folder) == before
    assert [r.running for r in putback.runs()] == [False]  # The command itself is no prompt to undo.
    told = call(folder, "hook", "UserPromptSubmit", prompt="Go on")["hookSpecificOutput"]["additionalContext"]
    assert "The person used putback to undo" in told
    assert "undone" in call(folder, "list")  # The way the agent runs it, when it is asked to.


@needs_sh
def test_codex_calls_its_commands_with_another_sign(folder):
    call(folder, "hook", "UserPromptSubmit", prompt="Tidy up", turn_id="1")
    (folder / "plan.md").unlink()
    assert "$putback:undo plan.md" in call(folder, "hook", "Stop", turn_id="1")["systemMessage"]
    said = call(folder, "hook", "UserPromptSubmit", prompt="$putback:undo", turn_id="2")
    assert set(said) == {"decision", "reason"} and "$putback:redo" in said["reason"]
    assert (folder / "plan.md").exists()


def test_a_command_that_is_wrong_only_says_so(folder, monkeypatch):
    monkeypatch.setattr(_words, "CHAT", "/putback:")
    for given, answer in [
        ("setup claude", "These work: /putback:undo"),
        ("undo --what", "can't do that: unrecognized arguments"),
        ("undo it's gone", "No prompt in notes/ has changed a file yet."),
        ("undo", "No prompt in notes/ has changed a file yet."),
        ("list", "No prompt in notes/ has changed a file yet."),
    ]:
        said = _plugin._do(given, event("UserPromptSubmit"))
        assert answer in said and "putback setup" not in said and "Traceback" not in said, said


def test_a_long_answer_is_cut_at_the_end_of_a_line(folder, monkeypatch):
    monkeypatch.setattr(_words, "CHAT", "/putback:")
    ask("plugin", "write a lot")
    put(folder / "plan.md", "".join(f"line {n}\n" for n in range(5000)))
    ask("plugin", "", "Stop")
    said = _plugin._do("diff", event("UserPromptSubmit"))
    assert len(said) < 9100 and re.search(r"\+line \d+\n… and [\d,]+ more lines$", said)


# Next to the other ways to set it up


@pytest.mark.parametrize("seed", range(40))
def test_three_setups_in_any_order(folder, seed):
    """The model in TLA+ says that every prompt gets one undo point, and a typed command none. Here it is the real code."""
    dice, start, prompts, loaded = random.Random(seed), picture(folder), [], ["plugin"]
    for number in range(8):
        if dice.random() < 0.4:
            loaded = dice.sample(sorted(SETUPS), dice.randint(1, 3))
        typed = "plugin" in loaded and dice.random() < 0.3
        text = "/putback:list" if typed else f"p{number}"
        for setup in dice.sample(loaded, len(loaded)):
            ask(setup, text, prompt_id=str(number))
        at_work = [r._data["label"] for r in putback.runs() if r.running]
        assert at_work == ([] if typed else [text])
        if typed:
            continue
        prompts.append(text)
        put(folder / "plan.md", f"{number}")
        for setup in dice.sample(loaded, len(loaded)):
            ask(setup, "", "Stop")
        assert not [r for r in putback.runs() if r.running]
    assert [r._data["label"] for r in putback.runs()] == prompts[::-1]
    if prompts:
        putback.undo(to=putback.runs()[-1].id)
    assert picture(folder) == start


def test_the_home_folder_is_left_out_and_it_says_so_once(folder, tmp_path, monkeypatch):
    monkeypatch.setattr(_words, "CHAT", "/putback:")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "user"))
    said = [ask("plugin", text).get("systemMessage", "") for text in ("a", "b")]
    assert "no undo points in this chat" in said[0] and said[1] == ""


# Finding a Python


def stand_in(folder, name, code):
    make(folder, {name: f"#!/bin/sh\n{code}\n"})
    (folder / name).chmod(0o755)


@needs_sh
def test_without_a_python_it_says_so_once_and_stays_out_of_the_way(folder, tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("sh", "dirname", "uname", "cat"):
        (tools / name).symlink_to(shutil.which(name))
    stand_in(tools, "python3", "exit 99")  # What the plugin's start.py does with one that is too old.
    assert "needs Python 3.9 or newer" in call(folder, "start", "SessionStart", path=str(tools))["systemMessage"]
    assert call(folder, "hook", "UserPromptSubmit", path=str(tools)) == ""
    stand_in(tools, "python3.12", f'exec "{sys.executable}" "$@"')
    assert call(folder, "hook", "UserPromptSubmit", path=str(tools)) == ""
    assert [r.running for r in putback.runs()] == [True]


@needs_sh
def test_a_file_of_the_project_is_not_taken_for_pythons_own(folder):
    make(folder, {"json.py": "raise SystemExit('wrong one')", "putback/__init__.py": "raise SystemExit('wrong one')"})
    assert call(folder, "hook", "UserPromptSubmit", prompt="Tidy up") == ""
    assert [r.running for r in _run._all(_run._files.true_path(folder))] == [True]
