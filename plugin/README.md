# putback for Claude Code and Codex

An undo button. Every prompt you give gets its own undo point, and one command puts your files back.

```
/plugin install putback --marketplace tokenlesss/putback
```

Start a new chat after that. Then type this whenever something went wrong:

```
/putback:undo
```

## Why not /rewind?

Claude Code's own `/rewind` brings back the files that Claude changed with its edit tools. [Its documentation](https://code.claude.com/docs/en/checkpointing#limitations) says what it leaves out: files that only a shell command changed, and most edits by helper agents. So after an `rm`, a `mv` or a script that went wrong, those files stay gone.

putback compares the folder itself, so it doesn't matter what changed a file.

## The commands

| Type this | To do this |
| --- | --- |
| `/putback:undo` | Undo the last prompt |
| `/putback:undo plan.md` | Put back one file |
| `/putback:list` | See the prompts you can go back to |
| `/putback:undo --to ID` | Go back to how it was before that prompt |
| `/putback:show` | See what the last prompt changed |
| `/putback:diff` | See the edits line by line |
| `/putback:redo` | Bring back what undo took away |
| `/putback:forget` | Delete the saved copies for this project |

They answer at once, without the AI model, so they use no tokens. Claude Code prints "operation blocked by hook" above the answer. That only means that your command didn't go to the model.

You can also just ask: "undo that". If a prompt deletes one of your files, you hear about it right away.

## In Codex

Type these two in your terminal:

```
codex plugin marketplace add tokenlesss/putback
codex plugin add putback@putback
```

Then start Codex and type `/hooks` once, to say that you trust it. The commands start with a `$` there: `$putback:undo`. If a menu opens, press Enter twice.

## Good to know

- It never overwrites your work. If you changed a file after the agent finished, undo leaves that file alone and tells you.
- It covers the files in the folder you opened. It can't take back emails, web requests, a `git push` or changes on a database server.
- It is a safety net, not a wall. Keep real backups of what matters.
- It leaves out your home folder itself, very big folders, and folders that tools can rebuild, such as `node_modules`.
- It works with the Python that comes with Apple's developer tools, or any other from 3.9 on. If there is none, it says so. It is tested on a Mac. Windows isn't tested yet.
- If you already ran `putback setup` in a project, both can stay. Each prompt still gets one undo point.

## What it runs and keeps

When you send a prompt, a small Python program that is part of this plugin looks through the project folder and copies what changed since the last time. When the agent stops, it compares. The copies are plain files in `.putback` in your home folder, so they hold whatever your files held. They stay for two weeks (less if they take more than 2 GB), and for a project's last 50 prompts for a month.

Nothing leaves your computer. The plugin has no code that uses the network, counts nothing and downloads nothing.

The same undo works for your own Python programs and other agents: [putback on GitHub](https://github.com/tokenlesss/putback). MIT licence, without any warranty.
