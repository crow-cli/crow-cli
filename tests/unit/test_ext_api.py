"""The extension API: outcomes, hook composition, config parsing, the rail.

Every hook returns a tri-state ``Outcome``; ``invoke`` is the boundary that
turns a raise, a timeout or a wrong return type into ``unavailable`` — never
into an exception or a refusal. Composites across several extensions fail
closed at gates (first non-accepted wins) and fail open on context (merge what
was accepted). These are the properties the rest of the seams assume.
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

from crow_cli.client2.subagent import agent_argv
from crow_cli.config.config import Config, parse_extensions
from crow_cli.config.default.defaults import SYSTEM_PROMPT
from crow_cli.ext import (
    AgentHooks,
    ExtensionConfig,
    KernelHooks,
    Outcome,
    ReconcileBatch,
    SessionRef,
    TaskIntent,
    context_text,
    invoke,
    load_agent_extensions,
    load_kernel_extensions,
    merge_agent_hooks,
    merge_kernel_hooks,
    session_ref,
)
from crow_cli.agent.prompt import render_template
from crow_cli.memory.ids import build_agent_id


def fake_module(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


@pytest.fixture(autouse=True)
def _drop_fake_modules():
    from crow_cli.ext import kernel as ext_kernel
    from crow_cli.tools import register

    before = set(sys.modules)
    saved_state = dict(ext_kernel._state)
    ext_kernel._state.clear()
    yield
    for name in set(sys.modules) - before:
        if name.startswith("fake_ext_unit_"):
            sys.modules.pop(name, None)
    ext_kernel._state.clear()
    ext_kernel._state.update(saved_state)
    # begin_cell keeps the last payload; a test that set one must not leak it
    # into every later begin_cell in this process.
    register._extensions = None


# ---------------------------------------------------------------------------
# Outcome + invoke
# ---------------------------------------------------------------------------


def test_outcome_tri_state_constructors():
    assert Outcome.accepted(x=1).status == "accepted"
    assert Outcome.accepted(x=1).data == {"x": 1}
    refused = Outcome.refused("closed")
    assert (refused.status, refused.reason) == ("refused", "closed")
    down = Outcome.unavailable("daemon down")
    assert (down.status, down.reason) == ("unavailable", "daemon down")


@pytest.mark.asyncio
async def test_invoke_passes_through_none_and_accepted():
    assert await invoke(None) is None

    async def ok(*args):
        return Outcome.accepted(context="hello")

    outcome = await invoke(ok, "arg")
    assert outcome.status == "accepted"
    assert outcome.data["context"] == "hello"


@pytest.mark.asyncio
async def test_invoke_turns_crash_timeout_and_wrong_type_into_unavailable():
    async def boom():
        raise RuntimeError("kaput")

    assert (await invoke(boom)).status == "unavailable"
    assert "kaput" in (await invoke(boom)).reason

    async def slow():
        await asyncio.sleep(1)
        return Outcome.accepted()

    timed = await invoke(slow, timeout=0.01)
    assert timed.status == "unavailable"
    assert "timed out" in timed.reason

    async def wrong():
        return {"status": "accepted"}

    bad = await invoke(wrong)
    assert bad.status == "unavailable"
    assert "want Outcome" in bad.reason

    def sync_fn():
        return Outcome.accepted()

    non_awaitable = await invoke(sync_fn)
    assert non_awaitable.status == "unavailable"
    assert "non-awaitable" in non_awaitable.reason


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_hooks_merge_accepted_contexts_and_skip_refusals():
    async def a(_ref):
        return Outcome.accepted(context="first")

    async def b(_ref):
        return Outcome.refused("nope")

    async def c(_ref):
        return Outcome.accepted(context="second")

    mod_a = fake_module(
        "fake_ext_unit_a",
        agent_hooks=lambda s: AgentHooks(session_new=a),
    )
    mod_c = fake_module(
        "fake_ext_unit_c",
        agent_hooks=lambda s: AgentHooks(session_new=c),
    )
    loaded = load_agent_extensions(
        {
            "a": ExtensionConfig(name="a", module=mod_a.__name__),
            "c": ExtensionConfig(name="c", module=mod_c.__name__),
        }
    )
    hooks = merge_agent_hooks(loaded)
    outcome = await hooks.session_new(SessionRef("s", "s", "/tmp", "new"))
    assert outcome.status == "accepted"
    assert outcome.data["context"] == "first\n\nsecond"


@pytest.mark.asyncio
async def test_gate_hooks_fail_closed_on_first_non_accepted():
    calls = []

    async def allow(intent):
        calls.append("allow")
        return Outcome.accepted(a=1)

    async def refuse(intent):
        calls.append("refuse")
        return Outcome.refused("item closed")

    async def never(intent):
        calls.append("never")
        return Outcome.accepted()

    mod = fake_module(
        "fake_ext_unit_gate",
        kernel_hooks=lambda s: KernelHooks(task_reserve=allow),
    )
    mod2 = fake_module(
        "fake_ext_unit_gate2",
        kernel_hooks=lambda s: KernelHooks(task_reserve=refuse),
    )
    mod3 = fake_module(
        "fake_ext_unit_gate3",
        kernel_hooks=lambda s: KernelHooks(task_reserve=never),
    )
    loaded = load_kernel_extensions(
        {
            "one": {"module": mod.__name__},
            "two": {"module": mod2.__name__},
            "three": {"module": mod3.__name__},
        }
    )
    hooks = merge_kernel_hooks(loaded)
    outcome = await hooks.task_reserve(TaskIntent("s", None, "d", 1))
    assert outcome.status == "refused"
    assert outcome.reason == "item closed"
    assert calls == ["allow", "refuse"]


@pytest.mark.asyncio
async def test_gate_merges_accepted_data_from_every_extension():
    async def reserve(intent):
        return Outcome.accepted(context={"id": 1})

    async def allow_a(arg):
        return Outcome.accepted(a=1, context="steps")

    async def allow_b(arg):
        return Outcome.accepted(b=2, context="notes")

    mod = fake_module(
        "fake_ext_unit_merge1",
        kernel_hooks=lambda s: KernelHooks(
            task_reserve=reserve, task_bound=allow_a, task_check=allow_a
        ),
    )
    mod2 = fake_module(
        "fake_ext_unit_merge2",
        kernel_hooks=lambda s: KernelHooks(task_bound=allow_b, task_check=allow_b),
    )
    hooks = merge_kernel_hooks(
        load_kernel_extensions(
            {
                "a": {"module": mod.__name__},
                "b": {"module": mod2.__name__},
            }
        )
    )
    intent = TaskIntent("s", None, "d", 1)
    reservation = await hooks.task_reserve(intent)
    assert reservation.data == {"context": {"id": 1}}
    for outcome in (await hooks.task_bound(None), await hooks.task_check(intent)):
        assert outcome.status == "accepted"
        assert outcome.data == {"a": 1, "b": 2, "context": "steps\n\nnotes"}


@pytest.mark.asyncio
async def test_report_bookkeeping_runs_all_and_acks_only_when_all_accept():
    seen = []

    async def ok(report):
        seen.append("ok")
        return Outcome.accepted()

    async def down(report):
        seen.append("down")
        return Outcome.unavailable("daemon down")

    mod = fake_module(
        "fake_ext_unit_rep1",
        kernel_hooks=lambda s: KernelHooks(task_report=ok),
    )
    mod2 = fake_module(
        "fake_ext_unit_rep2",
        kernel_hooks=lambda s: KernelHooks(task_report=down),
    )
    hooks = merge_kernel_hooks(
        load_kernel_extensions(
            {"ok": {"module": mod.__name__}, "down": {"module": mod2.__name__}}
        )
    )
    outcome = await hooks.task_report(None)
    assert outcome.status == "unavailable"
    assert seen == ["ok", "down"]


@pytest.mark.asyncio
async def test_context_hooks_drop_blank_contributions_and_require_strings():
    async def blank(_ref):
        return Outcome.accepted(context="   ")

    async def real(_ref):
        return Outcome.accepted(context="steps")

    mod_a = fake_module(
        "fake_ext_unit_ctx_a",
        agent_hooks=lambda s: AgentHooks(session_resume=blank),
    )
    mod_b = fake_module(
        "fake_ext_unit_ctx_b",
        agent_hooks=lambda s: AgentHooks(session_resume=real),
    )
    hooks = merge_agent_hooks(
        load_agent_extensions(
            {
                "a": ExtensionConfig(name="a", module=mod_a.__name__),
                "b": ExtensionConfig(name="b", module=mod_b.__name__),
            }
        )
    )
    outcome = await hooks.session_resume(SessionRef("s", "a", "/tmp", "resume"))
    assert outcome.status == "accepted"
    assert outcome.data["context"] == "steps"


@pytest.mark.asyncio
async def test_context_hooks_turn_a_non_string_context_into_unavailable():
    async def bad(_ref):
        return Outcome.accepted(context={"steps": 1})

    mod = fake_module(
        "fake_ext_unit_ctx_bad",
        agent_hooks=lambda s: AgentHooks(session_resume=bad),
    )
    hooks = merge_agent_hooks(
        load_agent_extensions(
            {"bad": ExtensionConfig(name="bad", module=mod.__name__)}
        )
    )
    outcome = await hooks.session_resume(SessionRef("s", "a", "/tmp", "resume"))
    assert outcome.status == "unavailable"
    assert outcome.reason == "extension context must be a string"


@pytest.mark.asyncio
async def test_context_hooks_keep_a_failure_only_when_nothing_was_accepted():
    async def refused(_ref):
        return Outcome.refused("no plan")

    async def accepted(_ref):
        return Outcome.accepted(context="snapshot")

    mod_r = fake_module(
        "fake_ext_unit_ctx_refused",
        agent_hooks=lambda s: AgentHooks(session_resume=refused),
    )
    only = merge_agent_hooks(
        load_agent_extensions({"r": ExtensionConfig(name="r", module=mod_r.__name__)})
    )
    outcome = await only.session_resume(SessionRef("s", "a", "/tmp", "resume"))
    assert (outcome.status, outcome.reason) == ("refused", "no plan")

    mod_a = fake_module(
        "fake_ext_unit_ctx_ok",
        agent_hooks=lambda s: AgentHooks(session_resume=accepted),
    )
    both = merge_agent_hooks(
        load_agent_extensions(
            {
                "a": ExtensionConfig(name="a", module=mod_a.__name__),
                "r": ExtensionConfig(name="r", module=mod_r.__name__),
            }
        )
    )
    outcome = await both.session_resume(SessionRef("s", "a", "/tmp", "resume"))
    assert outcome.status == "accepted"
    assert outcome.data["context"] == "snapshot"


@pytest.mark.asyncio
async def test_gate_drops_blank_context_and_rejects_a_non_string():
    async def blank(arg):
        return Outcome.accepted(a=1, context="  ")

    async def real(arg):
        return Outcome.accepted(b=2, context="steps")

    mod = fake_module(
        "fake_ext_unit_gctx1",
        kernel_hooks=lambda s: KernelHooks(task_bound=blank),
    )
    mod2 = fake_module(
        "fake_ext_unit_gctx2",
        kernel_hooks=lambda s: KernelHooks(task_bound=real),
    )
    hooks = merge_kernel_hooks(
        load_kernel_extensions(
            {"a": {"module": mod.__name__}, "b": {"module": mod2.__name__}}
        )
    )
    outcome = await hooks.task_bound(None)
    assert outcome.status == "accepted"
    assert outcome.data == {"a": 1, "b": 2, "context": "steps"}

    async def bad(arg):
        return Outcome.accepted(a=1, context={"x": 1})

    mod3 = fake_module(
        "fake_ext_unit_gctx3",
        kernel_hooks=lambda s: KernelHooks(task_bound=bad),
    )
    hooks3 = merge_kernel_hooks(
        load_kernel_extensions({"bad": {"module": mod3.__name__}})
    )
    outcome = await hooks3.task_bound(None)
    assert outcome.status == "unavailable"
    assert outcome.reason == "extension context must be a string"


@pytest.mark.asyncio
async def test_gate_refusal_after_earlier_context_refuses_the_whole_gate():
    async def allow(arg):
        return Outcome.accepted(context="steps", a=1)

    async def refuse(arg):
        return Outcome.refused("item closed")

    mod = fake_module(
        "fake_ext_unit_grefuse1",
        kernel_hooks=lambda s: KernelHooks(task_bound=allow),
    )
    mod2 = fake_module(
        "fake_ext_unit_grefuse2",
        kernel_hooks=lambda s: KernelHooks(task_bound=refuse),
    )
    hooks = merge_kernel_hooks(
        load_kernel_extensions(
            {"a": {"module": mod.__name__}, "b": {"module": mod2.__name__}}
        )
    )
    outcome = await hooks.task_bound(None)
    assert outcome.status == "refused"
    assert outcome.reason == "item closed"
    assert outcome.data == {}


def test_context_text_reads_only_accepted_nonblank_strings():
    assert context_text(None) == ""
    assert context_text(Outcome.refused("no")) == ""
    assert context_text(Outcome.unavailable("down")) == ""
    assert context_text(Outcome.accepted()) == ""
    assert context_text(Outcome.accepted(context="   ")) == ""
    assert context_text(Outcome.accepted(context={"x": 1})) == ""
    assert context_text(Outcome.accepted(context="snapshot")) == "snapshot"


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def test_load_kernel_extensions_passes_settings_and_requires_module():
    got = {}

    def kernel_tools(settings):
        got["tools"] = settings
        return {"probe": lambda: None}

    def kernel_hooks(settings):
        got["hooks"] = settings
        return KernelHooks()

    mod = fake_module(
        "fake_ext_unit_kernel", kernel_tools=kernel_tools, kernel_hooks=kernel_hooks
    )
    loaded = load_kernel_extensions(
        {"probe": {"module": mod.__name__, "settings": {"k": "v"}}}
    )
    assert got == {"tools": {"k": "v"}, "hooks": {"k": "v"}}
    assert set(loaded["probe"].tools) == {"probe"}
    assert loaded["probe"].kernel_hooks is not None

    with pytest.raises(ValueError, match="no module"):
        load_kernel_extensions({"x": {"settings": {}}})

    bad = fake_module("fake_ext_unit_bad", kernel_tools=lambda s: ["not", "a", "dict"])
    with pytest.raises(ValueError, match="must return a dict"):
        load_kernel_extensions({"bad": {"module": bad.__name__}})


def test_load_agent_extensions_calls_factory_with_settings_copy():
    seen = {}

    def agent_hooks(settings):
        seen.update(settings)
        return AgentHooks()

    mod = fake_module("fake_ext_unit_agent", agent_hooks=agent_hooks)
    loaded = load_agent_extensions(
        {"a": ExtensionConfig(name="a", module=mod.__name__, settings={"x": 1})}
    )
    assert seen == {"x": 1}
    assert loaded["a"].agent_hooks is not None
    assert loaded["a"].kernel_hooks is None


# ---------------------------------------------------------------------------
# SessionRef
# ---------------------------------------------------------------------------


class _Session:
    def __init__(self, agent_id, cwd="/work"):
        self.agent_id = agent_id
        self.cwd = cwd


def test_session_ref_trunk_and_fork():
    trunk = session_ref(_Session(build_agent_id("brave-otter", 1, 1)), "new")
    assert trunk.session_id == "brave-otter"
    assert trunk.agent_id == "brave-otter-1-1"
    assert trunk.parent_session_id is None
    assert trunk.kind == "new"

    fork_id = build_agent_id("brave-otter", 2, 2)
    fork = session_ref(_Session(fork_id), "fork")
    assert fork.session_id == fork_id
    assert fork.parent_session_id == "brave-otter"

    mid = session_ref(_Session(build_agent_id("brave-otter", 2, 1)), "compact")
    assert mid.session_id == "brave-otter"
    assert mid.agent_id == "brave-otter-2-1"


# ---------------------------------------------------------------------------
# Config: parse_extensions, active_extensions, flags, extension_payload
# ---------------------------------------------------------------------------


def test_parse_extensions_reads_module_settings_and_enabled():
    parsed = parse_extensions(
        {
            "kata": {
                "module": "crow_cli.ext.kata",
                "settings": {"actor": "thomas"},
            },
            "off": {"module": "x.y", "enabled": False},
        }
    )
    assert parsed["kata"] == ExtensionConfig(
        name="kata",
        module="crow_cli.ext.kata",
        settings={"actor": "thomas"},
        enabled=True,
    )
    assert parsed["off"].enabled is False
    assert parse_extensions(None) == {}


def test_parse_extensions_rejects_bad_shapes():
    with pytest.raises(ValueError, match="must be a mapping"):
        parse_extensions(["kata"])
    with pytest.raises(ValueError, match="module"):
        parse_extensions({"kata": {"settings": {}}})


def _config_with(extensions, **kw) -> Config:
    return Config(
        config_dir=Path("/tmp"),
        extensions=parse_extensions(extensions),
        **kw,
    )


def test_active_extensions_presence_is_the_switch_and_flags_override():
    declared = {
        "kata": {"module": "m.kata"},
        "other": {"module": "m.other", "enabled": False},
    }
    cfg = _config_with(declared)
    assert set(cfg.active_extensions()) == {"kata"}

    cfg = _config_with(declared, no_extensions=True)
    assert cfg.active_extensions() == {}

    cfg = _config_with(declared, extensions_on=["other"])
    assert set(cfg.active_extensions()) == {"kata", "other"}

    cfg = _config_with(declared, extensions_off=["kata"])
    assert cfg.active_extensions() == {}

    cfg = _config_with(
        declared, extensions_on=["other"], extensions_off=["other"]
    )
    assert set(cfg.active_extensions()) == {"kata"}

    cfg = _config_with(declared, extensions_on=["nope"])
    with pytest.raises(ValueError, match="unknown extension"):
        cfg.active_extensions()


def test_extension_payload_is_module_plus_settings():
    cfg = _config_with(
        {"kata": {"module": "crow_cli.ext.kata", "settings": {"actor": "t"}}}
    )
    assert cfg.extension_payload() == {
        "kata": {"module": "crow_cli.ext.kata", "settings": {"actor": "t"}}
    }


def test_a_child_agent_never_inherits_extensions():
    argv = agent_argv(model="m")
    assert "--no-extensions" in argv


# ---------------------------------------------------------------------------
# The prompt template: extension_context block
# ---------------------------------------------------------------------------


def _render(**overrides) -> str:
    context = {
        "session_id": "test-session",
        "workspace": "/work",
        "display_tree": "/work",
        "agents_full": [],
        "agents_catalog": [],
        "skills": [],
        "skills_dir": "/x/skills",
        "skills_roots": ["/x/skills"],
    }
    context.update(overrides)
    return render_template(SYSTEM_PROMPT, **context)


def test_prompt_renders_extension_context_only_when_present():
    plain = _render()
    assert "<EXTENSION_CONTEXT>" not in plain

    with_ctx = _render(extension_context="PLAN SNAPSHOT")
    assert "<EXTENSION_CONTEXT>" in with_ctx
    assert "PLAN SNAPSHOT" in with_ctx
    assert with_ctx.index("<EXTENSION_CONTEXT>") < with_ctx.index("<HARNESS>")


# ---------------------------------------------------------------------------
# The kernel rail: begin_cell(extensions=...) binds subtools
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_ext_state():
    from crow_cli.ext import kernel as ext_kernel

    saved = dict(ext_kernel._state)
    ext_kernel._state.clear()
    yield ext_kernel
    ext_kernel._state.clear()
    ext_kernel._state.update(saved)


def test_begin_cell_binds_extension_subtools_into_the_caller_namespace(clean_ext_state):
    calls = {"tools": 0}
    seen = {}

    async def reserve(intent):
        seen["reserve"] = intent
        return Outcome.accepted()

    def kernel_tools(settings):
        calls["tools"] += 1
        return {"probe_tool": lambda: settings["tag"]}

    mod = fake_module(
        "fake_ext_unit_rail",
        kernel_tools=kernel_tools,
        kernel_hooks=lambda s: KernelHooks(task_reserve=reserve),
    )
    payload = {
        "probe": {"module": mod.__name__, "settings": {"tag": "T"}},
    }
    ns: dict = {}
    exec(
        "from crow_cli.tools.register import begin_cell\n"
        f"begin_cell(session_id='s1', extensions={payload!r})\n",
        ns,
    )
    assert "probe_tool" in ns
    assert ns["probe_tool"]() == "T"
    # the merged KernelHooks are live for the task subtool
    assert clean_ext_state.hooks().task_reserve is not None
    # one reconcile flag per activation that has a task_reconcile hook: none here
    assert clean_ext_state.take_reconcile() is False

    # same payload on the next cell: activate is a no-op, nothing reloaded
    exec(
        "from crow_cli.tools.register import begin_cell\n"
        "begin_cell(session_id='s1', db_uri=None)\n",
        ns,
    )
    assert calls["tools"] == 1
    assert ns["probe_tool"]() == "T"


def test_activation_with_task_reconcile_sets_the_once_flag(clean_ext_state):
    async def reconcile(batch):
        return Outcome.accepted()

    mod = fake_module(
        "fake_ext_unit_reconcile",
        kernel_hooks=lambda s: KernelHooks(task_reconcile=reconcile),
    )
    payload = {"rec": {"module": mod.__name__, "settings": {}}}
    ns: dict = {}
    exec(
        "from crow_cli.tools.register import begin_cell\n"
        f"begin_cell(session_id='s1', extensions={payload!r})\n",
        ns,
    )
    assert clean_ext_state.take_reconcile() is True
    assert clean_ext_state.take_reconcile() is False


def test_a_broken_extension_module_fails_open_for_the_cell(clean_ext_state, capsys):
    payload = {"probe": {"module": "fake_ext_unit_does_not_exist"}}
    ns: dict = {}
    exec(
        "from crow_cli.tools.register import begin_cell\n"
        f"begin_cell(session_id='s1', extensions={payload!r})\n",
        ns,
    )
    # fail-open: identity is still stamped and the error is loud on stderr
    from crow_cli.tools.register import current_cell

    cell = current_cell()
    assert cell is not None and cell.session_id == "s1"
    assert "probe_tool" not in ns
    assert "extension activation failed" in capsys.readouterr().err


def test_begin_cell_without_extensions_binds_nothing(clean_ext_state):
    ns: dict = {}
    exec(
        "from crow_cli.tools.register import begin_cell\n"
        "begin_cell(session_id='s1')\n",
        ns,
    )
    assert "probe_tool" not in ns
    assert clean_ext_state.hooks().task_reserve is None
