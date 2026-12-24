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
  `~/.agents/crow/`. An extension is enabled by the person who launches the
  agent (`--extension` / `--include-todo`), selecting an entry they declared
  in that user-level `config.yaml`. A checkout cannot enable an adapter by
  construction, without a trust system.
* **The Hermes bridge / Node sidecar.** Kata ships a native MCP server
  (`kata mcp serve`, stdio or HTTP). The adapter is a Python module that talks
  to it with `fastmcp.Client`. Nothing from `kata-plugin`'s Hermes plugin needs
  to run in Crow.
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

An **extension** is an importable Python module named in `config.yaml`:

```yaml
extensions:
  kata:
    module: crow_cli.ext.kata      # importable module path
    settings: { ... }              # the extension's own free-form dict
```

and enabled for a launch with `--extension <name>` on `crow-cli acp2`
(repeatable). `--include-todo` is the preset alias that enables the built-in
`kata` extension. Config only *declares* an extension (module + settings); the
launch flag *enables* it. Absent the flag nothing is imported, and default
startup needs neither Kata nor Node.

**Process scope.** Only the process launched with the flag loads the extension.
`task` and `rlm` children are spawned by `agent_argv()`
(`client2/subagent.py:292-347`) with no extension flag, so no child agent ever
fires the extension's session hooks; a task child's identity reaches the
adapter through the parent kernel's `task_bound` call, and an `rlm` fork is
invisible in the child process too. `session_fork` fires only for forks made by
a served client on the enabled process (`CrowAgentV2.fork_session`). A delegate
that should carry its own adapter is a separate opt-in, not the default.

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
| `session_resume(ref)` | `resume_session` (`agent.py:394`) after provision, before `driver_for` | `SessionRef(kind="resume")` | bookkeeping / re-association only |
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

No `pre_llm_call`-style per-request hook in v1. The issue needs context at
session open and after compaction, and both are events above. If a plan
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
`task_send` does the same from `task_check` and `attempt + 1`; it takes the
`plan_item_id` and `delegation_id` from the row's latest attempt, not from the
model.

`task_read` gains the attempt list (attempt, delegation, plan item, status,
reported/ack state) so the model can see a refused/accepted report without
opening sqlite.

## The Kata adapter (built-in, opt-in)

`crow_cli/ext/kata.py`, selected by `--include-todo`:

- Opens `kata mcp serve` with `fastmcp.Client` (stdio by default; `settings`
  may name an HTTP endpoint). The `--as` actor, workspace/project scope are
  settings from config, not model arguments.
- `todo` subtool: a small plan surface (show plan, create/edit/claim items)
  over the few Kata MCP calls it needs; uses `@subtool(tool="todo")` so the
  calls appear as ACP subtool rows under `execute`.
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

The adapter owns every mapping to Kata: project binding, teammate identity,
claims, retries, evidence checks, closing. Crow owns process, transcript,
mailbox, attempts and the outbox. Kata decides when an issue is done; a refused
close is shown, not swallowed.

## Out of scope / open questions

- Per-request (`pre_llm_call`) context injection: not in v1; open whether a
  plan refresh mid-session should ride the `todo` return text or a hook.
- `task_cancel` has no extension hook: cancel is synchronous and local
  (`_CANCEL_TIMEOUT = 15s`). The attempt row ends `cancelled` and is reported
  like any outcome.
- Whether `task_send` may accept an explicit `plan_item_id` to move a task to a
  different item; default is reuse-the-row's.
- `turn_ended` (activity/usage observation) is not in v1.
- `session_resume` returning fresh context has no defined placement yet (the
  persisted prompt args are the session's; rewriting them mid-life is a prompt
  change). Association only until a consumer needs more.

## Suggested PR slicing

1. `crow_cli/ext` types + `Outcome`, `SessionRef`, `AgentHooks`, `KernelHooks`;
   fake adapter in tests; agent-process seams (new/resume/fork/close/compacted);
   kernel `_meta` rail + `begin_cell` binding. No DB change.
2. `task_attempts` + delegation/attempt minting + `task_reserve/bound/release/
   check/report/reconcile` hooks in `task_tool.py`; `plan_item_id` argument;
   `task_read` attempt rows. Fake adapter end-to-end.
3. `crow_cli/ext/kata.py` + `--include-todo`, `fastmcp.Client`, `todo` subtool,
   generated CLI + app skill.
