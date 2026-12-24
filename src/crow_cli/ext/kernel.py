"""Kernel-process binding of the extension API.

The execute MCP server receives the active extensions on the ``_meta`` rail
(``CrowAgentV2`` -> ``_run_execute`` -> ``_kernel_context`` -> ``_prologue`` ->
``begin_cell(extensions=...)``) and hands them here. This module imports each
extension once per kernel, binds its subtool callables into the model's
namespace, and holds the merged :class:`~crow_cli.ext.KernelHooks` the ``task``
subtool reads.

Module-level state is per IPython kernel process (one kernel per session), so
there is no cross-session leakage. ``reload()`` re-execs ``crow_cli.tools.*``
and re-runs ``begin_cell`` with identity fields only — the extension payload
match below makes the re-run a no-op, and the bound subtool names live in the
user namespace where reload does not touch them.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from . import KernelHooks, LoadedExtension, load_kernel_extensions, merge_kernel_hooks

_state: dict[str, Any] = globals().setdefault("_state", {})


def activate(extensions: dict[str, dict[str, Any]] | None, caller_globals: dict[str, Any]) -> None:
    """Load (once) the extensions named on the rail and bind their subtools.

    Idempotent for the same payload: the host sends the same extension block
    on every cell, and only a changed configuration reloads anything.
    """
    payload = extensions or {}
    key = json.dumps(payload, sort_keys=True, default=str)
    if _state.get("key") == key:
        return
    loaded: dict[str, LoadedExtension] = load_kernel_extensions(payload)
    tools: dict[str, Any] = {}
    for le in loaded.values():
        tools.update(le.tools or {})
    caller_globals.update(tools)
    _state.clear()
    _state["key"] = key
    _state["loaded"] = loaded
    _state["tools"] = tools
    _state["hooks"] = merge_kernel_hooks(loaded)
    # task_tool takes this flag on the first task action after activation and
    # fires task_reconcile once — the kernel-side half of "once per attach".
    _state["reconcile"] = _state["hooks"].task_reconcile is not None
    if tools:
        print(
            f"crow extension: bound subtool(s) {', '.join(sorted(tools))}",
            file=sys.stderr,
        )


def hooks() -> KernelHooks:
    """The merged KernelHooks for this kernel; an empty table when none."""
    return _state.get("hooks") or KernelHooks()


def active() -> dict[str, LoadedExtension]:
    return dict(_state.get("loaded") or {})


def tools() -> dict[str, Any]:
    return dict(_state.get("tools") or {})


def take_reconcile() -> bool:
    """True exactly once per activation that has a task_reconcile hook."""
    if not _state.get("reconcile"):
        return False
    _state["reconcile"] = False
    return True
