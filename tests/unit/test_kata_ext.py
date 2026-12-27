"""The Kata extension's decisions, without a daemon.

``_call`` — the one function that opens ``kata mcp serve`` — is replaced with
a scripted fake, so every hook is exercised on its own logic: what it claims,
what it refuses, what it reports, and the exact Kata arguments (idempotency
keys, evidence, metadata) it sends. The live protocol is the e2e tier's job.
"""

from __future__ import annotations

import pytest

from crow_cli.ext import (
    Outcome,
    ReconcileBatch,
    SessionRef,
    TaskBinding,
    TaskIntent,
    TaskRelease,
    TaskReport,
)
from crow_cli.ext import kata as kata_mod
from crow_cli.ext.kata import KataError, KataSettings, TodoResult


def intent(**overrides) -> TaskIntent:
    kw = dict(
        owner_session="brave-otter",
        task_id="task-1",
        delegation_id="del-1",
        attempt=1,
        plan_item_id="kg22",
        prompt="do it",
        kind="subagent",
    )
    kw.update(overrides)
    return TaskIntent(**kw)


def fake_call(responses, log=None):
    """An async ``_call`` driven by a dict of tool -> response or exception."""

    async def _call(settings, tool, args):
        if log is not None:
            log.append((tool, args))
        value = responses.get(tool)
        if isinstance(value, Exception):
            raise value
        if callable(value):
            return value(args)
        if value is None:
            raise AssertionError(f"unexpected kata tool call: {tool} {args}")
        return value

    return _call


ISSUE_OPEN = {"status": "open", "ref": "kg22", "title": "Wire hooks", "owner": "thomas"}


@pytest.fixture
def settings():
    return {"command": "/bin/kata", "actor": "thomas", "project": "crow-play"}


# ---------------------------------------------------------------------------
# Settings and transport
# ---------------------------------------------------------------------------


def test_settings_read_every_knob():
    s = KataSettings.from_settings(
        {
            "command": "/x/kata",
            "actor": "thomas",
            "project": "p",
            "workspace": "~/ws",
            "args": ["--verbose"],
            "env": {"KATA_HOME": "/tmp/h"},
            "timeout": 5,
            "context_items": 3,
        }
    )
    assert s.command == "/x/kata"
    assert (s.actor, s.project) == ("thomas", "p")
    assert s.workspace.endswith("/ws") and "~" not in s.workspace
    assert s.args == ("--verbose",)
    assert s.env == {"KATA_HOME": "/tmp/h"}
    assert (s.timeout, s.context_items) == (5.0, 3)


def test_stdio_transport_carries_actor_project_workspace_and_env(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, transport):
            captured["transport"] = transport

    monkeypatch.setattr(kata_mod, "Client", FakeClient)
    s = KataSettings.from_settings(
        {
            "command": "/x/kata",
            "actor": "thomas",
            "project": "p",
            "workspace": "/ws",
            "args": ["--verbose"],
            "env": {"KATA_HOME": "/tmp/h"},
        }
    )
    kata_mod._client(s)
    t = captured["transport"]
    assert list(t.args) == [
        "mcp", "serve", "--as", "thomas", "--project", "p",
        "--workspace", "/ws", "--verbose",
    ]
    assert t.command == "/x/kata"
    assert t.cwd == "/ws"
    assert t.env["KATA_HOME"] == "/tmp/h"


def test_http_url_skips_stdio(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, url):
            captured["url"] = url

    monkeypatch.setattr(kata_mod, "Client", FakeClient)
    kata_mod._client(KataSettings.from_settings({"url": "http://127.0.0.1:1/mcp"}))
    assert captured["url"] == "http://127.0.0.1:1/mcp"


# ---------------------------------------------------------------------------
# Agent hooks: plan context
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_new_returns_rendered_plan_context(settings, monkeypatch):
    ready = {"issues": [
        {"ref": "kg22", "title": "Wire hooks", "status": "open"},
        {"ref": "p4es", "title": "Play issue 2", "status": "open", "owner": "thomas"},
    ]}
    mine = {"issues": [{"ref": "p4es", "title": "Play issue 2", "status": "open", "owner": "thomas"}]}
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_ready": ready, "kata_list": mine}, log),
    )
    hooks = kata_mod.agent_hooks(settings)
    outcome = await hooks.session_new(SessionRef("s", "s-1-1", "/work", "new"))
    assert outcome.status == "accepted"
    ctx = outcome.data["context"]
    assert "Project crow-play, actor thomas" in ctx
    assert "kg22" in ctx and "Play issue 2" in ctx
    assert "plan_item_id" in ctx
    # the mine-list is scoped to the actor
    assert ("kata_list", {"owner": "thomas", "status": "open", "limit": 15}) in log


@pytest.mark.asyncio
async def test_session_new_reports_unavailable_when_kata_is_down(settings, monkeypatch):
    monkeypatch.setattr(
        kata_mod, "_call", fake_call({"kata_ready": RuntimeError("no daemon")})
    )
    hooks = kata_mod.agent_hooks(settings)
    outcome = await hooks.session_new(SessionRef("s", "s-1-1", "/work", "new"))
    assert outcome.status == "unavailable"
    assert "no daemon" in outcome.reason


@pytest.mark.asyncio
async def test_fork_and_compaction_return_fresh_context(settings, monkeypatch):
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call(
            {
                "kata_ready": {"issues": []},
                "kata_list": {"issues": []},
            }
        ),
    )
    hooks = kata_mod.agent_hooks(settings)
    a = SessionRef("s", "s-1-1", "/work", "fork")
    b = SessionRef("s", "s-2-1", "/work", "fork")
    for outcome in (
        await hooks.session_fork(b, a),
        await hooks.session_compacted(a, b),
    ):
        assert outcome.status == "accepted"
        assert "Ready items: (none)" in outcome.data["context"]


# ---------------------------------------------------------------------------
# Kernel hooks: task lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_reserve_claims_an_open_item(settings, monkeypatch):
    log = []
    responses = {
        "kata_show": {"issue": ISSUE_OPEN},
        "kata_claim": {"changed": True, "issue": {**ISSUE_OPEN, "owner": "thomas"}},
    }
    monkeypatch.setattr(kata_mod, "_call", fake_call(responses, log))
    hooks = kata_mod.kernel_hooks(settings)
    outcome = await hooks.task_reserve(intent())
    assert outcome.status == "accepted"
    assert outcome.data["item"] == "kg22"
    assert [t for t, _ in log] == ["kata_show", "kata_claim"]


@pytest.mark.asyncio
async def test_task_reserve_refuses_closed_missing_or_foreign_items(settings, monkeypatch):
    hooks = kata_mod.kernel_hooks(settings)

    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": {"issue": {**ISSUE_OPEN, "status": "closed"}}}),
    )
    outcome = await hooks.task_reserve(intent())
    assert outcome.status == "refused"
    assert "closed" in outcome.reason

    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": RuntimeError("404 not_found: no such issue")}),
    )
    outcome = await hooks.task_reserve(intent())
    assert outcome.status == "refused"
    assert "does not exist" in outcome.reason

    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": {"issue": {**ISSUE_OPEN, "owner": "someone-else"}}}),
    )
    outcome = await hooks.task_reserve(intent())
    assert outcome.status == "refused"
    assert "owned by someone-else" in outcome.reason

    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": {"issue": ISSUE_OPEN}, "kata_claim": RuntimeError("409 already_claimed")}),
    )
    outcome = await hooks.task_reserve(intent())
    assert outcome.status == "refused"
    assert "already_claimed" in outcome.reason


@pytest.mark.asyncio
async def test_task_reserve_skips_unattached_tasks(settings, monkeypatch):
    async def boom(*a):
        raise AssertionError("no call for an unattached task")

    monkeypatch.setattr(kata_mod, "_call", boom)
    hooks = kata_mod.kernel_hooks(settings)
    assert (await hooks.task_reserve(intent(plan_item_id=""))).status == "accepted"


@pytest.mark.asyncio
async def test_task_bound_records_the_delegation_in_metadata(settings, monkeypatch):
    log = []
    responses = {
        "kata_show": {"issue": ISSUE_OPEN},
        "kata_edit": {"changed": True},
    }
    monkeypatch.setattr(kata_mod, "_call", fake_call(responses, log))
    hooks = kata_mod.kernel_hooks(settings)
    outcome = await hooks.task_bound(
        TaskBinding(intent=intent(), sub_session="child-wire", reservation={})
    )
    assert outcome.status == "accepted"
    tool, args = log[-1]
    assert tool == "kata_edit"
    assert args["ref"] == "kg22"
    assert args["metadata"]["crow"] == {
        "task_id": "task-1",
        "delegation_id": "del-1",
        "attempt": 1,
        "sub_session": "child-wire",
        "owner_session": "brave-otter",
    }


@pytest.mark.asyncio
async def test_task_bound_refuses_when_ownership_was_lost(settings, monkeypatch):
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": {"issue": {**ISSUE_OPEN, "owner": "someone-else"}}}),
    )
    hooks = kata_mod.kernel_hooks(settings)
    outcome = await hooks.task_bound(TaskBinding(intent=intent(), sub_session="c"))
    assert outcome.status == "refused"


@pytest.mark.asyncio
async def test_task_check_gates_a_resend(settings, monkeypatch):
    hooks = kata_mod.kernel_hooks(settings)
    monkeypatch.setattr(
        kata_mod, "_call", fake_call({"kata_show": {"issue": ISSUE_OPEN}})
    )
    assert (await hooks.task_check(intent(attempt=2))).status == "accepted"

    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": {"issue": {**ISSUE_OPEN, "status": "closed"}}}),
    )
    refused = await hooks.task_check(intent(attempt=2))
    assert refused.status == "refused"
    assert "closed" in refused.reason


@pytest.mark.asyncio
async def test_task_release_hands_back_only_our_claim(settings, monkeypatch):
    hooks = kata_mod.kernel_hooks(settings)
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call(
            {
                "kata_show": {"issue": {**ISSUE_OPEN, "owner": "thomas"}},
                "kata_edit": {"changed": True},
            },
            log,
        ),
    )
    outcome = await hooks.task_release(
        TaskRelease(intent=intent(), reservation={}, reason="launch failed")
    )
    assert outcome.status == "accepted"
    tool, args = log[-1]
    assert tool == "kata_edit"
    assert args["clear_owner"] is True

    log.clear()
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": {"issue": {**ISSUE_OPEN, "owner": "someone-else"}}}, log),
    )
    outcome = await hooks.task_release(
        TaskRelease(intent=intent(), reservation={}, reason="launch failed")
    )
    assert outcome.status == "accepted"
    assert [t for t, _ in log] == ["kata_show"]  # nothing cleared


@pytest.mark.asyncio
async def test_task_report_comments_and_closes_a_completed_task(settings, monkeypatch):
    log = []
    responses = {
        "kata_comment": {"changed": True},
        "kata_close": {"changed": True},
    }
    monkeypatch.setattr(kata_mod, "_call", fake_call(responses, log))
    hooks = kata_mod.kernel_hooks(settings)
    outcome = await hooks.task_report(
        TaskReport(
            intent=intent(attempt=2),
            sub_session="child-wire",
            status="completed",
            result="all tests pass; wrote src/x.py",
        )
    )
    assert outcome.status == "accepted"
    assert outcome.data["note"] == "commented and closed"

    comment = dict(log[0][1])
    assert comment["ref"] == "kg22"
    assert comment["idempotency_key"] == "crow:del-1:2:comment"
    assert "task-1" in comment["body"] and "all tests pass" in comment["body"]

    close = dict(log[1][1])
    assert close["ref"] == "kg22"
    assert close["reason"] == "done"
    assert close["idempotency_key"] == "crow:del-1:2:close"
    assert close["evidence"] == [{"type": "external", "account": "crow:del-1:2"}]
    assert len(close["message"]) >= 40


@pytest.mark.asyncio
async def test_task_report_pads_a_short_result_for_close(settings, monkeypatch):
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_comment": {}, "kata_close": {}}, log),
    )
    hooks = kata_mod.kernel_hooks(settings)
    await hooks.task_report(
        TaskReport(intent=intent(), sub_session="c", status="completed", result="ok")
    )
    close = log[1][1]
    assert len(close["message"]) >= 40


@pytest.mark.asyncio
async def test_task_report_comments_but_does_not_close_a_failure(settings, monkeypatch):
    log = []
    monkeypatch.setattr(kata_mod, "_call", fake_call({"kata_comment": {}}, log))
    hooks = kata_mod.kernel_hooks(settings)
    outcome = await hooks.task_report(
        TaskReport(intent=intent(), sub_session="c", status="failed", result="boom")
    )
    assert outcome.status == "accepted"
    assert outcome.data["note"] == "commented"
    assert [t for t, _ in log] == ["kata_comment"]
    assert "failed" in log[0][1]["body"]


@pytest.mark.asyncio
async def test_task_report_is_unavailable_when_the_comment_fails(settings, monkeypatch):
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_comment": RuntimeError("daemon down")}),
    )
    hooks = kata_mod.kernel_hooks(settings)
    outcome = await hooks.task_report(
        TaskReport(intent=intent(), sub_session="c", status="completed", result="x")
    )
    assert outcome.status == "unavailable"
    assert "daemon down" in outcome.reason


@pytest.mark.asyncio
async def test_task_report_keeps_ack_when_only_the_close_is_refused(settings, monkeypatch):
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call(
            {
                "kata_comment": {},
                "kata_close": RuntimeError("close policy refused"),
            },
            log,
        ),
    )
    hooks = kata_mod.kernel_hooks(settings)
    outcome = await hooks.task_report(
        TaskReport(intent=intent(), sub_session="c", status="completed", result="done well")
    )
    assert outcome.status == "accepted"
    assert "close refused" in outcome.data["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["subagent", "kata-handoff"])
async def test_task_reconcile_replays_unreported_and_leaves_open_alone(settings, monkeypatch, kind):
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_comment": {}, "kata_close": {}}, log),
    )
    hooks = kata_mod.kernel_hooks(settings)
    batch = ReconcileBatch(
        open=[{"task_id": "task-2", "attempt": 1, "delegation_id": "d2", "plan_item_id": "kg22", "status": "running"}],
        unreported=[
            {
                "task_id": "task-1",
                "attempt": 1,
                "delegation_id": "d1",
                "plan_item_id": "kg22",
                "sub_session": "child-1",
                "status": "completed",
                "result": "shipped",
                "owner_session": "brave-otter",
                "kind": kind,
            }
        ],
    )
    outcome = await hooks.task_reconcile(batch)
    assert outcome.status == "accepted"
    assert outcome.data["replayed"] == 1
    assert outcome.data["open"] == 1
    assert log[0][1]["idempotency_key"] == "crow:d1:1:comment"
    if kind == "kata-handoff":
        assert [name for name, _ in log] == ["kata_comment"]
    else:
        assert log[1][1]["idempotency_key"] == "crow:d1:1:close"


@pytest.mark.asyncio
async def test_task_reconcile_reports_unavailable_when_replay_fails(settings, monkeypatch):
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_comment": RuntimeError("still down")}),
    )
    hooks = kata_mod.kernel_hooks(settings)
    batch = ReconcileBatch(
        unreported=[{"task_id": "t", "attempt": 1, "delegation_id": "d", "plan_item_id": "kg22", "status": "failed"}]
    )
    outcome = await hooks.task_reconcile(batch)
    assert outcome.status == "unavailable"
    assert "still down" in outcome.reason


# ---------------------------------------------------------------------------
# Kernel subtools: the todo* surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_todo_lists_ready_and_owned(settings, monkeypatch):
    ready = {"issues": [{"ref": "kg22", "title": "Wire hooks", "status": "open"}]}
    mine = {"issues": [{"ref": "p4es", "title": "Play issue 2", "status": "open", "owner": "thomas"}]}
    monkeypatch.setattr(
        kata_mod, "_call", fake_call({"kata_ready": ready, "kata_list": mine})
    )
    tools = kata_mod.kernel_tools(settings)
    result = await tools["todo"]()
    assert isinstance(result, TodoResult)
    assert "kg22  Wire hooks  (open, unowned)" in result.text
    assert "p4es  Play issue 2  (open, owner thomas)" in result.text
    assert result.acp_payload()["text"] == result.text


@pytest.mark.asyncio
async def test_todo_create_passes_a_fresh_idempotency_key(settings, monkeypatch):
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_create": {"issue": {"ref": "z9z9", "title": "New thing"}}}, log),
    )
    tools = kata_mod.kernel_tools(settings)
    result = await tools["todo_create"]("New thing", body="details", priority=2)
    assert "created z9z9" in result.text
    tool, args = log[0]
    assert tool == "kata_create"
    assert args["title"] == "New thing"
    assert args["body"] == "details"
    assert args["priority"] == 2
    assert args["idempotency_key"]


@pytest.mark.asyncio
async def test_todo_show_renders_the_issue_and_comments(settings, monkeypatch):
    shown = {
        "issue": {
            "ref": "kg22",
            "title": "Wire hooks",
            "status": "open",
            "owner": "thomas",
            "body": "the body",
            "comments": [{"author": "thomas", "body": "a comment"}],
        }
    }
    monkeypatch.setattr(kata_mod, "_call", fake_call({"kata_show": shown}))
    tools = kata_mod.kernel_tools(settings)
    result = await tools["todo_show"]("kg22")
    assert "kg22: Wire hooks" in result.text
    assert "owner: thomas" in result.text
    assert "the body" in result.text
    assert "[thomas] a comment" in result.text


@pytest.mark.asyncio
async def test_todo_claim_and_comment(settings, monkeypatch):
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call(
            {
                "kata_claim": {"changed": True, "issue": {"ref": "kg22", "owner": "thomas"}},
                "kata_comment": {"changed": True},
            },
            log,
        ),
    )
    tools = kata_mod.kernel_tools(settings)
    assert "claimed" in (await tools["todo_claim"]("kg22")).text
    assert "commented on kg22" in (await tools["todo_comment"]("kg22", "hi")).text
    assert log[1][1]["body"] == "hi"
    assert log[1][1]["idempotency_key"]


@pytest.mark.asyncio
async def test_todo_close_validates_before_calling_kata(settings, monkeypatch):
    log = []
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_close": {"changed": True}}, log),
    )
    tools = kata_mod.kernel_tools(settings)

    with pytest.raises(KataError, match="needs evidence"):
        await tools["todo_close"]("kg22", "a long enough message " * 3)
    with pytest.raises(KataError, match="at least 40"):
        await tools["todo_close"]("kg22", "short", test="pytest -q")
    with pytest.raises(KataError, match="at least 60"):
        await tools["todo_close"]("kg22", "short", reason="wontfix")
    with pytest.raises(KataError, match="only reason"):
        await tools["todo_close"]("kg22", "x" * 70, reason="duplicate")
    assert log == []

    long = "the change is verified by the new unit tests and passes"
    result = await tools["todo_close"]("kg22", long, reason="done", test="pytest -q")
    assert "closed kg22 (done)" in result.text
    tool, args = log[0]
    assert tool == "kata_close"
    assert args["reason"] == "done"
    assert args["evidence"] == [{"type": "test", "command": "pytest -q"}]
    assert args["idempotency_key"]

    log.clear()
    result = await tools["todo_close"](
        "kg22",
        "not doing this because the approach was superseded by the new design doc",
        reason="wontfix",
    )
    assert args["reason"] == "done"
    assert log[0][1]["reason"] == "wontfix"
    assert log[0][1]["evidence"] == []


@pytest.mark.asyncio
async def test_todo_wraps_kata_failures_in_a_clean_error(settings, monkeypatch):
    monkeypatch.setattr(
        kata_mod,
        "_call",
        fake_call({"kata_show": RuntimeError("404 not_found")}),
    )
    tools = kata_mod.kernel_tools(settings)
    with pytest.raises(KataError, match="todo_show: RuntimeError: 404 not_found"):
        await tools["todo_show"]("nope")


@pytest.mark.asyncio
async def test_todo_subtools_record_into_the_subtool_register(settings, monkeypatch):
    from crow_cli.tools.register import clear, pending

    clear()
    monkeypatch.setattr(kata_mod, "_call", fake_call({"kata_ready": {"issues": []}, "kata_list": {"issues": []}}))
    tools = kata_mod.kernel_tools(settings)
    await tools["todo"]()
    entries = pending()
    assert [e.tool for e in entries] == ["todo"]
    assert entries[0].status == "completed"
    assert entries[0].result_kind == "text"
    clear()


@pytest.mark.asyncio
async def test_completed_handoff_allows_another_attempt(settings, monkeypatch):
    log = []
    responses = {"kata_comment": {}, "kata_show": {"issue": ISSUE_OPEN}}
    monkeypatch.setattr(kata_mod, "_call", fake_call(responses, log))
    hooks = kata_mod.kernel_hooks(settings)
    report = TaskReport(
        intent=intent(kind="kata-handoff"), sub_session="child",
        status="completed", result="Finished step A",
    )
    assert (await hooks.task_report(report)).status == "accepted"
    retry = await hooks.task_check(intent(kind="kata-handoff", attempt=2))
    assert retry.status == "accepted"
    assert [name for name, _ in log] == ["kata_comment", "kata_show"]


@pytest.mark.asyncio
async def test_handoff_reads_current_steps_only_when_requested(settings, monkeypatch):
    steps = [
        {"id": "A", "text": "Write", "done": False},
        {"id": "B", "text": "Read", "done": True},
    ]
    issue = dict(ISSUE_OPEN, metadata={"checklist": steps})
    responses = {"kata_show": {"issue": issue}, "kata_claim": {}, "kata_edit": {}}
    monkeypatch.setattr(kata_mod, "_call", fake_call(responses))
    hooks = kata_mod.kernel_hooks(settings)
    handoff = intent(kind="kata-handoff")
    reservation = await hooks.task_reserve(handoff)
    assert reservation.status == "accepted"
    assert "context" not in reservation.data

    steps[0]["text"] = "Rewrite\n[ ] extra continuation"
    binding = TaskBinding(intent=handoff, sub_session="child", reservation=reservation.data)
    context = (await hooks.task_bound(binding)).data["context"]
    assert "kg22 (2 steps)" in context
    assert "[ ] A Rewrite [ ] extra continuation\n[x] B Read" in context
    assert "Start your final answer with the IDs" in context

    steps[0]["done"] = True
    assert "[x] A Rewrite" in (await hooks.task_check(handoff)).data["context"]
    ordinary = TaskBinding(intent=intent(), sub_session="child")
    assert "context" not in (await hooks.task_bound(ordinary)).data
    assert "context" not in (await hooks.task_check(ordinary.intent)).data
    steps.pop()
    assert "(1 step)" in (await hooks.task_check(handoff)).data["context"]
    steps.clear()
    assert "(0 steps)" in (await hooks.task_check(handoff)).data["context"]
    issue.pop("metadata")
    assert "(0 steps)" in (await hooks.task_bound(binding)).data["context"]
    assert "(0 steps)" in (await hooks.task_check(handoff)).data["context"]


@pytest.mark.asyncio
async def test_todo_check_rejects_non_boolean_before_calling_kata(settings, monkeypatch):
    log = []
    monkeypatch.setattr(kata_mod, "_call", fake_call({"kata_checklist": {}}, log))
    check = kata_mod.kernel_tools(settings)["todo_check"]
    with pytest.raises(KataError, match="done must be a bool"):
        await check("kg22", "A", done="false")
    assert log == []


@pytest.mark.asyncio
async def test_todo_check_updates_by_id_and_surfaces_missing_tool(settings, monkeypatch):
    log = []
    responses = {"kata_checklist": {}}
    monkeypatch.setattr(kata_mod, "_call", fake_call(responses, log))
    check = kata_mod.kernel_tools(settings)["todo_check"]
    await check("kg22", "A")
    await check("kg22", "A", done=False)
    assert log == [
        ("kata_checklist", {"ref": "kg22", "action": action, "item_id": "A"})
        for action in ("done", "undone")
    ]
    responses["kata_checklist"] = RuntimeError("unknown tool kata_checklist")
    with pytest.raises(KataError, match="unknown tool kata_checklist"):
        await check("kg22", "A")


@pytest.mark.asyncio
async def test_todo_show_keeps_findings_and_close_surfaces_refusal(settings, monkeypatch):
    finding = "Review\n" + "a" * 410 + "\rMissing assertion"
    issue = dict(
        ISSUE_OPEN,
        metadata={"checklist": [{"id": "A", "text": "Write\r[ ] extra continuation", "done": False}]},
        comments=[{"author": "reviewer", "body": finding}],
    )
    responses = {"kata_show": {"issue": issue}, "kata_close": RuntimeError("bad evidence")}
    monkeypatch.setattr(kata_mod, "_call", fake_call(responses))
    tools = kata_mod.kernel_tools(settings)
    shown = await tools["todo_show"]("kg22")
    assert "[ ] A Write [ ] extra continuation" in shown.text
    assert "  [reviewer] Review\n    " + "a" * 410 + "\n    Missing assertion" in shown.text
    with pytest.raises(KataError, match="bad evidence"):
        await tools["todo_close"]("kg22", "All three steps passed the verification run.", test="true")
