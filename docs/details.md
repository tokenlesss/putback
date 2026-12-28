# putback: the details

The [README](../README.md) says how to use it. This page is for when you want to know exactly what happens.

## What is saved, where, and for how long

- It copies the folder before the agent starts. On a Mac, and on some Linux disks, that takes almost no extra space. Elsewhere it needs room for one full copy until the run ends, and it stops with an error if that is more than 2 GB (`max_gb`).
- After a run, only the files that changed stay saved, for two weeks (less if they take more than 2 GB), and always for the last 50 runs of a folder. What an undo took away stays for a month. They are plain copies in `.putback` in your home folder, so they hold whatever your files held.
- `putback forget` deletes what is saved for a folder, and `putback forget --all` everything.

## What comes back

- A file comes back with its contents, permissions, dates and tags. Not with the access lists that some shared folders use (`chmod +a` on a Mac, the Security tab on Windows). If it was a hard link to a file somewhere else, it comes back as a file of its own, and the other one stays as it is.
- In a Git worktree, or when you cover only a part of a Git project, Git's own records are outside the folder. Undo then puts the files back, but commits the agent made stay.
- If a program has a database file open while the copy is made, that copy may not be usable.
- If you rename or move the folder, undo still finds its runs. After a move to another disk, say where it is now: `putback undo --run ID --folder FOLDER`.
- Folders that tools can rebuild, such as `node_modules` and `.venv`, are left out. The report says which.

## In a coding agent, with `putback setup`

- One copy of the project also stays between prompts, for up to a week, so that the next prompt starts fast. With 10,000 files, the first prompt took 3 seconds longer on our Mac, and later ones 0.3 seconds. The first words of each prompt are saved too, for the list. All of it stays on your computer.
- Two chats can work in one folder at the same time. Undoing one leaves alone every file that may be the other's work, and names it. `--force` takes those back too.
- In the chat, a `!` in front runs a command without asking the agent: `!putback undo`. We tried it in the terminal versions of all five. In Codex, Copilot CLI, Gemini CLI and OpenCode that uses no tokens. Claude Code answers every such command by itself, which does, unless you put `"respondToBashCommands": false` in its settings.
- What Claude Code changes in such an answer counts as part of the prompt before it, and undoing that prompt then needs `--force`. If you had already undone that prompt, those changes have no undo point.
- Before you uninstall putback, run `putback setup --remove` in the projects where you set it up, or `putback setup --everywhere --remove`. Otherwise the agent goes on calling it and reports an error at every prompt.
- What a command does in the background after the agent has answered isn't part of that prompt, so undo leaves it alone.
- Copilot CLI and Gemini CLI don't say when you stop them with Esc. putback then can't tell the agent's changes from your own, so undoing that prompt needs `--force`. In Copilot CLI, that is also so when you send a message while it is still at work.

## For all projects, with `putback setup --everywhere`

- It leaves out your home folder itself, folders with more than 30,000 files, folders where a copy would take more than 0.5 GB of real space, and folders with much that is only in iCloud. It says so once in the chat. Except for the home folder, you can have it there anyway: run `putback setup claude` in that folder.
- What it saved is deleted after 30 days, also the last 50 runs of a folder.
- `--protect .env` guards every file with that name that was there when the prompt began. A new one that the agent makes stays. In a setup for one project, a new one is taken away.
- A project with a setup of its own keeps that, with its own options. Each prompt still gets one undo point, not two.
