# putback

An undo button for AI agents. Let one work on your files, see in plain words what it changed, and put it all back with one line.

```
uv tool install putback
```

![A terminal. An agent deletes plan.md, empties todo.txt, changes budget.csv, moves notes.txt and adds summary.md, and putback lists all of it. After "putback undo", the folder is as it was.](https://raw.githubusercontent.com/tokenlesss/putback/main/docs/putback.svg)

Put it in front of any command:

```
putback run -- claude
```

Or use it in Python:

```python
import putback

with putback.start("my_folder"):
    run_my_agent()
```

In async code, `async with` works as well.

It works with any agent, in any framework. There is no account to make, nothing runs in the background, and you don't need Git.

## Install

- **For the command:** `uv tool install putback`, or `pipx install putback`. If you have neither, [get uv](https://docs.astral.sh/uv/getting-started/installation/) first. It also brings a Python if yours is too old.
- **For your own Python code:** `pip install putback`, in the environment of your project. That has the command too.

It needs Python 3.11 or newer. If pip says "externally managed", or that it finds no version of putback, use the first way.

<video src="https://github.com/user-attachments/assets/602d23c4-38c8-49f9-8743-f2dc22d679d7" controls width="720">
  <a href="https://github.com/user-attachments/assets/602d23c4-38c8-49f9-8743-f2dc22d679d7"><img src="https://raw.githubusercontent.com/tokenlesss/putback/main/docs/video.png" alt="Watch the video, 42 seconds: an agent tidies a folder too well, and putback puts everything back." width="720"></a>
</video>

## An undo for every prompt, in your coding agent

### Claude Code: as a plugin

Type this in the chat, once. You don't have to install anything else, and it works in all your projects:

```
/plugin install putback --marketplace tokenlesss/putback
```

Then `/putback:undo` undoes the last prompt, `/putback:list` shows the prompts you can go back to, and `/putback:undo --to 9e02d5` goes back to how it was before that one. These answer without the AI model, so they use no tokens. [More about the plugin](https://github.com/tokenlesss/putback/tree/main/plugin#readme), also for Codex.

### Any of five agents: with the command

Run this once in your project:

```
putback setup claude
```

That is for Claude Code. The others are `putback setup codex`, `putback setup copilot` (GitHub Copilot CLI), `putback setup gemini` (Gemini CLI) and `putback setup opencode` (OpenCode). If you only type `putback setup`, it finds the one you have. In Codex, type `/hooks` once after that, to say that you trust it.

From then on, every prompt you give the agent gets its own undo point:

```
$ putback list
c41b07  2026-12-24 18:52  7 changes     Now make the tests pass
9e02d5  2026-12-24 18:47  1 change      Shorten the intro
b8f551  2026-12-24 18:40  3 changes     Tidy up my notes
```

`putback undo` undoes the last prompt. `putback undo --to 9e02d5` goes back to how it was before that one. You can type that in the chat itself, with a `!` in front: `!putback undo`. It covers everything the prompt changed in the project, also with shell commands and helper agents. Or ask the agent: "undo that with putback". If a prompt deletes one of your files, you hear about it right away. And if you undo something, the agent is told, so it doesn't count on work that is gone.

`putback setup claude --remove` stops it.

To have it in all your projects, also the ones you start next month:

```
putback setup --everywhere --protect .env
```

This does it for every coding agent it finds on your computer. The `--protect .env` part is optional: when a prompt changes a file with that name, such as the one with your secret keys, it is put back. It leaves out your home folder itself and very big folders, and says so in the chat. `putback setup --everywhere --remove` stops it.

## What you see

When a run is over:

```
putback  5 changes in my_folder/  (run 1cd05e)

  deleted   plan.md                     48 lines
  emptied   todo.txt                    had 12 lines, now empty
  changed   budget.csv                  +3 -40 lines
  moved     notes.txt -> old/notes.txt
  new       summary.md                  20 lines

Put it all back:   putback undo
Only one of them:  putback undo plan.md
See the edits:     putback diff
```

The worst news comes first. In Python, the same undo is `putback.undo()`.

## What it does

- **Undoes everything in the folder.** Edits, deleted files, moved folders, changed permissions, Git commits, even the whole folder being deleted. It compares the files themselves, so it doesn't matter what the agent used.
- **Never overwrites your work.** If you changed a file after the agent finished, undo leaves that file alone and tells you.
- **Undoes the undo.** Whatever undo takes away is kept. `putback redo` brings it back.
- **Guards the files you name.** With `protect=["budget.csv"]`, or `--protect budget.csv`, that file is put back at the end if the agent changed it.
- **Goes back further.** `putback list` shows the earlier runs, `putback list plan.md` those that changed that file, and `putback undo --to ID` undoes that run and everything after it.
- **Can ask you first.** `putback.start("my_folder", ask=True)` shows the changes at the end and asks whether to keep them. With `undo_on_error=True`, a run that fails leaves the folder as it was.
- **Tells the agent the truth.** `putback.last().report()` is a short text of what really changed. Give it to your agent to check its own work.

## Good to know

- It covers one folder. It can't take back emails, web requests, database servers, or files changed anywhere else.
- It is a safety net, not a wall: it doesn't stop an agent from doing something, and an agent that can reach your whole computer could delete the saved copies too. Keep real backups of what matters.
- It can't tell who made a change. If you edit files in the folder while the agent works, undo takes your edits back too.
- Folders that tools can rebuild, such as `node_modules` and `.venv`, are left out. Leave out more with `skip=["data"]`.
- It copies the folder before the agent starts. On a Mac that takes almost no extra space. Elsewhere it needs room for one full copy until the run ends, and it stops with an error if that is more than 2 GB (`max_gb`).
- What it saves is in `.putback` in your home folder, as plain copies, for about two weeks. `putback forget` deletes the copies for a folder.

[The details](https://github.com/tokenlesss/putback/blob/main/docs/details.md) say more: two chats in one folder, what is kept for how long, Git worktrees, databases, and what each coding agent doesn't tell putback.

## Usage counts

putback can count which of its features you use. This is off unless you turn it on with `putback usage on`, and nothing is sent yet, because there is nowhere to send it.

`putback usage` shows every name it would count and the exact report. It holds whole numbers, the versions of putback and Python, and your system, such as Windows. It never holds prompts, code, file names or an ID. `putback usage off` deletes everything, and `DO_NOT_TRACK=1` keeps it off.

This is an early version, so names and output may still change. MIT licence.

## Disclaimer

putback comes as is, without any warranty. You use it at your own risk. As far as the law allows, its author isn't liable for any damage or loss that comes from using it. putback can't bring back everything, so keep a backup of files you can't lose. The full terms are in the [LICENSE](https://github.com/tokenlesss/putback/blob/main/LICENSE) file.
