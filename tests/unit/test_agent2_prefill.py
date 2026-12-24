"""llama.cpp prefill progress: provider typing, the request flag, stream
detection, the emitter's wire shape, and the TUI's overwriting line.

Hermetic - no LLM, no network. The stream tests use REAL openai SDK chunk
models: ``prompt_progress`` rides in ``model_extra``, which is the actual
path the live stream takes. The emitter tests serialize through the real v2
schema and ``dump_update``; the renderer tests drive the real TerminalClient.
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
import yaml
from acp.experimental.v2 import schema as vs
from openai.types.chat import ChatCompletionChunk
from rich.console import Console

from crow_cli.agent2.emitter import Emitter
from crow_cli.agent2.llm import StreamState, send_request, stream
from crow_cli.client2.main import TerminalClient, dump_update
from crow_cli.config import Config, provider_type_for


# ---------------------------------------------------------------------------
# provider type: config parsing + resolution
# ---------------------------------------------------------------------------


def _type_provider(config_dir, type_="llamacpp", **model_keys):
    config_file = config_dir / "config.yaml"
    data = yaml.safe_load(config_file.read_text())
    data["providers"]["test-provider"]["type"] = type_
    data["models"]["test-model"].update(model_keys)
    config_file.write_text(yaml.dump(data))


def test_provider_type_parses_from_yaml(test_config_dir):
    _type_provider(test_config_dir)
    cfg = Config.load(test_config_dir)
    assert cfg.llm.providers["test-provider"].type == "llamacpp"
    assert provider_type_for(cfg, "test-model-id") == "llamacpp"


def test_provider_type_defaults_to_none(test_config):
    assert test_config.llm.providers["test-provider"].type is None
    assert provider_type_for(test_config, "test-model-id") is None


def test_provider_type_none_for_unknown_model(test_config):
    assert provider_type_for(test_config, "not-in-config") is None


# ---------------------------------------------------------------------------
# send_request: return_progress only for a llamacpp-typed provider
# ---------------------------------------------------------------------------


class FakeLLM:
    """Captures the create() kwargs; returns a sentinel. No network."""

    def __init__(self):
        self.kwargs = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.kwargs = kwargs
        return "RESPONSE"


async def test_llamacpp_request_asks_for_progress(test_config_dir):
    _type_provider(test_config_dir, top_k=20)
    cfg = Config.load(test_config_dir)
    llm = FakeLLM()
    await send_request(llm, [{"role": "user", "content": "hi"}], "test-model-id",
                       [], 100, config=cfg)
    extra = llm.kwargs["extra_body"]
    assert extra["return_progress"] is True
    assert extra["top_k"] == 20  # merged, not replaced


async def test_standard_provider_request_has_no_progress_flag(test_config):
    llm = FakeLLM()
    await send_request(llm, [{"role": "user", "content": "hi"}], "test-model-id",
                       [], 100, config=test_config)
    assert "return_progress" not in (llm.kwargs.get("extra_body") or {})


async def test_configless_request_has_no_progress_flag():
    llm = FakeLLM()
    await send_request(llm, [{"role": "user", "content": "hi"}], "m", [], 100)
    assert "return_progress" not in (llm.kwargs.get("extra_body") or {})


# ---------------------------------------------------------------------------
# stream: prompt_progress detection + done on the first generated token
# ---------------------------------------------------------------------------


def mk_chunk(content=None, reasoning=None, progress=None, tool_name=None,
             reasoning_field="reasoning_content"):
    delta = {}
    if content is not None:
        delta["content"] = content
    if reasoning is not None:
        delta[reasoning_field] = reasoning
    if tool_name is not None:
        delta["tool_calls"] = [{"index": 0, "id": "t1", "type": "function",
                                "function": {"name": tool_name, "arguments": "{}"}}]
    raw = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
           "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
    if progress is not None:
        raw["prompt_progress"] = progress
    return ChatCompletionChunk.model_validate(raw)


async def async_iter(items):
    for item in items:
        yield item


def prog(processed, total=7500, cache=120, time_ms=3200):
    return {"total": total, "cache": cache, "processed": processed, "time_ms": time_ms}


async def test_progress_emitted_and_done_on_first_token():
    chunks = [mk_chunk(progress=prog(3000)), mk_chunk(progress=prog(6000)),
              mk_chunk(content="Hello"), mk_chunk(content=" world")]
    calls, content = [], []

    async def on_prefill(d):
        calls.append(d)

    async def on_content(t):
        content.append(t)

    completion = await stream(async_iter(chunks), StreamState(),
                              on_prefill=on_prefill, on_content=on_content)
    assert len(calls) == 3
    assert calls[0] == prog(3000)
    assert calls[1] == prog(6000)
    assert calls[2] == {**prog(6000), "done": True}
    assert content == ["Hello", " world"]
    assert completion.content == "Hello world"


async def test_no_progress_means_no_prefill_calls():
    chunks = [mk_chunk(content="Hello"), mk_chunk(content=" world")]
    calls = []

    async def on_prefill(d):
        calls.append(d)

    await stream(async_iter(chunks), StreamState(), on_prefill=on_prefill)
    assert calls == []


async def test_progress_after_done_is_ignored():
    chunks = [mk_chunk(progress=prog(3000)), mk_chunk(content="Hi"),
              mk_chunk(progress=prog(7500))]
    calls = []

    async def on_prefill(d):
        calls.append(d)

    await stream(async_iter(chunks), StreamState(), on_prefill=on_prefill)
    assert len(calls) == 2
    assert calls[-1]["done"] is True


async def test_first_tool_call_token_also_ends_prefill():
    chunks = [mk_chunk(progress=prog(3000)), mk_chunk(tool_name="execute")]
    calls = []

    async def on_prefill(d):
        calls.append(d)

    await stream(async_iter(chunks), StreamState(), on_prefill=on_prefill)
    assert calls[-1]["done"] is True


async def test_openrouter_reasoning_field_is_thinking():
    # OpenRouter names the thinking stream `reasoning` (not reasoning_content);
    # it must land in the thinking channel, not vanish.
    chunks = [mk_chunk(reasoning="hmm", reasoning_field="reasoning"),
              mk_chunk(content="4")]
    completion = await stream(async_iter(chunks), StreamState())
    assert completion.thinking == "hmm"
    assert completion.content == "4"


async def test_reasoning_token_ends_prefill():
    chunks = [mk_chunk(progress=prog(3000)), mk_chunk(reasoning="hmm")]
    calls = []

    async def on_prefill(d):
        calls.append(d)

    await stream(async_iter(chunks), StreamState(), on_prefill=on_prefill)
    assert calls[-1]["done"] is True


# ---------------------------------------------------------------------------
# emitter: the wire shape
# ---------------------------------------------------------------------------


class CapturingConn:
    def __init__(self):
        self.updates = []

    async def session_update(self, session_id, update, **kwargs):
        self.updates.append(update)


async def test_prefill_wire_shape():
    conn = CapturingConn()
    await Emitter(conn, "s1").prefill(prog(3000))
    assert dump_update(conn.updates[0]) == {
        "sessionUpdate": "_prefill_progress",
        "processed": 3000, "total": 7500, "cache": 120,
        "timeMs": 3200, "done": False,
    }


async def test_prefill_done_wire_shape():
    conn = CapturingConn()
    await Emitter(conn, "s1").prefill({**prog(7500), "done": True})
    wire = dump_update(conn.updates[0])
    assert wire["done"] is True
    assert wire["processed"] == 7500


async def test_prefill_omits_absent_optional_fields():
    conn = CapturingConn()
    await Emitter(conn, "s1").prefill({"processed": 10, "total": 100})
    wire = dump_update(conn.updates[0])
    assert "cache" not in wire
    assert "timeMs" not in wire
    assert wire["done"] is False


async def test_prefill_is_best_effort():
    class DeadConn:
        async def session_update(self, **kwargs):
            raise ConnectionError("client gone")

    await Emitter(DeadConn(), "s1").prefill(prog(3000))  # must not raise


# ---------------------------------------------------------------------------
# TUI: one overwriting line, finalized on done or the next render
# ---------------------------------------------------------------------------


class Harness:
    """Rich output to StringIO; raw stdout writes caught by capfd."""

    def __init__(self, capfd):
        self.capfd = capfd
        self.rich = io.StringIO()
        self.console = Console(file=self.rich, width=200,
                               force_terminal=False, no_color=True)
        self.client = TerminalClient(self.console)
        self._fd = ""

    @property
    def fd(self):
        self._fd += self.capfd.readouterr().out
        return self._fd


@pytest.fixture
def harness(capfd):
    return Harness(capfd)


def prefill_update(**overrides):
    fields = {"processed": 3000, "total": 7500, "cache": 120, "timeMs": 3200,
              "done": False}
    fields.update(overrides)
    return vs.OtherSessionUpdate(session_update="_prefill_progress", **fields)


def test_prefill_renders_one_overwriting_line(harness):
    harness.client.render(prefill_update())
    out = harness.fd
    assert "prefill 40% (3,000/7,500)" in out
    assert "900 tok/s" in out  # (3000-120) / 3.2s
    assert out.startswith("\r")
    assert not out.endswith("\n")  # still open


def test_prefill_done_finalizes_the_line(harness):
    harness.client.render(prefill_update())
    harness.client.render(prefill_update(processed=7500, done=True))
    assert harness.fd.endswith("\n")
    assert harness.client._prefill_open is False


def test_other_render_finalizes_an_open_prefill_line(harness):
    harness.client.render(prefill_update())
    harness.client.render(
        vs.AgentMessageChunk(message_id="m1", content=vs.TextContentBlock(text="hello"))
    )
    assert "\n" in harness.fd
    assert harness.client._prefill_open is False
    assert "hello" in harness.rich.getvalue()
