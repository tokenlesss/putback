"""The plugin for OpenCode, run by Node with a made-up OpenCode around it: version 1 and version 2."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import picture, put

import putback
from putback import __main__, _hook

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node")

# What OpenCode does, as far as the plugin sees it. "main" is a chat, "helper" was started by it, "other" is a second chat.
AROUND = """
import fs from "node:fs"
import { pathToFileURL } from "node:url"
const [file, version] = process.argv.slice(2)
const load = async (file) => (await import(`${pathToFileURL(file).href}?${loads++}`)).default
let loads = 0
const parents = { helper: "main", deeper: "helper" }
const seen = []
const wait = (ms) => new Promise((done) => setTimeout(done, ms))
const until = async (check) => { for (let i = 0; i < 400 && !check(); i++) await wait(50) }
const start = async (file, directory = process.cwd()) => {
let open, close
if (version === "2") {
  const hooks = {}, waiting = []
  let wake = () => {}
  const events = async function* ({ types, signal }) {
    while (!signal.aborted) {
      while (waiting.length) { const event = waiting.shift(); if (types.includes(event.type)) yield event }
      await new Promise((done) => { wake = done; signal.addEventListener("abort", done) })
    }
  }
  const on = (domain) => ({ hook: async (name, callback) => void (hooks[domain + name] = callback) })
  const cleanup = await (await load(file)).setup({
    location: { directory }, event: { subscribe: events }, tool: on("tool "), shell: on("shell "),
    session: {
      ...on("session "),
      get: async ({ sessionID }) => ({ id: sessionID, parentID: parents[sessionID] }),
      synthetic: async ({ sessionID, text, resume }) => void seen.push([sessionID, text, resume]),
    },
  })
  const say = (how, sessionID) => { waiting.push({ type: `session.execution.${how}`, data: { sessionID } }); wake() }
  open = {
    prompt: (sessionID, text) => hooks["session prompt"]({ sessionID, prompt: { text } }),
    starts: (id) => say("started", id), ends: (id, how = "succeeded") => say(how, id),
    env: async (sessionID, command) => {
      const event = { command, env: {} }
      await hooks["tool execute.before"]({ sessionID, input: { command } })
      await hooks["shell create.before"](event)
      return event.env
    },
  }
  close = cleanup
} else {
  const hooks = await (await load(file)).server({ directory, client: {
    session: { get: async ({ path }) => ({ data: { id: path.id, parentID: parents[path.id] } }) },
    tui: { showToast: async ({ body }) => void seen.push(["toast", body.message]) },
  } })
  const say = (sessionID, type) => void hooks.event({ event: { type: "session.status", properties: { sessionID, status: { type } } } })
  open = {
    prompt: async (sessionID, text) => {
      const parts = [{ id: "prt_1", type: "text", text }]
      await hooks["chat.message"]({ sessionID }, { message: { id: "msg_1" }, parts })
      for (const part of parts.slice(1)) seen.push([sessionID, part.text, part.synthetic])
    },
    starts: (id) => say(id, "busy"), ends: (id) => say(id, "idle"),
    env: async (sessionID) => { const env = {}; await hooks["shell.env"]({ sessionID }, { env }); return env },
  }
  close = hooks.dispose
}
return { ...open, close }
}
const all = [await start(file)] // One for each project that is open.
const reload = async () => { await all[0].close(); all[0] = await start(file) } // What OpenCode does when its settings change.
const close = async () => { for (const one of all) await one.close() }
const prompt = (...args) => all[0].prompt(...args), env = (...args) => all[0].env(...args)
const starts = async (id) => { for (const one of all) one.starts(id); await wait(30) } // OpenCode has more to do than this between two events.
const ends = async (id, how) => { for (const one of all) one.ends(id, how); await wait(30) }
const write = (name, text) => fs.writeFileSync(name, text)
const states = () => {
  const runs = process.env.PUTBACK_HOME + "/runs"
  return fs.readdirSync(runs).sort().map((name) => JSON.parse(fs.readFileSync(`${runs}/${name}/run.json`)).state)
}
const ended = () => until(() => !states().includes("running"))
"""


@pytest.fixture(params=["1", "2"])
def opencode(request, folder, home, tmp_path):
    _hook.setup("opencode", folder, protect=["todo.txt"])

    def play(what: str, end: str = "await close()"):
        code = AROUND + what + "\n" + end + "\nconsole.log(JSON.stringify(seen))\nprocess.exit(0)\n"
        out = run_node(tmp_path, code, folder / _hook._FILES["opencode"], request.param, folder, killed="SIGKILL" in end)
        return json.loads(out) if out else []

    return play


def run_node(tmp_path, code, plugin, version, folder, killed=False):
    around = tmp_path / "around.mjs"
    around.write_text(code, encoding="utf-8")
    env = os.environ | {"PYTHONPATH": str(Path(putback.__file__).parent.parent)}
    done = subprocess.run([NODE, around, plugin, version], cwd=folder, env=env, capture_output=True, timeout=100, check=False)
    if killed:
        return b""
    assert (done.returncode, done.stderr.decode()) == (0, "")
    return done.stdout


def labels():
    return [(r._data["label"], r._data["session"], sorted(c.path for c in r.changes)) for r in putback.runs(".")]


@needs_node
def test_every_prompt_gets_its_own_run(opencode, folder):
    start = picture(folder)
    seen = opencode("""
        await prompt("main", "Tidy up, señor 🙂"); await starts("main")
        fs.unlinkSync("plan.md"); write("todo.txt", "agent"); await ends("main")
        await ended()
        await prompt("main", "And more"); await starts("main")
        write("more.txt", "more"); await ends("main")
    """)
    assert labels() == [("And more", "main", ["more.txt"]), ("Tidy up, señor 🙂", "main", ["plan.md", "todo.txt"])]
    said = "\n".join(text for _, text, _ in (s if len(s) == 3 else [*s, None] for s in seen))
    assert "put back todo.txt" in said
    assert "deleted or emptied plan.md" in said
    assert "protected by putback" in said  # For the agent, with the second prompt.
    assert all(resume is False for *_, resume in seen if resume is not True and len(seen[0]) == 3)
    putback.undo(to=putback.runs()[-1].id)  # Neither needs force.
    assert picture(folder) == start


@needs_node
def test_a_helper_belongs_to_the_prompt_that_started_it(opencode, folder):
    """The main agent ends while its helper is at work, and goes on when the helper reports back."""
    opencode("""
        await prompt("main", "Ask a helper"); await starts("main")
        await prompt("helper", "From the main agent"); await starts("helper")
        await prompt("deeper", "From the helper"); await starts("deeper")
        await ends("main"); await wait(900)
        if (states().join() !== "running") throw new Error(states())
        write("sub.txt", "sub"); await ends("deeper"); await ends("helper"); await starts("main")
        write("main.txt", "main"); await ends("main")
        await ended()
    """)
    assert labels() == [("Ask a helper", "main", ["main.txt", "sub.txt"])]
    putback.undo()
    assert not (folder / "sub.txt").exists()


@needs_node
def test_a_prompt_to_a_helper_that_has_finished(opencode, folder):
    opencode("""
        await prompt("main", "Ask a helper"); await starts("main"); write("a.txt", "a"); await ends("main"); await ended()
        await prompt("helper", "One more thing"); await starts("helper"); write("b.txt", "b"); await ends("helper"); await ended()
    """)
    assert labels() == [("One more thing", "main", ["b.txt"]), ("Ask a helper", "main", ["a.txt"])]


@needs_node
def test_a_prompt_while_the_agent_is_at_work(opencode, folder):
    """The run before it ends there. That the agent stops a moment later must not end the new one."""
    opencode("""
        await prompt("main", "First"); await starts("main"); write("a.txt", "a")
        const second = prompt("main", "Second"); await ends("main"); await second
        await wait(700)
        await starts("main"); write("b.txt", "b"); await ends("main"); await ended()
    """)
    assert labels() == [("Second", "main", ["b.txt"]), ("First", "main", ["a.txt"])]
    putback.undo(to=putback.runs()[-1].id)
    assert not (folder / "a.txt").exists()


@needs_node
def test_opencode_loads_the_plugin_again_during_a_prompt(opencode, folder):
    """It does that when the agent changes a file in .opencode, for example."""
    opencode("""
        await prompt("main", "Add a command"); await starts("main"); await starts("helper")
        await reload(); await ends("helper"); await wait(700)
        if (states().join() !== "running") throw new Error(states())
        await reload(); write("a.txt", "a"); await ends("main"); await ended()
    """)
    assert labels() == [("Add a command", "main", ["a.txt"])]
    putback.undo()


@needs_node
def test_the_end_counts_when_opencode_closes_right_after_it(opencode, folder):
    opencode('await prompt("main", "Quick"); await starts("main"); write("a.txt", "a"); await ends("main")')
    assert [r.running for r in putback.runs()] == [False]
    putback.undo()


@needs_node
@pytest.mark.parametrize("end", ["await ended()", ""])
def test_two_projects_in_one_opencode(opencode, folder, tmp_path, end):
    """Both plugins hear everything. Each has to look after its own chats only."""
    second = tmp_path / "second"
    second.mkdir()
    _hook.setup("opencode", second)
    opencode(
        f"""
        const second = {json.dumps(str(second))}
        all.push(await start(second + "/.opencode/plugins/putback.js"))
        await prompt("main", "In the first"); await starts("main")
        await all[1].prompt("other", "In the second"); await starts("other")
        write("a.txt", "a"); write(second + "/b.txt", "b")
        if ({json.dumps(end)}) {{ await ends("main"); await ends("other") }}
    """,
        end=end,
    )
    assert labels() == [("In the first", "main", ["a.txt"])]
    assert [(r.running, [c.path for c in r.changes]) for r in putback.runs(second)] == [(False, ["b.txt"])]


@needs_node
@pytest.mark.parametrize("end", ["", "await close()"])
def test_opencode_is_closed_while_the_agent_is_at_work(opencode, folder, end):
    opencode('await prompt("main", "Cut off"); await starts("main"); await reload(); write("a.txt", "a")', end=end)
    assert labels() == [("Cut off", "main", ["a.txt"])]
    putback.undo()  # Without force.
    assert not (folder / "a.txt").exists()


@needs_node
def test_what_was_open_when_opencode_was_killed(opencode, folder):
    opencode('await prompt("main", "Cut off"); await starts("main"); write("a.txt", "a")', end='process.kill(process.pid, "SIGKILL"); await wait(9000)')
    assert putback.last().running
    opencode('await prompt("main", "Next"); await starts("main"); write("b.txt", "b"); await ends("main")')
    assert [label for label, *_ in labels()] == ["Next", "Cut off"]
    putback.undo()
    with pytest.raises(putback.PutbackError, match="force"):  # A person may have edited files in between.
        putback.undo(to=putback.runs()[-1].id)


@needs_node
def test_a_putback_command_of_the_agent_knows_its_chat(opencode, monkeypatch, folder, capsys):
    opencode("""
        await prompt("main", "Mine"); await starts("main"); write("a.txt", "a"); await ends("main"); await ended()
        await prompt("other", "Of another chat"); await starts("other"); write("b.txt", "b"); await ends("other"); await ended()
        for (const id of ["main", "helper"]) write(id + ".json", JSON.stringify(await env(id, "python -m putback undo")))
    """)
    assert json.loads((folder / "main.json").read_text()) == json.loads((folder / "helper.json").read_text()) == {"PUTBACK_CHAT": "main"}
    monkeypatch.setenv("PUTBACK_CHAT", "main")
    assert __main__.main(["undo"]) == 0
    assert "took away a.txt" in capsys.readouterr().out
    assert (folder / "b.txt").exists()


@needs_node
def test_it_says_when_putback_is_gone(opencode, folder, tmp_path):
    file = folder / _hook._FILES["opencode"]
    file.write_text(file.read_text(encoding="utf-8").replace(json.dumps(sys.executable), json.dumps(str(tmp_path / "gone"))), encoding="utf-8")
    seen = opencode('await prompt("main", "Go on"); await starts("main"); write("a.txt", "a"); await ends("main")')
    assert "putback can't make an undo point here" in seen[0][1]
    assert (folder / "a.txt").exists()  # OpenCode goes on.


def test_setup_and_remove(folder, capsys):
    start = picture(folder)
    file = folder / ".opencode" / "plugins" / "putback.js"
    assert __main__.main(["setup", "opencode", "--protect", "todo.txt"]) == 0
    out = capsys.readouterr().out
    assert "every prompt you give OpenCode" in out
    assert "--force" not in out
    first = file.read_text(encoding="utf-8")
    assert '"--protect=todo.txt"]' in first
    assert __main__.main(["setup", "opencode"]) == 0  # Again, with other options.
    assert "--protect" not in file.read_text(encoding="utf-8")
    assert __main__.main(["setup", "opencode", "--remove"]) == 0
    assert picture(folder) == start
    capsys.readouterr()
    assert __main__.main(["setup", "opencode", "--remove"]) == 0
    assert "isn't set up for OpenCode" in capsys.readouterr().out


def test_a_plugin_of_somebody_else_stays(folder, capsys):
    file = folder / ".opencode" / "plugins" / "putback.js"
    file.parent.mkdir(parents=True)
    put(file, "export default {}")
    for more in ([], ["--remove"]):
        assert __main__.main(["setup", "opencode", *more]) == 1
        assert "is not from putback" in capsys.readouterr().err
    assert file.read_text() == "export default {}"
