# context-mode: keep large tool output out of the context (installed by the OpenHQ)

The context-mode plugin runs commands and scripts in a sandbox and indexes their output. Only the part you ask for enters the conversation. Its own hooks inject its routing rules. These are additions for HQ work.

## Use it for

- **A command whose raw output is large when you only need a digest:** CI logs (`gh run view --log-failed`), test and type-checker output, dev-server and container logs, `gh api` review threads, database dumps. Use `ctx_batch_execute` or `ctx_execute`, and pass an `intent` so long output is indexed and filtered instead of cut off.
- **A big local file:** a trace, an exported log, a JSON dump. Use `ctx_execute_file`. It reads only inside the session's project folder: for a file outside it, use `ctx_execute` and open the path in the script.
- **A long documentation page that you query several times in one session:** `ctx_fetch_and_index`, then `ctx_search`. For a single lookup, the web-search tools stay first.
- **Local JSON from a dev server:** `curl -s -o <file> <url>`, then parse the file in a script. Do not print it to the conversation.

## Skip it for

- **Short output that you want to see as it is:** `git status` on a clean tree, `pwd`, one line of a version.
- **Commands that change state:** git, mkdir, moving files. Run those directly.
- **Writing files.** Sandbox scripts do not change the host files: use the editor tools.
- **Indexing repository code.** Code search tools already cover it.

If the `ctx_*` tools are missing, run the plugin's doctor (`/context-mode:ctx-doctor`). An auto-update can leave the plugin folder empty: reinstall the plugin.
