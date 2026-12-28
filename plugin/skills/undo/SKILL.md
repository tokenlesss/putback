---
name: undo
description: Undo what a prompt changed in the project's files, also what shell commands and helper agents changed, deleted or moved. Use when the person asks to undo, revert or bring back files that you changed or deleted.
argument-hint: "[file] [--to ID]"
---

putback made an undo point before every prompt. Run what fits, in the project folder:

- `"${CLAUDE_PLUGIN_ROOT}"/scripts/putback.sh undo`: undo the person's last prompt that changed something, not the one you are working on. Add a file name to put back only that file.
- `"${CLAUDE_PLUGIN_ROOT}"/scripts/putback.sh list`: the prompts so far, with their ids. With a file name, only those that changed that file.
- `"${CLAUDE_PLUGIN_ROOT}"/scripts/putback.sh undo --to ID`: go back to how it was before that prompt.
- `"${CLAUDE_PLUGIN_ROOT}"/scripts/putback.sh show`: what the last prompt changed. `diff` shows the edits line by line.
- `"${CLAUDE_PLUGIN_ROOT}"/scripts/putback.sh redo`: bring back what the last undo took away.

What the person typed after the command: $ARGUMENTS

Then tell the person in one or two sentences what is back and what was left alone.

- Only undo when the person asked for it, or when it is your own change that failed.
- "Left alone: changed after the run" means that the person edited that file later. "May be another chat's work" means that a second chat was at work here. Use `--force` for those only if the person says so.
- It covers files in this project. It can't undo emails, web requests, a database server or a `git push`, so never say that those are safe.
- When its output names a command such as `/putback:redo`, that is one the person can type here in the chat.
