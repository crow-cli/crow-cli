"""Extension API: in-process Python hooks an opt-in module plugs into.

An extension is an importable module named in ``config.yaml`` under
``extensions:``. Presence there is the switch — nothing is imported when the
block is absent. Loading asks the module for its hook tables:

* ``agent_hooks(settings) -> AgentHooks`` — called in the ACP agent process;
  fires around the session lifecycle (new / resume / fork / compact / close).
* ``kernel_hooks(settings) -> KernelHooks`` — called in the execute kernel
  process; gates and reports the ``task`` subtool's lifecycle.
* ``kernel_tools(settings) -> dict[str, Callable]`` — subtool callables the
  kernel binds into the model's namespace (the ``todo`` of the Kata adapter).

This is NOT a wire protocol. Crow calls Python functions and gets
:class:`Outcome` values back; tri-state so a *refusal* (a decision, reason shown
to the model) stays distinct from *unavailability* (an outage). A hook that
raises or exceeds its timeout becomes ``unavailable`` at the call site — never
propagated, because a plan service that is down must not crash the harness.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Literal, Optional

#: Default bound on one hook call. A hung adapter must not wedge a cell or a
#: session/new; gates fail closed when it expires.
HOOK_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class ExtensionConfig:
    """One ``extensions:`` entry from config.yaml.

    ``enabled: false`` declares an extension without switching it on, so the
    runtime flags stay overrides: ``--extension NAME`` turns one on for a
    launch, ``--no-extension NAME`` off, ``--no-extensions`` all off.
    """

    name: str
    module: str
    settings: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True


@dataclass(frozen=True)
class Outcome:
    """What every hook returns, and what every gate branches on."""

    status: Literal["accepted", "refused", "unavailable"]
    reason: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def accepted(cls, **data: Any) -> "Outcome":
        return cls("accepted", "", data)

    @classmethod
    def refused(cls, reason: str, **data: Any) -> "Outcome":
        return cls("refused", reason, data)

    @classmethod
    def unavailable(cls, reason: str, **data: Any) -> "Outcome":
        return cls("unavailable", reason, data)


@dataclass(frozen=True)
class SessionRef:
    """One session, as an extension sees it.

    ``session_id`` is the stable wire identity (a fork has its own; compaction
    keeps it). ``agent_id`` names the current generation and changes under
    compaction, which is why the extension is told via ``session_compacted``
    instead of being asked to register the session again.
    """

    session_id: str
    agent_id: str
    cwd: str
    kind: str  # new | resume | fork | compact | close
    parent_session_id: Optional[str] = None
    engine: Any = None


def session_ref(
    session: Any,
    kind: str,
    *,
    engine: Any = None,
    parent_session_id: Optional[str] = None,
) -> SessionRef:
    """Build a SessionRef from an AgentSession-shaped object."""
    from crow_cli.memory import parse_agent_id, wire_session_id

    parent = parent_session_id
    if parent is None:
        try:
            bare, _, fork_idx = parse_agent_id(session.agent_id)
        except ValueError:
            bare, fork_idx = session.session_id, 1
        parent = bare if fork_idx > 1 else None
    return SessionRef(
        session_id=wire_session_id(session.agent_id),
        agent_id=session.agent_id,
        cwd=session.cwd,
        kind=kind,
        parent_session_id=parent,
        engine=engine,
    )


@dataclass(frozen=True)
class TaskIntent:
    """What a task launch is about, before and after it has a task id."""

    owner_session: str
    task_id: Optional[str]
    delegation_id: str
    attempt: int
    plan_item_id: str = ""  # "" = unattached task, no plan item
    prompt: str = ""
    kind: str = "subagent"


@dataclass(frozen=True)
class TaskBinding:
    """A child session bound to the reservation its launch reserved."""

    intent: TaskIntent
    sub_session: str
    reservation: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskRelease:
    """A reservation that is being handed back: launch/bind failed."""

    intent: TaskIntent
    reservation: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True)
class TaskReport:
    """One attempt that reached a terminal state."""

    intent: TaskIntent
    sub_session: str
    status: str  # completed | failed | cancelled
    result: str = ""


@dataclass(frozen=True)
class ReconcileBatch:
    """Attempts the adapter should compare against its own view.

    ``open``: attempts still marked running (a kernel was reset mid-flight).
    ``unreported``: terminal attempts whose report was never acknowledged.
    Entries are plain dicts so the adapter does not import crow's ORM.
    """

    open: list[dict[str, Any]] = field(default_factory=list)
    unreported: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class AgentHooks:
    """Hooks called in the ACP agent process. All optional, all async."""

    session_new: Optional[Callable[[SessionRef], Awaitable[Outcome]]] = None
    session_resume: Optional[Callable[[SessionRef], Awaitable[Outcome]]] = None
    session_fork: Optional[
        Callable[[SessionRef, SessionRef], Awaitable[Outcome]]
    ] = None
    session_close: Optional[Callable[[SessionRef], Awaitable[Outcome]]] = None
    session_compacted: Optional[
        Callable[[SessionRef, SessionRef], Awaitable[Outcome]]
    ] = None


@dataclass
class KernelHooks:
    """Hooks called in the execute kernel around the ``task`` subtool.

    ``task_reserve`` / ``task_bound`` / ``task_check`` are gates: anything but
    ``accepted`` fails closed. Accepted ``task_bound`` and ``task_check`` data
    may include a ``context`` string appended only to that turn's child prompt:
    it must be a string (a non-string turns the gate unavailable), empty
    contributions are dropped, and several extensions' contributions join in
    order. ``task_reserve``'s data is the reservation's own: a ``context`` key
    there is never used as prompt text. ``task_release`` / ``task_report`` /
    ``task_reconcile`` are bookkeeping: their outcome is recorded, never
    allowed to affect delivery of the task's answer.
    """

    task_reserve: Optional[Callable[[TaskIntent], Awaitable[Outcome]]] = None
    task_bound: Optional[Callable[[TaskBinding], Awaitable[Outcome]]] = None
    task_release: Optional[Callable[[TaskRelease], Awaitable[Outcome]]] = None
    task_check: Optional[Callable[[TaskIntent], Awaitable[Outcome]]] = None
    task_report: Optional[Callable[[TaskReport], Awaitable[Outcome]]] = None
    task_reconcile: Optional[Callable[[ReconcileBatch], Awaitable[Outcome]]] = None


@dataclass
class LoadedExtension:
    """One extension after loading, with whichever halves this process asked for."""

    name: str
    config: ExtensionConfig
    agent_hooks: Optional[AgentHooks] = None
    kernel_hooks: Optional[KernelHooks] = None
    tools: dict[str, Callable[..., Any]] = field(default_factory=dict)


async def invoke(
    hook: Optional[Callable[..., Awaitable[Outcome]]],
    *args: Any,
    timeout: float = HOOK_TIMEOUT_S,
) -> Optional[Outcome]:
    """Call one hook, turning any failure into ``Outcome.unavailable``.

    None in, None out (no hook registered). A non-Outcome return is a broken
    extension, not a refusal — same status as a crash.
    """
    if hook is None:
        return None
    try:
        result = hook(*args)
        if not inspect.isawaitable(result):
            return Outcome.unavailable(
                f"{hook!r} returned a non-awaitable {type(result).__name__}"
            )
        outcome = await asyncio.wait_for(result, timeout)
    except TimeoutError:
        return Outcome.unavailable(f"timed out after {timeout}s")
    except Exception as exc:  # noqa: BLE001 — the boundary must not raise
        return Outcome.unavailable(f"{type(exc).__name__}: {exc}")
    if not isinstance(outcome, Outcome):
        return Outcome.unavailable(
            f"hook returned {type(outcome).__name__}, want Outcome"
        )
    return outcome


def context_text(outcome: Optional[Outcome]) -> str:
    """The accepted turn-context string an outcome carries, else ``""``.

    Turn context is model input, so only a real string counts: ``str()`` of a
    misconfigured extension's dict would put its repr in the prompt. The kernel
    gates reject non-string context outright; this is the read side for the
    session seams (new / resume / fork / compact), where a bad value means "no
    context" rather than a broken session.
    """
    if outcome is None or outcome.status != "accepted":
        return ""
    text = outcome.data.get("context")
    if not isinstance(text, str) or not text.strip():
        return ""
    return text


def _module_half(module: Any, attr: str, settings: dict[str, Any]) -> Any:
    factory = getattr(module, attr, None)
    if factory is None:
        return None
    return factory(dict(settings))


def load_agent_extensions(
    configs: dict[str, ExtensionConfig],
) -> dict[str, LoadedExtension]:
    """Import each enabled extension and ask for its agent hooks."""
    loaded: dict[str, LoadedExtension] = {}
    for name, cfg in configs.items():
        module = importlib.import_module(cfg.module)
        loaded[name] = LoadedExtension(
            name=name,
            config=cfg,
            agent_hooks=_module_half(module, "agent_hooks", cfg.settings),
        )
    return loaded


def load_kernel_extensions(
    payload: dict[str, dict[str, Any]],
) -> dict[str, LoadedExtension]:
    """Import each extension named on the kernel rail and ask for its
    kernel hooks and subtools."""
    loaded: dict[str, LoadedExtension] = {}
    for name, entry in (payload or {}).items():
        module_path = entry.get("module")
        if not module_path:
            raise ValueError(f"extension {name!r}: no module in the kernel rail")
        settings = dict(entry.get("settings") or {})
        cfg = ExtensionConfig(name=name, module=module_path, settings=settings)
        module = importlib.import_module(module_path)
        tools = _module_half(module, "kernel_tools", settings) or {}
        if not isinstance(tools, dict):
            raise ValueError(
                f"extension {name!r}: kernel_tools() must return a dict, "
                f"got {type(tools).__name__}"
            )
        loaded[name] = LoadedExtension(
            name=name,
            config=cfg,
            kernel_hooks=_module_half(module, "kernel_hooks", settings),
            tools=tools,
        )
    return loaded


# -- composition across several extensions ----------------------------------


def _collect_context(hooks: list[Any], nargs: int) -> Optional[Callable[..., Awaitable[Outcome]]]:
    if not hooks:
        return None

    async def composite(*args: Any) -> Outcome:
        parts = []
        failure: Optional[Outcome] = None
        for hook in hooks:
            outcome = await invoke(hook, *args)
            if outcome is None:
                continue
            if outcome.status != "accepted":
                # A session still opens/resumes/compacts without this
                # extension's context; keep the failure so the caller logs it.
                if failure is None:
                    failure = outcome
                continue
            ctx = outcome.data.get("context")
            if ctx is None:
                continue
            if not isinstance(ctx, str):
                return Outcome.unavailable("extension context must be a string")
            if ctx.strip():
                parts.append(ctx)
        if parts:
            return Outcome.accepted(context="\n\n".join(parts))
        if failure is not None:
            return failure
        return Outcome.accepted()

    return composite


def _all_ack(hooks: list[Any]) -> Optional[Callable[..., Awaitable[Outcome]]]:
    if not hooks:
        return None

    async def composite(*args: Any) -> Outcome:
        for hook in hooks:
            await invoke(hook, *args)
        return Outcome.accepted()

    return composite


def _gate(hooks: list[Any], *, context: bool = False) -> Optional[Callable[..., Awaitable[Outcome]]]:
    """First non-accepted outcome wins (fail closed); accepted data merges."""
    if not hooks:
        return None

    async def composite(arg: Any) -> Outcome:
        merged: dict[str, Any] = {}
        parts = []
        for hook in hooks:
            outcome = await invoke(hook, arg)
            if outcome is None:
                continue
            if outcome.status != "accepted":
                return outcome
            data = dict(outcome.data)
            if context and "context" in data:
                text = data.pop("context")
                if not isinstance(text, str):
                    return Outcome.unavailable(
                        "extension context must be a string"
                    )
                if text.strip():
                    parts.append(text)
            merged.update(data)
        if parts:
            merged["context"] = "\n\n".join(parts)
        return Outcome.accepted(**merged)

    return composite


def _all_reported(hooks: list[Any]) -> Optional[Callable[..., Awaitable[Outcome]]]:
    """Run every hook; accepted only when all accepted (an ack)."""
    if not hooks:
        return None

    async def composite(arg: Any) -> Outcome:
        first_failure: Optional[Outcome] = None
        merged: dict[str, Any] = {}
        for hook in hooks:
            outcome = await invoke(hook, arg)
            if outcome is None:
                continue
            if outcome.status != "accepted" and first_failure is None:
                first_failure = outcome
            else:
                merged.update(outcome.data)
        if first_failure is not None:
            return first_failure
        return Outcome.accepted(**merged)

    return composite


def merge_agent_hooks(loaded: dict[str, LoadedExtension]) -> AgentHooks:
    tables = [le.agent_hooks for le in loaded.values() if le.agent_hooks is not None]

    def hooks_for(name: str) -> list[Any]:
        return [getattr(t, name) for t in tables if getattr(t, name, None) is not None]

    return AgentHooks(
        session_new=_collect_context(hooks_for("session_new"), 1),
        session_resume=_collect_context(hooks_for("session_resume"), 1),
        session_fork=_collect_context(hooks_for("session_fork"), 2),
        session_close=_all_ack(hooks_for("session_close")),
        session_compacted=_collect_context(hooks_for("session_compacted"), 2),
    )


def merge_kernel_hooks(loaded: dict[str, LoadedExtension]) -> KernelHooks:
    tables = [le.kernel_hooks for le in loaded.values() if le.kernel_hooks is not None]

    def hooks_for(name: str) -> list[Any]:
        return [getattr(t, name) for t in tables if getattr(t, name, None) is not None]

    return KernelHooks(
        task_reserve=_gate(hooks_for("task_reserve")),
        task_bound=_gate(hooks_for("task_bound"), context=True),
        task_check=_gate(hooks_for("task_check"), context=True),
        task_release=_all_reported(hooks_for("task_release")),
        task_report=_all_reported(hooks_for("task_report")),
        task_reconcile=_all_reported(hooks_for("task_reconcile")),
    )
