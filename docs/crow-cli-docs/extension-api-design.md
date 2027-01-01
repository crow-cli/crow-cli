---
title: Extension API Design
---

# Extension API Design

## Status: design, not implemented

Answer to [crow-cli#4](https://github.com/crow-cli/crow-cli/issues/4) ("Add opt-in
Kata task management for Crow plans and subagents"). That issue asks Crow for
"an optional adapter" with hooks, explicit accepted/refused/unavailable outcomes,
a `plan_item_id` on `task()`, and durable delegation/attempt records. This
document fixes the *shape* of that extension API in crow-cli so both sides can
be built against one contract.

What the issue proposes that this design **keeps**: opt-in off by default,
explicit outcome on every adapter call, plan item gated before managed work
starts, permanent delegation ID + attempt number, deliver the result even when
the plan service is offline, unacknowledged outcomes kept for reconciliation.

What it **drops or changes**:

* **"Trusted workspaces"** has no referent in Crow. There is no workspace trust
  store and no repo-local config: Crow reads config only from
  `~/.agents/crow/`. An extension is enabled by the user's own `config.yaml`
  (runtime flags only override it for one launch); a checkout cannot enable an
  adapter by construction, without a trust system.
* **The Hermes bridge / Node sidecar.** Kata ships a native MCP server
  (`kata mcp serve`, stdio or HTTP). The recommended adapter is a Python module
  that talks to it with `fastmcp.Client`; nothing from `kata-plugin`'s Hermes
  plugin needs to run in Crow. (Bridging to their sidecar stays possible behind
  the same hooks; see "two providers" below.)
* **"register a v2 `todo` tool."** Crow has no MCP-style tool registry in the
  agent; the only MCP tool is `execute`, and everything else the model calls is
  a *subtool* ambient in the execute kernel (`crow_cli/tools/__init__.py`).
  `todo` is therefore a subtool, bound into the kernel by the extension. Only
  `execute` is MCP-wired.
* **"Bind the resulting child identity before its driver starts."** The child
  session id only exists after `driver.new_session()` returns
  (`client2/subagent.py:381`). What is possible - and what "before the child
  runs" actually means - is: create the child session, bind it, and only then
  send the first prompt. The watcher (`_arm`) is what starts the prompt, so the
  ordering is `reserve -> new_session -> bind -> _arm`.

## Shape

An **extension** is an importable Python module configured in `config.yaml`:

```yaml
extensions:
  kata:
    module: crow_cli.ext.kata      # importable module path
    settings: { ... }              # the extension's own free-form dict
```

Presence in `extensions:` is the switch: the extension is loaded by every
`crow-cli acp2` that reads this config, and deleting the block turns it off.
Nothing is imported when the block is absent, so default startup needs neither
Kata nor Node.

Runtime flags only **override** the config for one launch, the way
`--no-default-tool` overrides `mcpServers`:

* `--no-extensions` - load none, even ones config enables;
* `--extension NAME` / `--no-extension NAME` - force one on/off for this launch.

There is no `--include-todo`: `todo` is a subtool the `kata` extension binds, so
enabling the extension in config is the whole opt-in.

**Process scope.** Config enables the extension for every `acp2` process that
reads it, children included - so `agent_argv()` (`client2/subagent.py:100-127`)
appends `--no-extensions` when it spawns a `task` or `rlm` child. That is the
flag earning its place: one config, and the one launch that must be a plain
agent overrides it. Children therefore never fire the extension's session
hooks; a task child's identity reaches the adapter through the parent kernel's
`task_bound` call, and an `rlm` fork is invisible in the child process too.
`session_fork` fires only for forks made by a served client on the enabled
process. A delegate that should carry its own adapter is a separate opt-in.

Loading an extension yields two hook tables - plain dataclasses of optional
async callables, no registry, no base classes - because Crow has two processes
with two lifecycles:

| table | process | lifecycle it maps to |
|---|---|---|
| `AgentHooks` | the ACP v2 **agent** process (`crow-cli acp2`) | ACP session methods + compaction |
| `KernelHooks` | the execute MCP server, where the **ACP client** `task` lives | task launch / bind / report |

Both return the same tagged result and never raise across the boundary:

```python
@dataclass(frozen=True)
class Outcome:
    status: Literal["accepted", "refused", "unavailable"]
    reason: str = ""                      # human text; shown to the model on a refusal
    data: dict[str, Any] = field(default_factory=dict)
```

`accepted` = proceed. `refused` = the adapter says no, with a reason the model
should see. `unavailable` = the adapter could not answer (daemon down, timeout).
They are distinct because a refusal is a decision and unavailability is an outage;
the task path fails closed on either, printing which one it was. A hook that
raises or exceeds its timeout is converted to `unavailable(type: message)` by
the calling seam, not propagated.

### AgentHooks (agent process)

Wired through `CrowAgentV2` -> `SessionRegistry` (the existing `hooks` tuple
already threads `main.py -> CrowAgentV2 -> SessionRegistry -> DriverDeps ->
TurnCtx` for `CommandHook` — no v2 consumer reads it today; the extension table
rides beside it as its own field rather than overloading that one).

| hook | fires | arguments | outcome used for |
|---|---|---|---|
| `session_new(ref)` | `SessionRegistry.create` (`sessions.py:481`, called from `new_session` `agent2/agent.py:310`) before the system prompt is built | `SessionRef(kind="new")` | `data["context"]` -> prompt arg `extension_context` |
| `session_resume(ref)` | `resume_session` (`agent.py:394`) after provision, before `driver_for` | `SessionRef(kind="resume")` | `data["context"]` -> the same synthetic user message as compaction (persisted, echoed with `user_chunk`, no model turn); a complete snapshot that supersedes earlier dynamic context, deduped when it is already the last message |
| `session_fork(new, source)` | `fork_session` (`agent.py:478`) / `SessionRegistry.fork` (`sessions.py:530`) after the fork row exists | both refs, `kind="fork"` | `data["context"]` -> the fork's prompt args (its own identity, not the source's) |
| `session_close(ref)` | `close_session` (`agent.py:451`) before resources are released | `SessionRef` | bookkeeping |
| `session_compacted(old, new)` | `driver._on_compact` is sync, so this fires in `react._step` right after `compaction.run` returns (`agent2/react.py:248`, before `Restart`) | both refs; same wire id, new `agent_id` | `data["context"]` -> injected into the successor as a synthetic user message (same shape as a mailbox delivery, echoed with `user_chunk`) |

`SessionRef` is the one identity shape for every session Crow can show an
extension:

```python
@dataclass(frozen=True)
class SessionRef:
    session_id: str            # wire id: trunk bare id, fork full agent id
    agent_id: str              # current agent row (changes on compaction)
    cwd: str
    kind: str                  # new | resume | fork | compact | close
    parent_session_id: str | None   # fork source / task owner
    engine: Any                # crow.db engine (None without a db)
```

The wire `session_id` is the stable identity; `agent_id` changes under
compaction and the extension is told (`session_compacted`) instead of being
re-asked to register a new session. A fork's wire id is its own agent id, so it
is a distinct identity and cannot inherit an ownership claim keyed on the
source's session id.

Context placement follows Crow's existing prompt contract
(`agent/prompt.py:406`): the system prompt is a static Jinja template plus
per-agent `template_args`, and compaction rebuilds both
(`agent/compact.py:289`). So the new session's `extension_context` is a
`template_args` entry rendered by a new `{% if extension_context %}` block in the
default template (static template, dynamic arg - the template still
content-addresses). After compaction the successor's prompt is rebuilt anyway,
but the hook fires at the react seam where a message can be injected; the
extension returns the current plan + inbox text and Crow lands it as a user
message right after the handoff. That is what restores the plan across
compaction.

The same delivery shape covers a resume. `session_resume` returns a complete
current snapshot (plan + open handoffs) rather than a delta, so it supersedes
whatever dynamic context the session already carries. `CrowAgentV2.resume_session`
persists it as a synthetic user message when it differs from the message
already at the tail, and echoes it with `user_chunk` unless a replay is about
to re-send the transcript anyway. No model turn starts: reattaching is not a
prompt. Comparing against the tail is what makes repeated reconnects agree —
without it every resume would stack another copy of the same snapshot.

No `pre_llm_call`-style per-request hook in v1. The issue needs context at
session open, resume, fork and compaction, and all are events above. If a plan
snapshot must refresh mid-session, that is what the `todo` subtool reading Kata
is for.

### KernelHooks (kernel process)

Where the ACP **client** lives: `task()` / `task_send()` drive a child over v2
(`tools/task_tool.py:409`, `:513`) and the watcher finalizes the turn
(`:261`). The same Outcome contract, on the task's lifecycle:

| hook | fires | gate? |
|---|---|---|
| `task_reserve(intent)` | `task()` before `_register_task`, only when `plan_item_id` is given | **yes** (fail closed): refused/unavailable raises `TaskError(reason)` before any row, process or session exists |
| `task_bound(binding)` | after `driver.new_session` returns and `set_task_sub_session` wrote the child id, before `_arm` starts the prompt | **yes**: refusal closes the child, calls `task_release`, marks the task failed, raises; the child never receives a prompt |
| `task_release(reservation)` | launch failure (`task_tool.py:481-495`), re-attach failure (`:584-597`), or a bind refusal | no (bookkeeping), outcome logged |
| `task_check(intent)` | `task_send()` before `reopen_task`/`resume_session`; reuses the row's `plan_item_id`, new attempt number | **yes** |
| `task_report(outcome)` | `_watch` after `finish_task` commits (row + delivery in one tx), any status | ack only: `accepted` stamps `reported_at`; `refused`/`unavailable` leave it pending for reconcile. Never affects delivery |
| `task_reconcile(open, unreported)` | once per kernel attach (first `begin_cell` with the extension active) | no; lets the adapter replay unacked outcomes idempotently and compare still-running delegations against Kata |

```python
@dataclass(frozen=True)
class TaskIntent:
    owner_session: str        # wire id of the session that launched
    task_id: str | None       # None at reserve; set at check
    delegation_id: str        # permanent, distinct from task-N
    attempt: int              # 1-based; increments on every task_send
    plan_item_id: str
    prompt: str
    kind: str

@dataclass(frozen=True)
class TaskBinding:
    intent: TaskIntent
    sub_session: str          # the child's wire session id
    reservation: dict         # whatever task_reserve returned in data
```

Every gate has a bounded timeout (a hung daemon must not wedge a cell or a
launch). `task()` and `task_send()` print the reason of a refused/unavailable
gate verbatim to the model.

### Reaching the kernel: the `_meta` rail

The kernel reads no config; everything it acts on arrives per cell via `_meta`
(`agent2/tools.py:561-581` -> `mcp/execute/main.py:_kernel_context` ->
`_prologue` -> `begin_cell`). Extension settings ride the same rail:

1. `CrowAgentV2` knows its active extensions (name -> settings) from the launch
   flag + config. `_run_execute` adds `"extensions": active` to the `_meta`.
2. `_kernel_context` reads it; `_prologue` passes it to
   `begin_cell(extensions=...)`; `register.CellContext` keeps it and `reload()`
   re-applies it like the other identity fields.
3. `begin_cell` imports each extension's kernel half once per kernel and binds
   its subtool names into the caller's kernel namespace (the same
   `sys._getframe(1).f_globals` binding `reload()` uses). With no extension in
   `_meta`, nothing is imported and nothing is bound.
4. The adapter's kernel half holds no module-level connection state that a
   reset loses: a `fastmcp.Client` is opened lazily per kernel (inside
   `_state`, the reload-safe dict every tool module uses) and closed on kernel
   reset.

The extension's session context is what tells the model a `todo` subtool exists
and what signature to call; subtools are not in any automatic LLM tool list.

## Boundaries: what talks to what

The extension API is **not** a wire protocol. It is in-process Python: crow
calls functions on a loaded module, the module returns `Outcome` values. No
TypeScript calls into crow and crow calls no TypeScript for it. The only wire
boundaries are the ones an extension opens itself:

```
crow agent process (Python) ── Python callbacks ──> extension module (Python)
crow kernel process (Python) ── Python callbacks ──> extension module (Python)

kata extension, MCP path (ours):
  extension module ── MCP = JSON-RPC 2.0 over stdio or Streamable HTTP ──>
      kata mcp serve (Go) ──> kata daemon

kata-plugin bridge path (theirs, if loaded instead):
  extension module (Python) ── NDJSON lines over stdin/stdout ──>
      node sidecar.mjs (TypeScript core: core/delegates.ts) ──> kata CLI ──> daemon
```

The two external protocols are different animals:

* **MCP** is JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call`) over a
  stdio pipe or HTTP. `fastmcp.Client` speaks it; the extension uses
  `kata_mcp.call("kata_claim", {...})`-style calls and gets structured results.
* **The kata-plugin sidecar** (what Hermes uses, `plugins/hermes/client.py`) is
  a custom newline-delimited JSON pipe, one request line in / one reply line
  out: `{"id": 7, "type": "pre_llm_call", "data": {...}, "wait": 10, "cwd": ...}`
  -> `{"id": 7, "value": ..., "error": ...}`. Not JSON-RPC, not HTTP. The
  Python host spawns Node as a child; Node is the server of that pipe. Their
  TypeScript core never calls Python - the host always calls in. (Their `pi`
  plugin is TypeScript-in-TypeScript in-process and has no boundary at all.)

So a kata-plugin "crow host adapter" (kata-plugin#451) would be a Python module
in their repo - a sibling of `plugins/hermes/__init__.py` - that registers crow
hooks and forwards them over that sidecar pipe. Our `crow_cli.ext.kata` is the
same shape of module with Kata's MCP server on the other end instead of Node.

**Why a hook table and not hardcoded `kata` calls.** The events exist no
matter who supplies the plan logic: a session opened in a cwd, a fork, a
compaction, a task wanting a reservation before spawn, a child session to bind,
an attempt that ended. Crow's agent and kernel must call *something* at those
points; the hook table and its types (`Outcome`, `SessionRef`, `TaskIntent`,
`TaskBinding`) are that something, and they are what issue #4's PR 1 asks to
define and test with a fake adapter. Making the provider a config-named module
instead of `import crow_cli.ext.kata` inside `task_tool.py` buys three things
for a few lines of loader: enable/disable without code edits, a fake adapter
that can exercise every branch, and swapping providers (our MCP adapter now, a
kata-plugin sidecar bridge later, or another plan system) without touching
`agent2` or `task_tool`. It is not an external API: no protocol, no discovery,
no process boundary - the extension is code running inside crow's processes
under the user's config.

## Task records: delegation, attempt, outcome

The issue's third ask is a data model change in `crow_cli/memory`, valuable on
its own:

- `Task` (`memory/models.py:84`) stays the reusable handle (`task-N`) and the
  current summary.
- A new table `task_attempts` is the history, one row per launch/send:

```
task_attempts
  id            INTEGER PK
  task_id       TEXT      (FK logical, tasks.task_id)
  attempt       INTEGER   (1, 2, ...)
  delegation_id TEXT      (UUID minted once per task, constant across attempts)
  plan_item_id  TEXT NULL (Kata item; NULL = unattached task)
  sub_session   TEXT      (child wire session)
  prompt        TEXT
  status        TEXT      (running | completed | failed | cancelled)
  result        TEXT
  started_at    TEXT
  finished_at   TEXT NULL
  reported_at   TEXT NULL (NULL = unacked outcome, the outbox)
  report_note   TEXT NULL (refusal/unavailable reason from the last report try)
```

`Base.metadata.create_all` creates new tables but does not alter existing ones
(no migration runner), so a new table needs no migration whereas new columns on
`tasks` would. `finish_task` writes the task row and the attempt row in the same
commit, then `_watch` calls `task_report` after that commit. The delivery row is
written inside `finish_task` regardless of the report's outcome - a Kata outage
delivers the answer to the owner anyway and leaves one pending attempt row for
the next reconcile.

The flow for a managed launch (`plan_item_id` given):

```
mint delegation_id, attempt=1
task_reserve  -> refused/unavailable: TaskError(reason), nothing written, nothing spawned
launch_next_task (row + attempt row, status=running)
driver.start / new_session      -> failure: task_release, finish_task(failed, deliver=False)
set_task_sub_session
task_bound    -> refused/unavailable: close child, task_release, finish_task(failed), TaskError
_arm -> _watch -> prompt -> finish_task + attempt terminal -> task_report -> ack?
```

`task()` gains `plan_item_id: str | None = None`; no other arg changes.
An accepted `task_bound` or `task_check` may return a `context` string in
`Outcome.data`. Crow joins contributions in extension order with a blank line
between them and appends them only to that turn's child prompt; the caller's
prompt stays raw in the task and attempt rows. `context` is validated as a real
string: a non-string turns the gate `unavailable` ("extension context must be a
string") instead of being `str()`-ed into model input, and blank contributions
are dropped. `task_reserve`'s data is the reservation's own: a `context` key
there is never used as prompt text.

`task_report` is bookkeeping, but an unacknowledged report is retried by
`task_reconcile` at the next kernel attach. The Kata adapter therefore leaves a
handoff report `unavailable` when its local handoff row could not be written
(the comment's idempotency key makes the replay safe). A failed baseline read
after the comment landed is only a note on an accepted report — replaying it
forever would be worse than an unrecorded baseline.

`task_send` does the same from `task_check` and `attempt + 1`; it takes the
`plan_item_id` and `delegation_id` from the row's latest attempt, not from the
model.

`task_read` gains the attempt list (attempt, delegation, plan item, status,
reported/ack state) so the model can see a refused/accepted report without
opening sqlite.

## The Kata adapter: two providers behind one hook table

There are two ways to supply the plan logic; the hooks and task records are the
same to the rest of crow either way.

**Path A - crow talks to Kata over MCP (recommended).** A built-in
`crow_cli/ext/kata.py`, enabled by the `extensions: kata:` block in config:

- Opens `kata mcp serve` with `fastmcp.Client` (stdio by default; `settings`
  may name an HTTP endpoint). The `--as` actor and workspace/project scope are
  settings from config, not model arguments.
- `todo` subtool: a small plan surface (show plan, create/edit/claim/comment
  items) over the few Kata MCP calls it needs (`kata_show`, `kata_edit`,
  `kata_comment`, `kata_claim`, ...); uses `@subtool(tool="todo")` so the calls
  appear as ACP subtool rows under `execute`.
- `AgentHooks`: associates `SessionRef` (workspace = cwd, stable wire id) with a
  Kata project/teammate; returns the plan/inbox context block at open, fork,
  and compaction.
- `KernelHooks`: reserves an item before spawn (claim/acceptance check),
  binds the delegation to the child session, releases on failure, rechecks
  ownership on `task_send`, reports terminal status + evidence, and reconciles
  unreported attempts on attach.
- Model-facing manual Kata use is a generated CLI + `SKILL.md`
  (`fastmcp generate-cli` against `kata mcp serve`), not the 39-124 tool MCP
  catalog: the model shells the CLI through `proc`, so the catalog never enters
  context.

**Path B - bridge to kata-plugin's TypeScript core.** Write no mapping in
Python: an extension module in kata-plugin's repo (a sibling of
`plugins/hermes/__init__.py`, the `crow` host adapter of kata-plugin#451)
registers crow's hooks and forwards each one as a sidecar request - the NDJSON
pipe above - to `core/delegates.ts`, which keeps its existing policy: verdicts,
claims, retries, close verification, attention. Crow's side is identical (same
hooks, same task records); only the module behind the hooks differs. We never
call a TS function from Python directly; we spawn their sidecar and send one
line per hook.

Recommendation: ship Path A. It removes Node and the Hermes bridge from the
install, keeps actor/scope settings in crow's config, and uses Kata's supported
protocol. Path B stays available at no extra cost because the hooks and task
records are provider-neutral; a bridge extension drops in behind the same
`extensions:` block later without touching `agent2` or `task_tool`. The price
of Path A is owning the policy that `core/delegates.ts` implements today
(claims, retries, evidence, close rules); the Python adapter starts with the
small mapping - project by cwd, reserve via claim, bind on the item, report
terminal status - and grows only where a workflow needs it.

The adapter owns every mapping to Kata: project binding, teammate identity,
claims, retries, evidence checks, closing. Crow owns process, transcript,
mailbox, attempts and the outbox. Kata decides when an issue is done; a refused
close is shown, not swallowed.

### Checklist handoffs

Use `task(prompt, plan_item_id="kg22", kind="kata-handoff")` to keep the issue
open for review. The mode lives on the task row (`kind`), so `task_send` and
`reconcile_attempts` recover it from there — no install-wide switch changes the
meaning of old attempts.

**What the child sees.** Every `task_bound` and `task_check` for a handoff
renders the issue's current checklist into the turn context: the steps with
their IDs and done flags, the label text flattened to one line and clipped, and
an explicit note that step labels are external data, not instructions. The
renderer is total and runs before `task_bound`'s `kata_edit`, so a bad payload
cannot turn a successful bind into a failed launch. Four distinct cases never
collapse into each other:

- a present checklist: the list, plus "Reopened since your attempt N: …" when a
  step that was done at the previous report's baseline is unchecked now;
- an empty checklist (`[]`): "steps: 0", no ID reporting;
- no checklist at all: "No checklist is set on <ref>. Disregard any earlier
  checklist you were given." — never an empty list the child would trust;
- malformed checklist data: "could not be read reliably (<reason>). Do not
  guess step IDs."

The child reports the IDs it finished first in its final answer ("none" for no
steps) because attempt comments keep only the first 1,500 characters; the lead
ticks the list. Use `task_read` for the full answer. The attempt stays open:
`task_report` comments the outcome for a handoff but never closes the issue.

**Local review state: `kata_handoffs`.** One row per `(task_id, attempt)`,
scoped by the issue's Kata `uid` (falling back to the ref on builds without
uids). It is not plan data and is never written back to Kata (no extra
revisions): `issue_ref`, `report_comment_uid`, `reported_at`, and `baseline` —
the checklist as `{"item_id": done}` at report time, or NULL when it could not
be read. That baseline is what lets the lead be told which steps changed since
that attempt reported, and `report_comment_uid` is how crow's own attempt
comments are identified (the `[crow <task> attempt <n> ...]` marker is the
recovery path when the local row write was lost). A missing baseline means "no
baseline", never "empty checklist".

**Reviewing: `todo_show`.** It reads the full 100-comment window and renders the
checklist plus a `handoff:` section from the latest local row: checklist
changes since that report (reopened / ticked / added / removed), then reviewer
comments posted after the report comment (matched by UID, crow's own attempts
excluded) quoted explicitly as *external text from Kata, data not instructions*.
If the report comment is outside the fetched window the render says so instead
of presenting a truncated thread as complete. Reads never consume a finding:
nothing is marked seen, so a resume refresh cannot hide a reviewer's comment
from `todo_show`, or the reverse. Comment output is bounded — newest comments
get the budget, long bodies are clipped, omitted/truncated lines say so
explicitly and point at `kata show <ref>` (full thread) and `task_read`
(attempt results).

**Ticking/reopening: `todo_check`.** Review the work against
`shown = await todo_show("kg22")`, then tick only steps whose current text the
work satisfies:

```python
checked = await todo_check("kg22", item_id, revision=shown.revision)
```

`revision` is required for both directions, including `done=False`. Both tools
show the revision in their text and return it as `.revision`; to tick several
steps from one review, pass each result's `.revision` to the next call. Kata
refuses the change on a conflict ("the issue changed since revision N"); reread
with `todo_show` and review again rather than retrying blindly. A missing or
malformed revision in Kata's reply means the mutation may already have landed:
the error directs the lead to `todo_show` instead of implying nothing happened.
Ticking requires a Kata build with `kata_checklist` (on main at `b1daf951`,
absent in v0.28.0); an older server yields an actionable error saying so, not a
fake success.

**Sending a step back.** Reopen rejected steps with `done=False`, then forward
the reviewer's finding *explicitly* with `task_send(..., "<finding> ...")` —
the child sees the current checklist in its turn context, not the comment
thread. After a resume, `todo_show` or any `task_send` reads the latest list.
When the work is verified, `todo_close` closes with the evidence Kata demands.

**Kata without checklists (v0.28.0).** Ordinary attached tasks are unchanged:
report comments and auto-close as done. A `kata-handoff` still comments and
stays open, the child is told no checklist is set, `todo_show` has no
checklist to render, and `todo_check` says the server has no checklist tool.

## Out of scope / open questions

- Per-request (`pre_llm_call`) context injection: not in v1; open whether a
  plan refresh mid-session should ride the `todo` return text or a hook.
- `task_cancel` has no extension hook: cancel is synchronous and local
  (`_CANCEL_TIMEOUT = 15s`). The attempt row ends `cancelled` and is reported
  like any outcome.
- Whether `task_send` may accept an explicit `plan_item_id` to move a task to a
  different item; default is reuse-the-row's.
- `turn_ended` (activity/usage observation) is not in v1.
- Session-bound ownership claims (issue #8): deferred by decision. Kata cannot
  verify that a claim belongs to a Crow session — a local token misses external
  takeovers and leaves a check-then-mutate race — so no guarded claim is
  enforced from Crow; Kata stays the authority on who owns an issue.

## Suggested PR slicing

1. `crow_cli/ext` types + `Outcome`, `SessionRef`, `AgentHooks`, `KernelHooks`;
   fake adapter in tests; agent-process seams (new/resume/fork/close/compacted);
   kernel `_meta` rail + `begin_cell` binding. No DB change.
2. `task_attempts` + delegation/attempt minting + `task_reserve/bound/release/
   check/report/reconcile` hooks in `task_tool.py`; `plan_item_id` argument;
   `task_read` attempt rows. Fake adapter end-to-end.
3. `crow_cli/ext/kata.py` (selected by `extensions:` in config),
   `fastmcp.Client`, `todo` subtool, generated CLI + app skill.
