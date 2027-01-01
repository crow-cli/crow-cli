"""The extension API at the agent seams, through a real ``CrowAgentV2``.

The extension here is a real importable module named in ``config.yaml``'s
``extensions:`` block — the production loading path, not a stub registry. The
assertions are made on what the model was actually sent (the ScriptedLLM call
kwargs) and on what landed in the persisted transcript, because those are the
two places an extension's context can fail to arrive.
"""

from __future__ import annotations

import json
import sys
import uuid

import pytest
import yaml

from acp.experimental import v2

from crow_cli.config import Config

from tests.integration.test_agent2_gate import CEILING, gate, text, usage

pytestmark = pytest.mark.asyncio


EXT_MODULE = '''"""A real extension module, loaded by name from config.yaml."""

from crow_cli.ext import AgentHooks, Outcome

EVENTS = []


def agent_hooks(settings):
    marker = settings["marker"]
    resume_context = settings.get("resume", False)

    async def new(ref):
        EVENTS.append({
            "hook": "new", "kind": ref.kind, "session_id": ref.session_id,
            "agent_id": ref.agent_id, "parent": ref.parent_session_id,
            "cwd": ref.cwd,
        })
        return Outcome.accepted(context=f"{marker}:new:{ref.session_id}")

    async def fork(new_ref, source_ref):
        EVENTS.append({
            "hook": "fork", "kind": new_ref.kind,
            "session_id": new_ref.session_id, "agent_id": new_ref.agent_id,
            "parent": new_ref.parent_session_id,
            "source": source_ref.session_id,
        })
        return Outcome.accepted(
            context=f"{marker}:fork:{new_ref.session_id}:from:{source_ref.session_id}"
        )

    async def compact(old_ref, new_ref):
        EVENTS.append({
            "hook": "compact", "kind": new_ref.kind,
            "session_id": new_ref.session_id, "agent_id": new_ref.agent_id,
            "old_agent_id": old_ref.agent_id,
            "new_agent_id": new_ref.agent_id,
        })
        return Outcome.accepted(
            context=f"{marker}:compact:{old_ref.agent_id}->{new_ref.agent_id}"
        )

    async def resume(ref):
        EVENTS.append({
            "hook": "resume", "kind": ref.kind, "session_id": ref.session_id,
            "agent_id": ref.agent_id, "cwd": ref.cwd,
        })
        if resume_context:
            return Outcome.accepted(context=f"{marker}:resume:{ref.session_id}")
        return Outcome.accepted()

    async def ack(ref):
        EVENTS.append({
            "hook": ref.kind, "kind": ref.kind, "session_id": ref.session_id,
            "agent_id": ref.agent_id, "cwd": ref.cwd,
        })
        return Outcome.accepted()

    return AgentHooks(
        session_new=new,
        session_resume=resume,
        session_fork=fork,
        session_compacted=compact,
        session_close=ack,
    )
'''


def write_ext_module(tmp_path, monkeypatch) -> str:
    """Write the extension module into tmp_path and make it importable."""
    name = f"ext_gate_{uuid.uuid4().hex[:12]}"
    (tmp_path / f"{name}.py").write_text(EXT_MODULE)
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


def ext_config(tmp_path, module: str, marker: str, **extra) -> Config:
    root = tmp_path / "config"
    root.mkdir(parents=True, exist_ok=True)
    (root / ".env").write_text("API_KEY=gate-key\n")
    (root / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "gate-provider": {
                        "api_key": "${API_KEY}",
                        "base_url": "https://gate.invalid/v1",
                    }
                },
                "models": {"gate-model": {"provider": "gate-provider", "model": "gate-model-id"}},
                "extensions": {
                    "fake": {
                        "module": module,
                        "settings": {"marker": marker, **extra},
                    }
                },
            }
        )
    )
    config = Config.load(root)
    config.db_uri = f"sqlite:///{tmp_path / 'gate.db'}"
    return config


def as_text(message: dict) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else json.dumps(content)


async def test_session_new_context_lands_in_the_system_prompt(tmp_path, monkeypatch):
    """``session_new`` runs before the system prompt is built, and its context
    rides ``template_args`` into the block the default template renders."""
    name = write_ext_module(tmp_path, monkeypatch)
    marker = "EXT-NEW"
    config = ext_config(tmp_path, name, marker)
    async with gate(tmp_path, [text("hi") + [usage(2)]], config) as g:
        await g.new_session()
        await g.wait_for_idle(1)
        sid = g.session_id
        await g.prompt(v2.schema.TextContentBlock(text="hello"))
        await g.wait_for_idle(2)

        system = g.llm.calls[0]["messages"][0]
        assert system["role"] == "system"
        assert f"{marker}:new:{sid}" in as_text(system)

        new_events = [e for e in sys.modules[name].EVENTS if e["hook"] == "new"]
        assert len(new_events) == 1
        ev = new_events[0]
        assert ev["kind"] == "new"
        assert ev["session_id"] == sid
        assert ev["agent_id"] == f"{sid}-1-1"
        assert ev["parent"] is None
        assert ev["cwd"] == str(tmp_path)


async def test_fork_context_lands_as_a_user_message_on_the_fork(tmp_path, monkeypatch):
    """``session_fork`` receives (new, source) and its context lands on the
    fork's transcript as a real user message — not in the inherited system
    prompt, because the fork inherits the source's prompt snapshot."""
    name = write_ext_module(tmp_path, monkeypatch)
    marker = "EXT-FORK"
    config = ext_config(tmp_path, name, marker)
    scripts = [text("one") + [usage(2)], text("two") + [usage(2)]]
    async with gate(tmp_path, scripts, config) as g:
        await g.new_session()
        await g.wait_for_idle(1)
        source = g.session_id
        await g.prompt(v2.schema.TextContentBlock(text="first"))
        await g.wait_for_idle(2)

        await g.fork_session(source)
        fork_id = g.last_result()["sessionId"]
        await g.wait_for_idle(3)

        fork_events = [e for e in sys.modules[name].EVENTS if e["hook"] == "fork"]
        assert len(fork_events) == 1
        ev = fork_events[0]
        assert ev["kind"] == "fork"
        assert ev["session_id"] == fork_id
        assert ev["source"] == source
        assert ev["parent"] == source

        expected = f"{marker}:fork:{fork_id}:from:{source}"
        history = await g.history_of(fork_id)
        assert [m["role"] for m in history] == ["system", "user", "assistant", "user"]
        assert expected in as_text(history[-1])

        g.session_id = fork_id
        await g.prompt(v2.schema.TextContentBlock(text="second"))
        await g.wait_for_idle(4)
        sent = g.llm.calls[1]["messages"]
        assert any(
            expected in as_text(m) for m in sent if m["role"] == "user"
        ), "the fork's context was not sent to the model"


async def test_compaction_context_lands_on_the_successor(tmp_path, monkeypatch):
    """``session_compacted`` receives (old, new) and its context is sent to the
    model on the restarted turn, after the handoff."""
    name = write_ext_module(tmp_path, monkeypatch)
    marker = "EXT-COMPACT"
    config = ext_config(tmp_path, name, marker)
    config.MAX_COMPACT_TOKENS = CEILING
    scripts = [
        text("answer") + [usage(5000)],
        text("SUMMARY of the job"),
        text("done"),
    ]
    async with gate(tmp_path, scripts, config) as g:
        await g.new_session()
        await g.wait_for_idle(1)
        sid = g.session_id
        await g.prompt(v2.schema.TextContentBlock(text="do the big job"))
        await g.wait_for_idle(2)

        compacts = [e for e in sys.modules[name].EVENTS if e["hook"] == "compact"]
        assert len(compacts) == 1
        ev = compacts[0]
        assert ev["old_agent_id"] == f"{sid}-1-1"
        assert ev["new_agent_id"] == f"{sid}-2-1"
        expected = f"{marker}:compact:{sid}-1-1->{sid}-2-1"

        successor = await g.history_of(f"{sid}-2-1")
        assert any(expected in as_text(m) for m in successor)

        third = g.llm.calls[2]["messages"]
        assert [m["role"] for m in third] == ["system", "user", "user"]
        assert "SUMMARY of the job" in as_text(third[1])
        assert expected in as_text(third[2])


async def test_resume_and_close_hooks_are_told_about_the_session(tmp_path, monkeypatch):
    """The lifecycle acks fire on the wire events that name them, with the
    same wire session id the client holds."""
    name = write_ext_module(tmp_path, monkeypatch)
    config = ext_config(tmp_path, name, "EXT-LIFE")
    async with gate(tmp_path, [], config) as g:
        await g.new_session()
        await g.wait_for_idle(1)
        sid = g.session_id

        await g.resume_session()
        await g.close_session()

        events = sys.modules[name].EVENTS
        resumes = [e for e in events if e["hook"] == "resume"]
        closes = [e for e in events if e["hook"] == "close"]
        assert [e["session_id"] for e in resumes] == [sid]
        assert [e["session_id"] for e in closes] == [sid]
        assert closes[0]["kind"] == "close"

        # This extension's resume hook is a bare ack: no context means no
        # synthetic message and nothing on the wire.
        assert g.of_kind("user_message_chunk") == []
        assert all(
            m.get("role") != "user" for m in await g.history_of(f"{sid}-1-1")
        )


async def test_resume_context_lands_as_a_user_message_without_a_turn(
    tmp_path, monkeypatch
):
    """A resume refresh is persisted and shown, but starts no model turn.

    The hook's context is a complete current snapshot, carried the way
    compaction carries its context: a synthetic user message in the
    transcript, echoed to the client, which the next prompt sends to the
    model. Reattaching again with no change must not append it twice.
    """
    name = write_ext_module(tmp_path, monkeypatch)
    marker = "EXT-RESUME"
    config = ext_config(tmp_path, name, marker, resume=True)
    scripts = [text("answer") + [usage(2)], text("again") + [usage(2)]]
    async with gate(tmp_path, scripts, config) as g:
        await g.new_session()
        await g.wait_for_idle(1)
        sid = g.session_id
        await g.prompt(v2.schema.TextContentBlock(text="first"))
        await g.wait_for_idle(2)
        calls_before = len(g.llm.calls)

        await g.resume_session()
        expected = f"{marker}:resume:{sid}"
        chunks = g.of_kind("user_message_chunk")
        assert [c["content"]["text"] for c in chunks] == [expected]

        history = await g.history()
        assert [m["role"] for m in history] == [
            "system", "user", "assistant", "user",
        ]
        assert expected in as_text(history[-1])
        assert len(g.llm.calls) == calls_before, "resume started a model turn"

        # Nothing changed: a second reattach reuses the snapshot already at
        # the tail instead of stacking another copy.
        await g.resume_session()
        assert len(g.of_kind("user_message_chunk")) == 1
        history = await g.history()
        assert [m["role"] for m in history] == [
            "system", "user", "assistant", "user",
        ]

        # The next turn's model call sees the refresh in its history.
        await g.prompt(v2.schema.TextContentBlock(text="second"))
        await g.wait_for_idle(3)
        sent = g.llm.calls[1]["messages"]
        assert any(
            expected in as_text(m) for m in sent if m["role"] == "user"
        ), "the resume refresh was not sent to the model"


async def test_resume_refresh_with_replay_is_replayed_not_duplicated(
    tmp_path, monkeypatch
):
    """With ``replayFrom`` the refresh joins the transcript before the replay,
    so the client gets it as part of the replayed history — one user_message
    upsert, not that plus a stray chunk."""
    name = write_ext_module(tmp_path, monkeypatch)
    marker = "EXT-REPLAY"
    config = ext_config(tmp_path, name, marker, resume=True)
    async with gate(tmp_path, [text("answer") + [usage(2)]], config) as g:
        await g.new_session()
        await g.wait_for_idle(1)
        sid = g.session_id
        await g.prompt(v2.schema.TextContentBlock(text="first"))
        await g.wait_for_idle(2)

        await g.resume_session(replay=True)
        expected = f"{marker}:resume:{sid}"
        assert g.of_kind("user_message_chunk") == []
        whole = [u for u in g.of_kind("user_message") if expected in json.dumps(u)]
        assert len(whole) == 1, g.of_kind("user_message")
        history = await g.history()
        assert history[-1]["role"] == "user"
        assert expected in as_text(history[-1])
