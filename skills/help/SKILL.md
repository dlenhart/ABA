---
name: help
description: Lists every ABA command, in Claude Code and in the terminal, with what each one does. Use when the user types /aba:help, or asks what ABA's commands are or how to use ABA.
allowed-tools: Bash(aba help)
---

# List ABA's commands

Run `aba help` and show the user its output as it is, in a code block. Add nothing, unless they asked something more
specific: then answer that from the output.

If `aba` isn't found, or `help` is an unknown command, ABA's command is missing or out of date. Tell the user to run
this in a terminal, then type `/aba:help` again:

```
"${CLAUDE_PLUGIN_ROOT}/scripts/install.sh"
```
