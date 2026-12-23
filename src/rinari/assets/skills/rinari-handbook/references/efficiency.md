# Working with few calls

Every call costs a round trip and context. Before calling, know what you will do with the answer.

## Choose the right tool
- Typed tools before shell: `fs.*`, `search.*`, `git.*`, `ssh.inspect`, `rinari.*` return structured, bounded data; shell output is raw and long.
- Remote machines: `ssh.run` sends a whole script on stdin, with no nested quoting; never `shell.exec` with `ssh host '...'`. Read `references/remote.md` before changing a remote machine.
- On-demand tools: one `capability.search` finds them and gives the best one's schema and exact `tool.call`; run them through `tool.call`. Search the exact name of another to get its own. The name of a connector alone gives all it has: by families when it is large, with the search that shows each one. Activating a skill gives the `tool.call` of the tools it requires that are not in the list. The tool list itself never changes during a conversation, which keeps the provider's cache.
- Questions about your own state go to `rinari.*`, never to SQL over the home or to guessing.

## Batch and narrow
- `fs.read` takes up to 16 paths in one call; read the files you need together, not one per turn.
- Search before reading: `search.regex` / `search.files` / `fs.search_text` locate the lines; then read only those ranges (`fs.read_lines`).
- Paginate instead of re-reading: use `next_offset` / `next_line` and stop when you have the answer.
- `rinari.status` lists models only with `provider` or `include_models`; `rinari.turn` adds raw events only with `detail: "events"`.

## Do not repeat work
- Never re-read a file or re-run a command whose result is already in context and has not changed. A re-read of an unchanged file whose text you still have returns `unchanged: true` instead of the text; `fresh: true` forces it only when you truly need it again.
- Parallelize independent reads in one step; chain only what depends on a previous result.
- Background long processes (`shell.exec` with `background: true` or `process.start`) and read them with `process.output` instead of waiting in a loop.
- Wait for a server, port, log line or file with `wait.for` (port, url, output + handle, file), never with `sleep`, `ping`, `timeout` or `Start-Sleep`: it returns as soon as the condition holds and says what it saw if it does not.

## Stop
- Stop when the evidence answers the question; one more confirming call is waste.
- When stuck after two attempts on the same approach, change the approach or report the exact blocker; do not retry blindly.
