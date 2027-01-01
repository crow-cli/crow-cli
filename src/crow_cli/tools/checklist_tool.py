"""checklist — the answer ledger: what the user asked, ticked off with evidence.

A nine-part question is answered by nine answers. It is not answered by the
four parts the model found interesting, however good those four are. That gap
is not a knowledge gap — the observations are already in the transcript — it is
a bookkeeping gap: the questions sit at the top of a hundred-message history
and the tool outputs that answer them are scattered through the middle.

So this is the bookkeeping, as a tool:

    checklist.set([...])            the questions, verbatim, one per item
    checklist.tick(3, "evidence")   an item answered, with the line that proves it
    checklist.audit()               what is still open — printed, not remembered
    checklist.render()              the answer skeleton: item -> evidence

The ledger is a file in the temp dir, not module state: ``reload()`` re-executes
this module and a kernel reset discards the namespace, and a ledger that dies
with either is a ledger nobody writes to twice.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .register import subtool
from .results import ChecklistError, ChecklistResult

_OPEN = "[ ]"
_DONE = "[x]"


def _path() -> Path:
    return Path(os.environ.get("CROW_CHECKLIST") or Path(tempfile.gettempdir()) / "crow_checklist.json")


def _load() -> list[dict]:
    path = _path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _save(items: list[dict]) -> None:
    path = _path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _resolve(items: list[dict], key) -> int:
    """Index (0-based) for an item key: a 1-based number or a substring."""
    text = str(key).strip()
    if text.isdigit():
        n = int(text)
        if 1 <= n <= len(items):
            return n - 1
        raise ChecklistError(f"no item {n}: the ledger has {len(items)}")
    matches = [i for i, it in enumerate(items) if text.lower() in it["item"].lower()]
    if not matches:
        raise ChecklistError(f"no item matching {text!r}")
    if len(matches) > 1:
        raise ChecklistError(
            f"{len(matches)} items match {text!r} — use the number: "
            + ", ".join(str(i + 1) for i in matches)
        )
    return matches[0]


def _rows(items: list[dict]) -> str:
    lines = []
    for i, it in enumerate(items, 1):
        mark = _DONE if it.get("evidence") else _OPEN
        lines.append(f"{mark} {i}. {it['item']}")
        if it.get("evidence"):
            for ln in str(it["evidence"]).splitlines():
                lines.append(f"      {ln}")
    return "\n".join(lines)


class Checklist:
    """See the module docstring. Every method returns the ledger as text."""

    @staticmethod
    @subtool(tool="checklist", mode="set")
    async def set(items: list[str] | str) -> ChecklistResult:
        """Record the questions the user asked — the answer's table of contents.

        Args:
            items: one item per question or required observation, in the order
                the user asked them. A single string is split on newlines.
                Replaces any previous ledger.
        """
        if isinstance(items, str):
            items = [ln.strip(" -*\t") for ln in items.splitlines() if ln.strip(" -*\t")]
        clean = [str(x).strip() for x in items or () if str(x).strip()]
        if not clean:
            raise ChecklistError("checklist.set needs at least one item")
        rows = [{"item": x, "evidence": ""} for x in clean]
        _save(rows)
        return ChecklistResult(
            text=f"recorded {len(rows)} items\n" + _rows(rows), open_items=len(rows)
        )

    @staticmethod
    @subtool(tool="checklist", mode="tick")
    async def tick(key: int | str, evidence: str) -> ChecklistResult:
        """Mark an item answered, with the evidence that proves it.

        Args:
            key: the item's 1-based number, or a substring unique to it.
            evidence: the concrete thing that answers it — the command and the
                line it printed, the identifier and the file:line, the number
                with its unit. This is what the final answer will quote, so
                quote rather than describe.
        """
        rows = _load()
        if not rows:
            raise ChecklistError("no checklist yet — call checklist.set(items=[...]) first")
        evidence = str(evidence).strip()
        if not evidence:
            raise ChecklistError("checklist.tick needs evidence= — what proves this item")
        i = _resolve(rows, key)
        rows[i]["evidence"] = evidence
        _save(rows)
        open_items = sum(1 for r in rows if not r["evidence"])
        return ChecklistResult(
            text=_rows(rows) + f"\n\n{len(rows) - open_items}/{len(rows)} answered, {open_items} open",
            open_items=open_items,
        )

    @staticmethod
    @subtool(tool="checklist", mode="audit")
    async def audit() -> ChecklistResult:
        """Print the ledger: which items are answered, which are still open."""
        rows = _load()
        if not rows:
            raise ChecklistError("no checklist yet — call checklist.set(items=[...]) first")
        open_items = sum(1 for r in rows if not r["evidence"])
        tail = (
            "every item is answered"
            if not open_items
            else f"{open_items} OPEN — answer these before you finish"
        )
        return ChecklistResult(text=_rows(rows) + f"\n\n{len(rows) - open_items}/{len(rows)} answered, {tail}", open_items=open_items)

    @staticmethod
    @subtool(tool="checklist", mode="render")
    async def render() -> ChecklistResult:
        """The answer skeleton: every item, in order, with its evidence under it."""
        rows = _load()
        if not rows:
            raise ChecklistError("no checklist yet — call checklist.set(items=[...]) first")
        lines = []
        for i, it in enumerate(rows, 1):
            lines.append(f"{i}. {it['item']}")
            lines.append("   " + (it.get("evidence") or "[OPEN — not answered]"))
            lines.append("")
        open_items = sum(1 for r in rows if not r["evidence"])
        return ChecklistResult(text="\n".join(lines).rstrip(), open_items=open_items)


checklist = Checklist
