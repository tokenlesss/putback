# putback, for coding agents

Use it when a person's files are about to be changed by an AI agent or a command that could go wrong, and there has to be a way back.

In a Python program that runs an agent on a folder, wrap only the part where the agent works:

```python
import putback

with putback.start("workspace"):  # the folder the agent works in
    run_agent()
```

It prints what changed when the block ends. If the program has no single place where the agent runs, call `putback.start("workspace")` once, near the top. That run ends with the program. In a notebook, use the `with` block. In async code, `async with` works too.

For anything that isn't Python, or before a risky command of your own:

```
putback run --folder workspace -- COMMAND ARGS
```

For a person who works with a coding agent, run `putback setup claude` once in their project, if they ask for it. Or `setup codex`, `setup copilot` (GitHub Copilot CLI), `setup gemini` (Gemini CLI) or `setup opencode` (OpenCode). Every prompt then gets its own undo point. It adds hooks to that agent's settings in the project, and `--remove` takes them out again. Codex users also have to trust the hooks once, with `/hooks`.

In Claude Code they can also add it as a plugin, by typing `/plugin install putback --marketplace tokenlesss/putback` in the chat. That covers all their projects and adds `/putback:undo`.

`putback setup --everywhere` does that for all their projects and for every coding agent on the computer. It changes settings in their home folder, so run it only when they ask for all projects. `--everywhere --remove` takes it out again.

When the person says "undo that" in a project where this is set up, run `putback undo`. It undoes their last prompt, not the one you are working on. They can also type `!putback undo` in the chat themselves.

- `putback` shows the last run, `putback undo` puts everything back, `putback undo FILE` one file, `putback redo` reverses the undo, `putback diff` shows the edits. In Python: `putback.undo()`, `putback.undo("a.txt")`, `putback.redo()`, and `putback.last()` with `.changes`, `.report()` and `.diff()`.
- Only undo when the person asked for it, or when it is your own change that failed.
- To go back several runs, find the id with `putback list` (or `putback list FILE`: only the runs that changed it) and use `putback undo --to ID`, or `putback.undo(to=ID)`. That undoes the run with this id and every later one. `putback.runs()` gives the saved runs, the newest first.
- "Left alone: changed after the run" means the person edited that file later. Don't use `--force` or `force=True` unless they say those edits can go.
- putback commands on one folder wait for each other, so it is safe to run them side by side.
- "Left alone: may be another chat's work" means that a second chat was at work in the folder at the same time. Ask the person before you use `--force` on those files.
- Give it the agent's folder, not the home folder. It refuses the home folder and the disk itself.
- Options for `start()`: `skip=["data"]`, `protect=["budget.csv"]` (files the agent has to leave alone; they are put back at the end), `ask=True` (asks the person at the end), `undo_on_error=True` (needs the `with` block), `max_gb=2.0`, `quiet=True`.
- It covers files in that one folder. It can't undo emails, web requests, or a database server, so never tell the person that those are safe.
- `putback usage on` is for the person to run, not for you. It asks for their own yes.
- `putback.PutbackError` says what is wrong and what to do.
