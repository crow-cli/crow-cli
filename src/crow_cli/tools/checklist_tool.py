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
import re
import tempfile
from pathlib import Path

from .register import subtool
from .results import ChecklistError, ChecklistResult

_OPEN = "[ ]"
_DONE = "[x]"


def _path() -> Path:
    return Path(os.environ.get("CROW_CHECKLIST") or Path(tempfile.gettempdir()) / "crow_checklist.json")


def _load() -> tuple[list[dict], list[str]]:
    path = _path()
    if not path.exists():
        return [], []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    if isinstance(data, list):  # a v1 ledger: a bare list of items
        return [r for r in data if isinstance(r, dict)], []
    if isinstance(data, dict):
        return list(data.get("items") or []), [str(n) for n in (data.get("notes") or [])]
    return [], []


def _save(items: list[dict], notes: list[str] | None = None) -> None:
    path = _path()
    tmp = path.with_suffix(".tmp")
    payload = {"items": items, "notes": list(notes or [])}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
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


#: Words that carry no evidence — a reader does not look for them.
_STOP = frozenset("""
about after before been being could doing done each else even every first from
have just like made make many more most much must need only other over same
should some such take than that their them then there these they thing think
those time under until very want were what when where which while will with
would your
""".split())

_SPAN_RE = re.compile(r"`([^`\n]{2,})`")
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[./][A-Za-z0-9_]+)*|\d+(?:\.\d+)?")


def _evidence_terms(evidence: str) -> list[str]:
    """The terms in an evidence string a reader could look for in an answer.

    Backticked spans verbatim; otherwise what a reader can grep for — snake_case
    identifiers, dotted paths, camelCase and numbers. Prose gets dropped: an
    evidence sentence of ordinary words is not evidence.
    """
    terms: list[str] = [s.strip() for s in _SPAN_RE.findall(evidence)]
    for tok in _TOKEN_RE.findall(evidence):
        if len(tok) < 4 or tok.lower() in _STOP:
            continue
        if any(c in tok for c in "._/") or any(c.isupper() for c in tok[1:]) or tok[0].isdigit():
            terms.append(tok)
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


class Checklist:
    """See the module docstring. Every method returns the ledger as text."""

    @staticmethod
    @subtool(tool="checklist", mode="set")
    async def set(items: list[str] | str) -> ChecklistResult:
        """Record the questions the user asked — the answer's table of contents.

        Args:
            items: one item per question or required observation, in the order
                the user asked them. A single string is split on newlines.
                Replaces any previous items; the notes (what you saw) are kept.
        """
        if isinstance(items, str):
            items = [ln.strip(" -*\t") for ln in items.splitlines() if ln.strip(" -*\t")]
        clean = [str(x).strip() for x in items or () if str(x).strip()]
        if not clean:
            raise ChecklistError("checklist.set needs at least one item")
        rows = [{"item": x, "evidence": ""} for x in clean]
        _items, notes = _load()
        _save(rows, notes)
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
        rows, notes = _load()
        if not rows:
            raise ChecklistError("no checklist yet — call checklist.set(items=[...]) first")
        evidence = str(evidence).strip()
        if not evidence:
            raise ChecklistError("checklist.tick needs evidence= — what proves this item")
        i = _resolve(rows, key)
        rows[i]["evidence"] = evidence
        _save(rows, notes)
        open_items = sum(1 for r in rows if not r["evidence"])
        return ChecklistResult(
            text=_rows(rows) + f"\n\n{len(rows) - open_items}/{len(rows)} answered, {open_items} open",
            open_items=open_items,
        )

    @staticmethod
    @subtool(tool="checklist", mode="audit")
    async def audit(answer: str | None = None) -> ChecklistResult:
        """Print the ledger: which items are answered, which are still open.

        Args:
            answer: your draft final message. When given, every evidence term
                the draft does not contain is listed, item by item — the facts
                you verified and then left out of the answer. This is the
                check for the failure that costs the most: the observation is
                in the transcript, the sentence is not in the answer.
        """
        rows, notes = _load()
        if not rows:
            raise ChecklistError("no checklist yet — call checklist.set(items=[...]) first")
        open_items = sum(1 for r in rows if not r["evidence"])
        tail = (
            "every item is answered"
            if not open_items
            else f"{open_items} OPEN — answer these before you finish"
        )
        text = _rows(rows) + f"\n\n{len(rows) - open_items}/{len(rows)} answered, {tail}"
        if answer is not None:
            draft = str(answer).lower()
            lines = []
            for i, it in enumerate(rows, 1):
                missing = [t for t in _evidence_terms(it.get("evidence") or "")
                           if t.lower() not in draft]
                if missing:
                    lines.append(f"{i}. " + ", ".join(missing[:8]))
            text += (
                "\n\nEVIDENCE NOT IN THE DRAFT:\n" + "\n".join(lines)
                if lines
                else "\n\nevery ticked evidence term appears in the draft"
            )
            unquoted = [
                n for n in notes
                if any(t.lower() not in draft for t in _evidence_terms(n))
            ]
            if unquoted:
                text += "\n\nNOTES NOT IN THE DRAFT:\n" + "\n".join(
                    f"- {n[:160]}" for n in unquoted
                )
        return ChecklistResult(text=text, open_items=open_items)

    @staticmethod
    @subtool(tool="checklist", mode="note")
    async def note(fact: str) -> ChecklistResult:
        """Record one observation, in the literal form you would quote it.

        The ledger of what you SAW, as distinct from what the user ASKED: a
        value, a status line, an error, a path. It lives in the same file as
        the items, so it survives a compaction too, and
        ``checklist.audit(answer=<draft>)`` names the notes whose terms the
        draft does not contain. One fact per call.

        Args:
            fact: the observation, verbatim — "GET /auth/login -> 200
                text/html <form name=email>", "rc=1 No module named
                kittens.icat.__main__; 'kittens.icat' is a package and cannot
                be directly executed".
        """
        items, notes = _load()
        fact = str(fact).strip()
        if not fact:
            raise ChecklistError("checklist.note needs a fact")
        notes.append(fact)
        _save(items, notes)
        return ChecklistResult(
            text=f"noted ({len(notes)}):\n" + "\n".join(f"- {n}" for n in notes)
        )

    @staticmethod
    @subtool(tool="checklist", mode="render")
    async def render() -> ChecklistResult:
        """The answer skeleton: every item, in order, with its evidence under it."""
        rows, _notes = _load()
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
