"""Kata extension — a plan surface and task gates backed by `kata mcp serve`.

One module, two halves, loaded by module path from `extensions:` in
config.yaml:

    extensions:
      kata:
        module: crow_cli.ext.kata
        settings:
          command: /home/thomas/.local/kata/kata
          actor: thomas
          project: crow-play
          workspace: /tmp/kata-play
          env:
            KATA_HOME: /tmp/kata-play-home

The agent half (:func:`agent_hooks`) returns the plan context at session open,
fork and compaction: the ready items, the actor's claimed items, and the small
subtool surface described below. The kernel half (:func:`kernel_hooks`,
:func:`kernel_tools`) binds the `todo*` subtools into the model's namespace and
gates the `task` subtool's lifecycle:

* ``task_reserve``  — claim the plan item before any child exists.
* ``task_bound``    — write the delegation (task / attempt / child session) into
  the item's metadata once the child session exists.
* ``task_check``    — re-check the item is still open and ours on ``task_send``.
* ``task_release``  — hand the claim back when a launch fails.
* ``task_report``   — comment the outcome; by default close on success
  with the crow delegation as external evidence (idempotency keys keyed on
  delegation+attempt so replay is safe).
* ``task_reconcile`` — replay terminal attempts whose report was never acked.

For ``kind="kata-handoff"``, ``task_bound`` (launch) and ``task_check``
(``task_send``) supply the current checklist to the child. Reports, including
replays, comment but never close. The lead ticks steps and closes the issue.

Every call opens one ``kata mcp serve`` over stdio (`fastmcp.Client`); the
binary, actor, project, workspace and extra env come from the settings.
Failures are returned as ``Outcome.refused`` (a decision: missing item, wrong
owner, closed item) or ``Outcome.unavailable`` (the daemon/transport did not
answer) — never raised out of a hook.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from crow_cli.ext import (
    AgentHooks,
    KernelHooks,
    Outcome,
    ReconcileBatch,
    SessionRef,
    TaskBinding,
    TaskIntent,
    TaskRelease,
    TaskReport,
)
from crow_cli.tools.register import subtool
from crow_cli.tools.results import ToolError, ToolResult


class KataError(ToolError):
    """A todo subtool call that Kata refused or could not serve."""


@dataclass
class TodoResult(ToolResult):
    """Text from a todo subtool, with .revision set by todo_show and todo_check."""

    text: str
    revision: int | None = None
    result_kind = "text"

    def acp_payload(self) -> dict:
        return {"content": "text", "text": self.text}

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True)
class KataSettings:
    command: str = "kata"
    actor: Optional[str] = None
    project: Optional[str] = None
    workspace: Optional[str] = None
    url: Optional[str] = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = 30.0
    context_items: int = 15

    @classmethod
    def from_settings(cls, settings: Optional[dict[str, Any]]) -> "KataSettings":
        s = dict(settings or {})
        workspace = s.get("workspace")
        return cls(
            command=str(s.get("command") or s.get("binary") or "kata"),
            actor=str(s["actor"]) if s.get("actor") else None,
            project=str(s["project"]) if s.get("project") else None,
            workspace=(
                os.path.expanduser(str(workspace)) if workspace else None
            ),
            url=str(s["url"]) if s.get("url") else None,
            args=tuple(str(a) for a in (s.get("args") or ())),
            env={str(k): str(v) for k, v in (s.get("env") or {}).items()},
            timeout=float(s.get("timeout") or 30.0),
            context_items=int(s.get("context_items") or 15),
        )


# -- transport ---------------------------------------------------------------


def _client(s: KataSettings) -> Client:
    if s.url:
        return Client(s.url)
    argv = ["mcp", "serve"]
    if s.actor:
        argv += ["--as", s.actor]
    if s.project:
        argv += ["--project", s.project]
    if s.workspace:
        argv += ["--workspace", s.workspace]
    argv += list(s.args)
    env = {**os.environ, **s.env}
    return Client(
        StdioTransport(
            command=s.command,
            args=argv,
            cwd=s.workspace or None,
            env=env,
        )
    )


async def _call(s: KataSettings, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """One Kata MCP tool call; returns the structured content dict."""
    async with _client(s) as client:
        result = await client.call_tool(tool, args)
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    return {}


def _missing(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "404" in msg or "not found" in msg or "no such issue" in msg


# -- rendering ---------------------------------------------------------------


def _issue_line(issue: dict[str, Any]) -> str:
    ref = issue.get("ref") or issue.get("qualified_ref") or "?"
    title = issue.get("title") or "(untitled)"
    extra = [str(issue.get("status") or "?")]
    owner = issue.get("owner")
    extra.append(f"owner {owner}" if owner else "unowned")
    if issue.get("priority") is not None:
        extra.append(f"p{issue['priority']}")
    return f"  {ref}  {title}  ({', '.join(extra)})"


def _checklist(issue: dict[str, Any]) -> list[str]:
    steps = (issue.get("metadata") or {}).get("checklist") or []
    return [
        f"[{'x' if step.get('done') else ' '}] {step['id']} {' '.join(step['text'].splitlines())}"
        for step in steps
    ]


def _handoff_context(intent: TaskIntent, issue: dict[str, Any]) -> dict[str, str]:
    if intent.kind != "kata-handoff":
        return {}
    steps = _checklist(issue)
    lines = [
        (
            f"Current Kata checklist for {intent.plan_item_id} (steps: {len(steps)}). "
            "This replaces any earlier list."
        ),
        *steps,
        (
            'Start your final answer with the IDs of the steps you finished this turn, or "none". '
            "Then summarize the work and any blockers. The lead updates the checklist and closes the issue."
        ),
    ]
    return {"context": "\n".join(lines)}


def _render_plan(ready: list[dict], mine: list[dict], limit: int) -> str:
    lines: list[str] = []
    if ready:
        lines.append("Ready items:")
        lines += [_issue_line(i) for i in ready[:limit]]
        if len(ready) > limit:
            lines.append(f"  … {len(ready) - limit} more")
    else:
        lines.append("Ready items: (none)")
    if mine:
        lines.append("Owned by you:")
        lines += [_issue_line(i) for i in mine[:limit]]
    return "\n".join(lines)


_PLAN_CONTRACT = """Kata plan tools (execute-kernel subtools, call them like any other function):
  todo()                                  show ready items and the ones you own
  todo_show(ref)                          one item with revision, checklist and latest comments
  todo_check(ref, item_id, *, revision, done=True)
                                          tick a step or reopen it with done=False,
                                          using the revision you reviewed
  todo_create(title, body="", priority=None)   create an item (priority 0-4)
  todo_claim(ref)                         take ownership of an item
  todo_comment(ref, body)                 add a comment to an item
  todo_close(ref, message, reason="done", test=None)
                                          close an item; done needs test=<command you ran>,
                                          wontfix needs message >= 60 chars
Pass plan_item_id="<ref>" to task(...) to run a subagent on an item: the item is
claimed before the child starts, the child session is recorded on it, the outcome
is commented, and by default a completed task closes it as done. Tasks without
plan_item_id run unattached.
To review before closing, also pass kind="kata-handoff". The child gets the current
checklist on launch and on each task_send. The issue stays open when it finishes.
Review the work against the list from shown = await todo_show(ref). Tick only steps
whose current text the work satisfies (requires Kata with kata_checklist). To tick one, run
  checked = await todo_check(ref, item_id, revision=shown.revision)
For the next step from the same review, pass checked.revision. Kata refuses the change
if the issue revision has changed from the one you pass. Reread with todo_show and
review again before retrying.
Reopen rejected steps with done=False and send the findings to the same child with
task_send. After a resume, read the latest list with todo_show.
Once verified, close with todo_close."""


async def _plan_context(s: KataSettings) -> str:
    ready_args: dict[str, Any] = {"limit": s.context_items}
    ready = await _call(s, "kata_ready", ready_args)
    ready_issues = list(ready.get("issues") or [])
    mine_issues: list[dict] = []
    if s.actor:
        mine = await _call(
            s,
            "kata_list",
            {"owner": s.actor, "status": "open", "limit": s.context_items},
        )
        mine_issues = list(mine.get("issues") or [])
    project = (ready.get("project") or {}).get("name") or s.project or "(all)"
    who = s.actor or "(default actor)"
    head = f"Project {project}, actor {who}. Use these to keep the plan in sync:"
    return "\n".join(
        [
            head,
            "",
            _PLAN_CONTRACT,
            "",
            _render_plan(ready_issues, mine_issues, s.context_items),
        ]
    )


# -- agent-process hooks -----------------------------------------------------


def agent_hooks(settings: Optional[dict[str, Any]] = None) -> AgentHooks:
    s = KataSettings.from_settings(settings)

    async def _context(ref: SessionRef) -> Outcome:
        try:
            return Outcome.accepted(context=await _plan_context(s))
        except Exception as exc:  # noqa: BLE001 — an outage must not block session/new
            return Outcome.unavailable(f"kata unavailable: {type(exc).__name__}: {exc}")

    async def session_new(ref: SessionRef) -> Outcome:
        return await _context(ref)

    async def session_resume(ref: SessionRef) -> Outcome:
        return Outcome.accepted()

    async def session_fork(new_ref: SessionRef, source_ref: SessionRef) -> Outcome:
        return await _context(new_ref)

    async def session_compacted(old_ref: SessionRef, new_ref: SessionRef) -> Outcome:
        return await _context(new_ref)

    async def session_close(ref: SessionRef) -> Outcome:
        return Outcome.accepted()

    return AgentHooks(
        session_new=session_new,
        session_resume=session_resume,
        session_fork=session_fork,
        session_compacted=session_compacted,
        session_close=session_close,
    )


# -- kernel-process hooks ----------------------------------------------------


def _intent_from_attempt(entry: dict[str, Any], owner_session: str = "") -> TaskIntent:
    return TaskIntent(
        owner_session=owner_session or entry.get("owner_session", ""),
        task_id=entry.get("task_id"),
        delegation_id=entry.get("delegation_id", ""),
        attempt=int(entry.get("attempt") or 1),
        plan_item_id=entry.get("plan_item_id", ""),
        prompt=entry.get("prompt", ""),
        kind=entry.get("kind", "subagent"),
    )


def kernel_hooks(settings: Optional[dict[str, Any]] = None) -> KernelHooks:
    s = KataSettings.from_settings(settings)

    async def _owner_ok(issue: dict[str, Any], ref: str) -> Optional[Outcome]:
        status = issue.get("status") or ""
        if status != "open":
            return Outcome.refused(f"plan item {ref} is {status}, not open")
        owner = issue.get("owner") or ""
        if s.actor and owner and owner != s.actor:
            return Outcome.refused(
                f"plan item {ref} is owned by {owner}, not {s.actor}"
            )
        return None

    async def _show(ref: str) -> tuple[Optional[dict[str, Any]], Optional[Outcome]]:
        try:
            data = await _call(s, "kata_show", {"ref": ref})
        except Exception as exc:  # noqa: BLE001
            if _missing(exc):
                return None, Outcome.refused(f"plan item {ref!r} does not exist: {exc}")
            return None, Outcome.unavailable(
                f"kata_show failed: {type(exc).__name__}: {exc}"
            )
        return (data.get("issue") or {}), None

    async def task_reserve(intent: TaskIntent) -> Outcome:
        ref = intent.plan_item_id
        if not ref:
            return Outcome.accepted()
        issue, err = await _show(ref)
        if err is not None:
            return err
        assert issue is not None
        blocked = await _owner_ok(issue, ref)
        if blocked is not None:
            return blocked
        try:
            claimed = await _call(s, "kata_claim", {"ref": ref})
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "already_claimed" in msg or "409" in msg:
                return Outcome.refused(f"cannot claim {ref}: {msg}")
            return Outcome.unavailable(f"kata_claim failed: {type(exc).__name__}: {msg}")
        claimed_issue = claimed.get("issue") or issue
        return Outcome.accepted(
            item=ref,
            owner=claimed_issue.get("owner") or issue.get("owner") or "",
            claimed=bool(claimed.get("changed")),
        )

    async def task_bound(binding: TaskBinding) -> Outcome:
        intent = binding.intent
        ref = intent.plan_item_id
        if not ref:
            return Outcome.accepted()
        issue, err = await _show(ref)
        if err is not None:
            return err
        assert issue is not None
        blocked = await _owner_ok(issue, ref)
        if blocked is not None:
            return blocked
        metadata = {
            "crow": {
                "task_id": intent.task_id,
                "delegation_id": intent.delegation_id,
                "attempt": intent.attempt,
                "sub_session": binding.sub_session,
                "owner_session": intent.owner_session,
            }
        }
        try:
            await _call(s, "kata_edit", {"ref": ref, "metadata": metadata})
        except Exception as exc:  # noqa: BLE001
            return Outcome.unavailable(f"kata_edit failed: {type(exc).__name__}: {exc}")
        return Outcome.accepted(
            item=ref, sub_session=binding.sub_session, **_handoff_context(intent, issue)
        )

    async def task_check(intent: TaskIntent) -> Outcome:
        ref = intent.plan_item_id
        if not ref:
            return Outcome.accepted()
        issue, err = await _show(ref)
        if err is not None:
            return err
        assert issue is not None
        blocked = await _owner_ok(issue, ref)
        if blocked is not None:
            return blocked
        return Outcome.accepted(
            item=ref, owner=issue.get("owner") or "", **_handoff_context(intent, issue)
        )

    async def task_release(release: TaskRelease) -> Outcome:
        ref = release.intent.plan_item_id
        if not ref:
            return Outcome.accepted()
        issue, err = await _show(ref)
        if err is not None:
            return err
        assert issue is not None
        if issue.get("status") != "open":
            return Outcome.accepted(note=f"{ref} is {issue.get('status')}; nothing to release")
        owner = issue.get("owner") or ""
        if s.actor and owner and owner != s.actor:
            return Outcome.accepted(note=f"{ref} owned by {owner}; nothing to release")
        if owner == "":
            return Outcome.accepted(note=f"{ref} is unowned; nothing to release")
        try:
            await _call(
                s, "kata_edit", {"ref": ref, "clear_owner": True, "metadata": {"crow": None}}
            )
        except Exception as exc:  # noqa: BLE001
            return Outcome.unavailable(f"kata_edit failed: {type(exc).__name__}: {exc}")
        return Outcome.accepted(released=ref)

    async def _do_report(report: TaskReport) -> Outcome:
        intent = report.intent
        ref = intent.plan_item_id
        if not ref:
            return Outcome.accepted(note="unattached task; no plan item to report to")
        base = f"crow:{intent.delegation_id}:{intent.attempt}"
        text = (report.result or "").strip()
        excerpt = text[:1500] + ("…" if len(text) > 1500 else "")
        body = f"[crow {intent.task_id} attempt {intent.attempt} {report.status}]"
        if excerpt:
            body += f"\n\n{excerpt}"
        try:
            await _call(
                s,
                "kata_comment",
                {"ref": ref, "body": body, "idempotency_key": f"{base}:comment"},
            )
        except Exception as exc:  # noqa: BLE001
            return Outcome.unavailable(
                f"kata_comment failed: {type(exc).__name__}: {exc}"
            )
        note = "commented"
        if report.status == "completed" and intent.kind != "kata-handoff":
            message = excerpt
            if len(message) < 40:
                message = (
                    (message + "\n\n" if message else "")
                    + f"Subagent {intent.task_id} (attempt {intent.attempt}) completed "
                    "and reported its outcome through the crow session."
                )
            try:
                await _call(
                    s,
                    "kata_close",
                    {
                        "ref": ref,
                        "reason": "done",
                        "message": message,
                        "evidence": [{"type": "external", "account": base}],
                        "idempotency_key": f"{base}:close",
                    },
                )
                note = "commented and closed"
            except Exception as exc:  # noqa: BLE001
                note = f"commented; close refused: {type(exc).__name__}: {exc}"
        return Outcome.accepted(note=note)

    async def task_report(report: TaskReport) -> Outcome:
        return await _do_report(report)

    async def task_reconcile(batch: ReconcileBatch) -> Outcome:
        problems: list[str] = []
        replayed = 0
        for entry in batch.unreported:
            intent = _intent_from_attempt(entry)
            outcome = await _do_report(
                TaskReport(
                    intent=intent,
                    sub_session=entry.get("sub_session", ""),
                    status=entry.get("status", ""),
                    result=entry.get("result", ""),
                )
            )
            if outcome.status == "accepted":
                replayed += 1
            else:
                problems.append(
                    f"{entry.get('task_id')}#{entry.get('attempt')}: {outcome.reason}"
                )
        if problems:
            return Outcome.unavailable("; ".join(problems[:5]))
        return Outcome.accepted(
            replayed=replayed, open=len(batch.open)
        )

    return KernelHooks(
        task_reserve=task_reserve,
        task_bound=task_bound,
        task_check=task_check,
        task_release=task_release,
        task_report=task_report,
        task_reconcile=task_reconcile,
    )


# -- kernel-process subtools -------------------------------------------------


def kernel_tools(settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    s = KataSettings.from_settings(settings)

    async def _guarded(tool: str, fn):
        try:
            return await fn()
        except KataError:
            raise
        except Exception as exc:  # noqa: BLE001 — a clean message the model can act on
            raise KataError(f"{tool}: {type(exc).__name__}: {exc}") from exc

    async def todo() -> TodoResult:
        """Show the Kata plan: ready items and the items you own.

        Returns a TodoResult whose .text lists each item as
        ``ref  title  (status, owner)``. Call ``todo_show(ref)`` for one item.
        """
        async def run() -> TodoResult:
            ready = await _call(s, "kata_ready", {"limit": s.context_items})
            ready_issues = list(ready.get("issues") or [])
            mine_issues: list[dict] = []
            if s.actor:
                mine = await _call(
                    s,
                    "kata_list",
                    {"owner": s.actor, "status": "open", "limit": s.context_items},
                )
                mine_issues = list(mine.get("issues") or [])
            return TodoResult(text=_render_plan(ready_issues, mine_issues, s.context_items))

        return await _guarded("todo", run)

    async def todo_show(ref: str) -> TodoResult:
        """Show one Kata item with its revision, checklist and latest comments.

        Args:
            ref: the issue ref (e.g. "kg22") or qualified ref ("crow-play#kg22").
        """
        async def run() -> TodoResult:
            data = await _call(s, "kata_show", {"ref": ref, "comment_limit": 10})
            issue = data.get("issue") or {}
            lines = [
                f"{issue.get('ref', ref)}: {issue.get('title', '(untitled)')}",
                f"status: {issue.get('status', '?')}"
                f"  owner: {issue.get('owner') or 'unowned'}"
                + (f"  priority: {issue.get('priority')}" if issue.get("priority") is not None else ""),
                f"revision: {issue.get('revision')}",
            ]
            if issue.get("body"):
                lines.extend(["", str(issue["body"])])
            if steps := _checklist(issue):
                lines.extend(["", "Checklist:", *steps])
            if comments := issue.get("comments") or []:
                lines.extend(["", "comments:"])
                for c in comments[-10:]:
                    body = "\n    ".join(c.get("body", "").splitlines())
                    lines.append(f"  [{c.get('author', '?')}] {body}")
            return TodoResult(text="\n".join(lines), revision=issue.get("revision"))

        return await _guarded("todo_show", run)

    async def todo_create(
        title: str, body: str = "", priority: int | None = None
    ) -> TodoResult:
        """Create a Kata item in the configured project.

        Args:
            title: one-line title.
            body: optional description.
            priority: optional 0-4 (higher is more important).
        """
        async def run() -> TodoResult:
            args: dict[str, Any] = {
                "title": title,
                "idempotency_key": uuid.uuid4().hex,
            }
            if body:
                args["body"] = body
            if priority is not None:
                args["priority"] = priority
            data = await _call(s, "kata_create", args)
            issue = data.get("issue") or {}
            return TodoResult(
                text=f"created {issue.get('ref', '?')}: {issue.get('title', title)}"
            )

        return await _guarded("todo_create", run)

    async def todo_claim(ref: str) -> TodoResult:
        """Claim a Kata item (take ownership). Claiming one you already own is
        a no-op; claiming one owned by someone else is refused."""
        async def run() -> TodoResult:
            data = await _call(s, "kata_claim", {"ref": ref})
            issue = data.get("issue") or {}
            changed = "claimed" if data.get("changed") else "already yours"
            return TodoResult(
                text=f"{issue.get('ref', ref)}: {changed}"
                f" (owner {issue.get('owner') or '?'})"
            )

        return await _guarded("todo_claim", run)

    async def todo_comment(ref: str, body: str) -> TodoResult:
        """Add a comment to a Kata item.

        Args:
            ref: the issue ref.
            body: the comment text.
        """
        async def run() -> TodoResult:
            await _call(
                s,
                "kata_comment",
                {"ref": ref, "body": body, "idempotency_key": uuid.uuid4().hex},
            )
            return TodoResult(text=f"commented on {ref}")

        return await _guarded("todo_comment", run)

    async def todo_check(ref: str, item_id: str, *, revision: int, done: bool = True) -> TodoResult:
        """Tick or reopen a step by full ID. On revision conflict, reread and review."""
        async def run() -> TodoResult:
            if not isinstance(done, bool) or type(revision) is not int or revision < 1:
                raise KataError("todo_check: done must be a bool, revision a positive int")
            action = "done" if done else "undone"
            args = {"ref": ref, "item_id": item_id, "action": action, "revision": revision}
            data = await _call(s, "kata_checklist", args)
            new = (data.get("issue") or {}).get("revision")
            return TodoResult(text=f"{ref}: {item_id} {action} (revision {new})", revision=new)

        return await _guarded("todo_check", run)

    async def todo_close(
        ref: str,
        message: str,
        reason: str = "done",
        test: str | None = None,
    ) -> TodoResult:
        """Close a Kata item.

        Args:
            ref: the issue ref.
            message: substantive completion message (>= 40 chars for done,
              >= 60 chars for wontfix).
            reason: "done" (default) or "wontfix".
            test: for reason="done", the command you ran to verify — it is
              the evidence Kata requires. Closing as done without it is
              refused before the call.
        """
        async def run() -> TodoResult:
            if reason == "done":
                if not test:
                    raise KataError(
                        "todo_close: reason='done' needs evidence — pass "
                        "test='<command you ran to verify>'"
                    )
                if len(message) < 40:
                    raise KataError(
                        f"todo_close: reason='done' needs a message of at least "
                        f"40 chars (got {len(message)}) — say what changed and "
                        "what verified it"
                    )
                evidence = [{"type": "test", "command": test}]
            elif reason == "wontfix":
                if len(message) < 60:
                    raise KataError(
                        f"todo_close: reason='wontfix' needs a message of at "
                        f"least 60 chars (got {len(message)}) — say why not"
                    )
                evidence = []
            else:
                raise KataError(
                    "todo_close: only reason='done' (with test=...) or "
                    f"reason='wontfix' are supported here, got {reason!r}"
                )
            await _call(
                s,
                "kata_close",
                {
                    "ref": ref,
                    "reason": reason,
                    "message": message,
                    "evidence": evidence,
                    "idempotency_key": uuid.uuid4().hex,
                },
            )
            return TodoResult(text=f"closed {ref} ({reason})")

        return await _guarded("todo_close", run)

    return {
        "todo": subtool(tool="todo")(todo),
        "todo_show": subtool(tool="todo_show")(todo_show),
        "todo_create": subtool(tool="todo_create")(todo_create),
        "todo_claim": subtool(tool="todo_claim")(todo_claim),
        "todo_comment": subtool(tool="todo_comment")(todo_comment),
        "todo_check": subtool(tool="todo_check")(todo_check),
        "todo_close": subtool(tool="todo_close")(todo_close),
    }
