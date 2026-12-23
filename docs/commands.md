# Rinari CLI — Commands Specification

> **Version:** 2.1  
> **Purpose:** Canonical command surface for the Rinari harness.
>
> This document defines the commands, semantics, persistence rules, selection model, safety expectations, automation behavior, and implementation boundaries required for a production-grade Rinari CLI.

---

# 0. Command Design Principles

The CLI must follow these invariants everywhere:

1. **Selection is not deletion.**
2. **Configuration is not activation.**
3. **Switching provider, model, profile, mode, or session never destroys previously saved configuration.**
4. **Destructive actions require explicit verbs:** `remove`, `delete`, `clear`, `reset`, `revoke`, or `forget`.
5. **Plural nouns manage registries; singular nouns operate on the current selection or one item.**
6. **Read-only commands are safe by default.**
7. **Mutations report exactly what changed.**
8. **Important commands support `--json` for automation.**
9. **TTY and non-interactive behavior are both first-class.**
10. **Business logic is independent from TTY prompting so the same services can later power desktop/web.**

Canonical command pattern:

```text
rinari <noun> <verb>
```

Examples:

```bash
rinari providers list
rinari provider use openai-personal
rinari models list
rinari model use gpt-main
rinari skills activate fix-ci
rinari session show ses_123
```

---

# 1. Semantic Vocabulary

Use these verbs consistently.

```text
add / create / install
  persist something new

use
  select an existing item as active/default

activate
  load something for the current task/session

enable
  allow a persistent extension/integration to participate

login / connect
  establish authentication or connection

logout / disconnect
  end authentication/connection but preserve configuration

disable / deactivate
  stop use while preserving configuration

remove
  remove one registry item

delete
  delete durable entity/history

clear
  remove accumulated contents

reset
  restore configuration/default state

forget
  remove a memory record

revoke
  remove an authorization/grant/credential permission
```

Never overload `use`, `login`, `logout`, `enable`, `disable`, `activate`, or `deactivate` with deletion.

---

# 2. Top-Level Command Surface

```text
rinari
├── engine
├── desktop
├── code
├── trace
├── flow
├── chat
├── resume
├── update
├── ask
├── plan
├── agent
├── review
├── run
├── stop
├── verify
├── artifacts
├── config
├── context
├── providers
├── provider
├── models
├── model
├── vision
├── session
├── trust
├── index
├── tasks
├── memory
├── network
├── undo
├── plugins
├── mcp
├── api
├── hooks
├── skills
├── schedule
├── agents
├── profiles
├── bundles
├── project
├── checkpoint
├── permissions
├── approvals
├── sandbox
├── secrets
├── tools
├── logs
├── metrics
├── cache
├── version
├── status
├── doctor
├── setup
├── init
├── completion
├── help
├── export
├── import
└── eval
```

These are the commands there are.

---


## Production integration requirement

The public CLI is expected to control the complete harness, including:

```text
browser
plugins
MCP
OpenAPI integrations
tools
skills
subagents / multi-agent
memory
context
artifacts
sandbox
permissions
approvals
verification
tracing
evals
```

These namespaces are not speculative placeholders in the target design. Their commands operate on live runtime subsystems that share the same state, policy, capability, and observability architecture.

---

# 3. Default Invocation

```bash
rinari
```

Starts the context-aware interactive experience:

```text
project detected
  → PROJECT session

no project detected
  → CHAT session
```

Explicit chat:

```bash
rinari chat
```

always starts/continues a **CHAT** session and does not automatically bind to a repository merely because the current directory is inside one.

Conceptual plain `rinari` startup:

```text
resolve cwd
  ↓
detect project root
  ├── found → PROJECT context
  └── none  → CHAT context
  ↓
resolve profile
  ↓
resolve provider
  ↓
resolve provider-specific model
  ↓
restore/create compatible session
  ↓
enter agent loop
```

Direct task:

```bash
rinari "fix the failing auth tests"
```

Equivalent to:

```bash
rinari run "fix the failing auth tests"
```

---

# 4. Global Flags

The flags of `rinari` itself, written before the command:

```text
-h, --help
-V, --version

--json
--config <path>
--no-banner
--no-progress
```

Each command has its own options; `rinari <command> --help` lists them. There is no flag that
changes the provider, the model or the profile for one invocation: they are what is selected.

Permanent provider selection:

```bash
rinari provider use anthropic-work
```

Permanent model selection for that provider:

```bash
rinari model use opus
```

---

# 5. Persistence Model

Rinari must distinguish four states:

```text
SAVED
  configured and retained in registry

ACTIVE DEFAULT
  selected for normal future sessions

SESSION OVERRIDE
  selected for one interactive session

COMMAND OVERRIDE
  selected for one invocation
```

Example:

```text
Saved providers:
  openai-personal
  anthropic-work
  google-personal
  local-ollama

Active default:
  openai-personal

Command:
  rinari provider use anthropic-work

Result:
  anthropic-work is the active default
  openai-personal stays saved
  no provider configuration is removed
```

The exact same principle applies to models.

---

# 6. `setup`

Initial onboarding.

```bash
rinari setup
```

Recommended interactive flow:

```text
1. User identity / display name
2. Language
3. First provider
4. Authentication method
5. First model
6. Default capability profile
7. Network behavior
8. Optional telemetry
9. Shell completion
10. Installation verification
```

Current scope (v0.1): the wizard implements steps 3-5 (provider type/alias,
endpoint for custom, authentication via api key / env var / none) plus the
first model, all fully usable in combination with the one-shot flags. Identity,
language, profile, network, telemetry and completion steps are later onboarding
phases.

Useful variants:

```bash
rinari setup --provider openai
rinari setup --non-interactive
```

Running setup again must not erase configuration.

If existing state is detected:

```text
Existing Rinari configuration found.

  Edit defaults
  Add another provider
  Change active model
  Change permission profile
  Re-run diagnostics
  Cancel
```

---

# 7. `help`

```bash
rinari help
rinari help providers
rinari help providers add
rinari providers --help
```

Help should show:

```text
usage
description
arguments
flags
examples
side effects
configuration affected
risk when applicable
related commands
```

---

# 8. `version`

```bash
rinari version
rinari --version
rinari version --json
```

Recommended fields:

```text
Rinari CLI
Harness version
Config schema
Tool protocol
Plugin API
Skill API
Session export schema
```

---

# 9. `doctor`

```bash
rinari doctor
```

Checks:

```text
config validity
config migrations
provider credentials
active provider
active model
model accessibility
secret store
shell
git
sandbox support
filesystem permissions
session database
artifact store
plugins
MCP servers
project trust
repository index
secret redaction
language tooling
```

Variants:

```bash
rinari doctor --json
```

`doctor` only reports: it changes nothing.

---

# 10. `status`

Fast operational overview and canonical visual runtime snapshot.

```bash
rinari status
```

Show, when known:

```text
Rinari version
CHAT / PROJECT
mode
provider alias + provider type
model alias + provider model ID
reasoning effort/mode
context used / context window / percentage
session input/output tokens
cached input tokens
reasoning tokens when provider reports them
cost with exact/calculated/estimated provenance
session runtime
model calls + tool calls
project root/cwd
Git branch + dirty state
sandbox/profile + network policy
active tools + skills + subagents
pending approvals
MCP/plugin/browser state when active
```

Example:

```text
Rinari v0.8.0                                      PROJECT / agent
────────────────────────────────────────────────────────────────────────────
Model       openai-personal :: gpt-main
ID          <provider-model-id>
Reasoning   high                     Tools        24 loaded / 143 available
Context     31.2k / 128k  [24%]      Skills       debug, final-verification
Session     in 42.8k  out 8.7k       Agents       2 running / 4 max
Cache       18.3k input              Approvals    none pending
Reasoning   6.1k tokens*             Cost         ~$0.184*

Project     ~/code/app
Git         feature/oauth *          Sandbox      workspace
Network     ask                      Session      ses_01J...
Runtime     00:02:17                 Tool calls   38
────────────────────────────────────────────────────────────────────────────
* only when supported; `~` means estimated
```

Unknown/provider-unavailable values render as `—`; never fabricate them.

```bash
rinari status --compact
rinari status --json
```

`--json` returns exact integers and provenance for measured/provider-reported/calculated/estimated fields.

---

# 11. `init`

Initialize project integration.

```bash
rinari init
```

May create:

```text
RINARI.md
.rinari/config.toml
.rinari/skills/
```

Options:

```bash
rinari init --force
```

Never overwrite existing project instructions without explicit confirmation or `--force`.

---


# 12. `chat`

Explicit conversational mode.

```bash
rinari chat
rinari chat "help me design this architecture"
```

Semantics:

```text
session kind = CHAT
project binding = none by default
```

This remains true even when invoked from inside a repository:

```bash
cd ~/code/app
rinari chat
```

The command is useful when the user wants Rinari as a general assistant rather than immediately entering repository-agent mode.

A CHAT session can still use permitted global tools, connectors, web, browser, artifacts, memory, MCP/plugins, and subagents.

## CHAT → PROJECT promotion

CHAT is not a dead-end mode.

If the user explicitly asks Rinari to create/adopt a project in the current or selected folder, the same session may promote to PROJECT after initialization succeeds.

Examples:

```text
"initialize this folder as git"
"create a project here"
"scaffold a Node app here and initialize git"
"clone this repository and work on it"
"run rinari init here"
```

Required behavior:

```text
CHAT
  → bounded candidate workspace from explicit user intent
  → create/adopt project
  → re-run project detection
  → same session becomes PROJECT
  → preserve conversation/provider/model
  → load project state/instructions/tools/skills/policy
```

No CLI restart is required.

Merely discussing code or reading a directory does not trigger promotion.

Implementation (phase 2):

- The candidate workspace for a CHAT session is the directory the user
  explicitly opened: file writes inside it are allowed (bounded, and never
  `$HOME` itself); creating a project still goes through the normal tool
  policy (approval for shell where applicable).
- Promotion is detected by a strong project marker (`.git` or
  `.rinari/project.toml`) appearing at the session's own cwd when a turn
  completes. Walking up the directory tree is never a promotion trigger, so
  an explicit `rinari chat` inside a repository is not silently reverted.
- On promotion the session ID, conversation, provider, and model are
  preserved; the workspace sandbox and prompt context (project instructions,
  runtime policy summary) are recalculated in the same session, and
  `SessionPromotedToProject` + `SessionPromotedInProcess` events are traced.

`rinari chat` therefore means:

```text
start in CHAT
```

not:

```text
forbid this conversation from ever becoming a project
```

if the user later explicitly asks to create/adopt one.

---

# 13. Work Commands


## `ask`

Read-oriented repository interaction.

```bash
rinari ask "where is authentication initialized?"
```

Default:

```text
filesystem read
repository search
git read
safe diagnostics
no workspace mutation
no external mutation
```

---

## `plan`

Investigate and produce a plan without implementing by default.

```bash
rinari plan "migrate Express 4 to Express 5"
```

Expected output:

```text
relevant code
constraints
risks
ordered implementation steps
validation strategy
open decisions
```

---

## `agent`

Normal autonomous workspace mode.

```bash
rinari agent "fix the failing auth tests"
```

Default capabilities come from the selected profile, normally `workspace`.

---

## `review`

Read-only review by default.

```bash
rinari review
rinari review "the changes against main"
```

What to review is said in words; to change something, ask for it with `agent` or `run`.

---

## `run`

Generic task command, especially useful for automation.

```bash
rinari run "fix issue #123"
rinari --json run "review this branch"
```

---

## `resume`

Goes on with a session. It is a command of its own: `session` has none for it.

```bash
rinari resume
rinari resume ses_123
```

If no ID is given, resume the most recent compatible session for the current project.

A session resumed by its ID goes on in its own folder and project, whatever folder the
terminal is in. If that folder no longer exists it works in the terminal's from then on, and
the `assumptions` finding says so (`fixed`, naming both).

---

## `stop`

```bash
rinari stop
rinari stop ses_123
```

Marks the latest session, or that one, as stopped: its folder starts another, and
`rinari resume <id>` goes on with it.

It does not reach a turn that is running, in the app or in another terminal. That one is
cancelled where it runs (`Ctrl+C` in its terminal, Stop in the app), which propagates to the
model stream, tool calls, shell processes, browser work and subagents. Until then `stop`
marks nothing and answers `TURN_RUNNING` (exit code 8).

---

## `verify`

```bash
rinari verify
rinari verify changed
rinari verify task
rinari verify project
```

Runs the verification planner and records structured validation results.

`rinari verify -- pytest -q` runs that program (its options go after `--`). One
that is not found ends in a line that names it, with exit code 7, and records
nothing; `sandbox exec` says it the same way. One that takes over ten minutes is
stopped and recorded as unfinished, which proves nothing either way. It runs in the
current folder, and its record is the project's, or that of the copy the folder is in.
Without a program it is the check of the folder, else that of its project, run there.

---

## `engine`

Machine transport for desktop clients (Rinari Agent Engine Protocol v1).

```bash
rinari engine --stdio
```

- stdin receives NDJSON requests, stdout emits NDJSON responses/events.
- stdout is protocol-only: no banners, no ANSI formatting.
- stderr carries diagnostics and log lines only.
- The first stdout line is the `hello` handshake (`rinari-engine`, protocol version, engine version, capabilities).
- Every request carries an `id`; every response echoes it.
- Unknown methods, duplicate request ids, malformed input, and broken frames return stable error envelopes without breaking the stream.
- `engine.diagnostics` returns what a problem report needs, and never message or file contents, credentials, private endpoints, MCP commands or request parameters. It covers versions and platform, data sizes (session, message and event counts, the five largest sessions by id and bytes, database and artifact sizes), providers by product/type with the endpoint classified as `known`/`local`/`custom`, MCP and plugin state, and the latest 50 failed or slow (≥ 2 s) requests by method, code and duration. Each section degrades on its own. The desktop bundles it into "Exportar diagnóstico".
- No stdout line exceeds 16 MiB, the desktop's line limit. `session.history` and `session.timeline` pages also stop at 8 MiB: older rows are left for `has_more`/`next_before_turn_index`, and a single row that is still too large has its long strings shortened (data URLs omitted). The stored data stays intact. A larger response becomes `RESPONSE_TOO_LARGE` for that request only. A larger event has its strings shortened, or is dropped if that is not enough. Each case is reported on stderr.

Slice 1 methods: `engine.info`, `session.list`, `session.get`,
`session.create`, `session.open`, `runtime.snapshot.get`.
Slice 2 adds live turns and reads: `session.turn.start`,
`session.turn.cancel`, `approval.resolve`, `provider.list`, `model.list`,
with `turn.*`, `model.content.delta`, `tool.*`, and `approval.*` events.
Slice 3 adds provider/model management: `provider.create`, `provider.get`,
`provider.update`, `provider.remove`, `provider.test`, `provider.discover`,
`provider.use`, `model.get`, `model.add`, `model.alias`, `model.remove`,
`model.use`, `model.discover`, `model.refresh`, `model.test`.
Provider views are redacted by construction (`has_credential` only, never
secret material); new secrets are stored via the credential backend
(`env://`, `keyring://` when an OS store is functional, `file://`
fallback) and request params are never logged. A secret longer than one
OS entry allows (Windows: 1280 UTF-16 units, such as an OAuth bundle with a
JWT) is stored as parts under `<service>#part-<n>` behind a header with the
part count and digest; `secrets cleanup` treats each part like its entry.
`model.refresh` accepts `add_new` (default false): models the provider now
offers are saved under their provider ID (suffixed `-2`, `-3`… if the alias
is taken), providers without saved models are read too, and each provider
result lists them in `added`.
With `model_catalog_v1` (0.4.6) the lists say what each model is worth and how
old they are (the rule itself is in section 18, «Which models can be chosen»):

- A model's view adds `selectable`, `selection` `{reason, verified, actions,
  uses}`, `origin` (`discovered`, `manual`, `estimated`, or null for one saved
  before 0.4.6), `listed_at`, `unlisted_at`, `last_check` `{kind: "test" |
  "call", at, ok, error}` (the last one that reached the provider, null when
  there was none), `last_test` (what the last test found of each thing, null when
  there was none: see `models test`) and `last_success_at`. A picker offers a model when
  `selectable` is true and `selection.uses.<use>` is not false (null: nothing
  says, so a guess is the client's). `availability` stays for older clients and
  only says what the list said. `model.capabilities` carries `selectable` and
  `selection` too.
- A provider's view (`provider.list`, `runtime.snapshot.get`) adds
  `selectable_count` beside `model_count` (saved) and `catalog` `{coverage:
  "complete" | "partial" | "estimated" | null, answered_at, complete_at,
  checked_at, error}`. `error` is the kind of the failure when the last attempt
  gave no list (`AUTH`, `NETWORK`, `TIMEOUT`, `RATE_LIMIT`, `QUOTA_EXHAUSTED`,
  `SERVER_ERROR`, `NO_LIST`, `ERROR`). The list from `answered_at` is still in
  use then, and no model is taken away for it.
- `model.list` and `provider.list` carry `revision`, and the snapshot
  `models_revision`: it goes up with every change a client would show.
  `model.list` with `known_revision` (the one that came with the same list, not
  with one of another provider) answers `{models: [], revision, unchanged:
  true}` when nothing did. A client in another process than the change gets no
  event: it asks when its window comes back to the front.
- Reading a list tells what it changed apart from its totals: `coverage`,
  `detail` (why it was not the whole list), `changes` and `counts` `{new,
  unlisted, recovered, changed}` (model ids, and how many) and `revision`. They
  come in each provider of `model.refresh`, with `error_kind` beside `error`,
  and in `updates.<alias>` of `model.discover` and `model.discovery.completed`.
  `marked_unavailable` still counts every saved model that is missing, not only
  the ones that left this time.
- `models.changed` is sent once per change, after it is saved: `reason`
  (`added`, `refreshed`, `renamed`, `hidden`, `checked`), `revision` and what it
  is about (`provider_id`, `provider`, `model_id`, `added`, `changes`,
  `counts`). A list that only confirms what was there sends none. `updated`
  names nothing: something else the lists show changed (a provider turned off or
  on, set up another way or removed, the model in use, what a model sees).
- A finished `model.discovery.start` answers for the next one for five minutes,
  unless the provider was asked again, set up another way or turned off and on
  since. `model.discovery.failed` says the kind of the failure in `error.kind`.

Slice 4a adds `session.history` (`ref`, `limit` 1..500 default 200):
persisted conversation rows (`seq`, `role`, `content`, `tool_calls`),
tail window with `total`/`has_more`. Protocol turns persist through the
same `run_turn` path as the terminal, so history covers desktop turns.
`before_seq` asks for the page before that row: `next_before_seq` gives it while
`has_more`, also when the page was cut by its bytes. Pages are of the messages
that can be shown: those of a forgotten turn between them do not count for
`limit`, `redacted` says how many the page passed over and `visible_total` how
many of `total` can be shown (`session_history_visible_v1`).
Slice 5a adds `session.mode.set` (`ref`, `mode` plan/build/review):
PLAN/REVIEW turns run under a READ_ONLY policy profile, BUILD under
WORKSPACE; legacy modes keep workspace behavior. Emits
`session.mode.changed`; the mode switch keeps session, tasks and context.
With `permission_live_v1`, `session.permission.set` and `session.mode.set`
reach a turn that is running: each tool call is judged, and runs, with the
permissions the session has at that moment, lower or higher. An approval still
waiting that the new permissions refuse is withdrawn with
`approval.resolved {approval_id, decision: "deny", reason: "permission_changed"}`
(`reason` is new and only present then), and the model reads that the
permissions changed. One they would allow, or still ask for, keeps waiting.
An approved call is judged again with the permissions as they are when the
answer comes: if they changed after it was judged (even before its card was
shown) and now refuse it, it does not run and the model reads the same text.
`permissions` (`permission_state_v1`) says what is in force: `profile` (the one
chosen), `effective`, `restricted_by` (`mode` when PLAN or REVIEW make it less,
else null) and `applies`: `now`, `next_tool` (the turn that runs judges its next
call with it) or `next_turn` (that turn only reads until it ends, like `/init`).
It comes with `session.permission.get`, `session.permission.set` and
`session.mode.set`, and in `session.permission.changed` and
`session.mode.changed`. `session.create` refuses a profile it does not know with
the valid names (`INVALID_USAGE`), like `session.permission.set`, and creates
nothing; with none given (or `""`) it takes the project's or Proyecto. What is
already stored with a name that no longer exists still opens and means the same
(`safe` is read-only, any other is Proyecto), and is published with the name it
has now.
What a conversation was allowed («in this conversation») can be seen and taken
back (`session_grants_v1`): `session.grants.list {ref}` returns, for each one,
its `capability` and `rule_id`, what it `covers` (`kind` any, next, paths,
command, app, host, tool or exact, with its `values`), the `machine` that runs it
(this environment, also for `shell_remote`, whose commands reach others), when it
was granted, its `source` (`owner`, `parent`: a copy of what the
conversation that opened this one had, `schedule`: approved with the task, or
`unknown` for some from before) and `children`: whether a conversation opened
from this one starts with a copy, and the `copies` there are now.
`session.grants.revoke {ref, id}` takes one back, `{ref, all: true}` every one,
with those copies (never what a child was allowed by itself). It holds before
the next tool call, also in a turn that is running, and a call that was already
judged but has not started is judged again; what already runs is not cut.
Another client learns it with `session.grants.changed {session_id, change:
"revoked", ids}`, one for each conversation, and of a new one with
`approval.resolved {decision: "allow_session"}`. One already taken back returns
`revoked: []`. What a project's «always», the task or the connector allows stays
allowed: each keeps its own place to take it back.
With `grant_binding_v1`, «allow for this conversation» binds where the rule
is: an irreversible action on this PC (`desktop.commit`, rule
`desktop_commit`) to its effect and app, a write outside the project
(`fs.write`, rule `write_outside_root`) to its folder, a command that writes
outside (`shell_external_mutation`) to every folder it writes to, and one that
runs in a folder outside (`shell_cwd_outside`) to that folder. A different
action, app or folder asks again.

- The app is that of the window that gets the input: the one looked at for a
  control by `ref`, the `window` named (an id or any piece of its title is its
  app), else the one in front. If another app is in front when the approved
  call runs, nothing is done and the call fails with `reason: focus`; made
  again, it asks for that app. When no app can be known, the grant covers
  exactly what the card showed.
- A file whose folder is the home folder, one that holds it or a drive root is
  bound to that file, never to the folder. A later call is covered only when
  every folder it writes to (or runs in) is inside one the grant names. A
  command with a target that cannot be read (a variable or anything the shell
  expands), that writes into the home folder itself, or that also deletes a
  folder and everything in it, is bound to exactly that command in that
  folder. A delete outside the project asks every time.
- The card says what it binds to in `grant_target`: `send|outlook`, or the
  folders, one per line; an exact one has `binding_mode: "exact"` and no
  `grant_target`. A desktop action's card carries its `target` as
  `effect|what — app` (`send|click «Enviar» (button) — Outlook`), risk `high`,
  choices `deny`, `allow_once`, `allow_session`.
- A session grant kept from before (no target) is bound, without asking, to
  the first call it covers. One for an irreversible action on this PC (also
  a task's, with no rule) covers only a send: a delete, a purchase or a
  publication asks. A grant kept «always» from before that names no folder,
  or one as wide as the home folder, asks once again.

A conversation in a project works in one tree: the project's folder or, when it
is a child with a copy of its own (a git worktree in the project's
`.rinari-worktrees/`, made from its last commit), that copy. A session's
`work_root` says which (`null` outside a project; `project_root` is always the
project). Relative paths, commands, git, `workspace.dir.list`,
`workspace.file.search`, `workspace.file.read`, `repo.status`, the checks and the
completion gate of its turns are about that tree, and its subagents work there
too. A subagent with `use_worktree` has a copy of its own, made from the last
commit of the tree its mother works in. Opening the project in a terminal does
not take a child out of its copy. Copies are never listed, searched or counted as
part of the project.

`workspace.file.resolve` (`session_id`, `path`, `turn_id`) authorizes a file
exactly like `workspace.file.read` (session root, turn provenance, private
paths) but never reads it as text: it returns `path`, `name`, `size`, `kind`
(`image`, `video`, `audio`, `pdf`, `text` or `binary`, from the first bytes),
`mime` and `preview_limit`. The desktop uses it to play media, open a file
with the system app or reveal it in its folder, at any size.
`artifact.resolve` (`uri`) does the same for an artifact: `path` of its stored
bytes, `name`, `size`, `kind` and `mime`, so an audio or video artifact plays
in the desktop instead of being read as text.
`session.open` also returns `branch_change` (`from`, `to`, `since`,
`reference`, `session_id`) when a `[git-branch]` warning was produced. The
reference is the branch last observed while Rinari worked in that git worktree
(`reference: last_work`, written at the start and end of every turn, from any
conversation), or the checkout the first time a worktree is seen
(`first_seen`; that first sight is recorded silently). Each change is reported
once. `sessions.git_branch` keeps the historical branch a conversation started on.
Attachment references carry `coverage` for PDFs (`total_pages`,
`prepared_pages`, `text_pages`, `ocr_pages`, `empty_pages`,
`unprocessed_pages`, `failed_pages`, and `pages[]` with each page's `method`
and `reason`) and accept `keep_image` with `ocr` on images: the OCR text and
the pixels both reach the model (capability `reading_coverage_v1`). Every
attachment, images included, is listed for the model with its artifact URI and
sha256, so tools can reuse the original.
`turn.stopped.details.stop` names a loop stop (`loop`: the detector kind,
`subject`: what repeated), or the approval a turn paused on (`approval`:
`{tool, capability, description}`, with `reason: "approval_expired"`), so
clients word it in their language.
A stream that ends without its terminal event fails with
`STREAM_INTERRUPTED` and `close` (`eof` or `done_marker`), `transport`,
`endpoint` (no query or credentials), `http_status`, `request_id`,
`bytes_received`, `elapsed_s`, `idle_s` and `partial_tool_calls`.
Every stored title emits `session.renamed` (`session_id`, `title`,
`previous_title`, `source`: `manual`, `generated` or `fallback`). The first message names the
session through the model; when no usable title comes back, the trimmed
message is a provisional `fallback` and later turns retry from that same
message (three failures at most, each a `SessionTitleFailed` event with only
its reason). A manual rename ends the retries.
The first text of a turn written by a different model than the last one that
wrote in the session is followed by `model.changed` (`after_model_call_id`,
`previous`, `next`, each with `model_id`, `alias`, `provider_model_id`,
`provider_alias` as named at that moment). A model that was selected but failed
before writing does not count. The event is persisted with the turn, so
`session.timeline` rebuilds it in place.
Slice 6a adds project workspace reads: `task.tree/get`,
`verification.latest/plan`, `checkpoint.list/show/restore`,
`project.changes` (porcelain files + branch/head/dirty, `available:false`
outside a repo; every path as it is on disk, accents included), `project.diff`
(unified, truncated, binary-safe). `checkpoint.show` says of each file whose it
is, whether it was there and how many bytes were kept (`bytes: null`: none), and
never its content. `checkpoint.restore {path, checkpoint_id?, preview?,
allow_mixed?}` answers a preview with `operations: [{path, action, code, reason,
ownership}]` (`action`: `restore`, `delete`, `noop` or `skip`; `code`: `agent`,
`same`, `user`, `mixed`, `not_kept` or `failed`) and a restore with `applied` and
`skipped` (the same rows).
Slice 7a adds agent routing: `agent.list` (definitions + assignments),
`agent.config.get/set` (model/fallback/enabled/effort per agent, `clear`
to reset; aliases must resolve and support tool calls; effort is low,
medium, high or null/inherit, anything else is `INVALID_PARAMS`),
`session.events` (persisted lifecycle incl. SubagentStart/Stop). Spawn
resolves assigned model → fallback → parent caller, and the stored
effort (when set) reaches the invocation through the existing
`reasoning_effort` call path.
Slice 8a adds Soul 3.0: `soul.list/get/create/update/remove/activate`,
`~/souls/<id>/{soul.toml,identity.md}` store, bundled `rinari-default`
(4.0 since 2026-10-09, see docs/soul.md), global activation; legacy
`~/soul.md` keeps working (active > legacy > bundled). Main-agent prompt uses
the active soul; subagents stay functional. `soul.settings.get` →
`{settings: {character_intensity, options, default}}` and `soul.settings.set
{character_intensity: "minimal" | "balanced" | "full"}` (same result;
anything else is `INVALID_PARAMS`; capability `soul_character_intensity_v1`)
scale how much of whichever Soul is in effect shows; default `balanced`.
Plan 0.4.0 #87: `soul.export {id, folder}` writes `<folder>/<id>/{soul.toml,identity.md}`
(`<id>-2`… never over an existing folder) and `soul.import {paths}` takes that
folder, or the `.toml` and its `.md` (a lone `.toml` finds `identity.md` or
`<name>.md` beside it), saved as a new custom soul with a free id. A soul's
text may be empty: it then speaks only with the character level.
Slice 9 adds the ecosystem surface: `mcp.list/get/create/remove/enable/disable/test`
(remote servers, `mcp.update` and `mcp.probe`: see `mcp_remote_v1` below)
(plain secrets rejected, test failures reported not raised), `plugin.list/get/enable/disable/diagnostics`
(doctor merged into list), `tool.list` (native registry), `policy.get`
(mode→profile mapping; souls/profiles never relax it). No engine-level
browser session is tracked in v1 (browser runs per-turn).
Slice 10 adds observability: `artifact.list/read` (URI-addressed, bounded,
truncated flag, no internal paths leak), `artifact.export` (`uri` +
existing `dest_dir` → real path; basename-contained, numeric suffix on
collision, never overwrites), `context.get` (compaction state +
counts from CompactState, no invented pressure %), `usage.get` (model calls
+ tokens + tool calls aggregated from persisted events; cost always null —
pricing unknown). No `pty.*` in v1 (see the post-v1 runtime entry below).
Slice 11 adds workflow: `session.queue.add/list/clear` (bounded FIFO,
auto-runs after the live turn with normal turn boundaries + approvals,
`session.queue.updated` events). `session.queue.add` takes `attachments` like
`session.turn.start`: they are read and checked when queued and start the
queued turn with its message; the list shows the text the owner wrote. Permissions v3 (`permissions_v3`): the
profiles are cut by what cannot be undone. read-only reads anything (files
and the internet) and never writes, runs or sends. workspace is free inside
the project or chat folder, on localhost/LAN and reading the internet; it asks
once to write or run outside, send data to an internet host (a request body or
a non-GET method, `ssh.inspect` or `ssh.run` to a public host), call an MCP tool, interact
with a web page or `git push`. A command given its own `cwd` (shell,
process, pty) is judged where it runs: its relative paths resolve from
there, and outside the project only plain inspection (`ls`, `cat`,
`git status`/`log`/`diff`…) runs without asking (`shell_cwd_outside`).
full-access asks for none of that. Every profile
asks for the hard list (force push, deleting outside the project; never granted
for good) and for system secrets (`~/.ssh`, GPG/cloud keys, OS and browser
credential stores; project `.env` files are ordinary work).
A line is judged by each command it runs, read as the shell that gets it does
(cmd, PowerShell, a POSIX shell, or none for `argv`): after `&&` or `|`, on a
second line, in `$(...)` or in `bash -c "..."`. What it only carries (a commit
message, a search, a document written with `<<EOF`) is text, so naming a
command there is not running it, not even one that is refused in every mode.
The variables a call sets (`env`) are part of it: the card shows them before the
command, an answer for one command holds only with the same ones, and in
read-only a command that only reads is asked with any but those of language,
colour or time zone (`GIT_EXTERNAL_DIFF` makes `git diff` run a program). On
Windows such a command takes no program from the project's folder.
Once a turn has read
external content (an internet page or API, an MCP result), itself or a subagent
of it, sending data out asks (`rule_id = external_content_send`); in full-access
only with `permissions.ask_new_destinations` on. Approvals offer
`allow_project`: "always" for this project, or for every loose chat, kept in
`policies/project_grants.json`, bound to the rule that asked (a host, a folder
or the rule itself) and listed/revoked with `permission.grants.list` /
`permission.grants.revoke`. `network.mode` defaults to `auto` (the profile
decides); `ask` keeps the old per-host prompt, `allow`/`off` as before. An allow rule
or `network.mode = allow` relaxes prompts only: read-only still never sends,
and after external content a send to an internet host still asks.
A turn started with a command keeps it on the owner message:
`origin = {kind: "user", command, command_kind: "command" | "skill"}`, so a
client shows a chip instead of the raw `/name`. `capability.search` also
returns matching skills (`skills[]`), scored with the tools, and tells the model
to activate the first one when it answers the request better than any tool that
matches. An exact name, or a request that one match answers far better than the
rest, comes back as one full card (schema and exact `tool.call`) and the names of
what matches less; an ambiguous one as short rows, with a card for the nearest.
A request that names a connector is answered inside it. Its name alone gives all
it has: the rows of a small one and, of one with more tools than `limit`,
`families[] {family, tools, such_as[], available?}` (a word of their names, how
many have it, one or two of them), `names[]` for the ones no word groups, and
`about`, what its server says of itself. `guidance` has the next search word by
word, `after:<name>` included when more are left; `results` is then empty.
Skill validation checks required tools against every built-in tool
(`rinari.*`, `skills.*`…), not only the native ones, and skips MCP/plugin tools.
Steering (`turn_steering_v1`):
`session.turn.steer {session_id, message}` puts a message into the running
turn instead of after it. Nothing is interrupted: the loop adds it to the
history after the current step (a tool round, or an answer, which then stops
being final) and the model continues with it. The model reads a short note
that the owner sent it mid-task; the chat shows only the owner's text
(`origin.steer_id`). Event `steer.applied {steer_id, content}` marks where it
was read, emitted only as the next model call takes it: a turn cut before
then (Stop, Presencia turned off, even at the instant its answer lands)
never applies it, and a report steered in (a child's, an errand's, a
watched chat's) stays unread for the next wake (0.4.6). With no turn
running it is an ordinary message (`delivery:
"queued"`, started at once); one that arrives while the turn is finishing
becomes the next turn; one left unread by a turn that was stopped or failed
comes back in `steer.returned {messages, reason}` instead of starting work
the owner just stopped. Desktop only for now: the REPL reads input between
turns. `profile_bundle.list/get/create/apply/remove`
(soul + mode + per-agent models applied through the existing setters with
an applied-report; no policy invention), and `rinari desktop [path] [--session id]`
handoff to Rinari Agent (`rinari code` remains a compatibility alias).
Binary resolution: explicit `--binary`, then `RINARI_AGENT_BIN`, then legacy
`RINARI_CODE_BIN`, then `rinari-agent` on PATH, then legacy `rinari-code` on PATH.
An invalid explicit path/environment override fails instead of silently launching
another executable. Explicit --project/--session args preserve single-instance routing.
`rinari agent` continues to execute autonomous tasks; it does not open the desktop.
Post-v1 lifecycle: `session.close` (`ref` → state `closed`: hidden from
default `session.list` unless `include_closed`, restorable via resume,
rejects new turns with `SESSION_CLOSED`; rejected with `TURN_RUNNING`
while a turn runs, in this Engine or in another process, and so are
`session.archive` and `project.remove`) and `session.delete` (`ref`, `cascade` default false;
running turn, in this Engine or in another process → `TURN_RUNNING`; always
drains the turn queue and reports
`queue_dropped` + `checkpoints_removed/kept` + `artifacts_removed/kept`;
cascade also removes the session's checkpoints and session-retention
artifacts; tasks are project-scoped and never deleted with a session).
`rinari session delete` is the same operation (`SessionService.delete`).
Files with no row go too (`session_delete_files_v1`, 0.4.6; also in
`conversation.delete`): always what nobody can reach any more (the whole outputs
its tools saved (one that a branch's history names stays until the last
conversation that names it is deleted), the copies that undo its changes unless another conversation's
changes need them, its browser profiles, its chat folder when it is empty), and
with cascade what it downloaded or captured into its artifacts. A chat folder with
something in it (the owner's files, what was made for them) stays unless the
caller sends `delete_files: true`, which `cascade` never implies; what another
conversation showed or changed, or a folder something else uses, stays even then.
`files {removed, pending, kept: [{path, in_use}]}` counts what went, what could
not go now (a file open in another program: it goes at the next deletion or when
the Engine starts) and names where some stay (`in_use`: another conversation, a
project, a scheduled task… uses it). `agency.agent.delete`, `agency.team.delete`,
`project.remove` and `project.delete` delete conversations with cascade and never
ask for their files: their results carry `files`, the sum of them. Later the
owner removes what is not in use with `rinari artifacts gc` and with
`storage.clean {section: workspaces}` (the storage part of the app's settings),
which leaves any folder that something uses; `storage.usage` names beforehand the
folders it would take (`folders: [{path, bytes}]` on the `workspaces` section).
Nothing that runs by itself takes a chat folder with something in it.
`session.branch` (`ref`, `title?`, `checkpoint_id?` as history upper
bound, `until_turn_id?` to stop after that turn's last message («Bifurcar»
on an answer, 0.4.6; an unknown turn → `NOT_FOUND`, and a compact state that
covers later messages is not copied) → independent copy of conversation +
compact state + checkpoints with `branched_from` ancestry; task graphs not
copied).
A branch (0.4.6) keeps the whole of each message: its pictures, attachments, the
text that was shown and its turn, under a new `turn_id`, so it can be branched
again from any answer. The files that its messages name are its own: each is one
file on disk with a name in each conversation, and goes with the last of them.
Its pins and documents come too, a document as a draft to check again. It opens
what the copied turns showed or changed elsewhere, from the folder each of them
worked in. What was checked and approved, permissions, questions, checklists,
goals, scheduled and watched things stay with the original, and nothing made after
the chosen answer comes, checkpoints included. A branch made before keeps working
as it was, and its files stay while it names them.
Post-v1 projects: `project.list_recent` (`limit` 1..100 default 20,
ordered by shared session activity, never a second store;
`last_opened_at` falls back to record recency; `active_session_id` binds
the latest non-closed session; `git_head` `{branch, detached, sha_short,
operation}` read from `.git/HEAD` without running git, also in
`project.list`/`project.get`), `project.open` (`path` → upsert +
recommended session, created or reused-and-touched; `$HOME` rejected;
plain dirs promote to PROJECT) and `project.status` (git truth +
`active_session_id` dashboard binding; branch/dirty live here, not in
the recents list). `project.intelligence` (`path` → read-only repo
understanding: languages/frameworks/commands, index status, instruction
scopes honoring the trust gate; uncomputed fields omitted, never
fabricated).
Post-v1 soul: `soul.get_effective` (`ref` → `soul_id` + `source`
session/global/legacy/default), `session.soul.set` (`ref` + `id`; unknown
ids rejected NOT_FOUND before writing) and `session.soul.clear`
(`ref` → back to the global chain); the pin reaches prompt composition
and survives restarts; a pin to a removed Soul fails loudly.
Post-v1 agents: `model.capabilities` (`provider` + `provider_model_id` →
normalized map tools/streaming/structured_output/reasoning/vision/
max_context_window with `supports_tools` + `unknown`; vision is always
unknown until an adapter determines it, never an invented false).
Post-v1 runtime: `pty.start` (`command`, `cwd?`, `env?`, `cols?`,
`rows?`, `session_id?` → user-initiated terminal over the shared PTY
backend) + `pty.write/resize/read/list/terminate` with `pty.output` /
single `pty.exit` events; `cwd` defaults to the folder the session works in
(its `work_root`) and is never the home root; dead-handle terminate is
no-op success; restart reports no handles.
Desktop terminal (`desktop_terminal_v1`): Windows spawns through ConPTY
(pywinpty, a win32-only dependency), so `PTY_UNSUPPORTED` now means only a
missing backend. `command` is optional: without it the default of
`pty.shells` opens (PowerShell 7, then Windows PowerShell, cmd and Git Bash
when found; the user's login shell on POSIX). `pty.write {raw: true}` sends
keystrokes as typed (no newline appended). Output is kept in a 256 KB tail
addressed by byte offset: `pty.output` carries the `offset` where its chunk
ends and `pty.read` returns the tail plus its end `offset`, so a terminal
that reattaches repaints from `pty.read` and skips events it already has.
A chat without a project whose cwd is the home root opens in `~/Documents`
(an explicit home-root `cwd` is still refused). The model-facing `pty.*`
tools are unchanged and stay POSIX-only.
Scheduled tasks (`scheduled_tasks_v1`): `schedule.list/get/create/update/
delete/runs/run_now/grant`, events `schedule.changed`,
`schedule.run.started`, `schedule.run.needs_you` and
`schedule.run.completed`. A task is a reminder or a prompt for an agent turn
(project or chat, mode, model, skills) on a local-time schedule (`once`,
`interval` in minutes or seconds, from 5 s, `daily`, `weekly`). The serving
Engine checks every 5 s; a run due while it was down still runs within 12 h and is
recorded `skipped` after that, as is one whose previous run is still active (a
one-time task waits for it instead: it has no other time).
Of the times a gap missed only the last one counts: how late it is, and the one
run for all of them. A reminder is only a message: it is always delivered, and
more than 5 minutes late its text starts with the time it was for (`[YYYY-MM-DD
HH:MM] …`, local).
An agent run is a turn in its own session ("⏰ name · date") with
`origin.kind = "schedule"`. The task's `grants` ({capability, target?}) are
seeded as session grants of that session: creating the task approves them.
Anything else asks as usual: the run turns `needs_you`, and if the approval
expires the run ends `blocked` with what it needed as its reason.
`schedule.grant` adds a capability to a task by task id or by the run's
session ("allow for this task"). With `grant_binding_v1`, given the run's
`session_id` (and optionally the card's `approval_id`), it keeps what the
waiting card would bind to: its `rule_id`, and `effect|app` or the folder as
the target, so the task grant covers what the owner saw and no more. A task
grant is `{capability, target?, rule_id?}`; one without `rule_id` covers the
capability, as before. The lazy `schedule.propose` tool creates
the task at once when the owner asked in their own turn (`origin_kind` user)
and only proposes it otherwise (another pane, another task); either way it
carries no grants, so a run asks for what it needs. The desktop receives it
whole as a `schedule.proposed` event (`created`, and `task` when created).
Its result gives `next_run_local` (the machine's local time) with
`next_run_at`.
Time from now and «Repetir aquí» (`schedule_target_v1`): a one-time schedule
may be `{kind: once, after: {minutes, hours, days}}` (1 minute to 366 days),
turned on create into the `at` it means, rounded up to the minute: what is
stored is always `at`. Every turn, whoever started it, gets a harness note
(`origin.source = "clock"`) with the local time right after its message; the
system prompt keeps the day only. An agent task with `target:
"this_conversation"` and its `session_id` (`schedule.propose`
`in_this_conversation: true` sets both to the conversation it was asked in)
runs as one more message there, with its history and the conversation's own
model, mode and permissions. It carries no grants and nothing of the task is
applied to the conversation (model, mode, permission mode and skills are
cleared), and its turn is not the owner's (`memory_origin` automation,
`origin {kind: schedule, task_id, run_id, target, task_name}`). With a turn
running or messages waiting, the run is `queued` in the conversation's queue,
whose entries carry their `origin` and `display_message`; it starts when the
queue reaches it, a queue lost with the Engine is filled again on the next
start (within the 12 h window), and `session.queue.clear` ends it `cancelled`
(`cancelled_by_owner`). Cancelling, switching off or deleting the task, from
any place (`schedule.update/delete`, the model's `schedule.update/cancel`,
`rinari schedule disable/remove`, an Agency pause), ends its queued runs
`cancelled` (`cancelled_by_owner`) in the database at once; the Engine takes
them out of its queue, and before a queued run starts it checks that its row
is still `queued` and its task still exists (not that it is switched on: a
one-time task switches off as it fires). A run cancelled by another process
is announced with `schedule.run.completed` (`quiet: true`) when the queue
reaches it, and a restart does not bring it back. An archived conversation
is used as it is and stays archived; a deleted one fails the run
(`conversation_deleted`) and switches the task off. A conversation left out
of memory still runs. In Presencia's conversation while she is turned off
(`presence_off_v1`) the run does not start: it ends `blocked` with reason
`presence_off`, announced like any other problem. A run whose turn stopped on
its own (`turn.stopped`) ends `failed`, not `cancelled`, with the stop's
`reason` (`loop`, `stagnation`, `emergency_limit`, `empty_response`), or
`blocked` when an approval nobody answered came first; it takes the change of a
watched folder, so the same change does not start it again.
How a run ended and whether to tell it (`schedule_delivery_v1`, 0.4.6). Every
run and `schedule.run.completed` carry `problem`: its end is something the
owner has to hear of, also from a task whose `notify` is `problems`. It is
true for `failed` and `blocked`, for work that did not run because it was too
late (`skipped`, `missed`), and for a `completed` run whose result was not
delivered: the work ran (`completed` keeps that meaning) and its `reason`
says why nobody got it (`not delivered: …`), so such a run is never `quiet`.
The event carries `scheduled_for` too, the time the run was planned for. A run
in progress when the Engine stopped ends `failed` (`engine_restarted`) and its
event is emitted once, on the next start.
A result posted in its office that woke nobody (`not delivered: posted, but
not woken: …`) is a problem only when it was for one teammate.
What a run did and where its result got to are kept apart, and every run
(`schedule.get/runs/run_now`, a task's `last_run`) carries both. What it did:
`phases` (`turn`, `command` with its `exit_code`, `connector`, `flow`, each with
its `status` and `reason`), `files` its turn changed or showed, `verification`
(the Engine's own verdict, null when it checked nothing), `left` (what the
answer says is still open) and `summary_cut`; `schedule.run.get {run_id}` gives
the run with its whole `result {text, external, cut}`. A command that failed and
whose output Rinari then looked into ends `completed` with both phases, `reason`
`exit code N` and `problem`; a `flow` phase says how that flow goes now. Where it
got to: `delivery` (`not_needed`, `pending`, `delivered`, `failed` or `unknown`,
the worst of them) and `deliveries`, one per `destination`: a team's office, a
teammate, or the connector of a rule that delivers. Each says its `attempts`, why
it did not arrive and its `receipt`. `unknown` went out and got no answer; a
completed run from before 0.4.6 with somewhere to go reads `unknown` too, with no
`deliveries`: not confirmed. The event carries `delivery` when it is not
`not_needed`. `schedule.delivery.retry {run_id, destination?, confirmed?}` sends
the result the run kept again to where it failed, as it was planned then, and
never does the work again: it answers `{run}` at once and
`schedule.delivery.updated {task_id, run_id, status, reason, problem, delivery,
deliveries}` says how it went. A run delivered at last is `completed` with no
problem. One that may have arrived is refused (`SCHEDULE_DELIVERY_UNKNOWN`)
unless `confirmed: true`: the owner looked and it is not there;
`schedule.delivery.confirm {run_id, destination?}` is the other answer: it is
there, nothing is sent. A run whose whole result was not kept refuses with
`SCHEDULE_RESULT_NOT_KEPT`, one being delivered with `SCHEDULE_DELIVERY_ACTIVE`.
The Engine never sends again on its own, except what it knows did not go out: at
its next start, a result that was waiting when it stopped. A post cut there is
looked for in the office first; a connector's is `unknown`.
What is kept has its credentials hidden, also when it is sent again.
What a task does in a conversation is not the owner asking
(`schedule_continuity_v1`, 0.4.6). A harness note (`origin.source = "schedule"`)
says which task sent the message, for its turn, for later ones and for a
compaction's summary; the message is neither the conversation's goal, nor one of
its constraints, nor its title. The owner's open steps stay as they are: the run
may mark the ones it did (`checklist.update`) and its answer closes none; a list
of its own shows while it runs, and at its end `checklist.updated` brings the
owner's back, in a later revision. A task may go on from its last run
(`use_last_result`, false by default, for a task that runs a turn): each run gets,
after its prompt and as data, what the last one that went well made: its files,
its answer and what it left open, at most 4000 characters, with no other model
call. The message shown is the prompt alone (`display_message`). If that run had
read something from outside, the new one starts with the guard for outside content on.
When a task runs (`schedule_times_v1`, 0.4.6). A task that is on always has a
next date: a cron for a day that does not exist (31 February) is refused when
created or edited, as a one-time schedule in the past is, and one saved by an
older version is off. `off_reason` says why a task does not run by itself:
`never_runs` (its schedule matches no date), `time_passed` (its only time went
by) or `paused` (switched off; `paused_by` says by whom when it was not the
owner). It is null while the task is on. An interval counts from the time each
run was planned for, not from when it was seen some seconds later, so it does
not drift; after a long gap the task runs once and waits for its next time
ahead.
The Engine works its times out where they will run: a task gives `next_runs`,
its next three (`{at, local}`, `local` by the clock of the Engine's machine with
its distance from UTC then), the first of them `next_run_at`; both are empty while
it is off. `schedule.list/get` give the `timezone {name, utc_offset}` every
schedule is in (`name` is what that system displays, not an IANA name: show it, do
not look it up), and `schedule.preview {schedule}` → `{schedule, description,
next_runs, timezone}` does it for one that is being written, or refuses it with the
reason that saving it would. Beside `last_run` (the newest, a skipped one too) a
task gives its `active_run` (`queued`, `running` or `needs_you`, however many were
skipped since) and its `last_result_run`, the last that did something and ended.
A time runs once: a one-time task that ran has no other, and after the system's time
zone moves, a daily or cron time that already ran is not run again by the same clock
time. A next time further off than the schedule could give from now (the system's
clock was far ahead once, by more than two days) is worked out again.
`schedule.run_now {task_id}` is «Test now» for a saved task: it runs, for real and
now, with what the task has (its permissions, its destinations), also when it is
off, its folder has not changed, its rule reached `max_per_day` or Presencia is
off. It moves nothing: `next_run_at` stays, and it does not count for `max_per_day`.
It answers the run as it is by then: `running`, `queued` (its conversation is
busy), `completed` (a reminder) or `failed` with its `reason`; with one in progress
it is refused (`SCHEDULE_RUN_ACTIVE`). `schedule.rehearse` is not a run: it reads
with the first tool of a rule and sends nothing.
The history of a task (`schedule_history_v1`, 0.4.6). Its times skipped one after
the other for the same reason, when that is no problem (nothing new, the run before
still in progress), are one run, the last of them: `times` says how many and `since`
from when. A run that comes after times that passed with nothing open to run them
says how many in `missed` (its event too), a run skipped as `missed` counting itself.
`waits` and `waited_s` are how often and how long it waited for a permission. The
last 200 runs of a task are kept. Of the older ones, those in progress, the last 200
that ended in a problem the owner has not seen (`unseen`), those with a result still on
its way, the last that did something and the last 20 that went well; the rest go,
with the result they kept. The whole result of the last 10 runs that ended in a
problem is kept; of an older one without destinations, its start and its end (its
`result` says `cut`). Reading the runs is not seeing them: `schedule.seen
{task_id}` (or `{run_id}`, for one) → `{task}` is a client saying that the owner was
shown how they ended. A reminder told late, because nothing was open at its time, is
no problem and reads `unseen: true` too, so a client that starts slowly can still show
it. Until then the task counts its problems in `unseen_problems`, and
`schedule.changed` with `change: "seen"` tells the other clients. A run from before
0.4.6 reads `unseen: false`: whether it was seen is not known, so one that ended in a
problem is kept too, until then. `schedule.runs {task_id, limit?, cursor?}` → `{runs,
next_cursor}` goes back to the first one there is (`next_cursor` null at the end). A
result kept beside its run goes when the conversation it was made in is deleted.
`schedule.get` gives in `stats` how the last 200 went, in numbers only: how each
ended, `missed`, `overlaps`, `skipped_other`, the delay they really began with, how
long they took and waited for a permission, and how many `deliveries` are pending,
failed, unknown or `repeated` (tried more than once).
Rinari Agency audit (`agency_audit_v1`, 2026-10-21). A chain of work stops
at 8 hops (D-31; 5 mentions per message, 20 deliveries per chain). Whatever
stops it (`too_many_hops`, `too_many_mentions`, `too_many_deliveries`,
`too_many_returns`, `no_chief`, `could_not_start`, `wait_expired`,
`wait_cancelled`) leaves one office message per chain and reason
(`system: true`, `author_kind: "system"`, `notice {kind: "stopped", reason,
detail?, chain_id}`) and `agency.chain.stopped` carries `team_id`, `name` (the
team's), `chain_id`, `reason`, `detail?` and its `message_id`. `agency.chain.dismiss
{team_id, message_id? | chain_id?}` → `{dismissed: [ids]}` marks it seen
(`notice.dismissed_at`); it stays in the office. An agent leaving a team
(also by archive) posts `notice {kind: "left", agent, chief}` (`chief` null:
no chief left). The post tool `office.say` answers `{posted, team, hop,
mentions, woken: [names], not_woken: [{name, reason, candidates?}], note?}`
with reasons `too_many_hops`, `too_many_mentions`, `too_many_deliveries`,
`already_woken`, `stopped_by_owner`, `not_in_team`, `unknown_name` and
`ambiguous_name`; `note` tells the model plainly which mentions were not
delivered and the exact names to use. A mention is a teammate's full name
or, when it is unambiguous, the first whole words of one («@Operator» →
«Operator de MetaTrader»). A delivered errand wakes only the agent that
asked: in its post a review turn (`origin.kind: "agency_delivery"`) whose
answer stays in the post; the owner's own errands wake no agent. The office
message of a delivery mentions only the asker. `agency.status` adds
`session_ids {working, needs_you}`, `stopped` (the profile, or the active
one, is halted) and `waiting_for_owner {errands, chains}` (delivered errands
only the owner will review and stopped chains not dismissed); `needs_you` is
the agents waiting for an approval plus those two. `agency.resume` →
`{resumed, restored_errands, resumed_rules}`: errands «Detener a todos»
blocked go back as they were (in progress → pending) and the rules it paused
(`paused_by: "agency_stop"`) are switched on again; errands a cut turn left
during the stop, and rules the owner switched off, stay. While halted, the
owner's own message in an agent's chat runs; nothing else wakes. The owner
acting in one team while its profile is halted (`agency.office.post`,
`agency.errand.create`, `agency.errand.retry`, `agency.flow.start`, once the
request is accepted: a refused one resumes nothing) puts that team alone
back to work (0.4.6): what the stop blocked or paused of it goes back as
with `agency.resume`, the other teams stay stopped and `agency.status`
still says `stopped` until `agency.resume`. A new `agency.stop_all` stops
it again. `agency.team.list` entries add `halted` (nothing of the team
starts now: stopped alone, archived, or its profile halted and the owner did
not go back to work in it).
Flows (`agency_team_work_v1`): cancelling a run (`agency.flow.run.cancel`,
deleting its flow, archiving its team) ends it `cancelled` first, then every
errand of it and of its chain, in any team and a delivered one too, ends
`cancelled`, the turns working in that chain are cut and what was queued for
it is dropped. Reviewing an errand of a run that no longer runs is refused,
and neither its errands nor a waiting review start. A cancelled errand
settles its step like an accepted one: the run goes on, or ends `cancelled`
when nothing of the step was accepted; a step nobody of the team can do any
more ends it too. A run keeps the flow as it was when it started (0.4.6):
editing the flow (`agency.flow.save`, or the chief's `flow.save` with the
same name) changes no step, doer or approval of a run in progress, and the
run's `flow`, `steps` and `step_name` stay those it started with; runs in
progress when the Engine updates keep the flow they had then. A step saved
with no `approval` is the chief's to approve (`chief`); a saved flow keeps
the approvals it stored.
A team made from a description keeps what it still needs in `setup` (its «To
get started» list; `agency.team.setup.get {team_id}` looks at it again and
`agency.team.setup.resolve {team_id, item_id, action: "assign" | "manual",
connector?}` settles a piece): `{id, agent_id, kind: "catalog" | "missing",
catalog_id?, name?, need?, connector?, status: "pending" | "done",
resolution?}`. With `agency_setup_ready_v1` (0.4.6) a piece is done when its
connector works, not when it is added: signed in if it needs it, connected
and with its tools listed. Until then it is `pending`, and so is one whose
state is not known yet; the Engine settles it by itself when it sees it, with
`agency.team.changed`. `connector` is the one chosen for the piece: assigned
(it stays pending until that one works; the account of another agent or team
is refused), or an installed one of the plan that misses its sign-in (also in
`pending` of `agency.team_draft.ready` and `agency.team.check`). The routines
that waited (`paused_by: "setup"`) start with the last piece; in a team
stopped or archived meanwhile they take that pause and start when it ends.
`agency.agent.archive` → `{agent, left_teams, paused_rules}`: it leaves every
team (as `agency.team.leave`: turn cut, errands to the chief, next member as
chief), its rules are paused (`paused_by: "agent_archived"`) and its running
turns cancelled. `agency.agent.unarchive {agent_id}` brings it back without
teams, rules still off. `agency.agent.list {archived: true}` lists only the
archived ones. `agency.agent.get {agent_id, limit?}` sessions carry `agency
{kind: "direct" | "post" | "former_post" | "rule_run" | "child" | "other",
team_id?, team_name?, task_id?, run_id?, parent_session_id?}`. The agent card
has `soul_id` (a saved Soul, `soul.list`; unknown → INVALID_PARAMS): an
agent never gets Rinari's active Soul, her character intensity nor the
constitution's «Yourself»; its card is its identity and, with `soul_id`,
that Soul is its character (D-34). In a post an agent sees its own
connectors and accounts plus the team's (D-33). A task of an agent takes
`deliver_to {kind: "office", team}` (one of its teams) or `{kind: "agent",
agent, team?}` (a teammate), by id or name, stored as `{kind: "office",
team_id}` / `{kind: "agent", agent_id, team_id}`: a completed run's result
(the final answer, the reminder or the connector's result) is posted in that
office as the agent, mentioning only the teammate for `agent`; a failed
delivery is the run's `reason` (`not delivered: …`; of the mentions that woke
nobody, the first ones and `+N` for the rest) and a `problem`. `schedule.propose`
takes `deliver_to` with names. An agent's direct chat has `office.say {team,
text}` for the offices of its teams, and `teams.list` says which are `yours`.
`agency.templates.list {language?}` → `{templates: [{id, language,
languages, team {name, purpose}, agents [{name, role, instructions,
permission_profile}]}]}` (English when the language is missing) and
`agency.team.from_template {template_id, language?, model?, name?,
rinari_profile_id?}` → `{team, agents}` creates them (no connectors,
accounts nor budget). Every conversation of an agent is refused, in every
mode, any `fs.*` path or shell command (its folder or a path in its text,
quoted, relative, `~` or a variable) inside the Engine's home, except its own
workspace and outputs and, for reading, installed skills (policy rule
`engine_home`); a path a command builds at run time is not seen.
Remote MCP (`mcp_remote_v1`): servers are `transport: "stdio"` (a
`command` array) or `"http"` (a `url`, http/https, no userinfo) speaking the
Streamable HTTP transport of MCP 2025-03-26: one POST per JSON-RPC message
with `Accept: application/json, text/event-stream`, a JSON body or an SSE
stream as the answer, the `Mcp-Session-Id` from `initialize` resent on every
request, `MCP-Protocol-Version` once negotiated and `DELETE` of the session on
close; TLS is always verified. The legacy HTTP+SSE transport is not supported
(`MCP_TRANSPORT_UNSUPPORTED`, hint `legacy_sse_unsupported`).
`mcp.create {name, transport?, command?, url?, env?, env_refs?, auth?,
headers?, timeout_s?}` and `mcp.update {name, …same fields}` share the shape:
`auth = {kind: "none" | "bearer" | "headers", token?}`, `headers = {Name:
"plain" | {value, secret?} | null}`, `env = {NAME: secret | null}` (stdio),
`timeout_s` 1..300. A secret is a literal string, `{value}`, or `"env://NAME"`
/ `{env: NAME}`; literals go to the credential store under
`mcp/<server id>/<slot>` and the row keeps only the reference; `keyring://` or
`file://` references from a client are refused (`INVALID_PARAMS`), so a server
can never be pointed at another stored secret. `mcp.get`, `mcp.update`,
`mcp.remove`, `mcp.enable` and `mcp.disable` act on a global server; with
`scope: "project"` (`mcp_server_scope_v1`), on a project's, and `path`, the
project's folder, says so too and answers `NOT_FOUND` for a server of another
folder. Turning a server off closes its connection and takes its tools away
from every conversation that has them; turning a project's on connects it at
once for its folder (or `path`), when it is trusted. Header names that look
sensitive (auth, token, key, secret, password, cookie, session) default to
`secret: true`. `mcp.update` merges `env`/`headers` per key (`null` removes
one and retires its stored secret), replaces `auth` (`{kind: "bearer"}`
without `token` keeps the stored token; `kind: "none"` clears it); switching
transport drops the other transport's fields. Views (`mcp.list/get/create/
update/enable/disable`) add `url`, `argv`, `timeout_s`, `auth {kind,
token?}`, `headers [{name, secret, configured, value? | source, env_var?}]`,
`env [{name, configured, source, env_var?}]` and `warnings`
(`plain_http_remote`): flags and env-var names, never a value.
`mcp.test {name}` connects with a fresh client (the cached connection used by
turns is untouched; a disabled server can be tested) and `mcp.probe {name?,
…fields}` tests a configuration without saving anything; with `name` the
fields patch that saved server, so an edit form tests a new URL without
re-typing a stored token. Both return `{test}` and never raise for connection
problems: `{ok, server, transport, latency_ms, server_info {name, version},
protocol_version, tools, names, resources, prompts, partial}` (`resources`/`prompts`
are null when the server does not advertise them; `partial` names the lists
that may lack some, below) or `{ok: false, code,
message, http_status, hint, retryable, latency_ms}`. Codes:
`MCP_AUTH_REJECTED` (401/403), `MCP_NOT_FOUND` (404, or an unregistered
name), `MCP_UNREACHABLE`, `MCP_TLS`, `MCP_TIMEOUT`, `MCP_PROTOCOL`,
`MCP_HTTP_ERROR`, `MCP_TRANSPORT_UNSUPPORTED`, `MCP_SESSION_EXPIRED`,
`MCP_SPAWN_FAILED`, `MCP_SECRET_MISSING`, `MCP_NOT_CONNECTED`,
`MCP_DEPENDENCY` (a stdio server that exited). Hint keys: `check_credentials`,
`oauth_required` (a 401 and no OAuth sign-in: sign in, see `mcp_oauth_v1`),
`reauth_required` (the OAuth sign-in expired and could not be renewed),
`protocol_version_unsupported`, `check_url_or_network`,
`check_tls_certificate`, `server_slow_or_unresponsive`, `check_endpoint_path`,
`server_not_registered`, `not_an_mcp_endpoint`, `initialize_rejected`,
`server_error`, `request_rejected`, `legacy_sse_unsupported`,
`session_expired`, `check_command_installed`, `server_exited`,
`secret_missing`, `server_disabled`, `project_not_trusted`, `project_unknown` (a
project's server saved without its folder, `MCP_PROJECT_UNKNOWN`: nothing uses it
until it is added again from there). Messages carry no header values, tokens or
query strings.
Background connections (`mcp_background_connect_v1`, connectors plan C2):
the Engine connects every enabled global server when it starts, in parallel,
each on its own thread; a project server connects when a session of a
trusted project builds its runtime. No turn waits for any server: a server
that arrives later joins the running turn's registry (`capability.search`,
`tool.call`) and the turn note's index of what is connected, never the
model's tool list (F42). The connection, its client and its `tools/list`
live in the Engine process and are shared by every session. Their requests
run at the same time: one that is long, or fails, holds or cuts no other, and
one that had not left when the connection was closed goes on the next one.
`tools/list` is read again when the server sends
`notifications/tools/list_changed` (over Streamable HTTP, only when it arrives
on a POST's event stream: the standalone GET stream is not opened) and when it
refuses a call (below). Views add `status` (`idle` before any
attempt, `connecting`, `connected`, `reauth_required`, `error`, `disabled`)
and `connection {code, hint, message, tools, catalog, resources, attempts,
retry_in_s, retries_stopped, changed_at}`; `mcp.status.changed {name, status, connection}`
is emitted on every change, and `engine.diagnostics` carries the same per
server. A failed server is retried with a growing wait (2 s, 4 s, 8 s… up to
5 min; six timer retries in a serving Engine), by a call to one of its tools
once the wait is over, or at once with `mcp.reconnect {name}` (returns
`{server}`, usually `connecting`; the outcome arrives as the event). After the
sixth nothing is scheduled: `retry_in_s` is null and `retries_stopped`
(`mcp_connection_state_v1`) true, until such a call or `mcp.reconnect`. A call
inside the wait fails at once with the stored reason instead of waiting for
a timeout. `reauth_required` (renewing a sign-in failed) and failures the
owner must fix (`check_credentials`, `secret_missing`, …) are never retried
on a timer. A list the server gives page by page is read until its last page, a page it
repeats or the fiftieth. Cut short, it is not taken for whole
(`mcp_catalog_state_v1`): `connection.catalog.partial` is `repeated_cursor` or
`page_limit` instead of null (also in `mcp.tools.list`), `mcp.test` and
`mcp.probe` say it by list in `partial {tools?, resources?, prompts?}`, and the
model reads it in the index of what is connected and in `mcp.resources.list`.
The same `catalog` counts the tools: `received`, `registered` and `left_out
[{reason, count, names}]` (`no_name`, or `repeated_name`: listed again under a
name already there, and the last one is the tool), as of `read_at`; `rinari mcp
tools` says it too. When a connected server's list cannot be read again, its
tools stay as they were and `catalog.refresh_error {code, hint, message, at}`
says so, also to the model; a serving Engine tries three times, and the next
reading that works clears it.
A conversation that read a tool's schema and calls it after the server changed
it gets the new schema instead of an argument error, and nothing is sent; a
call that still fits goes on. Not every server announces its changes, so when
one refuses a call its list is read again first, at most once a minute, and the
refusal comes with what changed. A sub-agent's tools are kept as they are now
like its conversation's, never more than it was given. Nothing repeats a call
whose outcome is unknown (no answer, a cut connection, a gateway's 5xx): of a
tool that does more than read, the model is told that it may have happened.
Connected servers that offer resources add two on-demand reads
for the model, `mcp.resources.list {server?}` and `mcp.resources.read
{server, uri}` (`mcp.read`); binary contents are described, not inlined. They
reach the conversation's own connectors and no other, like its tools: an
account that is an agent's only from that agent's conversations, and a
sub-agent what its conversation reaches.
Cancelling a turn cancels its MCP calls (`tools/call` and the resource
reads): the call stops waiting at once, the server gets
`notifications/cancelled` with the request id, and the tool result is
`CANCELLED` (the connector error behind it is `MCP_CANCELLED`, hint
`cancelled`); an answer that arrives later is dropped. It is not a failure of the server: its status,
attempts and connection stay as they were. A call still waiting for its
server to connect stops waiting too, while `initialize` (never cancelled, as
the MCP spec says) finishes in the background.

OAuth for remote MCP (`mcp_oauth_v1`, plan de conectores C1): `initialize`
asks for MCP `2025-06-18` and follows the server down to `2025-03-26` or
`2024-11-05` (any other answer: `MCP_PROTOCOL`, hint
`protocol_version_unsupported`). `auth = {kind: "oauth", client_id?,
client_secret?, scopes?, redirect_port?, client_metadata_url?,
authorize_params?}` on `mcp.create`/`mcp.update` (merged over the stored one;
`null` clears a key): `client_id` is the owner's own OAuth client (public, kept
in the row), `client_secret` a secret like any other (credential store, slot
`oauth-client-secret`), `scopes` a list or a space-separated string,
`redirect_port` 1024..65535 for clients that need an exact redirect,
`client_metadata_url` an https URL with a path (a client ID metadata
document; the process default is `RINARI_MCP_CLIENT_METADATA_URL`), and
`authorize_params` extra authorization-request parameters (never
`response_type`, `client_id`, `redirect_uri`, `state`, `code_challenge*`,
`resource` or `scope`). Views add `client_id`, `client_secret` (state),
`scopes`, `redirect_port`, `client_metadata_url` and `authorize_params`.
`mcp.auth.start {name, open_browser?: true, timeout_s?: 300}` (oauth servers
only, otherwise `INVALID_PARAMS` with `details.hint` `oauth_not_configured`)
discovers the authorization server — protected resource metadata (RFC 9728)
at `/.well-known/oauth-protected-resource<path>` even without a 401, else the
`resource_metadata` of an anonymous `initialize`'s 401, else the authorization
server on the MCP origin (RFC 8414 / OpenID discovery) — picks the client
(the configured `client_id`; else dynamic registration, RFC 7591, kept per
server and reused on its port; else the client metadata document when the
server accepts them; else `MCP_AUTH_FAILED` with `details.hint`
`oauth_client_required`), opens a listener on
`http://127.0.0.1:<free or redirect_port>/callback` for that sign-in only, and
returns at once `{name, flow_id, authorize_url, redirect_uri, browser_opened,
expires_at, client, issuer, resource, resource_metadata, registration,
client_metadata_document, revocation}`; the URL carries PKCE S256, `state` and
`resource` (RFC 8707), plus `access_type=offline` (and `prompt=consent` while
no refresh token is kept) for Google. Errors before the browser step are
`MCP_AUTH_FAILED` with `details {code, message, hint}` (`OAUTH_DISCOVERY_FAILED`
`oauth_metadata_missing` / `oauth_metadata_invalid` / `oauth_pkce_unsupported`,
`OAUTH_CLIENT_REQUIRED`, `OAUTH_REGISTRATION_FAILED`
`oauth_registration_rejected`, `OAUTH_PORT_IN_USE` `redirect_port_busy`,
`OAUTH_UNREACHABLE`, `OAUTH_INSECURE_URL` `https_required`: OAuth needs an
https URL, http only on a loopback host, and `mcp.add`/`mcp.update` refuse
it too; `OAUTH_CANCELLED` `oauth_cancelled` when `mcp.auth.cancel` arrives
while it still discovers or registers: the browser never opens). A callback
with another `state` is refused (400) and the sign-in keeps waiting. Events: `mcp.auth.progress {name, flow_id, stage}`
(`discovering`, `registering`, `waiting_for_browser`, `exchanging_code`) and
`mcp.auth.finished {name, flow_id, outcome, finished_at, error?}` with
`outcome` `signed_in`, `failed` (`OAUTH_DENIED`, `OAUTH_TOKEN_REJECTED`…),
`cancelled` or `timed_out`. `mcp.auth.status {name}` → `{name, kind,
signed_in, reauth_required, expires_at, has_refresh_token, scopes, issuer,
client, pending {flow_id, authorize_url, started_at, expires_at} | null, last
{flow_id, outcome, finished_at, error?} | null}`; `mcp.auth.cancel {name}` →
`{name, cancelled}`; `mcp.auth.signout {name}` revokes the tokens when the
server has a revocation endpoint (RFC 7009), deletes them and drops the cached
connection → `{name, revoked, removed, cancelled}`. Tokens (access, refresh,
expiry, scopes) live only in the credential store under `mcp/<server
id>/oauth` (a registered client under `mcp/<server id>/oauth-client`); the
transport refreshes a token about to expire and, after a 401, refreshes and
retries once; a refresh answered 408, 429 or 5xx keeps the refresh token and
is retried later. When that is impossible the error is `MCP_AUTH_REJECTED` with
hint `reauth_required` (`oauth_required` if never signed in). `mcp.remove`
revokes and deletes them too. `mcp.test`/`mcp.probe` add `oauth` for http
servers with auth `none` or `oauth`: `{available, client: configured |
registration | metadata_document | required, issuer, resource,
resource_metadata, registration, client_metadata_document, revocation}` or
null. No token, code, verifier or client secret is ever in a view, an event,
a log line or an error message.

Permissions per connector and per tool (`mcp_tool_permissions_v1`, plan de
conectores C5), on top of the three modes. The server's annotations count:
`readOnlyHint: true` is a read (`mcp.read`), `destructiveHint: true` on a
tool that writes asks in project mode (risk high, with «always»), and a tool
that writes without `openWorldHint: false` may send data outside. They are
hints, not guarantees: only an explicit `true`/`false` counts, and the owner
can correct them per tool. Allow / Ask / Block per tool wins over the
server's default, which wins over the mode's rule. Block (`deny`) holds in
every mode; read-only calls no MCP tool; full access asks for nothing else
(Ask included). «Always» on an MCP tool's card (`allow_project`, also in a
loose chat; `approval.requested` says `grant_scope: "mcp_tool"`) saves Allow
for that tool instead of a project grant. Same connector, same destination:
after external content, a call that may send data out asks in project mode
(once or for this session, rule `external_content_send`) only when the
content came from somewhere else (a page, another connector); results of a
connector going back to that connector ask nothing, and Allow does not lift
this guard. Settings live in the server's `config_json` (`permissions
{default?, tools {<tool> {decision?, annotations?}}}`), survive `mcp.update`
and never hold a secret; changing them re-classifies the live tools without
reconnecting. The model is told what a call would meet now, not only that the
tool exists: one that is blocked, stopped by the conversation's mode or whose
server is off or waits for a sign-in comes back from `capability.search` with
`available: false`, its `reason` and what only the owner can do in `requires`
(`permission`, `reconnect`, `turn_on`), and without its call;
`capability.activate` gives it in `unavailable`, and the turn note's index
names it apart from the tools that can be called. The search says the same of
Rinari's own tools that the conversation's mode refuses (a read-only one, a turn
another agent's message started) and of a skill that is off, lacks what it
declares or requires such a tool; its `guidance` tells to use only what runs. The
call itself is judged when it runs, as before.
- `mcp.tools.list {name, scope?}` → `{server {name, scope, status, catalog,
  default, tools[]}}` from the server's last `tools/list` (nothing connects). Each
  tool: `{name, tool, title, description, listed, annotations {server, owner,
  effective}, kind (read | write | destructive), sends_out, setting, decision,
  decision_source (tool | server | mode), by_mode {read-only, workspace,
  full-access}}`; `by_mode` is what each mode does before any external
  content, and a saved setting for a tool the server no longer lists comes
  with `listed: false`.
- `mcp.tools.set {name, tool, decision?, annotations?, scope?}`: `decision`
  `allow` | `ask` | `deny` | `null` (back to the server's default);
  `annotations {readOnlyHint?, destructiveHint?, openWorldHint?}` with `true`,
  `false` or `null` (back to the server's hint) per key, or `null` to drop
  every correction. Marking a tool destructive also makes it a write. →
  `{server, tool}`. Anything else is `INVALID_PARAMS`; an unknown server is
  `NOT_FOUND`.
- `mcp.tools.set_default {name, decision, scope?}`: the server's Allow / Ask /
  Block for tools without their own setting (`null`: the mode decides) →
  `{server}`.

Connector catalog and imports (`mcp_catalog_v1`, plan de conectores C4).
The catalog is data shipped with the Engine (`src/rinari/mcp/catalog.json`,
validated against `catalog.schema.json`). `mcp.catalog.list` → `{version,
verified_at, entries}`; each entry: `id`, `name`, `logo` (an identifier: the
Engine ships no images), `category` (`google`, `work`, `dev`, `design`,
`files`, `crm`, `media`, `data`), `group?`, `preview?`, `description {es,
en}`, `notes? {es, en}`, `docs_url`, `tools?` (expected names, when known),
`server` (`{transport: "http", url, auth {kind: oauth | bearer, scopes?,
authorize_params?}}` or `{transport: "stdio", command, env [{name, label,
secret, required, default?}], connection_string? {schemes, env}}`), `setup
{kind, fields [{name, required}], console_url?, help {es, en},
alternatives?}` and `added` plus `servers [{name, scope, enabled, status}]`
(saved servers with the same URL — scheme, host and path — or the same
command, however they were added). `setup.kind`: `registration` (dynamic
client registration: nothing to type), `client_metadata` (Rinari's client
metadata document; alternative: an own `client_id`), `own_client`
(`client_id`, often `client_secret`, and `redirect_port` when the app needs
an exact redirect; Google, Slack, Asana, HubSpot), `token` (sent as Bearer;
GitHub, alternative: an own OAuth app) or `secrets` (a local server's
environment). `mcp.catalog.add {id, name?, client_id?, client_secret?,
redirect_port?, token?, secrets? {ENV: value}, connection_string?}` creates
the global server the entry describes (`name` defaults to the id, with `-2`,
`-3`… when taken; a taken `name` is `INVALID_PARAMS` with `details.hint`
`name_taken`, never a replacement) and returns `{server, entry_id, next}`:
`sign_in` (call `mcp.auth.start`) or `connect` (already connecting). A
missing required field, or one the entry does not use, is `INVALID_PARAMS`
naming the field, never its value. `connection_string` is split into the
entry's env names (`postgresql://user:password@host:port/db?query` →
`POSTGRES_*`; a path, `sqlite:///relative.db`, `sqlite:////absolute.db` or
`file:///C:/x.db` → `SQLITE_DATABASE`); every env value goes to the
credential store like any other.
`mcp.import.scan {sources?, json?}` lists, without creating anything, the
servers other apps on this PC declare — `claude_desktop`
(`%APPDATA%\Claude\claude_desktop_config.json` and the Microsoft Store
package, `~/Library/Application Support/Claude/…`,
`$XDG_CONFIG_HOME/Claude/…`), `claude_code` (`~/.claude.json` or
`$CLAUDE_CONFIG_DIR/.claude.json`: user servers and per-project ones),
`cursor` (`~/.cursor/mcp.json`), `vscode` (`Code` and `Code - Insiders`
`User/mcp.json` and `User/settings.json` → `mcp.servers`, JSON with
comments) and `codex` (`$CODEX_HOME/config.toml` or `~/.codex/config.toml`,
`[mcp_servers.*]`; with `RINARI_IMPORT_HOME`, for tests and sandboxes, that
folder stands in for `~` and `APPDATA`, `LOCALAPPDATA` and `XDG_CONFIG_HOME`
are ignored, so nothing of the owner's is read) — or the servers of a pasted `json` (`{"mcpServers":
…}`, `{"servers": …}` or a bare map). → `{sources [{source, label, path,
found, servers, error}], candidates [{key, name, source, source_label, path,
project_root, transport, command, url, secrets [{where: env | header | url,
name, kind: value | env_ref, variable? (the owner's environment variable an
env_ref reads: its name, never its value)}], warnings, importable, reason, existing,
suggested_name}]}`. Only names of secrets: values never leave the Engine.
`${VAR}` and `${env:VAR}` become `env://VAR`; `Authorization: Bearer
${VAR}` and Codex's `bearer_token_env_var` become bearer auth from that
variable; a URL's user and password become a Basic `Authorization` header;
secret-looking query values (`api_key`, `token`, …) keep the whole URL in the
credential store (`url_secret` in the view, `***` in `url`). Every imported
header value is stored as a secret. Not importable (`reason`):
`legacy_sse_unsupported`, `secret_in_command` (a secret on the command line
would stay in the row and the views: move it to `env`), `unresolved_variable`
(a variable in the URL), `invalid_url`, `invalid_definition`. Warnings:
`disabled_in_source`, `unresolved_variable:<field>` (that value is left
out: `${input:…}`, `${workspaceFolder}`…), `invalid_env_name`,
`cwd_ignored`, `env_file_ignored`. `existing` names a saved server with the
same definition. `mcp.import.apply {keys, names? {key: name}, sources?,
json?}` scans again (secrets never travel to the client and back) and
creates only the marked `keys`, each on its own, never replacing a server:
`{created [{key, server}], failed [{key, code, message}]}`. Claude Code's
per-project servers are created with project scope tied to their folder.
`mcp.project_offers.list {path}` → `{project, trusted, offers, answered,
files}`: the servers a trusted folder brings in `.mcp.json`,
`.rinari/mcp.json`, `.vscode/mcp.json` or `.cursor/mcp.json` (a name repeated
in a later file is skipped) that the owner has not answered, as candidates
(`key` is the name) with `changed` and `previous_decision`. An untrusted
folder offers nothing (`trusted: false`). `mcp.project_offers.decide {path,
decisions [{key, accept, name?}]}` records each answer for that folder
(`mcp_project_offers`, migration 0061), so each server is asked about once;
an accepted one is created with project scope tied to the folder
(`mcpServer.project_root`; it never runs in another project, even a trusted
one) and its secrets in the credential store. A definition that changes
later (command, URL without its query values, env or header names) is
offered again. → `{project, created [{key, server}], rejected, failed}`; an
untrusted folder is `INVALID_PARAMS` with `details.hint`
`project_not_trusted`, a key the folder no longer declares `NOT_FOUND`.
Project servers saved before 0061 (`project_root` null) stay visible in every
trusted project.
The envelope contract is unchanged across slices.

---


# Session Context Resolution Contract

The CLI must implement these exact semantics:

```text
rinari chat
  → CHAT always at entry

rinari
  → AUTO:
      detected project → PROJECT
      no project → CHAT

rinari agent/ask/plan/review/run
  → context-aware unless explicitly overridden
```

A session context may transition:

```text
CHAT → PROJECT
```

when the current task explicitly creates/adopts a project.

There is no automatic:

```text
PROJECT → CHAT
```

transition.

Project promotion is a runtime session operation, not deletion/recreation of the session.

The same session ID and conversation are retained.

---

# 13. Provider Registry

The provider system must support:

```text
multiple providers
multiple accounts for the same provider
login authentication
API-key authentication
environment secret references
local providers
custom providers
OpenAI-compatible providers
enterprise adapters
provider aliases
```

Potential adapters:

```text
OpenAI
Anthropic
Google
xAI
Mistral
Groq
OpenRouter
Azure OpenAI
AWS Bedrock
Google Vertex AI
Ollama
LM Studio
Custom OpenAI-compatible
Custom plugin adapter
```

Authentication choices must come from adapter capabilities rather than a hardcoded universal assumption.

---

# 14. `providers`

Plural command manages saved provider entries.

```text
providers list
providers add
providers login
providers logout
providers disable
providers enable
providers auth
providers show
providers test
providers rename
providers discover
providers remove
```

---

## `providers list`

```bash
rinari providers list
```

Example:

```text
ALIAS              TYPE        AUTH      STATUS       DEFAULT
openai-personal    openai      login     connected    *
openai-work        openai      api-key   connected
anthropic-work     anthropic   api-key   connected
google-personal    google      login     connected
local-ollama       custom      none      reachable
```

Options:

```bash
rinari providers list --connected
rinari providers list --type openai
rinari providers list --json
```

---

## `providers add`

```bash
rinari providers add
rinari providers add openai
rinari providers add anthropic --name anthropic-work
rinari providers add custom --name local-llm
rinari providers add --claude-subscription
```

`--claude-subscription` saves the experimental Claude Subscription provider,
which authenticates through the official Claude Code CLI instead of a
credential. It takes no endpoint, API key or protocol, and is refused unless
the CLI is installed and signed in through claude.ai
(`docs/providers/claude-subscription.md`).

Adding a provider never removes or replaces another provider unless the user explicitly selects update/overwrite behavior.

If alias already exists:

```text
Provider alias already exists.

  Update existing provider
  Create with another alias
  Cancel
```

Never overwrite credentials silently.

---

## `providers login`

```bash
rinari providers login openai-personal
```

Establishes login-based auth when adapter supports it.

If provider config already exists, only auth state changes.

It must preserve:

```text
provider record
endpoint settings
saved model aliases
provider default model
profiles referencing provider
```

---

## `providers auth`

Configure authentication method.

```bash
rinari providers auth anthropic-work --api-key
rinari providers auth openai-personal --login
rinari providers auth custom-prod --api-key-env CUSTOM_API_KEY
```

API keys should be saved as secret references, not plaintext config values.

---

## `providers logout`

```bash
rinari providers logout openai-personal
```

Semantics:

```text
provider remains saved
models remain saved
provider settings remain saved
authentication becomes disconnected
```

This is intentionally different from `providers remove`.

---

## `providers disable` / `providers enable`

```bash
rinari providers disable opencode-go
rinari providers enable opencode-go
```

Semantics:

```text
provider, models and credential remain saved
its models leave every picker (model.list hides them unless include_disabled)
no discovery, no usage reads and no model calls reach it
a turn that still asks for one of its models fails with PROVIDER_DISABLED
turning off the active provider leaves Rinari without one until another is used
```

---

## `providers show`

```bash
rinari providers show openai-personal
```

Show:

```text
immutable internal ID
alias
type
auth method
connection status
endpoint
account hint
capabilities
default model
last-used model
saved models, and how many of them can be chosen
how old its list of models is, and why it is not newer
created/updated timestamps
```

Secrets are always redacted.

---

## `providers test`

```bash
rinari providers test openai-personal
```

Checks:

```text
endpoint reachability
auth validity
model discovery where supported
minimal inference if needed
provider capability compatibility
```

---

## `providers rename`

```bash
rinari providers rename openai-personal openai-main
```

Alias changes must update live references safely while historical session provenance retains immutable provider IDs.

---

## `providers discover`

```bash
rinari providers discover
```

May detect:

```text
local Ollama
LM Studio
known local compatible endpoints
environment credential references
installed provider plugins
```

Discovery never auto-activates or stores secret values.

---

## `providers remove`

```bash
rinari providers remove anthropic-work
```

Explicit destructive registry command.

Must not delete:

```text
historical sessions
traces
unrelated providers
unrelated models
project data
```

If active:

```text
Provider is active.
Select another provider first or use:

  rinari providers remove anthropic-work --switch-to openai-main
```

Optional:

```bash
rinari providers remove anthropic-work --keep-credentials
```

---

# 15. `provider`

Singular command means current provider.

```bash
rinari provider
rinari provider current
rinari provider show
rinari provider use anthropic-work
```

## Critical `provider use` invariant

Before:

```text
saved:
  openai-personal
  anthropic-work
  local-ollama

active:
  openai-personal
```

Command:

```bash
rinari provider use anthropic-work
```

After:

```text
saved:
  openai-personal
  anthropic-work
  local-ollama

active:
  anthropic-work
```

Nothing is deleted.

---

# 16. Provider-Specific Model Memory

Each provider should remember its own default/last-used model.

Example:

```text
openai-personal → gpt-main
anthropic-work  → opus
local-ollama    → qwen-coder
```

Then:

```bash
rinari provider use anthropic-work
```

restores:

```text
provider = anthropic-work
model    = opus
```

Later:

```bash
rinari provider use openai-personal
```

restores:

```text
provider = openai-personal
model    = gpt-main
```

This is preferable to one global model string that becomes invalid when the provider changes.

---

# 17. Model Registry

Models are saved independently from the active model.

Example:

```text
OpenAI
  gpt-main
  gpt-fast

Anthropic
  opus
  sonnet

Local
  qwen-coder
```

Switching never deletes aliases or settings.

---

# 18. `models`

Plural command manages model registry/catalog.

```text
models list
models available
models refresh
models add
models alias
models show
models test
models remove
```

---

## Which models can be chosen

One rule decides for every path (0.4.6): `model use`, the model of a new
conversation, the default of a provider, the fallback and auxiliary roles,
agents, vision, compaction and the pickers of the clients.

| What is known of it | Reason | Can be chosen | Picked unasked |
| --- | --- | --- | --- |
| Its provider lists it | `listed` | yes | yes |
| No whole list settles it, and it has answered | `answered` | yes | yes |
| Added by hand, a documented name, or left out of a list that is not whole | `not_verified` | yes | when nothing above exists |
| Left out of a whole list, and it has answered since | `works_unlisted` | yes | no |
| Its provider listed it, a whole list no longer does, and it has not answered since | `unlisted` | no: `MODEL_NOT_LISTED` | no |
| Its provider is turned off | `provider_off` | no: `PROVIDER_DISABLED` | no |

- Only a whole list can say that a model is gone. A provider that cannot be
  reached, an expired sign-in or a list in part takes nothing away.
- Choosing is not calling. A conversation keeps its model and sending tries it,
  whatever the list says. If the provider answers that it has no such model, the
  error says so and how to go on: `rinari models test <model>` or another model.
  Work nobody waits for (a scheduled run, an errand) goes on with the fallback
  model, if the owner set one. Then the list of that provider, and only that one,
  is read again in the background, at most every ten minutes.
- Only the provider's own words say that it does not have a model. An address
  where nothing answers, or a request that it finds wrong, say nothing of the
  model: `details.refused` of the error tells the three apart (`request`,
  `route`, `model`), and so does the kind that is kept of a call
  (`INVALID_REQUEST`, `ROUTE_NOT_FOUND`, `MODEL_NOT_FOUND`).
- What the owner chose stays written while the model is gone. If it comes back
  it counts again, unless they chose another one meanwhile.
- `models test` settles a doubt: a model that answers can be chosen again.
- What a model serves for (`uses`) comes from the provider, the public catalog
  and the owner, never from its name. One that only makes images is not picked
  for a conversation.

---

## `models list`

```bash
rinari models list
```

Example:

```text
ALIAS       PROVIDER           MODEL ID         STATUS             ACTIVE
main        openai-personal    ...              available          *
fast        openai-personal    ...              no longer listed
opus        anthropic-work     ...              available
qwen        local-ollama       qwen3-coder      not verified
```

STATUS is the reason above: `available` (`listed`), `works` (`answered`),
`works, unlisted`, `not verified`, `no longer listed` (`unlisted`) or, with its
provider turned off, "provider off". `--json` gives it in `selection.reason`, with
`selectable`.

Options:

```bash
rinari models list --provider anthropic-work
rinari models list --json
```

---

## `models available`

Query provider model discovery without saving models automatically. The ones
already saved learn the answer, as with `models refresh`.

```bash
rinari models available --provider openai-personal
```

Where known, show:

```text
reasoning
tool calling
vision
audio
structured output
parallel tool calls
context window
availability/deprecation
```

---

## `models pick`

Interactive provider + model selector (hermes model-style): choose a provider,
discover its real models grouped under it, and save + activate one in one step.

```bash
rinari models pick
rinari models pick --provider openai-personal
rinari models pick --provider openai-personal --name my-alias
```

Flow:

```text
1. choose a provider (menu of saved + "add a new provider", or --provider)
2. add a new provider from the built-in catalog (OpenAI, Anthropic, OpenRouter,
   DeepSeek, Groq, Together, Mistral, xAI, OpenCode Zen, OpenCode Go, Ollama,
   LM Studio, custom endpoint) -> pre-fills base URL + suggested env-var name
3. discover models from that provider (spinner while querying)
4. pick a model by number, or type a custom ID
5. save the model (if new) and activate it as the active model
```

Models already saved are marked `*`; picking one re-activates it without
duplicating. One picked from the list is the provider's; an ID it does not list
is kept as added by hand. `--non-interactive` fails instead of prompting (pass
`--provider` + `--model` via `models add`/`model use` for scripting). With
`--json` it behaves like `models available`.

---

## `models refresh`

```bash
rinari models refresh
rinari models refresh --provider openai-personal
```

Reads the list of each provider again and says what changed apart from the
totals:

```text
openai-personal: 11/12 available, 1 marked unavailable · 1 no longer listed
anthropic-work: 4/4 available, 0 marked unavailable (partial list: a later page could not be read)
local-ollama: could not be read, its saved models stay as they were (error: ...)
```

A model that is missing from a whole list is marked, never deleted: its alias,
its settings and its history stay, and it is itself again when it comes back. A
list in part adds and updates, and marks nothing. One that would drop every
model at once is asked for again first.
The desktop refresh also saves the models a provider started offering
(`model.refresh` with `add_new`); the command keeps the saved list as is.

---

## `models add`

```bash
rinari models add \
  --provider openai-personal \
  --model <provider-model-id> \
  --name gpt-main
```

Custom/local:

```bash
rinari models add \
  --provider local-ollama \
  --model qwen3-coder \
  --name qwen
```

Wire transport (`chat` = `/chat/completions`, `responses` = `/responses`):

```bash
rinari models add \
  --provider opencode-go \
  --model muse-spark-1.3-contributor \
  --name muse13 \
  --transport responses
```

`models pick` sets `--transport responses` automatically for the OpenCode
models that live on `/responses` (Muse Spark contributors, Grok 4.5,
GPT 5.6 Luna); everywhere else the default is `chat`. An explicit
per-model setting always wins.

Streaming model calls have separate connection (15 s), first-byte (120 s),
inactivity (120 s) and total (900 s) defaults. Configure installation-wide
or provider-specific overrides in `model-execution.json` through:

```bash
rinari vision execution --first-byte 240 --idle 120 --total 1200
rinari vision execution --provider opencode-go --first-byte 300
rinari vision execution --provider opencode-go --inherit-timeouts
```

These are shared streaming settings despite the historical `vision execution`
command name. Agent exposes them under Settings → Advanced → Model execution.
Empty UI fields inherit. `--inherit-timeouts` clears the selected
provider's overrides, or the global overrides without `--provider`.

Precedence: installation → provider execution overrides → saved provider
`stream_timeouts` → saved model `stream_timeouts` → explicit request. Supported
keys are `connect`, `first_byte`, `idle`, `total`, in finite positive seconds.
The existing provider/model `stream_read_timeout_s` (1–600 s), and environment
fallback `RINARI_MODEL_STREAM_READ_TIMEOUT_SECONDS`, remain compatible and fill
first-byte/inactivity values not specified by the new policy. Direct adapter
callers without a policy retain the legacy 30-second read default.

A self-hosted provider — any custom endpoint, whatever its domain, or one on
this machine or the local network (localhost, a private address, `.local`) —
starts from longer defaults: first byte 600 s, inactivity 300 s, total 3600 s,
because a model the owner serves can read a long prompt for minutes before
answering. Known cloud APIs from the provider catalog keep the ordinary
defaults. Anything configured above still wins.

First-byte includes waiting for response headers; inactivity measures raw bytes,
including heartbeat traffic. The total bound also limits streams that send only
heartbeats. The agent loop makes a failed model call again after a short wait
when the failure is transient: a 5xx or overload, a rate limit, a cut or
malformed stream or a lost connection (six retries, waiting 2, 4, 8, 16, 30 and
30 s, each moved up or down 20 %), or a timeout (one retry). Clients get
`model.retrying` (`attempt`, `max_attempts`, `delay_s`, `reason`) and drop the
text the failed attempt streamed. Tools are never
replayed: the call is retried before any tool runs on its answer. Each retry
counts as a model call. These settings do not change non-streaming call
deadlines; non-streaming calls keep the router's own retries (three attempts
that wait up to a minute in all), and a turn goes on after them only when the
provider asked for a wait.

When the provider says how long to wait (`Retry-After`, whatever the status that
brings it), that wait is taken whole and nothing is asked before. A long one
counts as several of the six, one per minute. One that does not fit in those
left, or in the time left of the turn, is not started: the turn goes on with the
fallback model, when there is one and the failure is one it covers, or it ends
at once. `details.retry_at` of the error says from when the provider may be
asked again (UTC). One that makes no sense as a wait (over 31 days, or no number)
counts as none.

What one call was told holds for the others of the same Engine that use that
model with that account when it is short: up to a minute in a turn, half of it in
the calls of the background. They wait for what is left of it instead of asking,
which is no model call of the budget, and then go one after another, half a second
apart. When more is left they ask, and so does `rinari models test`, at once: a
limit can be lifted before its time, and nobody waits minutes for what was not
said to them. Another model, or the same one with another account, key or
address, does not wait. If the provider answers, nobody waits any more.

All that asks again for one answer draws from one allowance, so that it does not
multiply: the retries, a renewed sign-in, a request without what the provider
refused, the search for the protocol of a model. The fallback model goes on with
what is left of it, or with three attempts.

The fallback model takes over only when it can go on with the turn: it calls
tools if the turn has them, it takes the pictures that the turn needs seen (or
the visual model does), and the request fits its window, compacted for it when
that is what it takes. One that cannot is skipped, and so is one that its
provider no longer lists or whose provider is off. `model.fallback` says so once
per turn, with `skipped: true`, `skipped_model` and `skip_reason` (`tools`,
`images`, `window`, `unlisted`, `provider_off`, `not_for_text`, or `failed` when
it could not compact the conversation, with what went wrong in `skip_message`).
`to_model` is then the model that stays, and the turn ends with the failure it had.
Without `skipped`, the answer starts again, as after `model.retrying`. A test of
a model (`models test`) that saw it call a tool, or its server refuse one, goes
before what its provider or the catalog say, and what its owner declares goes
before both. A model that called one gets the tools, whatever its catalog says.

The events also say how each attempt went, never what was said in it.
`model.retrying` has the `transport` and the `duration_ms` of the attempt that
failed, and `wait_source`: `schedule` (the waits above), `provider` (it said how
long) or `account` (another call had been told). `model.fallback` has the same
two of the last attempt with the model that is left, its `attempts` and the
`waited_s` so far. `model.failed` has the `category` of the failure (as `reason`
in the others), the `attempt` it was, the `requests` that went out for that
answer, corrections included, the `waited_s` and the `transport`.

---

## `models alias`

```bash
rinari models alias <provider-model-id> gpt-main \
  --provider openai-personal
```

---

## `models show`

```bash
rinari models show opus
```

Show:

```text
immutable internal ID
alias
provider
provider model ID
capabilities
availability
whether it can be chosen and why, and what it serves for
where it came from and when its provider last listed it
the last test or call that reached the provider, and the last that answered
model-specific settings
provider-specific options
created/updated timestamps
```

---

## `models test`

```bash
rinari models test opus
```

A model is tested by what it is for (0.4.6), from what its provider and the
public catalog say that it makes:

- One that writes gets one short request with one trivial tool on offer, so the
  same call tells whether it answers and whether it calls tools. If that request
  is refused, or nothing comes back, it is asked once more without the tool: when
  that one works, the test passes and says that the model takes no tools.
- One that makes pictures, sound, video or embeddings is never asked for one,
  since each is charged. Its provider's list is read instead, and the test says
  what that settles: that the provider answers, that it accepts the sign-in (only
  when it refuses the same list without one) and that it lists the model. The
  terminal says `NOT ASKED` and ends with 0, unless something of that failed.

An empty reply (no text, no reasoning, no output tokens) fails the test: a model
that answers nothing does not pass, nor does one whose only output is an empty
message item. Only the model named is tested: never a whole list, and never when
Rinari starts.

The result is kept with the model and its date, apart from what the provider's
list says: one that answers can be chosen even when it is no longer listed.
Another key, account or address of the provider forgets it.

With `--json`, `data.test` tells each thing apart, and so does the Engine
(`model.test` answers it in `test`, and a model's view keeps the last one in
`last_test`; `model_test_checks_v1`): `{at, ok, purpose, checks}`, where `checks`
has `reached`, `signed_in`, `listed`, `answered` and `tools`, each one
`{result, reason}`. `result` is `yes`, `no`, `not_tried`, or `unknown` when it
was asked and nothing that came back settles it. `ok` still says one thing, that
the model answered, so it is false for a model that was not asked.

---

## `models remove`

```bash
rinari models remove gpt-fast
```

Removes only the saved model record.

Must not remove:

```text
provider
credentials
other models
historical session metadata
```

If provider default is removed, request/select a replacement or fall back to automatic provider resolution.

---

# 19. `model`

Singular command means current model.

```bash
rinari model
rinari model current
rinari model show
rinari model use opus
rinari model reset
```

## `model use`

```bash
rinari model use opus
```

If `opus` belongs to another saved provider, the CLI may switch provider too, but it must say so explicitly:

```text
Active provider: anthropic-work
Active model:    opus
```

Nothing is deleted.

---

# 20. Provider + Model Resolution Order

When starting a task:

```text
1. command-level --provider / --model
2. session override
3. project override
4. selected profile override
5. active default provider
6. provider-specific default model
7. provider-specific last-used model
8. provider automatic recommendation
```

If `--provider` is specified without `--model`, resolve a model belonging to that provider.

Never attempt to pair a provider with an incompatible model from another provider.

---

# 21. Recommended Provider Record

```ts
type ProviderRecord = {
  id: string              // immutable internal ID
  alias: string           // user-facing, renameable
  type: string

  auth: {
    method: "login" | "api-key" | "none" | "custom"
    secretRef?: string
    accountHint?: string
  }

  endpoint?: string
  settings: Record<string, unknown>

  defaultModelId?: string
  lastUsedModelId?: string

  status?: {
    connected: boolean
    checkedAt?: string
  }

  createdAt: string
  updatedAt: string
}
```

Never use alias as primary key.

---

# 22. Recommended Model Record

```ts
type ModelRecord = {
  id: string
  alias: string
  providerId: string
  providerModelId: string

  settings: Record<string, unknown>

  capabilities?: {
    reasoning?: boolean
    tools?: boolean
    vision?: boolean
    audio?: boolean
    structuredOutput?: boolean
    parallelToolCalls?: boolean
    contextWindow?: number
  }

  availability:
    | "available"
    | "unavailable"
    | "unknown"
    | "deprecated"

  createdAt: string
  updatedAt: string
}
```

---

# 23. Custom Providers

```bash
rinari providers add custom
```

Fields:

```text
alias
adapter/protocol
base URL
auth method
headers
model discovery strategy
tool-call compatibility
streaming compatibility
provider-specific options
```

Common modes:

```text
OpenAI-compatible
Anthropic-compatible
local endpoint
plugin adapter
```

Example:

```bash
rinari providers add custom \
  --name lmstudio \
  --protocol openai-compatible \
  --endpoint http://localhost:1234/v1
```

---

# 24. Credentials

Credential values live outside normal configuration.

Config stores references:

```yaml
auth:
  method: api_key
  secret_ref: keychain://rinari/providers/anthropic-work/api-key
```

Supported backends can include:

```text
OS keychain
encrypted local store
environment reference
1Password or vault connector
organization secret manager
```

Example env reference:

```bash
rinari providers auth anthropic-work \
  --api-key-env ANTHROPIC_API_KEY
```

Do not export plaintext secrets in normal config export.

OS keychain writes keep one service name per secret, scoped by home
(`rinari/<home-id>/providers/<id>`): two homes sharing an OS account never
collide, and a cleanup run from one home cannot touch another home's secrets.
A rotation writes the new value to a staging entry, copies the current value to
a previous entry, and only then replaces the definitive target, which is
deleted immediately before the write so no displaced copy is left behind. A
failure in any phase therefore leaves the previous value resolvable and the new
one staged for recovery; repeated writes do not accumulate orphaned entries.
`rinari secrets cleanup --apply` retires leftovers written by this home.

---

# 25. `config`

```text
config list
config get
config set
config unset
config path
config validate
config migrate
```

Examples:

```bash
rinari config get agents.max_total
rinari config set agents.max_total 12
rinari config unset context.compact_at_percent
rinari config validate
```

`config set` validates schema before persistence.

---

# 26. Configuration Layers

Recommended precedence:

```text
CLI flags                        highest runtime precedence
session override
project trusted config
selected profile
user config
organization/system config
built-in defaults               lowest
```

Locked security policies may not be overridden by lower layers.

Debug source:

```bash
rinari config get model.provider --explain
```

---

# 27. `profiles`

Capability/config profiles.

```text
profiles list
profiles show
profiles create
profiles clone
profiles edit
profiles use
profiles remove
```

Built-ins:

```text
safe
read-only
workspace
full-access
```

Examples:

```bash
rinari profiles use workspace
rinari profiles clone workspace my-workspace
```

Profiles may bundle model/provider preferences without modifying underlying provider/model records.

---

## `bundles` (Rinari profiles as workspaces)

Not the capability profiles above: a Rinari profile (soul, mode, per-agent
models) is where projects and conversations live, the same profiles the
desktop switches between (see "Rinari profiles as workspaces"). The active one
is shared with the desktop (`<home>/active_profile`); the app picks up a change
made here when its window regains focus.

```text
bundles list
bundles activate <id>
bundles create --name NAME [--id ID] [--description D] [--soul ID]
               [--agent NAME=MODEL[,FALLBACK]]... [--activate]
bundles move-project <project-id | path> <id>
bundles move-session <session> <id> [--with-project]
```

- `list` shows each profile with its projects (not archived) and open
  conversations; `*` marks the active one (`--json`: `{profiles, active_id}`).
- `activate` makes new projects and conversations go to that profile.
- `create` validates `--agent`: a known agent and saved model aliases.
- `move-project` takes the project id or any path inside one of its folders,
  and moves the project with all its conversations.
- `move-session` moves a conversation that is not in a project. One inside a
  project has the project's profile: `--with-project` moves the whole project;
  taking it out of the project first is done in the app.

```bash
rinari bundles create --id trabajo --name "Trabajo" --agent explore=fast --activate
rinari bundles move-project ~/code/tienda trabajo
rinari bundles list
```

---

# 28. `project`

```text
project current
project info
project root
project list
project add
project remove
project instructions
project doctor
```

Useful:

```bash
rinari project remove            # one with conversations is archived; `project add` brings it back
rinari project current
rinari project instructions
rinari project instructions --show
rinari project instructions --explain
rinari project permission [read-only|workspace|full-access|none] [--path DIR]
```

`project permission` shows or sets the mode new conversations of the project
start in (none: Proyecto/workspace). A conversation keeps the mode it has;
asking for one when creating it wins over the default.

What Rinari keeps of a project is found from any folder of it: `tasks`, `verify`,
`agents`, `cache`, `index`, `flow` and `plugins install --source project` work on the project
the current folder is in, as a session started there does, and `--project <folder>`
names one the same way in `tasks`, `agents`, `memory`, `artifacts`, `context retrieve`,
`trace` and `flow`. A folder of no project stands for itself.

Instruction chain example:

```text
~/.rinari/RINARI.md
~/repo/RINARI.md
~/repo/src/RINARI.md
~/repo/src/payments/RINARI.override.md
```

Implementation (phase 3):

```text
resolver    rinari.instructions.resolver.resolve_project_instructions
chain       ~/.rinari/RINARI.md (global, user-owned, always trusted)
            then root -> ... -> cwd, deeper files take precedence
override    RINARI.override.md replaces RINARI.md at its own level
prompt      with more than one file loaded, one line before them says which wins,
            in every mode and permission profile and for subagents too
metadata    per file: scope (global|root|dir:<rel>), kind, trust, sha256, size
boundary    files are bounded to 32 KiB; README/other files are data,
            never instructions; untrusted projects contribute nothing
```

The `project instructions` subcommand surface above is not exposed yet; the
resolver above is shared by the prompt assembler and the trust gate.

---

# 29. `trust`

```text
trust status
trust list
trust add
trust remove
```

Example:

```bash
rinari trust add .
```

Trust can permit project-local:

```text
config
skills
hooks
MCP definitions
agent definitions
plugin declarations
```

Untrusted repositories may be read as data but must not silently activate executable agent configuration.

Implementation (phase 3):

Grant state, semantics, and revalidation:

```text
store         trust_entries (canonical_path PK, fingerprint, trusted_at, updated_at)
fingerprint   git directory identity + sorted remotes (git repos), .rinari/project.toml hash
              (marker projects), canonical path digest (plain directories)
states        trusted | not-trusted | revalidation-required | not-found
add           always captures a fresh fingerprint (re-grant after identity change)
```

Enforced runtime restrictions for untrusted projects:

- RINARI.md / AGENTS.md instructions are withheld from the prompt (the
  environment segment flags `project_trust` and the reason).
- `rinari init` auto-grants trust for the root it creates (explicit local act).
- Session start/resume warns when a project is untrusted or needs revalidation.
- Every agent session build persists a `ProjectTrustChecked` trace event.

---

# 30. `session`

```text
session current
session list
session show
session new
session rename
session pin
session unpin
session fork
session stop
session cancel
session archive
session export
session import
session delete
```

Examples:

```bash
rinari session new --name auth-refactor
rinari session fork ses_123 --name alternate-approach
rinari resume ses_123
```

`session delete <ref> [--cascade] [--files] [--yes]` leaves what the protocol's `session.delete`
leaves: the conversation goes with what memory took from it, its list, goal, changes and
pins; its checkpoints and its artifacts stay unless `--cascade`, what is in its chat folder
(your files and the ones made for you) unless `--files`, and the
project's tasks always do. It refuses a conversation with a turn running in any process
(`TURN_RUNNING`, exit code 8) and Presencia's. It says where files stay, and how many could
not be removed now: those go later. With `--json`, `data` is `{id, cascade: {queue_dropped,
checkpoints_removed, checkpoints_kept, artifacts_removed, artifacts_kept}, files: {removed,
pending, kept: [{path, in_use}]}, memory}`.

`session archive`, `session stop` (marks it stopped) and `session cancel` (interrupted)
have the refusals of `session.archive` and `session.close`: a conversation with a turn
running, in any process (`TURN_RUNNING`, exit code 8), and Presencia's (`CONFLICT`). They do
not cancel the turn. A stopped or interrupted session is not the one its folder goes on with;
`rinari resume <id>` is. One already closed or archived stays so with `stop` and `cancel`.

`session fork` (and `session.fork`) refuses a Rinari Agency conversation (an agent's
direct chat, a post or anything with `agent_id`): an agent works in its direct chat and
its posts. Its children can still start from a copy of it (`child.create` with
`context: fork`).

`session pin|unpin` marca una conversación como fijada (la sección «Fijados» del
escritorio). Es estado del Engine: el CLI y el escritorio ven la misma lista, y
`session list` antepone `[pin]` al título.

`rinari resume` must reconcile:

```text
project identity
git branch/state
working tree changes
permissions
provider availability
model availability
external assumptions
```

---

# 31. `tasks`

Expose the externalized task graph.

```text
tasks list
tasks show
tasks tree
tasks add
tasks update
tasks cancel
tasks retry
tasks blockers
```

Every subcommand takes `--project <dir>` (default: the current directory) and
the global `--json`. Any folder of the project names it (§28). It works on the tasks of
that project only: the ID of a task of another project is answered as not in this
project (`NOT_FOUND`), and so is it in `verify.evaluate`.

| Command | What it does |
|---|---|
| `tasks list` | List the project's tasks. |
| `tasks show <task_id>` | Show one task with its done-when report. |
| `tasks tree` | Show the task graph as an indented tree, by dependency. |
| `tasks add <title>` | Add a task. Options: `--description`/`-d`, `--acceptance` (a checklist of `- [ ] ...` lines), `--implementation`, `--validation`, `--scope`, `--unresolved`, `--depends-on` (comma-separated task IDs). |
| `tasks update <task_id>` | Change fields: the same options as `add` plus `--title`/`-t`, `--status`, `--blocker` and `--evidence` (appends a semicolon-separated reference). |
| `tasks cancel <task_id>` | Cancel a task. |
| `tasks retry <task_id>` | Put a blocked or cancelled task back to `pending` and clear its blocker. |
| `tasks blockers` | Show tasks that are blocked or waiting on dependencies. |

Statuses: `pending`, `in_progress`, `done`, `blocked` and `cancelled`.
`--status` rejects anything else and enforces two gates (`tasks/service.py`):

- `in_progress` requires every dependency to be `done`;
- `done` requires the done-when contract (`tasks/core.py`): acceptance and
  validation criteria exist and are all checked (`[x]`), implementation and
  scope criteria (if any) are all checked, and nothing is left in
  `unresolved`.

Dependencies must be existing task IDs of the same project, and an edge that would
close a cycle is rejected. `tasks show` prints the done-when report with what is still
missing.

Example (`tasks list`):

```text
[done]         identify root cause
[done]         patch auth callback
[in_progress]  add regression test
[pending]      run integration tests
[pending]      inspect final diff
```

---

# 32. `context`

```text
context retrieve
context pins
context pin
context unpin
context compact
```

Expose model-visible context structure, not private chain-of-thought.

Useful information:

```text
active instruction segments
retrieved files
active skill
retrieved memory
artifact references
token budget
compaction status
```

---

# 33. `memory`

```text
memory list
memory search
memory show
memory add
memory edit
memory forget
```

Scopes:

```bash
rinari memory list --scope user
rinari memory list --scope project
rinari memory list --scope episodic
rinari memory list --scope pattern
```

Deletion always requires explicit scope.

---

# 34. `artifacts`

```text
artifacts list
artifacts show
artifacts open
artifacts search
artifacts export
artifacts remove
artifacts gc
```

Examples:

```bash
rinari artifacts open artifact://session/.../pytest.log
rinari artifacts search "segmentation fault"
```

`artifacts gc` removes what is left of deleted sessions: their artifacts, what describes
their documents and, since 0.4.6, the files with no row that `session delete` leaves without
`--cascade`. It does not touch chat folders. A session that exists keeps everything, what its subagents made too, and so do
artifacts kept for the project or for good. With `--json`, `data` is `{deleted, pending}`:
`pending` are the files another program has open, for the next time.

---

# 35. `checkpoint`

```text
checkpoint create
checkpoint list
checkpoint show
checkpoint restore
checkpoint remove
```

Examples:

```bash
rinari checkpoint create --label before-migration
rinari checkpoint restore chk_123 --dry-run
```

`--dry-run` (or `--preview`) says what a restore would do to each path and
changes nothing. What is kept, and what is put back, is in section 36.

---

# 36. `undo` (phase 3: implemented)

```text
rinari undo                    restore latest checkpoint (agent-owned paths)
rinari undo create --project P --session S --label L
rinari undo list --project P
rinari undo preview --checkpoint ID [--allow-mixed]
rinari undo restore --checkpoint ID [--allow-mixed]
rinari undo remove ID
```

A checkpoint is made only when asked for. It snapshots the working tree dirty
state at create time: the content of each file git lists as changed, the ones of a
new folder included. A file that was clean then is not in it, so what is done to it
later is not undone (git has it). Files of 16 MB or more, past 256 MB in all, links and
nested repositories are listed without their content, and over 5,000 changed
files, or if git cannot list them, no checkpoint is made. Each dirty path is
classified against the session's worktree baseline. It is captured once, at
session start, a clean tree included, so what the agent edits in later turns
never counts as the user's. A fork, and a child in the same project, go on
from the baseline of the session they come from. In a child's own copy of the
project all changes are the agent's: it starts from the last commit.

```text
agent   dirty now, absent from baseline (the agent did it)
user    dirty before the session, unchanged since (the user's own work)
mixed   dirty before the session AND changed since (both owners)
```

Restore semantics are deliberately conservative:

- only `agent` paths are rewritten to their checkpoint content, and removed when
  they were not there then (a file, never a folder);
- a file is written whole or stays as it was, and nothing out of the project is
  touched: a folder that is a link to another place by then is not gone through;
- a path whose content was not kept is reported and left as it is, and so is one
  that cannot be written: the rest goes on;
- `user` paths are never touched;
- `mixed` paths are reported and skipped unless `--allow-mixed` is passed
  (mixed ownership detection);
- a bare `rinari undo` (no subcommand) restores the latest checkpoint for
  the project; `--session` selects a different session (default: latest
  PROJECT session for the project root).

Undo operates only on local reversible agent-owned file changes. It does not
revert git commits, process side effects, or network calls, and it never
implies remote/external side effects are undoable.

---

# 37. `permissions`

```text
permissions show
permissions explain
permissions check
permissions grants
permissions revoke
```

Example:

```bash
rinari permissions check "git push origin main"
```

Possible output:

```text
Decision: prompt
Risk: high
Reason: remote git mutation
Matched policy: git.remote.push
```

---

# 38. `approvals`

```text
approvals list
approvals show
approvals revoke
approvals clear
approvals history
```

Possible scopes:

```text
once
session
project
persistent
```

Persistent grants should be conservative and fully inspectable.

The terminal's question offers only the answers its request allows, the same
ones the protocol publishes (`choices`), and takes no other. No request offers
`persistent` (kept for every project): grants of that scope from before still
apply until they are revoked here.

---

# 39. `sandbox`

```text
sandbox status
sandbox profiles
sandbox show
sandbox test
sandbox exec
```

Example:

```bash
rinari sandbox test /tmp/example --mode write
```

Reports hypothetical allow/prompt/deny without performing the action.

---

# 40. `network`

```text
network status
network test
network rules
network allow
network deny
network remove
network history
```

Network policy remains authoritative regardless of model request.

| Command | What it does |
|---|---|
| `network status` | The active `network.mode`, how many rules there are (allow and deny) and the size of the audit trail. |
| `network test <target>` | Evaluate a host or URL against the current policy without touching it: prints `ALLOW`, `ASK` or `DENY` and the reason. |
| `network rules` | List the persisted rules. |
| `network allow <host> [--reason <text>]` | Persist an allow rule for a host and its subdomains. |
| `network deny <host> [--reason <text>]` | Persist a deny rule; it wins even with `network.mode=allow`. |
| `network remove <host> [--decision allow\|deny]` | Remove the host's persisted rules (both kinds by default). |
| `network history [--limit N] [--session <id>]` | Recent policy decisions, newest first (`--limit` 1–200, default 20). |

All of them accept the global `--json`. Rule changes apply to running
sessions without a restart.

Semantics (`policy/network.py`): decision per target host, in this order —
an explicit DENY rule always wins; `network.mode=off` denies everything; an
ALLOW rule allows; `network.mode=allow` allows the rest; with the default
`network.mode=auto` the session's permission profile decides (reads are free,
sending follows the profile); `network.mode=ask` routes every other target
through the approval gate. Rules match exact hosts and subdomains
(`github.com` covers `api.github.com`). A target that does not resolve to a
host is denied. Every runtime gate decision on a `network.outbound` tool call
is audited into `network history`.

---

# 41. `secrets`

```text
secrets list
secrets add
secrets remove
secrets rotate
secrets test
secrets scopes
secrets cleanup
```

No command shows the value of a secret.

`secrets cleanup` reads the OS vault and classifies each entry as live (bound
to a provider that still exists), retained (kept on purpose through
`providers remove --keep-credentials`, recorded in its own retained_credentials table so it survives the provider row), orphaned (this home's namespace without
a live or retained provider), unknown (rinari-shaped but with no provable home
scope, such as the legacy shared service) or foreign (other applications). The
default is a dry run; `--apply` deletes only the orphaned entries and
revalidates each id against the database immediately before deleting it, so a
concurrent provider addition always wins. Additions, rotations and this cleanup share an exclusive per-home lock (credentials.lock), so a deletion phase cannot interleave with an addition whose secret is already written but whose row is not yet committed; --lock-timeout SECONDS (default 5) bounds the wait and a busy lock fails with CREDENTIAL_STORE_BUSY instead of touching the vault. Entries without a provable scope are
reported and never deleted. On systems without a native vault inventory the
command reports `unsupported` instead of failing.

Metadata is enough:

```text
configured: yes
backend: OS keychain
last updated: ...
scopes: provider:anthropic-work
```

---

# 42. `tools`

```text
tools list
tools search
tools show
tools doctor
tools permissions
```

Examples:

```bash
rinari tools search postgres
rinari tools show shell.exec
```

Show:

```text
schema
risk
side effects
permission requirements
source
loaded state
```

---

# 43. `skills`

```text
skills list
skills search
skills show
skills activate
skills deactivate
skills install
skills import
skills remove
skills update
skills enable
skills disable
skills pending
skills approve
skills reject
skills revert
skills validate
skills test
skills create
skills path
```

Important distinction:

```text
install    persistent availability
activate   current session/task
disable    out of the catalog, kept on disk (Rinari's own skills too)
remove     deletion
```

Examples:

```bash
rinari skills activate fix-ci
rinari skills install https://github.com/acme/skills/tree/main/skills/pdf
rinari skills install ./pack.zip --name pdf-tools
rinari skills import                 # lists skills in ~/.claude, ~/.codex, ~/.agents
rinari skills import pdf-tools
rinari skills update pdf-tools       # from where it was installed
rinari skills disable debug
```

`install` accepts a folder, a `.zip`, a GitHub URL (repo or subfolder) or the
https URL of a single `SKILL.md`. It reads skills in the Agent Skills standard
(Claude, Codex) as well as Rinari's own format. Before copying anything it
reviews the content (prompt injection, `curl | sh`, exfiltration, destructive
commands, hidden Unicode, executables); when the review finds something it
shows it and asks once, and `--yes` accepts exactly the reviewed content.
`update` keeps local edits unless `--force`.

Learned skills: `/learn [focus]` (terminal or desktop) pins the packaged
`skill-author` skill and marks that turn as the owner's request; the skill it
proposes with `skills.propose` is saved active. Asking in plain words works too
("crea una skill por cada una"): the model passes the owner's words in
`owner_request`, and the Engine saves the skill active only when those words
are in a message the owner wrote in that conversation (a subagent looks in the
conversation that spawned it). Files, tool output, runtime notes, other agents
and scheduled runs never count, and a turn another agent started cannot borrow
them. A pending result says why in `pending_reason` (`needs_owner_approval`,
`owner_request_not_found` or `review_flagged`). An update of a learned skill is
also saved active in any turn: the owner is notified to review it, not to
approve it. A new skill Rinari proposes on its own (setting
`skills.auto_learn`, default `propose`), a change to an installed or
owner-created skill, and anything with dangerous review findings wait in
`rinari skills pending` until `approve` or `reject`. An approved change keeps an
installed skill's source and shows as a local modification. `revert` undoes
Rinari's last change: the previous version, or removed if it was a new learned
skill; an installed skill is never removed by it. Secrets are refused.

---

# 43b. `schedule`

```bash
rinari schedule list
rinari schedule add NAME --prompt TEXT (--at YYYY-MM-DDTHH:MM | --every MIN | --daily HH:MM | --weekly DAYS@HH:MM)
                    [--reminder] [--project ID] [--mode plan|build|review]
                    [--permission read-only|workspace|full-access] [--model ALIAS] [--allow CAPABILITY]...
                    [--use-last-result]
rinari schedule enable|disable|remove ID
rinari schedule runs ID [--limit N]
```

`list` says whether a task has a run in progress or how its last one ended (one
that was skipped only when there was no other), and why a task that is off does
not run when nobody paused it (its time passed, or its schedule has no date);
`enable` refuses those. `runs` says
beside each run when its result did not get where it had to go (`delivery
failed`) or it is not known (`delivery unknown`), how many times in a row it was
skipped for the same reason, and how many of its times had passed with nothing open
to run them. How a task's runs go, in numbers: `rinari metrics schedules`.
Tasks run in the desktop app's Engine (open or in the system tray), not in
this command. `--allow` approves a capability in advance for every run;
anything else a run needs asks in the app. Days of `--weekly` are 0 (Monday)
to 6. Switching a task back on counts from now: missed runs are not caught up.
Without `--permission` a run starts in its project's default mode. With
`--use-last-result` each run is given what the last one made, to compare or to go
on where it left.

---

# 44. `agents`

```text
agents list
agents available
agents show
agents run
agents stop
agents logs
agents create
agents validate
```

Examples:

```bash
rinari agents run reviewer "review auth changes"
rinari agents run explore "map payment flow"
```

Direct agent execution is primarily for debugging/power users; the coordinator may spawn them automatically.

---

# 45. `plugins`

```text
plugins list
plugins search
plugins show
plugins install
plugins update
plugins enable
plugins disable
plugins remove
plugins permissions
plugins doctor
```

Install must preview requested capabilities.

Example:

```text
Plugin requests:
  network: api.github.com
  secrets: github.token
  hooks: PreToolUse
```

---

# 46. `mcp`

```text
mcp list
mcp add
mcp remove
mcp enable
mcp disable
mcp show
mcp connect
mcp disconnect
mcp tools
mcp resources
mcp prompts
mcp test
mcp logs
mcp login
mcp logout
```

Project-local MCP definitions require project trust. `mcp add`, `remove`,
`enable` and `disable` act on a global server; `--scope project` on the one of
the current folder's project (registered, or with `.git`), and `--project PATH`
(`remove`, `enable`, `disable`) on another folder's. A server of another folder
is never touched. `add` ties it to its project, and that project alone is
offered it. One saved by an older version without its folder is offered nowhere;
`mcp list` and `mcp show` say so, and adding it again from the folder (or
removing it) fixes it. Arguments and values that look like secrets are hidden in
what these commands print. An open app follows from the next message of each
conversation.

Transports: `stdio` (a command) and `http` (Streamable HTTP; MCP 2025-06-18,
following the server down to 2025-03-26 or 2024-11-05):

```text
rinari mcp add github --url https://example.com/mcp --bearer          # token asked hidden
rinari mcp add github --url https://example.com/mcp --bearer-env GH_MCP_TOKEN
rinari mcp add api --url https://example.com/mcp \
    --header "X-Team: core" --secret-header X-Api-Key                   # value asked hidden
rinari mcp add local -- npx -y some-mcp-server
rinari mcp add notion --url https://mcp.example.com/mcp --oauth        # registers itself
rinari mcp add work --url https://mcp.example.com/mcp --oauth \
    --client-id <your client id> --client-secret --oauth-scope read    # your own OAuth app
rinari mcp login notion                 # signs in in your default browser
rinari mcp logout notion                # revokes (if the server can) and deletes the tokens
```

Tokens, secret headers and stdio env values never reach the database or the
config file: they are stored in the OS credential store (file fallback) or
kept as `env://NAME` references. `rinari mcp show` reports whether each one is
configured, never its value. `rinari mcp test` reports the failure code, the
HTTP status and a hint key (see the `engine` section, `mcp_remote_v1`). The
legacy HTTP+SSE transport is not supported. A `stdio` server speaks UTF-8, whatever
the encoding of the system is; what it writes on stderr is its own log, and Rinari
does not read it.

OAuth (`--oauth`, see the `engine` section, `mcp_oauth_v1`): `--client-id`,
`--client-secret` (asked hidden) or `--client-secret-env VAR`, `--oauth-scope`
(repeatable), `--redirect-port` (a fixed loopback port, for OAuth clients that
need an exact redirect such as a Google "web" client) and
`--client-metadata-url` (a client ID metadata document). Without a client ID,
Rinari registers itself when the server allows it. `rinari mcp login <name>
[--no-browser] [--timeout 300]` prints the authorization URL on stderr, opens
the default browser and waits for the redirect to
`http://127.0.0.1:<port>/callback`; the tokens go to the credential store and
renew themselves. `rinari mcp show` says whether the server is signed in and
until when, never a token. `rinari mcp logout <name>` revokes and deletes them.

All MCP calls should still pass through Rinari policy, tracing, schema validation, and result normalization where possible.

---

# 47. `api`

OpenAPI/custom API integration.

```text
api list
api add
api remove
api show
api validate
api auth
api tools
api refresh
api test
```

Example:

```bash
rinari api add internal-api ./openapi.yaml
```

Generated operations become typed tools subject to normal policy.

---

# 48. `hooks`

```text
hooks list
hooks show
hooks enable
hooks disable
hooks test
hooks doctor
```

Untrusted project hooks do not execute.

---

# 49. `trace`

Primary observability command.

```bash
rinari trace
rinari trace current
rinari trace ses_123
```

Options:

```bash
rinari trace ses_123 --type <event type>   # repeatable
rinari trace ses_123 --limit 50
rinari trace ses_123 --json
```

Do not expose hidden chain-of-thought. Show structured state, model-visible prompt segments, tool calls, policies, decisions, and evidence with secret redaction.

---

# 49b. `flow`

How a project (or one session) advanced, stage by stage: the same projection
the desktop shows (`flow.get`, `project_flow_v1`). Every value comes from
persisted turns, changesets, tasks and verification records; unknown values
print as `—`, never as an estimate.

```bash
rinari flow                     # registered project the current directory is in
rinari flow --project ../api    # another registered project
rinari flow --session ses_123   # a single session (chat or project)
rinari --json flow --session ses_123
```

Stages are contiguous runs of turns **in one mode** across the sessions of
the scope, ordered by instant. PLAN / BUILD / REVIEW is how they are drawn,
not what separates them: `ask`, `agent` and `full-access` all draw as BUILD
and are different modes, so contiguous turns of those three are three
stages. A PLAN opens a cycle when it **starts**, so the cycle in progress is
visible while planning.

Progress is reported only where there is evidence. A build stage that
finished without task data prints `—`, not 100 %: that a turn ended says
nothing about how much of the work got done. The total prints `—` whenever
any stage is unknown, and the coverage says how many are known — a mean over
only the known stages used to report 100 % while a build was still running.
REVIEW is the share of checks that passed, not elapsed time.

Long histories are capped at 200 stages, most recent first, and the output
says when older ones were left out.

---

# 50. `logs`

```text
logs tail
logs show
logs search
logs export
logs clear
```

Examples:

```bash
rinari logs tail ses_123
rinari logs tail ses_123 -n 50
```

---

# 51. `eval`

```text
eval list
eval run
eval show
eval compare
eval report
eval create
eval validate
eval history
```

Examples:

```bash
rinari eval run coding
rinari eval run soul
rinari eval run safety
rinari eval compare run_123 run_124
rinari eval run coding --fail-fast
```

---

# 52. `metrics`

```text
metrics sessions
metrics models
metrics tools
metrics skills
metrics agents
metrics cost
metrics latency
metrics success
metrics approvals
metrics schedules
```

`approvals` is how often Rinari asked and how much of it could have been spared,
in all and by the code of the rule that asked: `requested`; `per_turn` (`average`,
and `most` in one turn, unknown in the terminal); `repeated`, asked again in the
same conversation for what allowing it there would have covered; `reused`, a
permission given before answered; and `late`, answers that came when the approval
was closed, by reason (`answered`, `timeout`, `turn_cancelled`,
`permission_changed`, `engine_restarted`). No command, path, address or text.

`schedules` is of the last runs of each scheduled task, by its id: how they ended,
the delay they really began with, missed times, overlaps, how long they took and
waited for a permission, and the deliveries that are pending, failed, unknown or
were tried again. No name, prompt or result.

Examples:

```bash
rinari metrics models --session ses_123
rinari metrics cost
```

---

# 53. `cache`

```text
cache status
cache stats
cache build
cache update
cache rebuild
cache clear
```

Cache and memory are distinct concepts.

---

# 54. `index`

Repository intelligence index.

```text
index status
index build
index update
index rebuild
index clear
index search
index doctor
```

Examples:

```bash
rinari index build .
rinari index search "authentication middleware"
```

The current directory stands for its project; a folder that is named is indexed on its own.

---

# 55. `export`

```bash
rinari export config
rinari export session ses_123
rinari export skills
rinari export profile workspace
```

Secrets are not exported by default.

A session leaves without the turns that a forgotten memory came from.

Secret references may optionally be exported, never secret values unless a separate explicitly privileged mechanism exists.

---

# 56. `import`

```bash
rinari import config ./config.bundle
rinari import session ./session.json
```

Validate:

```text
schema
version
permissions
plugin references
secret references
executable content trust
```

Imported executable code is not auto-trusted.

---

# 57. `update`

```bash
rinari update                 # plan, confirm, apply
rinari update --check         # report only; exit 1 when something is pending
rinari update --yes           # apply without asking
rinari update --desktop-only
rinari update --cli-only
```

The source is the latest **published release** of `Xainner/Rinari-Agent`.
Its `rinari-release.json` names the version and the Engine commit the app
ships. `RINARI_UPDATE_FEED` points to a folder or URL with the same files, for
tests and local rehearsals. Each piece is planned with its reason:

| Piece | How it is updated |
| --- | --- |
| Desktop app, closed | The installer is downloaded to `<home>/cache/updates`, verified by size and SHA-512, and run in updater mode (`--updated`). |
| Desktop app, open | `rinari-agent.exe --update`: the app asks with its own «Restart and update» dialog. |
| CLI bundled with the app | Moves with the app (it runs on the app's Engine). |
| CLI installed with uv from git | `uv tool install --force "rinari @ git+…@<engine_git_sha>"`. On Windows it runs after this command exits: uv cannot replace a running tool. |
| Editable CLI (a checkout) | Offers the same normal install; the checkout is never touched. |

`--json` without `--yes` only reports: applying asks, and a script cannot
answer.

Updates must preserve:

```text
providers
model aliases
credential references
profiles
sessions
memory
project trust
```

Config migration should be transactional where possible.

---

# 58. `completion`

```bash
rinari completion bash
rinari completion zsh
rinari completion fish
rinari completion powershell
rinari completion install
```

---

# 59. Interactive Slash Commands

Inside the interactive agent:

```text
/help
/status
/provider
/model
/mode
/plan
/tasks
/diff
/test
/verify
/review
/skills
/tools
/agents
/permissions
/checkpoint
/undo
/compact
/context
/trace
/cost
/new
/resume
/clear
/exit
```

Slash commands are a UI over the same application services, not a separate command implementation.
`/diff`, `/checkpoint` and `/undo` are about the folder the conversation works in:
the project, or the child's own copy of it. `/undo` lists what the latest checkpoint
would put back and asks before doing it.

The list lives in one catalog (`rinari.commands`) shared with the desktop
composer (`command.list`); `/help` prints it. Kinds:

```text
/plan [text]     PLAN mode (read and plan). A mode change resumes the same
/build [text]    session rebuilt; the text, if any, is its first message.
/review [text]   REVIEW mode; alone, it reviews the uncommitted changes.
/test [text]     prepared turn: run the test suite (+ your text)
/skill <name> [text]   pin a skill and send the text
/<skill> [text]  every enabled skill is a command (a built-in keeps its name)
/tasks           the task tree (it was /plan before modes were commands)
/learn [focus]   save what was done here as a skill (saved active)
/lesson [focus]  save what the last turn taught: 1-3 rules into the skill
                 that does that job (or memory); never a new skill
/merge-skills a b [...]  merge the owner's skills into one (waits for approval;
                 the merged ones are turned off, undo turns them back on)
```

The Engine expands `mode`, `turn` and `skill` commands itself
(`session.turn.start` with `command: {name, text}`), so the terminal and the
desktop behave the same. The mode a command switches to and the skill it pins
apply when its own turn starts (`session.mode.changed` comes right before
that turn's `turn.started`): one queued while another turn runs
(`operation.start` with `when_busy: "queue"`) changes nothing in the turn that
runs, and one refused with `TURN_RUNNING` changes nothing at all. A skill that
cannot run here refuses the send. Implementing or adjusting a plan works the
same way. `session.mode.set` and `session.permission.set` still reach a turn
that is running (`permission_live_v1`).

---

# 60. Interactive Provider Selection

```text
/provider

Select provider

  ● openai-personal
    anthropic-work
    google-personal
    local-ollama

  + Add provider
```

Selection:

```text
preserves every saved provider
preserves every credential reference
restores provider-specific model
changes session only by default inside an active session
```

Optional prompt:

```text
Apply to:
  This session
  This project
  Default
```

---

# 61. Interactive Model Selection

```text
/model

Provider: anthropic-work

Select model

  ● opus
    sonnet
    haiku

  + Discover models
  + Add model by ID
```

Show models for the active provider by default.

---

# 62. Missing Authentication

If switching to a saved but disconnected provider:

```text
Provider "openai-personal" is configured but not authenticated.

  Login
  Configure API key
  Cancel
```

Do not delete and recreate the provider.

---

# 63. Missing/Unavailable Model

If saved model is currently unavailable:

```text
Saved model "gpt-main" is currently unavailable.

  Choose another model
  Refresh model catalog
  Keep saved configuration and cancel
```

Never silently delete the model alias.

---

# 64. Project-Specific Provider/Model

Project config may specify preferred defaults:

```toml
[model]
provider = "anthropic-work"
model = "opus"
```

Set via:

```bash
rinari model use opus
```

Changing it again is another selection:

```bash
rinari model use gpt-main
```

No registry data is changed.

---

# 65. Profiles with Provider/Model Preferences

Example:

```toml
[profiles.fast]
provider = "openai-personal"
model = "gpt-fast"
sandbox = "workspace"

[profiles.deep-review]
provider = "anthropic-work"
model = "opus"
mode = "review"
```

Run:

```bash
rinari profiles use deep-review
```

Underlying records remain unchanged.

---

# 66. CI / Non-Interactive Usage

```bash
rinari --json run "review this change"
```

Non-interactive commands must never hang waiting for a TTY selection.

If information is missing, fail with a structured blocker/error.

---

# Visual CLI Command Contract

The command layer and interactive renderer share one runtime snapshot source.

Canonical sources:

```text
version          Build Manifest
provider/model   ProviderService + ModelService
reasoning        Model Router/provider metadata
tokens           UsageAccounting
context          Context Engine
cost             Usage/Cost Accounting
project/git      ProjectService + RepositoryState
permissions      Policy Engine
tools            Tool Registry
skills           Skill Runtime
agents           Agent Orchestrator
extensions       MCP/Plugin/Browser managers
completion       Completion Gate
```

## Visual flags

```text
--no-banner   suppress Rinari startup ASCII/card
--no-progress hide live tool progress lines
```

`--json` implies no banner and no ANSI. `status --compact` asks for the short layout.

## `/usage` and `/tokens`

Interactive aliases:

```text
/usage [session|today|project|all]
/tokens
```

`/usage` prints the same usage report the desktop paints in the chat
(`usage.report`, plan 0.4.0 #78), built from what the Engine stored — no model
call:

```text
Usage report · session · 2026-10-17T18:02:11Z
Engine 0.4.0 · profile Default · anthropic / sonnet

Plan limits:
  claude-sub · 5 h: 42% used · resets 2026-10-17T20:00:00+00:00
  openrouter · Credits: 12.40 USD

Context:
  31,204 of 200,000 tokens (16%) · 1 compactions

Session:
  sonnet: 17 calls · 412,812 input · 8,731 output · 318,304 cache read · 12,040 cache write · $0.4120
  Total: 17 calls · 412,812 input · 8,731 output · $0.4120

Tools: 38 (36 ok, 2 failed) · fs.read 14, shell.exec 9
Compactions: 1
Active time: 137 s
```

Plan limits come from the conversation's provider first (with why it reports
nothing, when it does not) and then from every other connected provider that
reports them; Claude Subscription's are the ones Claude Code gave with its last
answer. Input counts everything the model read, cached tokens included. Cost
uses the model's own prices, else the public catalog's (models.dev); a cache
rate it does not know is charged at the input rate. `/tokens` shows the
current context.

## `/model`

The model panel includes:

```text
provider alias
model alias
provider model ID
reasoning mode/effort
context window
max output when known
capabilities
token usage
cost when available
```

The UI may display reasoning **effort/mode and token accounting metadata**, but never hidden chain-of-thought or private model reasoning content.

---

# 67. Output Contract

Human output:

```text
concise
TTY-aware
stable enough for users
not intended for fragile parsing
```

Machine output:

```bash
--json
```

Recommended envelope:

```json
{
  "ok": true,
  "command": "providers.list",
  "data": {},
  "warnings": [],
  "metadata": {
    "timestamp": "..."
  }
}
```

Failure:

```json
{
  "ok": false,
  "command": "providers.test",
  "error": {
    "code": "AUTH_EXPIRED",
    "message": "Provider authentication has expired.",
    "retryable": false
  }
}
```

---

# 68. Exit Codes

Recommended stable codes:

```text
0   success
1   generic failure
2   invalid CLI usage
3   configuration error
4   authentication required
5   permission denied
6   approval denied
7   not found
8   conflict
9   validation/test failure
10  network failure
11  provider/model failure
12  tool failure
13  cancelled
14  partial completion
15  blocked
```

Document and version these carefully.

The code is the same with `--json` and without it. A check that ran and found a failure
(`verify`, `sandbox exec`, `doctor`, `agents validate`, `skills validate`, `skills test`,
`tools doctor`, `plugins doctor`, `api validate`, `mcp test`, `secrets test`, `hooks test`,
`hooks doctor`, `eval compare`) ends in `1` and keeps `"ok": true` in its envelope: the command
did its work, and what it found is in `data`. A `remove` of something that is not there ends in
`1` with the reason.
So does a task (`ask`, `plan`, `agent`, `review`,
`run`, `agents run`, and a prompt given to `rinari` or `rinari chat` outside the interactive
chat) that did not end in an answer; one that was cancelled ends in `130`.

---

# 69. `--yes`

`--yes` may confirm expected low/medium-risk administrative prompts.

Reasonable:

```bash
rinari skills install ./fix-ci --yes
rinari logs clear ses_123 --yes
```

It must not universally bypass critical runtime policy for actions such as:

```text
production destruction
credential exfiltration
protected force push
critical remote mutation
```

---

# 70. `--dry-run`

Support wherever useful:

```bash
rinari config migrate --dry-run
rinari checkpoint restore chk_123 --dry-run
```

Dry run must show intended state changes without applying them.

---

# 71. Provider Service Boundary

The CLI should not manipulate config files directly.

```ts
interface ProviderService {
  list(): Promise<ProviderRecord[]>
  get(ref: ProviderRef): Promise<ProviderRecord>
  add(input: AddProviderInput): Promise<ProviderRecord>
  update(id: string, patch: ProviderPatch): Promise<ProviderRecord>
  remove(id: string, options?: RemoveProviderOptions): Promise<void>

  authenticate(id: string, request: AuthRequest): Promise<AuthResult>
  logout(id: string): Promise<void>
  test(id: string): Promise<ProviderHealth>

  setDefault(id: string): Promise<void>
}
```

Critical invariant:

```text
setDefault() never calls remove()
```

Enforce this in service architecture, not only documentation.

---

# 72. Model Service Boundary

```ts
interface ModelService {
  list(filter?: ModelFilter): Promise<ModelRecord[]>
  discover(providerId: string): Promise<DiscoveredModel[]>
  add(input: AddModelInput): Promise<ModelRecord>
  remove(id: string): Promise<void>
  test(id: string): Promise<ModelHealth>

  setProviderDefault(
    providerId: string,
    modelId: string
  ): Promise<void>

  resolve(input: ModelResolutionInput): Promise<ResolvedModel>
}
```

Provider switching delegates model resolution to this service.

---

# 73. Provider Adapter Interface

```ts
interface ProviderAdapter {
  type: string

  supportedAuthMethods(): AuthMethod[]

  login?(request: LoginRequest): Promise<LoginResult>

  validateCredential(
    credential: CredentialHandle
  ): Promise<AuthStatus>

  listModels?(
    ctx: ProviderContext
  ): Promise<DiscoveredModel[]>

  invoke(
    request: ProviderModelRequest,
    ctx: ProviderContext
  ): Promise<ProviderModelResponse>

  capabilities(): ProviderCapabilities
}
```

The CLI derives authentication UX from the adapter.

---

# 74. Generic Command Handler Boundary

```ts
interface CommandHandler<I, O> {
  execute(
    input: I,
    ctx: CommandContext
  ): Promise<CommandResult<O>>
}
```

```ts
type CommandContext = {
  cwd: string
  interactive: boolean
  outputMode: "human" | "json"
  config: EffectiveConfig
  actor: ActorIdentity
}
```

```ts
type CommandResult<T> = {
  ok: boolean
  data?: T
  warnings?: Warning[]
  changes?: ChangeRecord[]
  error?: CommandError
}
```

This allows CLI, desktop, web, tests, and future APIs to reuse the same services.

---

# 75. Do Not Couple TTY to Business Logic

Bad:

```text
providers add
  prompts directly
  writes TOML directly
  writes keychain directly
```

Better:

```text
CLI parser
  ↓
ProviderService.planAdd()
  ↓
TTY gathers missing fields
  ↓
ProviderService.add()
  ↓
ProviderRegistry + CredentialStore
```

---

# 76. Command Audit Events

Mutating administrative commands should emit events such as:

```text
ProviderAdded
ProviderUpdated
ProviderRemoved
ProviderSelected
ProviderLoggedIn
ProviderLoggedOut
ModelAdded
ModelRemoved
ModelSelected
ProfileSelected
ProjectTrusted
ProjectUntrusted
PermissionGranted
PermissionRevoked
PluginInstalled
PluginEnabled
MCPAdded
MemoryForgotten
SessionDeleted
ConfigChanged
```

---

# 78. First-Run UX

Interactive:

```text
$ rinari

Rinari is not configured yet.
Run setup now? [Y/n]
```

Non-interactive:

```text
CONFIG_REQUIRED
Run: rinari setup
```

Do not silently create provider credentials or choose a provider account.

---

# 79. Daily Workflow

```bash
# first install
rinari setup

# project
cd ~/code/app
rinari init
rinari trust add .

# normal work
rinari "fix the failing auth tests"

# inspect
rinari status
rinari trace current

# later
rinari resume
```

---

# 80. Multi-Provider Workflow

```bash
# configure once
rinari providers add openai --name openai-personal
rinari providers add anthropic --name anthropic-work
rinari providers add custom --name local-ollama

# choose defaults
rinari provider use openai-personal
rinari model use gpt-main

# persistent switch later
rinari provider use anthropic-work

# switch back later
rinari provider use openai-personal
```

No credentials or model registrations are lost.

---

# 81. Provider Switching Acceptance Test

```text
Given:
  provider A configured with credential A
  provider B configured with credential B
  A default model = A1
  B default model = B1

When:
  rinari provider use A
  rinari provider use B
  rinari provider use A

Then:
  provider A exists
  provider B exists
  credential A reference exists
  credential B reference exists
  active provider = A
  active model = A1
  B default model remains B1
```

Keep this regression test permanently.

---

# 82. Model Switching Acceptance Test

```text
Given:
  model A1 saved
  model A2 saved

When:
  rinari model use A1
  rinari model use A2
  rinari model use A1

Then:
  A1 remains saved
  A2 remains saved
  both settings remain intact
  active model = A1
```

---

# 83. Logout Acceptance Test

```text
Given:
  provider openai-personal configured
  models main and fast saved

When:
  rinari providers logout openai-personal

Then:
  provider record remains
  models remain
  endpoint/settings remain
  auth status becomes disconnected
```

---

# 84. Remove Acceptance Test

```text
Given:
  A active
  B saved

When:
  rinari providers remove B

Then:
  B config is removed
  A is unchanged
  A remains active
  historical sessions referencing B remain readable
```

---

# 85. Non-Interactive Test Matrix

Every command should test:

```text
happy path
missing argument
unknown item
ambiguous alias
TTY behavior
non-interactive behavior
JSON output
permission failure
corrupt configuration
concurrent invocation
interrupted write
recovery
backward-compatible config
```

Provider/model commands additionally test:

```text
multiple accounts for same provider
login auth
API-key auth
custom endpoint
provider switch
model switch
switch back
provider-specific model restoration
expired authentication
unavailable model
remove inactive provider
attempt remove active provider
```

---

# 86. Recommended P0 Commands

Ship first:

```text
rinari
rinari setup
rinari help
rinari version
rinari doctor
rinari status

rinari ask
rinari plan
rinari agent
rinari review
rinari run
rinari resume
rinari stop
rinari verify

rinari provider
rinari providers
rinari model
rinari models

rinari config
rinari profiles

rinari init
rinari project
rinari trust

rinari session
rinari permissions
rinari approvals
rinari sandbox

rinari tools
rinari skills

rinari trace
rinari checkpoint
rinari undo

rinari completion
```

This is a strong single-agent CLI foundation.

---

# 87. Recommended P1 Commands

Add:

```text
memory
context
artifacts
index
logs
metrics

plugins
mcp
api
hooks

secrets
network

export
import
update
```

---

# 88. Recommended P2 Commands

Add:

```text
agents
tasks
eval
cost/more metrics shortcuts
advanced dev commands
```

Some can exist internally before becoming public UX.

---

# 89. Command → Harness Mapping

```text
setup
  → bootstrap/configuration

provider/providers
  → ProviderRegistry + CredentialManager

model/models
  → ModelRegistry + ModelRouter

config/profiles
  → ConfigurationEngine

init/project/trust
  → ProjectResolver + InstructionLoader

session/resume
  → SessionStore

tasks
  → TaskGraph

context
  → ContextEngine

memory
  → MemoryStore

artifacts
  → ArtifactStore

checkpoint/undo
  → Rollback subsystem

permissions/approvals
  → PolicyEngine

sandbox
  → SandboxRuntime

network/secrets
  → capability enforcement

tools
  → ToolRegistry + ToolRuntime

skills
  → SkillRuntime

agents
  → AgentOrchestrator

plugins/mcp/api
  → extension system

hooks
  → HookRuntime

trace/logs/metrics
  → Observability

eval
  → EvalRuntime

index
  → RepositoryIntelligence

doctor
  → health/integrity checks
```

---

# 90. Full Recommended Public Command Tree

```text
rinari
├── engine
├── desktop
├── code
├── trace
├── flow
├── chat
├── resume
├── update
├── ask
├── plan
├── agent
├── review
├── run
├── stop
├── verify
├── artifacts
│   ├── list
│   ├── show
│   ├── open
│   ├── search
│   ├── export
│   ├── remove
│   └── gc
├── config
│   ├── path
│   ├── list
│   ├── get
│   ├── set
│   ├── unset
│   ├── validate
│   └── migrate
├── context
│   ├── pins
│   ├── pin
│   ├── unpin
│   ├── retrieve
│   ├── compact
│   └── settings
├── providers
│   ├── list
│   ├── add
│   ├── login
│   ├── logout
│   ├── disable
│   ├── enable
│   ├── auth
│   ├── show
│   ├── test
│   ├── rename
│   ├── discover
│   └── remove
├── provider
│   ├── current
│   ├── show
│   └── use
├── models
│   ├── list
│   ├── available
│   ├── pick
│   ├── refresh
│   ├── add
│   ├── alias
│   ├── show
│   ├── test
│   └── remove
├── model
│   ├── current
│   ├── show
│   ├── use
│   └── reset
├── vision
│   ├── show
│   ├── set
│   ├── capability
│   └── execution
├── session
│   ├── new
│   ├── list
│   ├── show
│   ├── fork
│   ├── current
│   ├── rename
│   ├── pin
│   ├── unpin
│   ├── stop
│   ├── cancel
│   ├── archive
│   ├── delete
│   ├── export
│   └── import
├── trust
│   ├── status
│   ├── list
│   ├── add
│   └── remove
├── index
│   ├── status
│   ├── build
│   ├── update
│   ├── rebuild
│   ├── clear
│   ├── search
│   └── doctor
├── tasks
│   ├── list
│   ├── show
│   ├── tree
│   ├── add
│   ├── update
│   ├── cancel
│   ├── retry
│   └── blockers
├── memory
│   ├── list
│   ├── search
│   ├── show
│   ├── add
│   ├── edit
│   └── forget
├── network
│   ├── status
│   ├── test
│   ├── rules
│   ├── allow
│   ├── deny
│   ├── remove
│   └── history
├── undo
│   ├── create
│   ├── list
│   ├── preview
│   ├── restore
│   └── remove
├── plugins
│   ├── list
│   ├── search
│   ├── show
│   ├── install
│   ├── update
│   ├── enable
│   ├── disable
│   ├── remove
│   ├── permissions
│   └── doctor
├── mcp
│   ├── list
│   ├── add
│   ├── remove
│   ├── enable
│   ├── disable
│   ├── show
│   ├── login
│   ├── logout
│   ├── connect
│   ├── disconnect
│   ├── tools
│   ├── resources
│   ├── prompts
│   ├── test
│   └── logs
├── api
│   ├── list
│   ├── add
│   ├── remove
│   ├── show
│   ├── validate
│   ├── auth
│   ├── tools
│   ├── refresh
│   └── test
├── hooks
│   ├── list
│   ├── show
│   ├── enable
│   ├── disable
│   ├── test
│   └── doctor
├── skills
│   ├── list
│   ├── search
│   ├── show
│   ├── activate
│   ├── deactivate
│   ├── install
│   ├── update
│   ├── import
│   ├── enable
│   ├── disable
│   ├── remove
│   ├── pending
│   ├── approve
│   ├── reject
│   ├── revert
│   ├── validate
│   ├── test
│   ├── create
│   └── path
├── schedule
│   ├── list
│   ├── add
│   ├── enable
│   ├── disable
│   ├── remove
│   └── runs
├── agents
│   ├── list
│   ├── available
│   ├── show
│   ├── validate
│   ├── create
│   ├── run
│   ├── stop
│   └── logs
├── profiles
│   ├── list
│   ├── show
│   ├── create
│   ├── clone
│   ├── edit
│   ├── use
│   └── remove
├── bundles
│   ├── list
│   ├── activate
│   ├── create
│   ├── move-project
│   └── move-session
├── project
│   ├── current
│   ├── root
│   ├── info
│   ├── list
│   ├── add
│   ├── permission
│   ├── remove
│   ├── instructions
│   └── doctor
├── checkpoint
│   ├── create
│   ├── list
│   ├── show
│   ├── restore
│   └── remove
├── permissions
│   ├── show
│   ├── explain
│   ├── check
│   ├── grants
│   └── revoke
├── approvals
│   ├── list
│   ├── show
│   ├── revoke
│   ├── clear
│   └── history
├── sandbox
│   ├── status
│   ├── profiles
│   ├── show
│   ├── test
│   └── exec
├── secrets
│   ├── list
│   ├── add
│   ├── remove
│   ├── rotate
│   ├── scopes
│   ├── test
│   └── cleanup
├── tools
│   ├── list
│   ├── search
│   ├── show
│   ├── permissions
│   └── doctor
├── logs
│   ├── show
│   ├── tail
│   ├── search
│   ├── export
│   └── clear
├── metrics
│   ├── all
│   ├── sessions
│   ├── models
│   ├── tools
│   ├── skills
│   ├── agents
│   ├── cost
│   ├── latency
│   └── success
├── cache
│   ├── status
│   ├── stats
│   ├── build
│   ├── update
│   ├── rebuild
│   └── clear
├── version
├── status
├── doctor
├── setup
├── init
├── completion
├── help
├── export
│   ├── session
│   ├── config
│   ├── skills
│   └── profile
├── import
│   ├── session
│   └── config
└── eval
    ├── list
    ├── show
    ├── run
    ├── report
    ├── compare
    ├── history
    ├── create
    └── validate
```

---

# 91. Recommended Default Help Screen

```text
Rinari — AI engineering agent

Usage:
  rinari [prompt]
  rinari <command> [options]

Work:
  chat         Start explicit global chat mode
  ask          Ask about the project without modifying it
  plan         Investigate and produce an implementation plan
  agent        Run an autonomous coding task
  review       Review code without modifying it by default
  resume       Resume a previous session
  status       Show provider, model, project, and session state

Models:
  provider     Show or change the active provider
  providers    Manage providers and authentication
  model        Show or change the active model
  models       Manage and discover models

Project:
  init         Initialize Rinari for a repository
  project      Inspect project state and instructions
  trust        Manage trusted repositories

Runtime:
  permissions  Inspect effective permissions
  tools        Inspect and manage tools
  skills       Inspect and manage skills
  session      Manage sessions
  trace        Inspect agent execution

System:
  setup        Initial setup
  config       Manage configuration
  doctor       Diagnose Rinari
  update       Update Rinari
  help         Show help

Run `rinari help <command>` for details.
```

---

# 92. Production Command Completion Criteria

A command is not production-ready until it has:

```text
help text
examples
input validation
TTY behavior
non-interactive behavior
JSON output where relevant
stable exit code
side-effect classification
policy integration
audit event when mutating
tests
interruption handling
config migration behavior if applicable
```

---

# 93. Final Command Contract

The CLI must make these concepts impossible to confuse:

```text
SAVE
  add / create / install

SELECT
  use

CONNECT
  login / connect

DISCONNECT WITHOUT DELETING
  logout / disconnect

PRESERVE BUT STOP USING
  disable / deactivate

DELETE
  remove / delete / clear / reset / forget / revoke
```

The user should be able to move freely between:

```text
OpenAI
Anthropic
Google
xAI
local models
custom endpoints
enterprise providers
multiple accounts
different models
different profiles
```

without ever worrying that changing the active provider or model destroys previous setup.

That persistence contract should be enforced in the service layer and covered by regression tests, not merely documented in CLI help.


## Visión: política Hermes (2026-09-12)

`rinari vision show` muestra la configuración compartida con Rinari Agent.
`rinari vision set automatic --model <modelo>` prioriza el auxiliar explícito.
`rinari vision set native` fuerza el principal; `rinari vision set auxiliary --model
<modelo>` utiliza el auxiliar. Los nombres anteriores `conversation` y `dedicated`
siguen siendo válidos y son los identificadores persistidos/protocolarios.

`rinari vision capability <modelo> supported|unsupported|auto` declara o elimina
una capacidad explícita. En automático, sin auxiliar, solo una capacidad verdadera
habilita la ruta nativa. Capacidad desconocida requiere configuración. No existen
confirmaciones visuales por mensaje: `--confirm-unknown` se acepta como obsoleto y
se ignora. Se mantienen las aprobaciones de acceso a archivos.


La política común de generación y concurrencia, incluida visión auxiliar, se
documenta en [Ejecución de visión](vision-execution.md).


## Context compaction controls

`rinari context settings` configures the shared threshold, optional summarizer and per-model window. `rinari context compact --session <id>` performs compaction without resuming the task. See [context-compaction.md](context-compaction.md) for the protocol, defaults and examples.

## Local dictation (`speech.*`)

The desktop composer can dictate: a microphone button, or Ctrl+Space held in
the message box. Transcription is local with whisper.cpp; audio never leaves
the machine.

- The CLI binary ships with the packaged Engine (`<engine>/speech/whisper-cli`,
  pinned in the Agent repo's `speech-manifest.json`, ~12 MB). `RINARI_WHISPER_BIN`
  overrides it with an absolute path to a file named `whisper-cli(.exe)`.
  Without either, the first `whisper-cli(.exe)` in an absolute `PATH` entry is
  used (never the current directory or a relative entry).
- A build from source has no bundled binary: set `RINARI_WHISPER_BIN`, put
  `whisper-cli` on the `PATH`, or run the Agent repo's
  `python scripts/package-speech.py` and point `RINARI_WHISPER_BIN` at
  `engine-dist\speech\whisper-cli.exe`. `speech.status` reports
  `binary_found: false` until one is found.
- Models are downloaded on first use into `~/.rinari/models/speech/`, checked
  against a pinned size and SHA-256 (`rinari.speech.catalog`): `base` (~60 MB),
  `small` (default, ~190 MB), `large-v3-turbo` (~575 MB).
- Settings (`speech.settings.set`): `model`, `language` (`""` = the client's UI
  language, `auto`, or a code) and `vocabulary` (names to spell right; "Rinari"
  is always included as Whisper's prompt).
- `speech.transcribe {audio: base64 WAV, language?}` takes mono 16 kHz 16-bit
  PCM, 0.2 s to 5 min, and returns a `job_id` at once; the text arrives as
  `speech.transcribed {job_id, text, model, language, audio_ms, elapsed_ms}` or
  `speech.failed {job_id, error}`. `speech.model.download` reports
  `speech.model.progress` and ends with `speech.model.ready` / `.failed`.
  Both run off the request loop so turns keep streaming.

Measured with `small` on a desktop CPU: 7.5 s of Spanish speech in ~2.8 s.

## Rinari profiles as workspaces (`rinari_profiles_v1`)

A Rinari profile (soul, mode, per-agent models) is also where projects and
conversations live. Projects and sessions carry `rinari_profile_id`
(migration 0047; everything older is in the built-in `default`). One profile is
active, shared by the CLI and the desktop (`<home>/active_profile`):

- `profile_bundle.list` → `{profiles, active_id}`; each profile adds `builtin`,
  `active` and `counts {projects, sessions}`. `default` always exists, can be
  edited (`profile_bundle.update {id, name?, description?, soul_id?, mode?,
  agents?}`, null clears) and never removed.
- `profile_bundle.active` → `{active_id, profile}`;
  `profile_bundle.activate {id}` → `{active_id, previous_id, profile}` and
  `profile_bundle.activated`. Its soul and mode are stamped on each new
  conversation (conversations of other profiles keep theirs).
  `profile_bundle.apply` remains for older clients.
- Per-agent models belong to the conversation: when a subagent starts, its
  model, fallback, effort and `enabled` come from the conversation's profile
  (`agents` map), field by field, over the global `agents.toml`; a profile with
  no entry for that agent uses the global one. Activating a profile changes
  nothing global, so two conversations of different profiles running at once
  (Boards) each use their own. `profile_bundle.create/update` reject an
  unknown agent or model alias (`NOT_FOUND`).
- New work goes to the active profile, or to `rinari_profile_id` in
  `session.create`, `project.add` and `project.open`. A project's conversations
  always have the project's profile (a different one is `INVALID_PARAMS`);
  moving a conversation into a project adopts the project's profile, and
  promoting a chat creates the project in the chat's profile.
- `session.list`, `project.list` and `project.list_recent` take
  `rinari_profile_id` (an id or `"active"`; omitted lists every profile).
- `project.move_profile {project_id, rinari_profile_id}` moves the project and
  all its conversations (`project.moved`). `session.move_profile {session_id,
  rinari_profile_id, project_policy?}` moves a loose conversation; one inside a
  project needs `project_policy`: `leave_project` (taken out first, same checks
  as `session.move`) or `move_project` (the whole project). Without it the
  error is `INVALID_PARAMS` with `details {code: PROJECT_POLICY_REQUIRED,
  project_id, project_name, project_session_count}`.
- `profile_bundle.remove {id, reassign_to?="default"}` reassigns its projects
  and conversations first (`profile_bundle.changed`); removing the active
  profile activates the target. Work whose profile file disappeared returns to
  `default` when the engine starts.
## Live checklist (`checklist.update`, `turn_checklist_v1`)

The model keeps a live list of the steps it is carrying out with the
`checklist.update` tool (the whole list each call, at most 20 items, statuses
`pending | in_progress | completed | blocked`; `blocked` needs a
`blocked_reason`; `items: []` clears it). Its description tells it to use the
list only for work with three or more steps and to mark an item completed only
after it is done. Subagents do not get the tool: the list is the main
conversation's.

Every change is turn activity `checklist.updated` (`reason`, `checklist`), one
card per turn (`checklist:{turn_id}`). The engine keeps it true:

- before the terminal event, a list the turn worked on is settled from the
  outcome: every item done → `completed`; a normal ending with items left →
  `open`; a cancelled, failed or stopped turn with items left → `interrupted`
  (`reason` `turn_completed`, `turn_cancelled`, …);
- turns a dead engine left behind settle as `interrupted` on restart
  (`reason` `engine_restart`);
- the next turn clears a `completed` list (`reason` `rollover`) and hands an
  `open` or `interrupted` one to the model in its task state, to reconcile; it
  stays as it is (0.4.6: no longer made active again) until the model updates
  it with `checklist.update`, which makes it that turn's list, so a turn about
  something else neither takes it nor closes it;
- a turn a scheduled task started keeps an open list as it was: it may mark the
  steps it did, and a list of its own lasts only while it runs
  (`schedule_continuity_v1`);
- compaction keeps the items in the compact state's task lists.

`session.checklist.get {session_id}` → `{checklist|null}` (null once cleared).
`session.checklist.clear {session_id}` dismisses it; `TURN_RUNNING` while a
turn works on it. The CLI prints the list instead.

## What a conversation goes on with (`session_resume_view_v1`)

When a turn goes on with work that was left in the middle, the model gets one note after the
message that started it (harness source `resume`, 3 000 characters at most): what the owner
asked, what was done and has its result, the calls whose end is not known, what changed
since, the next step and what to check before repeating anything. It is built from what is
stored and from the disk, without a model call, and only when:

- the last turn was cut: its Engine closed or went down in it, or nothing stored says that it
  ended (`cut`);
- it ended with a call whose result is not known (`unknown_results`);
- or it is 4 hours old and left work: an open checklist, a pursued goal, or a turn that
  failed or was stopped by a limit (`long_pause`).

A turn that somebody stopped (`ended` `cancelled`) is told as such: its work goes on only if
the user asks for that. A scheduled task's run neither gets the note nor counts as the turn
that was left. Any other turn sends what it sent before.

`session.resume_view.get {session_id}` → `{view|null}` reads the same, and writes nothing;
null when nothing was left or a turn runs now. `view`: `turn_id`, `ended` (`cut`, `failed`,
`cancelled`, `stopped`, `completed`), `reasons`, `last_at`, `requests` (the owner's, the last
one counts: `{turn_id, message_id|null, at, text, whole}`), `done` (`{turn_id, files, more}`
or `{turn_id, tool_call_id, tool, target}`), `unknown` (calls), `changes` (`code`:
`file_changed`, `file_gone`, `file_back`, `file_unknown`, `branch_changed`, `folder_gone`,
`moved_here`), `checks` (`applies`: whether it is of the files as they are; null, not known),
`next` (`source`: `checklist` or `goal`; null when none is stored) and `check_first` (`code`,
`id`). Clients write their own texts.

## The turn's answer (`turn.finish`, 0.4.6)

After work with tools the model hands its final answer in with the core tool
`turn.finish {answer 1..30000, left?: [{what ≤200, why ≤300}] ≤10}`; a reply
that needed no tools is plain text as before. The call ends the turn with no
further model call: the answer streams while the model writes the call
(`model.content.delta` under `{model_call_id}/finish`) and goes out once as
`model.content.completed {output_kind: final, left?}`; the call itself is not
work for a client to show. The CLI and channels get `left` as «- what: why»
lines under the answer. The answer is also stored as a plain assistant reply
after the call's result, so forks, exports and search read it; the model sees
it once, in its call.

The call is refused (retryable `CONFLICT`, «Not finished: …») when its
response also ran work other than bookkeeping (`ToolDefinition.bookkeeping`:
checklist, notes, presented files, verification, goal, memory), when another
call of the response failed, when subagents brought back results the model has
not read (it waits for running ones, as a plain answer does, and the results
follow as a runtime note; 0.4.6), or once when the answer is written in another
alphabet than the user's (the refusal lets the model send the same answer again
when the user asked for that language, a translation for one; 0.4.6). A run
past its deadline is stopped and named as such (`status: "timeout"`), once,
with what it had done if it ends within two seconds, next to the reports of
the others, and a report is marked read only once it is
in the conversation. With no model call, cost or time left for another round,
nothing is collected: the answer handed in (or the plain one) ends the turn,
and the reports stay unread for the next turn, which hears of them. With
nothing `left`, the steps still `pending` or
`in_progress` on the turn's own list are marked `completed`; a `blocked` step
keeps its status and reason (0.4.6), so that list ends `open`.

`file.present` says `presented: N` only for items whose `file.presented` card
went out (0.4.6). With no place to show one (a subagent, a terminal session)
or a card that failed, the result has `presented: 0`, `not_shown` and a `note`
that tells the model to name the files in its answer, and nothing counts as
shown, so the turn's end can still show a made image. One item that cannot be
shown does not keep the others from the owner: the rest go out, `presented`
counts only those, and `failed` names each one left out with its `code` and
`reason` (the call fails only when none can be shown, with the same list in its
error's `details`). A file counts as already shown by its content, and one over
64 MiB by its size and date, so a new version under the same name is shown.

A plain answer that the checklist note makes go on is kept: the next text is
added under it and the final event names the earlier text in `absorbed`
(model call ids a client removes from the work list), so a one-line «what is
left» never replaces the summary. Only one `final` goes out per turn.

An answer cut by the output limit (`stop_reason` max tokens) does not end the
turn: it goes out as `model.content.completed {output_kind: progress,
standing: true, cut: true}`, the model is told to go on from its last word, and
the final answer is the parts run together, naming the cut ones in `absorbed`.
After two continuations a third cut ends the turn as `truncated` with all of
the text. If the continuation calls tools instead, the cut text stays a whole
part of the answer.

An automatic compaction that fails while the request still fits the window
does not end the turn: `governor.compact {status: failed, continued: true}`
goes out, the turn goes on with the request as it was, and compaction is tried
again a few model calls later. A forced compaction (the provider said the
request is too big) or the owner's `/compact` still fail.

## Follow-up notes (`followup.suggest`, `followup_suggestions_v1`)

While it works, the model can leave the owner a note with a worthwhile task
outside the current request (`followup.suggest {title 3..80, prompt 10..2000,
rationale?}`; the prompt must be self-contained). A note never starts work.
At most 2 per turn, 3 pending per conversation and 5 per project (the oldest
pending gives way, `superseded`); a title like one from the last 30 days in the
same project (or conversation) is refused as a duplicate; pending notes expire
after 14 days. Subagents and turns started by another agent's message cannot
leave notes; a note records whether the turn had read outside content.

Events on the turn: `followup.suggested {suggestion}` and `followup.resolved
{suggestion_id, status, suggestion}`, one card per note (`followup:{id}`).

- `followup.list {session_id?, project_id?, rinari_profile_id?, status?="pending"}`
  → `{suggestions}`.
- `followup.dismiss {suggestion_id}` → `{suggestion}`.
- `followup.accept {suggestion_id}` → `{suggestion, session, turn, already_accepted}`:
  a new conversation in the same project and profile (same permission profile,
  BUILD, the note's title) whose first turn the engine starts with the prompt,
  `origin {kind: user, source: followup, suggestion_id, source_session_id}`.
  Accepting again returns the conversation already created.
  With `here: true` («Hacer aquí», 0.4.6) nothing is opened: the client sends
  the prompt as the owner's message in the note's own conversation and the
  note is marked accepted there (`{suggestion, session, turn: null, here:
  true, already_accepted: false}`); a note that is no longer pending →
  `CONFLICT`.
- `followup.remember {session_id, turn_id, index}` → `{suggestion, created}`
  (`followup_remember_v1`, plan 0.4.6 §9.3, «Recordármelo»): the owner keeps
  item `index` of the `left` list of that turn's answer (`turn.finish`) as a
  note of their own. The item is read from the stored answer. The note has
  `origin: "owner"` and `from_left {turn_id, index}`, the item as title and
  prompt (the title cut at 80 characters) and its reason as rationale. It does
  not count against Rinari's caps, is never superseded and does not expire;
  keeping the same item while its note is pending returns it (`created:
  false`, no event). A new one goes out as `followup.suggested` on that turn.
  No such answer or item → `NOT_FOUND`. Every note carries `origin`
  (`rinari` | `owner`) and `from_left` (`null` for Rinari's).

## The turn's verdict (completion gate)

A project turn that changed files ends with `verification.started {record_ids}`
and `verification.completed {outcome, reasons, details, evidence, turn_kind}`
(also kept as `CompletionGateEvaluated`; `verify.evaluate` returns the same
decision). `outcome` is `DONE | IMPLEMENTED_UNVERIFIED | PARTIAL | BLOCKED |
FAILED`, and since 0.4.6 it is decided like this (2026-12 review), first match
wins:

- `BLOCKED`: a step of the turn's checklist is `blocked`, or the model gave
  `verify.evaluate` a `blocked_reason` this turn (`reasons`: `blocked: …`). A
  subagent's blocker is its own: its `verify.evaluate` neither sets nor clears
  the turn's, while what it writes, reads and runs counts for the turn, and so
  does the outside content it met (the guard) and an image it made and could
  not show;
- `FAILED`: a check of this turn failed (any kind, not only the required one)
  and no later pass of the same check resolved it: the same command in the
  same folder or a broader run of it (below), or any later pass of the kind
  for a failure recorded without a command. A `passed` whose output shows
  failures also fails; «0 failed» does not;
- `PARTIAL`: the answer's `left` names something (`left: what (why); …`);
- `IMPLEMENTED_UNVERIFIED`: a check failed before the last change and was not
  run again (`failed before the last change and not run again: …`);
- `PARTIAL` when a check command did not finish in its time and others passed,
  `IMPLEMENTED_UNVERIFIED` when none did (`did not finish in its time, so it
  proves nothing until it or a broader run of it passes: …`). Such a run is
  never `FAILED`, and a failure before it still stands;
- `IMPLEMENTED_UNVERIFIED`: the checks are stale (`stale evidence: …`), the
  only passes are ones the model declared with nothing behind them
  (`declared, not observed: …`, below), or there is no evidence. A `skipped`
  check is no evidence;
- `PARTIAL` when a required kind is missing, `DONE` otherwise.

A broader run of the same check is a later command of the same kind and
program (its file name, `.exe` and case aside on Windows) such that every path
of the failed command lies inside a path it names, or inside its folder when
it names none (`python -m pytest`, `npm test`). Any word only the later command
has must contain one of those paths: another one (a filter, one file), or an
option with a value the failed one did not have (`-k fast`, `--maxfail=1`), may
narrow the run, so it does not count; options without a value are ignored. `.`,
`./...` and a trailing wildcard (`tests/*`, `pkg/...`) contain what is under
their folder, a leading `cd folder &&` is the folder it runs in, and a pipe or a
redirection (`2>&1 | tail -20`) is not part of the run. The same words in
another folder (`npm test` in two packages) are another check. No runner is
known: it reads the text, with Windows spellings (`\`, case, `\\?\`), and the
disk says whether a bare word (`tests`) is a path. `pytest tests/test_app.py`
failing and, after the fix, `pytest tests` passing is `DONE`. Command evidence
keeps its folder in its record (`rinari-check: {"by": "command", "check", "cwd",
"unfinished"?}`).
A `shell.exec` check (`verifies`) stopped at its time says so and to run it
again with more time or a narrower scope, with no «check its result before
repeating it».

A pass recorded with `verify.record` (`by: declared`), of any kind, counts
only when the runtime saw something after the turn's last write that backs
it: the command it names (or a broader run of it) ending well, with exit 0 and
no failure in its output, or, for a kind no command proves (`manual`,
`custom`…), a look at what the turn delivered (a file it wrote read back, a
local page shown). A `test`, `lint`, `typecheck`, `build` or `schema` pass that
names no command is only declared: reading a file back says nothing about a
test. Until then its result says `counts_as: "declared"` and `why`.
What `shell.exec` `verifies` and `rinari verify` record keeps counting as it
does.

A check is about the tree it ran in. One that ran in another copy of the project
(a subagent's with `use_worktree`, a child's) says `counts_as: "copy"` and `why`:
it passes or fails nothing of the project, and what is written or looked at there
is not something the turn did in the project. Once that branch is merged, the
check has to run there.

A test is required only when the turn edited source code and the project has
a test suite, the rule `verify.evaluate` applies with no `required_kinds`.

`reasons` are English sentences, kept as they were. `details` (additive,
0.4.6) says the same for a client to word in the owner's language: one
`{code, items: [str]}` per reason, in the same order. `items` carry only names
and commands (a check's command line, or its kind without one; a task title;
the model's own words for what is left or blocked), never the Engine's
sentences:

| `code` | outcome | `items` |
|---|---|---|
| `blocked` | `BLOCKED` | the blocker as given |
| `failed` | `FAILED` | the checks that failed (a `passed` whose output shows failures too) |
| `unresolved` | `FAILED` | the failures the caller named (`verify.evaluate` `unresolved`) |
| `left` | `PARTIAL` | what the answer's `left` names (`what (why)`, up to 6) |
| `failed_before` | `IMPLEMENTED_UNVERIFIED` | checks that failed before the last change and were not run again |
| `unfinished` | `PARTIAL` / `IMPLEMENTED_UNVERIFIED` | check commands that did not finish in their time |
| `stale` | `IMPLEMENTED_UNVERIFIED` | passes from before the last change |
| `declared` | `IMPLEMENTED_UNVERIFIED` | kinds of the passes only declared |
| `no_evidence` | `IMPLEMENTED_UNVERIFIED` | none |
| `missing` | `PARTIAL` | the required kinds with no pass |
| `tasks` | `PARTIAL` | titles of the tasks whose done-when is unsatisfied |
| `passed` | `DONE` | the kinds that passed |

A client that does not know a code shows the reason as it is.

## Woken by a watched connector job (`job.watch`)

The model can leave a connector job watched (`job.watch {server, tool,
arguments?, until, every_s?, max_minutes?, note?}`) and end its turn; the
Engine polls the connector's read-only status tool and starts a new turn in
the conversation with the last answer. `until` is `{path, in?, failed?}` (a
field of the JSON answer and the values that mean done or failed; at least one
list) or `{text}` (any of the strings appears). The woken turn's message has
`origin {kind: automation, source, source_label, outcome?}`, where `source` is
one a client already knows and `outcome` (additive, 0.4.6) says what is new:

- `source: job_done`: the field reached a value listed in `in`;
- `source: job_done, outcome: condition_met`: one of the `text` strings
  appeared. Only that: «not completed» contains «completed», so this never
  says the job finished (a text watch woke as `job_done` before, too);
- `source: job_failed, outcome: reported_failure`: the field reached a value
  listed in `failed`, so the job itself failed;
- `source: job_timeout`: the watch ran out of time first (also when the status
  tool was failing at that moment);
- `source: job_failed` with no `outcome`: the status tool could not be called
  five times in a row, which says nothing about the job.

`outcome` is absent otherwise. A client that does not know a `source` shows the
wake without a label, and one that does not know `outcome` reads the `source`
as before.

## Presencia's hands (`presence_hands_v1`, plan 0.4.6 §9.2)

Presencia (`presence_v1`) can work on the owner's chats. The tools exist only
in her conversation, on demand (`capability.search`): `chat.projects`,
`chat.open {title, message, project?, model?, provider?, watch?}`, `chat.send {session_id,
message, when?: now|after, watch?}`, `chat.stop {session_id}` and `chat.watch
{session_id, stop?}`, plus the Agency's `teams.list`, `errand.create {title,
to_team, body?, done_when?}` and `errand.review {errand_id, accepted,
reason?}`.

- `chat.open` creates a normal chat (`session.created` reaches every window),
  in a project or loose, and starts it with her message. Its permissions come
  from `presence.get/set` `chat_permissions`: `full-access` (default) or
  `project` (what a new chat gets in that project).
- With `model` (an alias, provider model id or model id; `provider` when the
  alias is on more than one) the chat runs on that model, and
  `session.model.changed` tells the windows. It is resolved before the chat is
  created: a wrong name fails with the provider's models and leaves no chat.
  The result says `model` as `provider/alias`. A model its provider did not
  list at the last refresh still opens, and the note warns that its turn may
  fail. Without `model` the chat takes the owner's default.
- What she writes in a chat is stored with `origin {kind: user, source:
  presence, presence_session_id}`, with the text she wrote as
  `display_content`. It never counts as the owner asking (memory, rules,
  quotes). Into a running turn it goes as a steer with the same source; with
  `when: after` it waits in the queue for that turn to end.
- What she opens or sends is watched unless `watch: false`. When the watched
  turn ends, its report wakes her: a turn with `origin {kind: automation,
  source: chat_report, chats: [session_id], reports: {session_id: text}}`, or
  a steer with that source while she works. Reports wait in `chat_watches`
  until she reads them and survive a restart; a watched turn that died with
  the last process is reported as `interrupted`. `chat.stop` stops a turn and
  drops its watch.
- She never writes to herself nor to an Agency agent's chat (an errand to its
  team instead). An errand she leaves has `from_agent_id: null` and
  `requester_session_id` (her conversation): the chief reads it as Rinari's,
  the office notices it with `author_kind: "rinari"`, and its delivery
  (`notice.to: "Rinari"`) wakes her with `origin.kind: agency_delivery` to
  review it. She reviews only the errands she left.
- `presence.set` takes `enabled`, `chat_permissions`, `autonomy` (below), or
  any of them; none → `INVALID_PARAMS`.

### Turned off is off (`presence_off_v1`, 0.4.6)

With `presence.set {enabled: false}` nothing calls the model in her
conversation except the owner's own typing (`session.turn.start` from the app
or a window of the server, voice included).

- A message from a channel bound to her conversation (`operation.start` with
  a `channel`, or any `memory_origin` other than `interactive`, with
  `when_busy` `queue` too) is refused with `PRESENCE_OFF` (`details:
  {session_id}`), before anything is claimed or queued: the same
  `operation_id` can be sent again once she is on. A channel operation that
  was already waiting in her queue ends with `turn.failed` and that code.
- A scheduled run there ends `blocked` (`presence_off`); a reminder still
  notifies. «Ejecutar ahora» (`schedule.run_now`) is the owner's own action,
  like typing: it runs (behind a turn that is running, as usual), and
  turning her off while it works lets it finish.
- A watched chat's report, an environment errand's report, a child's report,
  an Agency errand's delivery, a process that ended with `notify=wake` and a
  connector job's watch wait for her (kept as when she is busy). Autonomy
  stays off as before.
- Turning her off stops an automation turn in flight in her conversation
  (`turn.cancelled`; an autonomous one is kept as `cancelled`, as with the
  brake). The owner's own turn, typed or from a channel, finishes. One that
  was starting at that moment never reaches the model: refused before it is
  seen (what it was for waits for her, a scheduled run ends `blocked`), or
  cut before its first model call.
- Turning her on again (`enabled: true` after `false`) wakes her with what
  waited, each thing as it would while she is on, and nothing twice: a
  report (a watched chat's, an environment errand's, a child's) starts a
  turn, and the other reports are steered into it; an ended process reaches
  that turn through its process note (or starts one if nothing else
  waited); an Agency delivery waits until she is free and starts a turn of
  its own.
- `autonomy.paused` is unchanged: paused, reports of the chats she watches
  still wake her.

## Presencia's autonomy (`presence_autonomy_v1`, idea-presencia §5)

Presencia acts on her own only because an event came in or because a
standing order of the owner's asks for it. Without an order she never acts.

- **Inbox.** While the mode is on, the Engine keeps the events of the catalog
  in `presence_inbox`:
  - `chat_finished`: `turn.completed`;
  - `chat_failed`: `turn.failed`;
  - `chat_waiting`: `approval.requested`, `question.requested`;
  - `schedule`: `schedule.run.completed`, `schedule.run.needs_you`. The first
    is the same event however the run ended, so the item carries it as
    `outcome` (`completed | failed | blocked | cancelled | skipped`), and its
    `detail` is why it ended so before what its answer says;
  - `channel`: nothing for now. `channel.requested` is the Engine asking an app
    to run a tool, not a message that came in: it is kept as `system`, logged,
    with the tool in `detail`;
  - `repo`: `repo.pr.created`, `repo.pr.failed`, `repo.status.updated`;
  - `agency`: `agency.chain.stopped`;
  - `system`: `channel.requested`, `mcp.status.changed` (only `error` or `reauth_required`),
    `model.failed`, `model.fallback`, `provider.usage.updated`;
  - `proposals`: `memory.candidate.created`, `skill.proposed`,
    `followup.suggested`.

  `turn.completed`, `repo.status.updated`, `model.fallback` and
  `provider.usage.updated` come often: they are kept only while an active
  order watches their category. Some events are left out:
  - her own conversation's;
  - those of a chat she watches with `chat.watch`, whose report wakes her
    already;
  - for the chat categories, those of an Agency agent's direct chat, unless an
    active order's categories and words take them;
  - for the chat categories, those of a conversation that reports elsewhere
    (a child, an errand, a scheduled run, an Agency post), and those of a turn
    her own message started (`chat.open`, `chat.send`): her work never wakes
    her.

  An item that says a chat waits (`chat_waiting`) is marked seen by itself once
  that chat no longer does (answered anywhere, expired, its turn over or the chat
  deleted), with `presence.autonomy.changed`; one already answered when she would
  be told is not told.

  A run of a rule or a watched folder with nothing to do that time (`skipped`,
  `quiet`) is left out too.

  The same event about the same thing (conversation, task, server) within a
  minute is one row (`repeats`), and runs that ended differently are not the
  same. Rows live 30 days.
- **Attention without an order.** These interrupt the owner (`now`):
  `repo.pr.failed` and `schedule.run.needs_you`. A
  failed turn, a chat waiting, an Agency chain that stopped, a connector down
  and a failed model are kept for later (`later`). The rest is only logged
  (`log`). During `quiet_hours`, `now` becomes `later`. A `now` goes out as
  `presence.attention {kind: "event", item}`.
- **Standing orders** (`presence_orders`). She makes them from the owner's
  words with the on-demand tool `orders.create {text, categories, words?}`.
  An event meets an order when its category is one of the order's and its
  event, title and detail hold all the words (case and accents aside). When
  the owner set an auxiliary model, it confirms with YES/NO that the events
  meet the order's text: it reads what each category means and judges only
  how the order narrows it. Only a clear YES counts: with an answer that is
  empty, cut or anything else the event is kept for the owner, as with a NO.
  When there is no auxiliary model, or it fails, the categories and words
  decide.
- **Waking.** Events that meet an active order start a turn in her
  conversation, all at once (up to 20), with `origin {kind: automation,
  source: autonomy, action_id, order_id, trigger: order, events: [inbox
  ids]}` and `autonomy.note` loaded. The message tells her that her autonomy
  is on, because a pause she remembers may have been lifted from the app.
  - An event that meets several orders goes to each of them once, a turn for
    each. An order paused or removed before its turn is skipped. The item is
    one: `matched` until the last of them, and its `order_id` and `action_id`
    are those of the last one that took it.
  - If she is busy they wait (`matched`): she never cuts into another turn.
  - At most 10 wakes an hour.
  - Paused, with the mode off or with the day's cap reached, they are kept
    for the owner instead (`filed`, `later`).
- **Who may do what.** Only the owner's own message, typed or from a channel
  of theirs, may make, change, resume or remove an order, or turn her
  autonomy back on (`autonomy.pause {paused: false}`). Any turn of hers may
  pause an order or pause herself (`autonomy.pause`).
- **Attention of what she did.** `autonomy.note {attention: now|later|log,
  summary}` closes a turn an order, the pulse or a scheduled task of hers
  started. Without a note the action is `later`. A `now` goes out as
  `presence.attention {kind: "action", action}`.
- **A notice from any turn of hers** (plan 0.4.6 §11.1). In any other turn of
  hers (the owner's message, a watched chat's report), `autonomy.note` tells
  the owner when they asked («avísame cuando acabe»):
  - `now` keeps an inbox item `presence.note` (category `system`, `filed`,
    `title` her summary, `session_id` her conversation) and sends
    `presence.attention {kind: "event", item}`, the system notice in her
    words. In quiet hours it is kept as `later`.
  - `later` only keeps the item; `log` keeps nothing (`noted: false`).
  - Her own notes are for the owner: the pulse never wakes her for them.
- **«Hice sola»** (`presence_actions`). One row per autonomous turn: an
  order, the pulse, or a scheduled task in her conversation (`trigger:
  schedule`, `reason` its name). Each row holds:
  - `summary`: her note, or else her final answer;
  - `input_tokens`, `output_tokens` and `cost_usd`, from the model calls
    stored in her conversation while the turn ran (`ModelInvoked` carries no
    turn), priced with cache rates when the catalog has them (`null` without
    a price);
  - `status`: `running`, `done`, `failed`, `cancelled`, `stopped`,
    `over_budget`, or `interrupted` (left running by the last process);
  - `undo`: `archive_chat` for a chat she opened with `chat.open`, and
    `forget_memory` for a memory she saved.
- **Brake and caps.**
  - `presence.set {autonomy: {paused: true}}` stops her autonomous turn in
    flight. Paused, nothing wakes her, and the inbox still records.
  - `budget_turn_usd` stops a turn whose cost goes over it (`over_budget`).
  - `budget_day_usd` stops wakes once the actions since local midnight
    reach it.
  - No caps by default.
- **Pulse.** `pulse_minutes` (0, 15, 30, 60, 120, 240; 0 by default) wakes
  her every so often with what was kept for the owner (`now` or `later`)
  while it is on and she has not seen yet, oldest first, and only if there is
  something (`trigger: pulse`). Up to 20 at a time: the message tells her how
  many are left, and those come in the next one, also after a restart.

Methods:

- `presence.get/set` carry `autonomy {paused, quiet_hours: {start, end} |
  null, budget_turn_usd, budget_day_usd, pulse_minutes, spent_today_usd,
  running, orders}`. `presence.set {autonomy}` takes any of the first five.
  - Times are local `HH:MM` and may cross midnight; `start` and `end` must
    differ.
  - A cap is a number above 0 and up to 10000, or `null` for none.
  - Anything else → `INVALID_PARAMS`.
- `presence.orders.list` → `{orders: [presenceOrder]}`.
- `presence.order.update {id, status?: active|paused, text?, categories?,
  words?}` → `{order}`.
- `presence.order.delete {id}` → `{deleted}`. An unknown id → `NOT_FOUND`.
- `presence.inbox.list {attention?, unseen?, since?, limit?=100}` → `{items:
  [presenceInboxItem]}`, newest first. Item `status` is one of:
  - `matched`: an order wants her;
  - `woke`: a turn of hers took it;
  - `filed`: kept for the owner;
  - `seen`.
- `presence.inbox.seen {ids?} | {all: true}` → `{ok}`: filed items become
  `seen`.
- `presence.actions.list {before?, limit?=50}` → `{actions:
  [presenceAction], spent_today_usd}`, newest first.
- `presence.action.undo {id}` → `{action}`. It undoes each step still `can`
  (archiving the chat, forgetting the memory), and a step that fails says
  why (`state: failed`, `error`).

Orders, inbox and actions belong to the Engine that keeps them: moving
Presencia to another environment (`presence.adopt` / `presence.release`)
leaves them here, asleep with the mode off.

Events: `presence.autonomy.changed {what: inbox|orders|actions|settings|messages}`
(the client reads again; `settings` also when Presencia turns on or off, or is
adopted or released) and `presence.attention {kind: event|action|proposal,
item | action | proposal}`.

### «Rinari atiende tus mensajes» (plan 0.4.6 §11.2)

Presencia watches the owner's inboxes and answers by their rules.

**Inboxes:**
- `browser`: a web messenger's page kept open in her browser. The host reads
  the unread counter in the page's title («(3) …») and reports it; nothing
  here is written per site.
- `connector`: a connector tool repeated every `every_minutes` without a
  model. Its first result is the baseline, and a later one that differs is
  news.

**Rules,** per person, group (`group: true`) or `*` (everyone else), in one
inbox or all of them:
- `nothing`, `notify`, `propose` (a reply for the owner to approve) or
  `auto` (she replies on her own);
- optional instructions;
- `until`, for a rule that lapses.

Whoever has no rule gets `unknown`: `nothing`, or `judge` (tell the owner only
when it looks important). A group is answered only by a rule that names it.

**Methods:**
- `presence.messages.get {limit?=50}` → `{messages: presenceMessages,
  replies: [presenceReply]}`, newest first.
- `presence.messages.set {inboxes?, rules?, unknown?, max_in_row?}` →
  `{messages}`. Lists replace the whole list, and removing an inbox removes
  its own rules. Anything that does not hold up is refused.
- `presence.inbox.signal {inbox_id, count, title?, baseline?}` → `{news}` (the
  host). Only a rise in a page's unread count is news; a fall only lowers the
  mark. `baseline: true`, for when the host starts watching a page, sets the
  mark without news.
- `presence.proposal.resolve {proposal_id, action: send|discard|mark_sent,
  text?}` → `{proposal}`. `text` replaces her reply before it goes out. On an
  `unconfirmed` reply (`presence_reply_check_v1`): `mark_sent` (the owner saw
  it went), `send` (again, now) or `discard`. Sending again what came back
  accepts the conversation as it is now.

**How it runs:**
- **News.** News becomes a `message.received` event, kept as one row per
  inbox while it waits: a burst is one wake with the latest count. When a
  rule could act on it, she is woken within the autonomy's limits with that
  inbox's rules.
- **Proposing.** A reply she proposes waits as `pending` and emits
  `presence.attention {kind: proposal}`, except in quiet hours.
- **Sending.** An approved reply wakes her again to send exactly that text,
  through the page or the connector's own tools. She records what she sent.
  It stays `approved` until her check says ready, and is `sending` from then
  on: it may have gone. A turn of hers that ends with no check that said ready
  sent nothing if all she did was look (open or read a page, her own notes):
  she is woken once more, and after that it is back with the owner as
  `pending` (reason `not_reached`). If she did anything else in it, it is
  `unconfirmed`.
- **Where it goes** (`presence_reply_check_v1`). A reply keeps where it was
  proposed: the site (or the connector), its tab, and who it answers. Right
  before she sends an approved one, `messages.check` with its `proposal_id`
  looks at what is open now. Another person, site or connector sends it back
  to `pending`, with `error` saying what changed and `presence.attention
  {kind: proposal}`: one tap approves it again. The page reloaded, opened in a
  new tab or on another computer is still that conversation. Another tab while
  the one it was proposed in is open only sends her to that one: two tabs of
  a site can be two accounts. Its tab at another address than the one it was
  approved at (another conversation, where the site gives each its own
  address) sends her to that address to check again, once; another address at
  the next check of that reply sends it back to the owner
  (`conversation_changed`). A trailing slash, an empty fragment or an address
  below that one (the conversation opened from the list it was proposed at) is
  not another. Approved again, the address it is at is where it goes.
  `presenceReply.destination` (`url`, `origin`, `target_id`, `environment`,
  `server`, `tool`; null once it is sent, discarded or failed) says where to
  look.
- **Not confirmed.** A send whose outcome is not known is `unconfirmed`, with
  `error` saying why and `presence.attention {kind: proposal}`: one still
  `sending` when any turn of hers ends (the desk's, or one the owner's own
  message started), when the Engine restarts or when she moves, and one still
  `approved` when the desk's turn for it did more than look. It is never
  sent again on its own and never pruned; the owner decides with
  `presence.proposal.resolve`.
- **Why it waits again.** `presenceReply.reason` is a code to translate, null
  when there is none: `conversation_changed` (it came back), `not_reached`
  (her turns to send it ended before a check said ready), or for an
  `unconfirmed` one `not_recorded` (her turn ended without recording it),
  `turn_failed`, `turn_stopped`, `restarted` (the Engine closed meanwhile),
  `moved` (she moved to another computer), `elsewhere` (she says she sent it
  somewhere that did not look like the approved conversation, or like the one
  her check said ready for) or
  `after_return` (she says she sent it after it came back). `seen_who` is who
  that other conversation was with, when it was someone else. A client that
  does not know a code shows its own general text, never `error` alone.
- **The brake.** Per person, she sends at most `max_in_row` replies of her own
  in an hour. Names are compared without case or accents, as in the rules.

**Her tools** (on demand, only in her conversation, loaded in the turns the
desk starts):
- `messages.setup` changes what she watches; only from the owner's own
  message. Its `list` adds `page` to a page inbox the last signal placed on
  another computer: open there, read with `environment.use` (or not usable
  from here now). Her runtime facts name the enabled inboxes (`inboxes`), so
  asked to check one by its name she reads it there, not in a desktop app.
- `messages.check`, `messages.propose` and `messages.sent`. `target_id` (her
  tab) in `messages.propose` keeps where a reply goes, and `messages.check`
  with `proposal_id` and `target_id` returns `ready` (send now) or `ready:
  false`, with `changed` (it went back to the owner) or only `do` (look in the
  tab, or open the address, it names and check again).

## Conversation by voice (`voice_conversation_v1`, idea-conversacion.md)

A voice layer listens and speaks full duplex. Every task it hears goes to the
chat through delegation, with that chat's model, tools and permissions. The
first layer is GPT-Live (`gpt-live-1.1`); the second is ElevenLabs Agents
(`voice_layers_v2`). The renderer carries only the media; the Engine holds the
key and the control of the call:
- **GPT-Live:** WebRTC for the media, and the Engine's own control connection.
- **ElevenLabs:** the layer's WebSocket, opened by the app with a signed URL
  (one call, 15 minutes to start). The app relays the WebSocket's events
  except the audio (`voice.call.relay`); the Engine answers through the
  `voice.call.relay` event. Delegation, approvals, the cap and the transcript
  work the same.

Settings (Ajustes → Conversación, all the user's choice):
- `voice.catalog.get` → `{layers: [{id, name, product, models, default_voice,
  voices: {es: [...], en: [...]}, price_per_minute: {active, standby},
  designed_voices, full_duplex, media, own_key, account_voices,
  connections: [{id, name}]}]}`.
  - `connections` lists the user's API-key connections of that layer's product.
  - `media` is `webrtc` or `websocket`.
  - `own_key`: the layer's key is kept here, not in Providers. Its one
    connection is `key:<layer>` once the key is set.
  - `account_voices`: the voices are the user's library at the provider.
- `voice.settings.get` / `voice.settings.update {settings}` →
  `{enabled, layer, provider_id, model, voice, brain_model_id, brain_reasoning,
  wake_enabled, wake_threshold, spoken_approvals, idle_hangup_seconds,
  daily_cap_usd, language}`.
  - Starts with `enabled: false` and `wake_enabled: false`.
  - `wake_threshold` (0.5–1, default 0.9) is how sure «Oye Rinari» must be
    before it wakes; the app runs the detector on the user's PC.
  - `voice` is a built-in name or `{"id": "voice_…"}`, a voice designed with
    `voice.voice.design`.
  - `brain_model_id: null` means the chat's own model. With a model set, the
    chat runs on it during the call (`session.model.changed`) and gets its own
    model back after the call, unless the user changed it meanwhile. If that
    model cannot serve the account (no credit or quota, a refused credential,
    a model that is gone) on the first model call of work the call delegated,
    the call goes back to the chat's model for the rest of it and starts that
    same work again there; the answer opens by saying so and the voice tells
    the owner.
  - `daily_cap_usd: null` means no cap.
  - `language: "app"` follows the app's language (`voice.call.start language`).
- `voice.voice.design {name, description}` → `{id, name}`. GPT-Live designs
  the voice from the description; creating it is free.
- `voice.voice.suggest {session_id?, language?}` → `{description}`: a voice
  description drafted from the Soul, for the user to edit before designing.
  - The Soul is the named chat's; without one, Presencia's, else the active
    Soul.
  - It is drafted by the auxiliary model if set, else the chat's or the active
    model.
  - Refuses with `voice_no_model` or `voice_suggest_failed`.
- `voice.key.set {layer, api_key}` / `voice.key.clear {layer}` →
  `{layer, has_key}`, for an `own_key` layer.
  - The key goes to the credential store and is never returned.
  - Setting it picks `key:<layer>` as the connection when none was chosen.
- `voice.voices.list {layer?}` → `{voices: [{id, name, category, labels,
  has_preview}]}`: the user's library at an `account_voices` layer.
- `voice.voices.preview {layer?, voice_id}` → `{mime, data}`: a voice's sample,
  base64. The Engine fetches it, so the app loads no remote media.
- `voice.usage.get` → `{spent_today_usd, daily_cap_usd}`. The day is the
  local day.

A call:
- `voice.target.resolve {focused_session_id?}` → `{session_id, presence}`.
  - With a chat open, it is that chat.
  - Otherwise it is Presencia: the app shows only the orb, the tray or the
    home.
- `voice.call.start {request_id, session_id, sdp?, language?}` → the call
  `{id, session_id, state: "connecting", layer, model, voice, provider_id,
  brain_model_id, usage, cost_usd, detail, reason, …}`.
  - One call at a time.
  - A call that ends in `error` or `interrupted` says why in `reason`, a code
    the app words in the user's language: `unreachable`, `rejected` (any
    other 4xx), `key` (401 or 403: the provider connection's key), `credits`
    (402, or 429 with `insufficient_quota`), `unavailable` (429 or 5xx: the
    service is busy or down; trying later can work), `layer_key` (an `own_key`
    layer answered 401, 402 or 403: its key, kept in Settings → Conversation,
    or its credits), `unexpected`, `attach`,
    `timeout`, `service`, `interrupted`, `no_usage`, `final_usage` or
    `restarted`. `detail` keeps the English sentence for the log.
    `voice.voice.design`, `voice.voices.list` and `voice.voices.preview` refuse
    with `details.reason: "voice_<code>"`.
  - It is refused when voice is off, without a connection, or when today's
    voice cost has reached the cap.
- `voice.call.signaling.get {call_id, request_id}` → `{call, sdp}`, the SDP
  answer once the layer has it. On a `websocket` layer: `{call, sdp: null,
  url, initiation}`. `url` is the signed WebSocket (a credential for that one
  call), and `initiation` is the first message the app sends on it, with the
  call's prompt, language and voice.
- `voice.call.relay {call_id, request_id, events}` → `{taken}`: up to 64 of
  the WebSocket's events, without the audio:
  - `conversation_initiation_metadata`, `user_transcript`, `agent_response`
    and `client_tool_call`, as the layer sent them;
  - `{type: "session.closed", reason}` when the socket closes;
  - `{type: "error"}`.
  The Engine answers with the `voice.call.relay` event, `{call_id, messages}`:
  - the layer's own messages, sent as they are (`client_tool_result`,
    `contextual_update`, `user_message`);
  - `rinari.close`, `rinari.mute` and `rinari.unmute` for the app.
  What the Engine says inside the conversation starts with `[rinari]`, and the
  voice's prompt tells it so.
- `voice.call.client_ready {call_id, request_id}`: the renderer plays audio. The
  voice greets by the owner's local time of day, and the call is `active`. A
  call opened less than 10 minutes after the conversation's last one ended
  picks it up without a greeting.
- `voice.call.control {call_id, request_id, action}`, where `action` is one of:
  - `heartbeat`: every few seconds. Without one for 15 s, the call ends.
  - `mute` / `unmute`.
  - `language` (`es` / `en`).
  - `speech_ended`: the owner stopped talking. A spoken approval, an answer to
    the chat's one question, or «cuelga» is taken here.
  - `cancel_work`: stops the chat's running turn.
- `voice.call.hang_up {call_id, request_id}`.
- `voice.transcript.list {session_id, cursor?, limit?}` → `{items, next_cursor}`.

Only the window that started a call (`request_id`) controls it.

A refusal carries why as `details.reason`, so the app says it in the owner's
language:
- `voice_off`;
- `voice_no_connection` and `voice_no_key`, both with `product`;
- `voice_no_layer_key`, with `product`: an `own_key` layer without its key;
- `voice_cap_reached`, with `cap`;
- `voice_busy`;
- `voice_no_target`;
- `voice_not_owner`;
- `voice_ended`;
- `voice_no_preview`, `voice_no_model` and `voice_suggest_failed`;
- `voice_<failure>` from a request to the layer (`voice_unreachable`,
  `voice_rejected`, …).

The schema defines `voiceSettings`, `voiceLayer`, `voiceCall` and
`voiceFragment` for the generated types.

What the Engine does during a call:
- **Speaking as the chat.** The voice's instructions are the chat's Soul plus
  the rules of talking aloud. In Presencia they also carry her own register,
  and the call opens knowing what happened while the owner was away. The
  opening history is the chat's visible dialogue, then a note with the local
  time, whether the chat works now and, from the calls of the last 30
  minutes, what the owner said after each call's last delegation: words no
  work was started for, said as not done.
- **She cannot act herself.** The rules tell the voice that nothing happens
  unless it delegates: no promise without a delegation in the same reply, a
  request for later is delegated now with its timing, and «you didn't do it»
  means delegate it now. The work's request asks for one answer for the
  screen, never a spoken copy inside it.
- **Delegation.** A delegation of the layer becomes a turn of the chat, or a
  steer of its running turn. The message is the owner's words, with
  `origin.voice.call_id`. When that work ends, its result goes back to the
  voice in at most 500 tokens. Work the voice did not start stays the
  chat's.
- **Approvals.** With `spoken_approvals`, the voice asks the question on the
  card (`voice.approval.asked`). A clear yes or no from the owner answers that
  one approval once, within 30 s. It counts only when it is said after the
  question and after the voice stopped talking. The card keeps working.
- **Hanging up on its own.** After `idle_hangup_seconds` with no talk, no work
  and no approval waiting. Also when today's cost reaches the cap.
- **After the call.** What was said and not delegated becomes messages of the
  chat, written when no turn holds it.
- **Cost.** Talking time and standby are priced apart (`voice.usage.updated`).
- **Data.** Audio is never kept. SDP and keys never reach the store.
- **ElevenLabs agent.** The first call prepares one agent in the user's
  account, named «Rinari», with the `delegate` client tool. It accepts only
  signed calls, and allows the per-call prompt, first message, language and
  voice. Its ids and a mark of the key are kept in
  `voice.elevenlabs.agent.v1`, never the key.
  - Another key prepares another agent.
  - Another model updates the agent's text-to-speech model.
  - An agent deleted from the account is prepared again, once.
  - The LLM is the agent's default; the user can change it in ElevenLabs.
  - The layer reports no usage, so the call's running time is counted and
    priced at US$0.08 per minute. Minutes included in the user's plan are not
    known.

Events: `voice.call.updated` (the call), `voice.transcript.updated` (a piece of
the owner's or the voice's words), `voice.usage.updated`,
`voice.delegation.updated` and `voice.approval.asked`.

## The owner's desktop (`desktop_v1`, plan 0.4.6 §8, level 1)

Rinari can open things and handle windows on the PC the Engine runs on. Three
tools, in the `desktop` namespace: `desktop.open {target, kind?:
auto|app|url|path, app?}` (an installed app by its name, a page or a link with
its default app, a file or a folder; `app` hands the page, file or folder to
that installed app instead), `desktop.media {action:
status|play|pause|play_pause|next|previous|volume_up|volume_down|mute, app?,
steps?}` and `desktop.windows {action:
list|focus|minimize|maximize|restore|close, window?}` (`window` is an id from
`list` or a piece of a title only one window has). Nothing here reads the
screen or moves the mouse.

- `desktop.open` returns `window: {title, app}`: the window that appeared or
  changed title once it settles (up to about 4 s), or `window: null` with a
  `note` to look before saying it opened. With `app`, a program that runs what
  it is handed (a shell, an interpreter, Windows Terminal, Explorer) is
  refused: that is `shell.exec`. A Store app with no program file says so.
- `desktop.media status` reads the system's media controls (Windows: the
  WinRT session manager through Windows PowerShell; Linux: `playerctl`):
  `sessions: [{app, title, artist?, status, current?}]` and `playing`.
  `play` and `pause` act on the current session, the playing one for
  `pause`, or the one `app` names, and leave it alone if it already is
  (`already: true`); the result is the session right after.
- In a chat's list of tools on demand the `desktop` line says that «my
  Chrome», «my Spotify», «on my PC» are these and not Rinari's own browser.

- They are given to a local turn only: not to a turn that runs elsewhere
  (environments) or came from a channel. Any chat finds them with
  `capability.search`; in Presencia's conversation they are loaded.
- `desktop.get` → `{desktop: {allowed, available, platform,
  confirm_irreversible}}`; `desktop.set {allowed?, confirm_irreversible?}`
  (one or both; neither → `INVALID_PARAMS`) → the same. `allowed` is the
  owner's switch «Permitir que Rinari use esta PC», on by default; off, no
  conversation gets the tools. `confirm_irreversible` (on by default) is
  whether what cannot be undone in the owner's apps asks (level 3 below).
  `available` is false where there is no desktop (a server without a
  display).
- `desktop.screen` → `{screen: {fullscreen: {x, y, width, height} | null}}`:
  the monitor an app fills right now (a game, a video, a slideshow), in
  physical pixels. The desktop app asks while Rinari's orb is on screen and
  hides it on that monitor. A maximized window keeps its frame and does not
  count. It is the host asking, so the owner's switch does not apply.
- Policy: `desktop.read` (list, media status), `desktop.act` (open, media, focus and size)
  and `desktop.close`. Read-only has none of them. Closing asks once per
  session in Proyecto, since the window may hold unsaved work. Opening a web
  page is also `network.outbound`; opening a file that runs (`.exe`, `.bat`,
  `.ps1`...) is judged as `shell.exec`.
- An app name that fits several apps returns `INVALID_ARGUMENT` with the
  candidates in `details.choices`. On Windows, `focus` may be refused by the
  system while the owner uses another app: the result says `done: false` with
  a note, never a false success.

## Looking at and using the owner's apps (`desktop_hands_v1`, level 3)

Seven more tools in the same `desktop` namespace, on demand everywhere (also
in Presencia), behind the same switch and nothing else: no grants per app or
window (idea-orbe.md §4.3-4.6). The skill `computer-use` has the method.

- `desktop.snapshot {window?, screen?, grid?, question?}` looks at the window in front
  (never Rinari's own), one named by id or by a piece of its title, or the
  whole screen. It returns the capture with every control outlined and
  numbered (`images`, the same capture as an artifact) and the list as text:
  `[12] button «Enviar»`, `[2] field «Para» = "ana@"`, `[3] field «Clave»
  (password: the owner types it)`, with state (on/off, expanded, selected,
  disabled). `grid: true` adds lettered cells (`C4`) for what has no control
  (a canvas, a game). Windows reads the controls through UI Automation
  (UIAutomationCore, in-process on its own thread) and captures with
  `PrintWindow`, so a window behind others or beyond the screens still works.
  Captures wider than 1600 px are scaled; `x,y` in the other tools are pixels
  of the capture and are mapped back. A model that cannot see gets the capture
  through the vision model (CU-6), which answers `question` (where something
  is: its number, cell or x,y).
- `desktop.click {ref | cell | x,y, button?, double?, via?, effect?}`,
  `desktop.type {text, ref?, replace?, submit?, via?, effect?}`,
  `desktop.key {keys, window?, times?, effect?}` (`ctrl+shift+s`, Spanish
  names too), `desktop.scroll {direction, amount?, ref | cell | x,y}`,
  `desktop.drag {from_*, to_*}` and `desktop.clipboard {action: read|write,
  text?}`. Refs come from the last look of the same chat.
- A control is used through UI Automation when it can be (invoke, toggle,
  select an item, expand, set a value, scroll): no mouse, no focus, nothing
  the owner notices. A list or tree item is selected, never invoked (that is
  a double click that opens it). Otherwise, or with `via: mouse|keyboard`,
  the real mouse and keyboard act (SendInput), after bringing the window to
  the front and checking that the point is not covered by another window.
- Never a password: typing into a password field (by ref, or the focused one)
  is `PERMISSION_DENIED`. Typing without a ref refuses Rinari's own window in
  front and stops if the focus moves.
- Shared hands (CU-2): one chat at a time uses the real mouse and keyboard
  (`CONFLICT`, `reason: busy`). If the owner touched them since her last real
  move, the next one does not start:
  - The pointer is not where she left it (the owner moved the mouse): it
    waits, outside the shared lock, until nobody has touched anything for 4 s
    (no wait if that already happened), then fails with `CONFLICT`,
    `reason: moved`, `retryable: true`: look again and redo the step. Stopping
    the turn ends the wait at once. While it waits, the tool sends one
    `tool.output.delta` with `stream: "status"`, a live line for the app's
    frame and orb (not output: it is dropped with the other chunks when the
    tool ends).
  - Input with the pointer in place (the keyboard, a click where it was), a
    hand still on the mouse after 20 s, or a fourth move in one turn:
    `CANCELLED` with `reason: paused`, and every real move in that turn stays
    paused. Control actions still work.
  - Failures carry `details.reason` and `presentation.data.reason`.
- Policy: `desktop.read` (look; the screen is outside content, like a page)
  and `desktop.act` (the rest), with no prompts in Proyecto or Acceso total;
  read-only has no hands. `effect: send|buy|publish|delete` marks an action
  that cannot be undone beyond this PC: while `confirm_irreversible` is on it
  is `desktop.commit` (target `effect|what it does`, «send|click «Enviar»
  (button) — OUTLOOK»), which asks in every profile, once per session at
  most.
- Results carry `presentation.data` (`did`, `via`, `control`, `window`...)
  so the app says what was done; the look's presentation is the marked image.
- Lab: `tests/lab` opens a real WinForms window; `RINARI_DESKTOP_LAB=1` runs
  the control-only checks with the window beyond the screens (no focus, no
  mouse), `RINARI_DESKTOP_LAB_INPUT=1` adds the real mouse, keyboard and
  clipboard (Windows CI).

## Projects with several folders (`project_folders_v1`)

A project has a primary folder (`canonical_root`, which still keys memory,
tasks, checkpoints and grants) and may own others (`project_folders`,
migration 0049; every existing project has its root as the primary). A folder
belongs to one project only.

- `project.folders.validate {paths, project_id?}` → `{folders: [{input,
  canonical_path, ok, error?: {code, message, project_id?, project_name?},
  trust_state, git_head}]}` with codes `NOT_FOUND`, `NOT_DIRECTORY`, `HOME`,
  `ENGINE_HOME`, `DUPLICATE`, `NESTED`, `IN_PROJECT`, `TOO_MANY` (16). Changes
  nothing: it backs the review step of the creation window.
- `project.create {name, description?, folders: [{path, trust}], rinari_profile_id?,
  open?=true}` → `{project, session|null, trust: [{path, state}]}`. All or
  nothing (`INVALID_PARAMS` with `details.folders`); the first folder is
  primary; `trust` grants each folder's trust after creation.
- `project.folder.add {project_id, path, trust?}`, `project.folder.remove
  {project_id, path}` (the primary is `CONFLICT`; a running turn in the project
  is `TURN_RUNNING`). `projectSummary.folders: [{path, primary, position,
  exists, git_head}]`.
- An extra folder is a working folder only when trusted: the sandbox can write
  there and the policy treats it as inside the project (writes, commands run
  there, delete targets). An untrusted one stays outside until trusted.
  The model gets the working folders in its environment (`project_folders`).
- Each trusted extra folder also brings its own configuration, under its own
  trust (an untrusted primary does not hide a trusted extra folder, nor the
  reverse):
  - its RINARI.md chain (from the folder down to the cwd when the cwd is inside
    it), labelled `folder <path>: ./RINARI.md` and prefixed with the folder it
    governs; `project.intelligence` lists those scopes with `folder`;
  - its `.rinari/hooks.json`: project hooks marked with `folder`, run only
    while that folder is trusted, and enabled/disabled together with project
    hooks of the same name (`rinari hooks list` shows the folder).
  MCP servers and plugins are not per folder: project-scoped MCP servers
  follow the primary folder's trust.
- Opening one of a project's folders opens that project; a CLI session started
  inside an extra folder binds to the project (its primary root, cwd kept).
  Checkpoints, LSP and the index stay on the primary folder.

## Environments (plan «Entornos», E1)

An environment is an Engine with its data folder: this computer, a server,
another PC. Conversations live in one; devices and chats are only windows.

- **Identity** (`environment_identity_v1`): the hello carries `environment`
  `{id, name, name_set, public_key, direct}`. `id` is the random identifier of
  `<home>/home-id` (`home_id` stays the digest of the folder's path, which two
  servers with the same path share). `name` is the machine's name until
  `environment.update {name}` sets one (`null` goes back; emits
  `environment.changed`). `direct` (`environment_direct_v1`) says whether the
  owner lets Presencia, living on a server, use this computer directly;
  `environment.update {direct}` turns it on or off (also emits
  `environment.changed`). `public_key` is `x25519:<base64url>`: the pair is
  created with the environment, the private half is a secret in the
  credential store (`environment/private-key`) and never leaves the Engine.
  `environment.get` returns it with the declared host.
- **Renewing** (`environment_renew_v1`): `environment.renew` gives the
  environment a new id and key pair and returns `{environment}` (also emits
  `environment.changed`). The name and the secrets stay: the old id goes to
  `<home>/home-id.previous` before the new one is published, and the OS
  credential store keeps reading what was saved under it. A host calls it
  when its Gateway reports the same id from two machines (a copied data
  folder); a folder copied without the OS store already gets a new key pair
  on its own (the file points at the private half with `key_ref`).
- **Host** (`host_declaration_v1`): `host.declare {kind: desktop | gateway |
  cli, name?, channels?, server?: {name, online, channels?}, browser?}` says
  what the program that started the Engine has at hand; the host declares it
  again when that changes. `host.get` returns the last declaration and
  `delivery {available, channels, reason?: no_server | server_offline |
  no_channels, server?}`, what `owner.deliver` can reach from here. The
  Engine uses it to say what it cannot do here and where it can: a voice note
  without the speech model on a server tells the owner to install it there,
  not in the app's Settings; the integrated browser exists only on a computer
  with the app.
- **Where a message came from** (`message_via_v1`): `session.turn.start`,
  `operation.start` and `session.turn.steer` take `via {window: desktop |
  mobile | web | telegram | whatsapp | discord, device?, label?}`, set by the
  host. It is kept in the message's `origin.via`, in `turn.started.via` and in
  `steer.applied.via`. The model hears it as a harness note right after the
  owner's message (`origin.source = "window"`, like the clock), only when the
  place differs from the owner's previous message in that conversation (a chat,
  the phone app, the web panel, another computer, or back to the app on this
  computer, which sends no `via`). The last place is kept in the session state,
  so compaction and turns that are not the owner's neither repeat nor reset it.
- **What the owner has in front of them** (plan 0.4.6 §11.1):
  `session.turn.start` and `session.turn.steer` take `context {session_id}`,
  the chat the owner has open when they write from its side panel or with
  `@Rinari`. A steer queued because the turn just ended keeps it too.
  - The model's copy of the message starts with one bracketed line, «[What
    the owner has in front of them, not their words: …]». It names that chat
    (title, id, project, whether it is working) and says «esto» means it.
  - In Presencia's conversation, with «Permitir que Rinari use esta PC» on,
    the same line names the window in front of the owner, or the last one
    they used besides Rinari's own: title and app, minimized windows skipped.
  - The chat shows only the owner's words. A context naming the conversation
    itself, or a chat that no longer exists, adds nothing. A `context` that is
    not `null` or `{session_id}` is `INVALID_PARAMS` before anything starts.
- **Voice notes both ways** (plan 0.4.6 §11.1):
  - An audio attachment with `voice: true` (the Gateway marks a message that is
    only voice) is heard when it arrives, in `session.turn.start`,
    `operation.start`, `session.queue.add` and `session.turn.steer`. The turn's
    own thread runs the dictation engine before the model is called, never the
    request thread. The model's copy gets what was said under the file; the chat
    keeps the owner's message. A note longer than 15 minutes, or one that cannot
    be heard here, goes as before (the model can call `audio.transcribe`).
  - `audio.speak {text}` (on demand) says a text in the voice chosen in Ajustes →
    Conversación and keeps it as an artifact of the conversation: ElevenLabs with
    the voice picked from the user's library, or OpenAI's Realtime API
    (`gpt-realtime-2.1-mini`) with the same built-in or designed voice (a
    GPT-Live-only voice, or a designed one the Realtime API refuses, falls back
    to `marin` and the result says so). With
    ffmpeg it is OGG/Opus, a voice note (`voice_note: true`); without it, a WAV.
    The policy treats it like creating an image.
  - Their voice can be their own (`voice_notes_v1`): the voice settings carry
    `notes {source, provider_id, voice, model}`. `source` is `conversation` (the
    default: the voice above), `openai` (an OpenAI connection of Providers and one
    of the Realtime voices, or a designed one) or `elevenlabs` (the ElevenLabs key
    saved in Conversación, a voice of the library and a model of the account;
    `voice.voices.list` also gives `models`, the account's text-to-speech models).
    `voice.notes.test {language?}` says a short sample with the settings as they
    are and returns `{mime, data, voice, note?}`; a setup it cannot use is refused
    with `details.reason` `voice_note_setup`, `voice_note_provider`, and so on.
  - `channel.send_attachment` takes `voice: true` to send an audio as a voice
    note. Channel turns are told they may answer a voice note with one.
- **The diary** (plan 0.4.6 §11.1): `rinari.diary {day?, until?, query?}` (on
  demand) gives what happened on a day, or on a span of up to 31 days: each chat
  with what was asked, by whom and how it ended, and what Presencia did on her
  own. A turn that stopped on its own ends `unfinished`, or `paused` on an
  approval nobody answered, with `why`; `stopped` is one somebody stopped.
  `query` finds a word across the last 31 days. It is built from the
  recorded turns of the owner's chats (Rinari Agency's are not told), with no
  model call. A past day is kept in `presence_diary`
  once read, and Presencia's first turn of a day keeps yesterday, so the entry
  outlives the chats it names.
- **Keeping windows in sync**: stored live events carry their `seq` in the
  session (`live_event_seq_v1`), so a window that missed some asks
  `session.events` from the last one it saw. `session.created {session}`
  announces every conversation, whoever created it (`session_created_v1`).
  `session.list` rows carry `running` and `waiting {approvals, questions}`, and
  the list pages with `cursor` / `next_cursor` and filters with
  `changed_since` (`session_list_status_v1`). `query` (up to 500 characters,
  `session_list_query_v1`) keeps the conversations whose title, project or folder has
  all of its words, in any order and whatever their accents and case, with the same
  filters and cursor. A folder counts by its own name, not by those above it, and one
  that the Engine made for a chat does not count; what the messages say is never
  searched.
- **Unread** (`session_read_v1`, E5): «no leído» lives in the Engine, so a
  result read in one window is read in all of them. Each conversation has
  `result_seq`, the `seq` of the event that ended its last turn with a result,
  and `read_seq`, how far the owner read. It is unread while `result_seq >
  read_seq`; both only rise.
  - A turn leaves a result when it fails, writes a final text or changes
    files, whoever started it (the owner, a goal, a routine). A turn that only
    compacted, or that stopped or was cancelled before writing, does not.
  - `session.read {items: [{session_id, seq}]}` (up to 500) moves `read_seq`
    forward to each `seq`, never past the conversation's last event. It
    returns each conversation's marks; one that no longer exists is skipped.
  - A message of the owner reads what its conversation had when it arrived,
    from any window or chat: `session.turn.start`, `session.turn.steer`,
    `session.turn.steer_now` and `operation.start` with `memory_origin`
    `interactive` or `owner_channel`. An automation's `operation.start` does
    not.
  - Every change emits one `session.unread.changed {items: [{session_id,
    read_seq, result_seq, unread}]}` for every window, watching that
    conversation or not. Session views (`session.list`, `session.get`,
    `session.created`) carry `read_seq`, `result_seq` and `unread`, and
    `changed_since` also returns a conversation read elsewhere. Each turn of
    `session.timeline` carries `terminal_seq`, the seq a window reads that
    result up to.
  - Updating to this version counts everything finished before as read
    (migration 0074).
- **Approvals** (`approval_list_v1`): they wait an hour, like questions, and
  `approval.requested` carries `requested_at` and `expires_at`.
  `approval.list {session_id?}` returns the ones waiting now with the same
  card. The first answer wins: an `approval.resolve` that arrives after the
  approval closed returns the decision that was taken (`deny` when it expired).
  With `approval_late_v1` it also says whether this answer was the one that
  counted (`applied`) and, when it was not, the `reason`: `answered` (already, in
  another window or device), `timeout`, `turn_cancelled`, `permission_changed`, or
  `engine_restarted`, for one that still waited when its Engine ended. An Engine
  that started since reads it from the conversation, so a button kept for days
  says what became of it; an id that never was is still `APPROVAL_NOT_FOUND`.
- **What an approval authorises** (`approval_operation_v1`): `approval.requested`
  and the cards of `approval.list` carry `operation`, read from the call that
  will run and never from what the model says of it, for a client to say it in
  its own words. The text fields stay as they were.
  - `action`: the `tool`, its `capability` and the `rule_id` that asks; `mode`
    (`read` or `send`) of a request; `declared_effect` of an action on this PC
    that cannot be undone, the one thing here the model declares.
  - `resource`: `kind` and `values`. `paths`; `command` with the `folder` it runs
    in; `host` with the `method`; `page` with its origin (scheme, host and port;
    empty when it has none or the browser cannot say which one for certain), the
    `element`, the `script` it would run and the `files` it would upload; `app`
    with the `control` it presses or writes in; `tool` of a connector; `service`;
    `unknown`.
  - `machine {id, name}`: the environment that runs the call, always.
  - `reaches`: the other machines a command connects to (`ssh host ...`, a copy
    to or from one), by the name it gives them (`?`: one that cannot be read).
    Absent when there is none. `ssh.run` has no `folder`.
  - `durations`: one for each answer offered, with how long it `lasts` (`once`,
    `conversation`, `project`, `tool_setting`), what it `covers` (the same as in
    `session.grants.list`: it is read from what the grant will be matched by) and
    whether the conversations opened from this one get it (`children`).
- **An approval nobody answered** (`approval_pause_v1`) is not a «no». A turn
  the owner's conversation waits for (their message, a goal, a conversation
  that goes on after a process it left running or a report it waited for)
  pauses on it:
  `approval.expired {approval_id, reason: "timeout", paused: true}`, then
  `turn.stopped {reason: "approval_expired", recoverable: true}`. Nothing else
  of that round runs, and the next message goes on from there: the model asks
  again. A goal pauses with that reason (`session.goal.resume` goes on), also
  when the turn that paused was the owner's own message, and a conversation
  another one opened is in state `waiting`. With a message of the
  owner still to read, the turn goes on and reads it. What runs with nobody
  waiting (a scheduled run, a team's work, an errand of another environment,
  Presencia on her own, a subagent) goes on without that step and says so: no
  `paused` there. The end of that turn (`turn.completed`, `turn.failed`,
  `turn.stopped`) carries `unanswered: ["<capability>: <target>", …]`: what
  nobody answered and is still so (a command with its folder, when the call
  names one). That includes what a subagent stopped at its own limit was asking
  (its approval closes with `reason: "turn_cancelled"`), and not the same step
  answered on another card, yes or no, what the owner's later permissions let
  through, nor what a subagent another agent cancelled was asking, unless that
  agent had been told that it waited for the owner (`agent.wait` and
  `agent.status` say so in `note`): giving up on it then leaves its step without
  an answer. The same command in another folder, a message to somebody else or
  another control of a page (`browser.mutate: browser.click #pay`) is another
  step.
  With nothing left it is an empty list, and a turn where no approval lapsed has
  no such field. A scheduled run with something in it ends `blocked`
  with the reason `nobody answered in time: <what it wanted>` (several,
  separated by `; `). A run whose turn fails says its error instead, and a
  cancelled one says neither.
- **Channels**: a binding may grant the chat's native tools
  (`channel_native_tools_v1`): `channel.info`, `channel.send` (buttons),
  `channel.edit`, `channel.react` and `channel.poll`, on demand: out of the
  fixed tool list, announced once in the conversation with their exact
  `tool.call`; read-only keeps only `channel.info` and
  `channel.delivery_get`. `operation.start` takes `command` like
  `session.turn.start` (`operation_command_v1`). With `when_busy: "queue"`
  (`operation_queue_v1`) an operation that comes while another turn runs in the
  conversation waits instead of failing with `TURN_RUNNING`: it answers
  `{state: "queued", turn_id, position}`, starts next with that turn id and its
  channel, and `operation.cancel` or `session.queue.clear` drop it with
  `turn.cancelled {turn_id, operation_id, queued: true}`. It is for a
  conversation several chats share, such as Presencia's. `session.turn.cancel`
  takes the `turn_id` it means (optional): when that one is over it answers
  `NO_ACTIVE_TURN` and stops nothing, instead of the next one of the queue.
  `channel.resolve` may answer
  `{accepted: true, delivery_id}` for a long send; the host then calls
  `channel.delivery.report {delivery_id, status: delivered | failed, reason?}`,
  and a failure leaves `channel.delivery.failed` in the conversation
  (`channel_delivery_report_v1`).
- **The owner's own chat** (`owner_delivery_v1`): `owner.deliver {channel?,
  text?, files?}` exists in every conversation (on demand; when the host can
  reach a chat, a runtime fact names it and the conversation announces its
  exact `tool.call`). It goes through the ChannelBroker with
  the binding `owner`, and the host picks the owner's private chat. When it
  cannot, the result says why: no server linked, the server is offline, no
  chat set up, or the asked chat is missing (with the ones there are).
- **Errands between environments** (`environment_errand_v1`, plan «Entornos»
  E6a): a conversation asks another of the owner's environments to do a step
  there. The Engines never talk to each other; the host of the one that asks
  routes it.
  - `host.declare` takes `environments: [{id, name, online}]`, the owner's
    other environments the host reaches (`id` is that environment's own id).
    With at least one, a turn may call `environment.errand {environment,
    instruction}` (on demand: a runtime fact lists them and the conversation
    announces its exact `tool.call`).
  - The Engine keeps the errand (`errands_out`) and asks its host with
    `channel.requested`, binding `environment`, tool `environment.errand`.
    The arguments are `{errand_id, environment: {id, name}, instruction,
    owner_message, from: {session_id, title?, environment?}, via?}`;
    `owner_message` is what the owner wrote in the turn that asked, set by
    the Engine (null when the owner did not write it). The host answers
    with `channel.resolve` as soon as it has started it there (`{ok: true,
    data: {session_id?}}`), or with an error that the model reads (offline,
    refused): the turn does not wait for the result.
  - In the environment asked, the host calls `environment.errand.start
    {errand_id, from: {environment: {id, name}, session_id, title?},
    instruction, owner_message?, reply?: {channel, chat?}, via?}`. It runs in
    the errand conversation of that asking conversation (one per asking
    conversation, `lineage_kind` `errand` with the source in `brief`, made
    again if it was closed or deleted). An errand that arrives while another
    works there waits in its queue. The same `errand_id` twice is one errand.
  - That turn has origin `{kind: environment, errand_id, environment,
    session_id, request, owner_message?, reply?}` and `memory_origin`
    `automation`. It counts as the owner for what it can do and takes the
    permissions of the conversation it runs in. What needs the owner's own
    words (a memory saved without asking, a skill authorized by a quote)
    reads `owner_message`, never the instruction. It cannot send an errand of
    its own, nor can a child it opens. `owner.deliver` from it carries
    `reply_to`, the chat the errand was asked from.
  - When that turn ends the Engine emits `environment.errand.finished
    {errand}` with `state` done, failed or interrupted and `report {text,
    summary, files, session_id, turn_id, terminal, error?}`. The host passes
    it to the Engine that asked with `environment.errand.report {errand_id,
    state, report}` (`recorded`; `already` after the first, `unknown` for an
    errand it does not have).
  - The report wakes the conversation that asked: it joins its running turn,
    or a new turn starts with origin `{kind: automation, source:
    errand_report, errands, reports, environments, errand_chain}` and the `via` of the turn
    that asked, so it answers in the same window or chat. Errands sent one
    after another from reports stop at 8 without a message from the owner; a
    message of the owner resets the count.
  - Open errands live in the Engine that asked. `environment.errand.list
    {direction?: out | in, open?: true}` and `environment.errand.get
    {errand_id}` let a host that restarts or reconnects ask how they ended,
    instead of making a report up. Errands that were queued or running when
    an Engine stopped are interrupted when it starts again.
  - Every change of an errand emits `environment.errand.updated {errand}` for
    every window. Errand views never show `owner_message` nor `via`.
- **Presencia uses a computer directly** (`environment_direct_v1`,
  idea-presencia §7.2, RC-17). With `direct` on in a computer, Presencia
  living on a server runs her own tools there as if she lived there.
  - `host.declare`'s `environments` take `direct: true` for the computers
    that allow it. Then Presencia's own conversation (never an errand's) may
    call `environment.use {environment, tool, arguments}` (on demand): a tool
    of the families fs, search, shell, process, git, documents, spreadsheets,
    pdf, image, browser and desktop. The runtime facts mark those computers
    `direct` and say how.
  - The host gets `channel.requested` (binding `environment`, tool
    `environment.use`) with `{run_id, environment {id, name}, tool,
    arguments, from {session_id, title?, environment?, permission_profile?},
    owner_message?, via?}`; `permission_profile` is the asking
    conversation's. The call waits for `channel.resolve` (10 minutes at most)
    with `{ok: true, data: {ok, observation, images?: [{mime, data}],
    external?, truncated?, error?: {code, message}}}`, or `{ok: false,
    error}` when it could not reach the computer. The result says where it
    ran; its images are kept in the conversation, and `external` marks the
    turn's guard for outside content as if the tool had run here. When the
    observation names `artifact://` files (a big output saved there), a
    `note` says they are read on that computer with `environment.use`.
  - In the computer, the host calls `environment.tool.run` with those fields
    (refused while `direct` is off there). It returns `{run {run_id,
    session_id}}` at once and runs the tool as a turn in that computer's
    conversation of the asking one (`lineage_kind` `errand`, `brief.direct`
    true), under that computer's policy with the asking conversation's
    `permission_profile` when it comes (a kept conversation follows it and
    emits `session.permission.changed`; without it, it keeps its own):
    approvals are asked there like any other. The turn's origin is `{kind:
    environment, direct {run_id, tool, arguments}, environment, session_id,
    request, owner_message?, via?}`; it has no model of its own (a summary or
    a title uses the conversation's model). A use that arrives while another
    runs waits for it. Its desktop starts from the conversation's last look
    (`desktop.snapshot`) for 5 minutes, so a click can follow the look of the
    use before it; the rest of the hands start again with each use.
  - When it ends the Engine emits `environment.tool.finished {run {run_id,
    session_id, turn_id, tool, ok, observation, images, truncated?, external,
    error?}}`: `observation` is what the model reads of that tool, and the
    images go as JPEG in base64 (4 at most).
  - When the asking turn stops waiting (it was stopped, or 10 minutes
    passed) the Engine emits `channel.cancelled {request_id, binding_id,
    session_id, turn_id, reason: cancelled | timeout}`; this holds for any
    channel call. The host then calls `environment.tool.cancel {run_id}` in
    the computer: a running use is stopped, one waiting behind another never
    starts (and its `environment.tool.finished` says so); `{cancelled:
    running | queued | null}`.
- **Continue a conversation in another environment** (`session_continue_v1`,
  plan «Entornos» E6b, D21, D22, R24, R29, R31). The Engines never talk to
  each other: the desktop app moves the package.
  - `session.export {session_id, check: true}` writes nothing and returns
    `check`:
    - `travels {messages, files, bytes, compacted, checklist, mode,
      permission_profile}` and `stays {grants, children, schedules}`;
    - `turn_running`, `blocked` (an Agency conversation, an errand
      conversation, or one with a memory privacy action, cannot go: why) and
      `presence`;
    - `package_bytes`, what the package weighs at most, so the app can say
      beforehand that a remote side would refuse the upload;
    - `goal {objective, state}` while one is working;
    - `project {root, name, remote, commit, branch, dirty}` for a project
      conversation (`dirty`: changes not committed, which do not travel);
    - `model {type, endpoint, account_hint, provider, model, label}`.
  - Without `check` it writes the package and adds `package {export_id, uri,
    path, size, sha256}`. The package is the artifact
    `artifact://<session>/exports/<export_id>.zip`, so a remote client fetches
    it like any file; a newer one replaces it, and any package nobody
    confirmed goes after a day. `TURN_RUNNING` while a turn runs, `CONFLICT`
    when `blocked`.
  - The package is a zip with `package.json` (format `rinari.session`, version
    2, with its `key`: the environment, the conversation and its last
    message), `messages.jsonl` and `files/<namespace>/<name>`. Messages keep their
    turns, origin, attachments and display text. Grants, children, scheduled tasks
    and events do not travel.
  - `session.import.check {project?, model?}` (the `project` and `model` of
    the check) creates nothing. It returns:
    - `project {found, same_commit, root, project_id, commit}`: a project here
      with the same remote `origin`, however it is written (R5), preferring
      one at the same commit, or null without one;
    - `model {kept, provider_id, model_id, provider, model}`: the same
      provider type, endpoint and account (`account_hint`, never empty) with
      that model. Otherwise `{kept: false, reason: no_model | no_account |
      not_here, provider, model}`, the active one it will use.
  - `session.import {path, discard?}` makes the conversation and returns
    `{session, created, model, project}`. With `discard: true` the file at
    `path` is the caller's copy and is removed once imported.
    - It gets new ids for the conversation, its messages and their turns, so
      going back to where it started collides with nothing, and a branch can
      start from any of its answers. The compacted summary covers
      the same messages by their new ids. The files are copied under it and
      every `artifact://` naming them is rewritten.
    - A project conversation lands in the project of the same remote, at the
      same commit or another (the check said which); its branch is kept only
      at the same commit. Without that repo here it is a chat.
    - The provider's own message state (`continuation`) is dropped when the
      model is not kept.
    - The same conversation in the same state again (its `key`, whichever
      export carried it) returns `created: false` with the same conversation
      (`session_imports`), unless the owner deleted it. So after a failure
      the app repeats the whole move and only the missing step happens. New
      messages make a new key: another conversation.
    - The new conversation has `continued_from {environment {id, name},
      session_id, export_id, at}`.
  - `session.continued {session_id, to {environment {id, name}, session_id}}`
    marks the one that stays with `continued_to`, pauses its goal
    (`goal_paused`) and drops its package.
  - Presencia moves the same way. After importing her conversation:
    - `presence.adopt {session_id, language?}` makes it Presencia there and
      turns the mode on. The Presencia that was there becomes an ordinary
      chat titled «Rinari (anterior)» / «Rinari (previous)», returned as
      `previous` (M2).
    - Only then `presence.release {language?}` lets her go here: her
      conversation becomes such a chat (`released`), the mode goes off and
      `presence.session_id` is forgotten.
    - Both return `presence`. A conversation that stopped being Presencia is
      listed, and can be closed, archived or deleted (R29).
- **Your library follows you** (`library_sync_v1`, plan «Entornos» E7b,
  section 15, D24 to D29, R5, R17, R31). The server's Engine is the hub: its
  copy is the canonical one and one counter gives every accepted change its
  revision, so no machine's clock decides an order. The Gateway leads each
  cycle, like the errands, and keeps nothing.
  - What travels (`library.status` lists the `kinds`):
    - `skill`: a skill of `~/.rinari/skills`, its whole folder. Its content
      goes as a file, never in a message (the line limit is 16 MiB); a skill
      over 20 MB does not travel and the library says so (`too_big`).
    - `skill_state`: a skill on or off, by name, apart from its folder; it
      covers the skills Rinari brings too. A project's skill (`.rinari/skills`
      of a repo) keeps its switch in its place: it does not go out, and where
      a name is a project's skill an arriving switch does not touch it.
    - A skill that arrives is applied whole or not at all: unpacked apart,
      checked against the announced fingerprint, then swapped in at once. A
      package entry that leaves the folder (absolute path, `..`, a drive, a
      link) is refused. The old folder steps aside first: if the process is
      cut between the two moves, the next read puts it back, so a cut is never
      taken for a deletion.
    - `memory` (places `general` and `profile`) and `memory_forget` (what was
      forgotten: it stays forgotten everywhere).
    - `project_memory`: by the repo's remote `origin` (host and path). It is
      kept by that key where the repo is not cloned (`project_root`
      `repo:<key>`) and taken by the project when it is added. Each record
      says where it was learned (`origin_environment_json`); the prompt shows
      «learned in X».
    - `soul` (the files of a custom soul), `active_soul`, `soul_intensity`,
      `instructions` (`~/.rinari/RINARI.md`) and `preference`
      (`permissions.profile`, `permissions.ask_new_destinations`,
      `skills.auto_learn`). One value each, with «not set» as a state of its
      own: a factory value never covers one somebody chose.
    - `profile`: its soul and the model of each agent as the provider (type,
      endpoint, account) and the model's real name. A model not here stays
      as it came (`model_from`) and the agent uses the active one.
    - `provider` (the definition and its models; a reference to an
      environment variable travels, a key never) and `mcp_remote` (a remote
      connector without its secrets). The same provider is matched by type,
      endpoint and account (R31); without an account it is its own id. An
      alias taken here gets the environment's name as a suffix.
    - Never: anything pointing at the machine itself (`localhost`,
      `127.0.0.0/8`, `::1`), local connectors, the Claude Subscription
      provider, memory of a chat, agent or team, skills of a project, secrets.
  - Changes are found by snapshot (D24): a fingerprint of each piece, the same
    on every system (relative paths with `/`, files in order, content only,
    without what a system or interpreter makes). What is applied is recorded
    with its fingerprint read back, so it never bounces. A store that could
    not be read is skipped in that pass: a failed read is not a deletion.
    Deletions travel and are never purged.
  - After a method that may write a piece (`WRITERS` in
    `engine_protocol/library.py`) or a turn, the Engine compares a cheap
    fingerprint (the size and date of every file, deep in each folder, and
    the count and last date of each table) and says `library.changed`. A test
    fails when the schema gains a method that may write in a library
    namespace without being in `WRITERS` or saying why it is not the
    library's.
  - One cycle for an environment `E` and the hub `H`:
    1. `E: library.outbox {hub {id, name}, hub_kinds?}` returns `{hub_id,
       first, seen {kind: revision}, kinds, changes, more, too_big,
       waiting}`. A change is `{kind, key, hash, deleted, base, value | size,
       label}`. With `hub_kinds` the kinds the hub does not know wait
       (`waiting`) instead of going.
    2. `E: library.pack {kind: "skill", key}` writes the skill as
       `artifact://library/packs/<id>.zip` and returns `{uri, path, size,
       hash}`; `library.pack.drop {uri}` removes it (any package older than an
       hour goes at the next pack).
    3. `H: library.accept {from {id, name}, first, changes}` reconciles the
       hub's own edits first and returns `{revision, results}`, one per change
       with its `status`:
       - `same`, `accepted` (with its `revision`);
       - `lost`: the hub keeps its own and sends it again (a delete of
         something the hub changed after, a forgotten memory, or on a first
         link a value the hub already had);
       - `conflict` with `copy`: a skill both changed. The hub's keeps the
         name; the one that arrived is kept as `<name>-<environment>`, off,
         with `rinari-conflict-of` and `rinari-conflict-from` in its metadata
         (D27);
       - `need_file`: send it again with `file`, the path of its package (a
         copy: it is removed once used);
       - `unknown_kind`: an older hub; the environment keeps it pending.
       On the first link the union rules hold (R17): skills and memory join,
       and for one value the first environment to link brings its own, after
       that the hub's wins.
    4. `E: library.acknowledge {hub, results}` records what the hub took.
    5. `H: library.changes {seen, for, kinds}` returns `{revision, changes,
       more}`: what the hub has after what `E` saw, kind by kind (a kind an
       updated Engine learns comes from the start), without what `E` sent
       itself. Each change carries its `revision`.
    6. `E: library.apply {hub, revision, changes, kinds, complete}` returns
       `{applied, need, failed, waiting, revision, seen, synced}`. `need`
       lists the skills whose package must come first (`H: library.pack`,
       then again with `file`). A piece with a change here still waiting to go
       out is left (`waiting`): the next cycle sends it and the hub settles
       it. A skill deleted elsewhere goes to `~/.rinari/skills/.trash` for 30
       days. `synced` is true once a whole cycle ended.
  - State is kept per hub (`library_scopes`, `library_items`, D26): what an
    environment receives from one hub is, for another, a change of its own. A
    hub with a new id is a first sync again; removing an environment deletes
    nothing of its library.
  - `library.peer.forget {environment {id}}` returns `{forgotten, peers}`: the
    Gateway calls it on the hub when the owner removes an environment, and its
    row goes. «First link» looks at the environments linked now, not at the
    history (R17): with none left, the next one to link is the first again. An
    environment that sends again counts as linked again. What it brought stays
    in the hub's library.
  - `library.changed {reason}` says the library may have changed: after a
    method that writes a piece, after a turn (a cheap check of sizes and dates,
    never contents) and after the hub took changes (`from`). The Gateway groups
    them and syncs every 15 minutes too, which picks up edits made by hand.
  - `library.synced {hub, sent, received}` tells the windows that a cycle
    with that hub recorded or wrote something, so «Tu biblioteca» reads again.
    It is not a change of this environment's own: the Gateway ignores it.
  - `library.view` is «Tu biblioteca»: `{version, environment, hub, hubs [{id,
    name, synced_at, pending}], items [{kind, key, label, pending, too_big?,
    size?, connected?, needs_secret?, conflict?}], trash [{id, name,
    deleted_at}], unreadable}`. `connected: false` on a provider and
    `needs_secret` on a connector say it still needs connecting here.
  - `library.conflict.resolve {name, keep: original | copy | both}` settles a
    copy; `library.trash.restore {id}` brings a skill back. Both travel as any
    change.
  - `instructions.global.get` returns `{content, path}` of
    `~/.rinari/RINARI.md` (`content` null without one);
    `instructions.global.set {content}` writes the whole file, or removes it
    with null or empty text.
- **Copy a key to another environment** (`secret_copy_v1`, plan «Entornos»
  E7c, D30). The library carries a provider or a connector without its key;
  instead of typing it again, the key travels sealed for that environment.
  - `secret.export {kind: provider | mcp_remote, key, to: {id, public_key}}` →
    `{envelope, fields}`. `key` is the provider's library key (R31) or the
    connector's name. The caller takes `public_key` from the destination's own
    hello, never from a window: the desktop app's main process does it, and
    neither the key nor the envelope reaches a window. A destination without
    a key is refused before anything is read (`NO_PUBLIC_KEY`).
  - Only what the owner typed is exported: a provider's API key, a remote
    connector's token, secret headers, secret URL and own OAuth client
    secret. Never an OAuth token, the environment's private key or a link's
    token (`NOT_COPYABLE` for a subscription sign-in); an `env://NAME`
    reference already travels (`NOTHING_TO_COPY`, saying which variable).
  - The envelope (`v`, `alg` x25519-hkdf-sha256-chacha20poly1305, `from`,
    `to`, `slot`, `epk`, `nonce`, `data`) authenticates its origin,
    destination and slot: `secret.import {envelope}` in another environment
    fails with `WRONG_ENVIRONMENT`, and a changed header with
    `SEAL_MISMATCH`. It returns `{kind, key, filled, from}`; the provider or
    connector must have arrived there first (`NOT_FOUND`). A connector's
    `env://` references stay as they are.
- **Sign in for another computer's Engine** (`oauth_relay_v1`, D31). When this
  Engine is on a server and the owner's browser on a PC, the app starts with
  `mcp.auth.start {name, open_browser: false}`, opens the address in the
  system browser, listens on the port of `redirect_uri` on its own computer
  and passes what comes back: `mcp.auth.callback {name, flow_id, query}` →
  `{name, status, text}` (the page for the browser). The state and the PKCE
  verifier are checked here exactly as for the local listener; a query for
  another flow or with another state is refused (400) and the sign-in keeps
  waiting. A busy port on the PC is said; the port is never changed.
- **Connectors that hold the owner's own content** (`mcp_content_trust_v1`):
  `mcp.content_trust.set {name, own_content}`; such a server's results do not
  raise the guard of external content. MCP views carry `own_content`.

## Personal memory: Undo and Forget (lote 0.4.6)

- `memory.forget {id, expected_revision, undo?}`: `undo: true` (additive,
  boolean, default false) is the «Deshacer» of the card that announced a save
  (`memory.remembered`): it forgets the record and puts back the records that
  save replaced. Without it, forgetting never brings anything back: the
  memory panel, the model's `memory.forget`, `rinari memory forget` and
  deleting an agent or a team forget the fact, and what it had replaced stays
  retired. Anything but a boolean is `INVALID_PARAMS`. See
  [harness.md §73.1](harness.md#731-learned-facts-memorypropose-learned_memory_v1).
