"""The answer ledger — what the user asked, ticked off with evidence.

``checklist`` exists because the failure it prevents is not a knowledge gap:
the observations are already in the transcript when the answer drops one of
them. So the tests are about the ledger's arithmetic — which item a key names,
what "open" means, and that the ledger survives the two things that used to
eat it (a ``reload()`` and a kernel reset), because it is a file.
"""

from __future__ import annotations

import importlib

import pytest

from crow_cli.tools.checklist_tool import checklist
from crow_cli.tools.results import ChecklistError


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    """A private ledger file per test — the default lives in the temp dir."""
    monkeypatch.setenv("CROW_CHECKLIST", str(tmp_path / "ledger.json"))
    return tmp_path / "ledger.json"


async def test_set_records_the_items_in_order():
    r = await checklist.set(["what does GET /health return?", "how are errors logged?"])
    assert r.open_items == 2
    assert "1. what does GET /health return?" in r.text
    assert "2. how are errors logged?" in r.text


async def test_a_newline_string_is_one_item_per_line():
    r = await checklist.set("first?\n- second?\n\nthird?\n")
    assert r.open_items == 3
    assert "[ ] 3. third?" in r.text


async def test_tick_by_number_marks_the_item_answered():
    await checklist.set(["one?", "two?"])
    r = await checklist.tick(2, "ran the test: 3 passed")
    assert r.open_items == 1
    assert "[x] 2. two?" in r.text
    assert "ran the test: 3 passed" in r.text
    assert "[ ] 1. one?" in r.text


async def test_tick_by_substring_spares_the_caller_counting():
    await checklist.set(["what does /health return?", "how are errors logged?"])
    r = await checklist.tick("errors", "log_runtime.warning at error.py:137")
    assert r.open_items == 1
    assert "[x] 2. how are errors logged?" in r.text


async def test_a_substring_matching_two_items_is_refused_not_guessed():
    await checklist.set(["first thing", "second thing"])
    with pytest.raises(ChecklistError, match="2 items match"):
        await checklist.tick("thing", "evidence")


async def test_audit_names_what_is_still_open():
    await checklist.set(["one?", "two?"])
    await checklist.tick(1, "observed: 200 ok")
    r = await checklist.audit()
    assert r.open_items == 1
    assert "1 OPEN — answer these before you finish" in r.text

    await checklist.tick(2, "observed: warning line")
    r = await checklist.audit()
    assert r.open_items == 0
    assert "every item is answered" in r.text


async def test_render_is_the_answer_skeleton_in_order():
    await checklist.set(["one?", "two?"])
    await checklist.tick(1, "evidence one")
    r = await checklist.render()
    assert r.text == "1. one?\n   evidence one\n\n2. two?\n   [OPEN — not answered]"


async def test_tick_on_an_empty_ledger_says_what_to_do_first():
    with pytest.raises(ChecklistError, match="checklist.set"):
        await checklist.tick(1, "evidence")


async def test_an_item_without_evidence_is_not_answered():
    await checklist.set(["one?"])
    with pytest.raises(ChecklistError, match="evidence"):
        await checklist.tick(1, "   ")


async def test_the_ledger_is_a_file_so_reload_and_reset_do_not_eat_it(ledger):
    await checklist.set(["one?"])
    await checklist.tick(1, "kept")

    module = importlib.import_module("crow_cli.tools.checklist_tool")
    importlib.reload(module)

    r = await module.checklist.audit()
    assert r.open_items == 0
    assert "kept" in r.text
    assert ledger.exists()
