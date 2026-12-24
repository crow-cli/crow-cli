"""The execute kernel's timeout path — a timeout is a cancel with a reason.

A cell that outlives its timeout is INTERRUPTED (SIGINT → KeyboardInterrupt),
its death throes are collected into the result, and the kernel is free for the
next call. The old contract — the cell keeps running and every later call
answers "(kernel busy)" until it finishes — was the hanging chad this
replaces. Only a cell that ignores the interrupt past the grace window stays
inflight, and says so honestly.

Plus the MCP tool's ``timeout`` argument: the caller can raise the ceiling for
a long-running process, and it actually reaches the kernel.
"""

import json
import sys
import time

import pytest
from fastmcp import Client

from crow_cli.mcp.execute import kernel as kernel_mod
from crow_cli.mcp.execute.kernel import CrowKernel


@pytest.fixture
def kernel():
    k = CrowKernel(python_path=sys.executable)
    try:
        yield k
    finally:
        k.shutdown()


def test_timeout_interrupts_the_cell_and_frees_the_kernel(kernel):
    """The cell dies to Ctrl+C at the deadline, its output is collected, and
    the NEXT real cell runs immediately — no execute("") collection step."""
    started = time.monotonic()
    result = kernel.execute("import time; time.sleep(30); print('NEVER')", timeout=1)
    elapsed = time.monotonic() - started

    assert result.timed_out is True
    assert "timed out after 1" in result.text
    assert "KeyboardInterrupt" in result.text
    # Line-based: the traceback ECHOES the source line containing print('NEVER');
    # only a line of its own would mean the print actually ran.
    assert "NEVER" not in [line.strip() for line in result.text.splitlines()]
    assert elapsed < 15, f"the interrupt took {elapsed:.0f}s"
    assert kernel.execute("print('alive')", timeout=15).text.strip() == "alive"


def test_timeout_interrupts_an_async_cell_with_one_sigint(kernel, monkeypatch):
    """The async pain case: ``await asyncio.sleep(...)`` must die to the FIRST
    SIGINT, not survive it. CPython 3.13 dropped run_forever's wakeup-fd setup,
    so a signal delivered to a non-main thread never woke the main loop and
    the cell slept on. With the wakeup armed at kernel start, one signal is
    enough — retries are disabled here so roulette cannot mask a regression."""
    monkeypatch.setattr(kernel_mod, "ABANDON_RETRY_S", 30.0)
    started = time.monotonic()
    result = kernel.execute(
        "import asyncio; print('start'); await asyncio.sleep(30); print('NEVER')",
        timeout=1,
    )
    elapsed = time.monotonic() - started

    assert result.status != "busy", "the async cell survived its interrupt"
    assert result.timed_out is True
    assert "timed out after 1" in result.text
    assert "CancelledError" in result.text
    assert "NEVER" not in [line.strip() for line in result.text.splitlines()]
    assert elapsed < 8, f"the interrupt took {elapsed:.0f}s"
    assert kernel.execute("print('alive')", timeout=15).text.strip() == "alive"


def test_next_cell_resyncs_after_a_timeout(kernel):
    """After a timeout the next real cell returns ITS OWN output — never the
    stale 'LATE' the interrupted cell would have printed. msg_id filtering
    keeps attribution honest with no kernel reset."""
    busy = kernel.execute("import time; time.sleep(30); print('LATE')", timeout=1)
    assert busy.timed_out is True

    out = kernel.execute("print('SECOND')", timeout=15).text
    assert "SECOND" in out
    assert "LATE" not in out


def test_a_cell_that_ignores_ctrl_c_stays_busy(kernel, monkeypatch):
    """The honest fallback: a cell that swallows KeyboardInterrupt cannot be
    freed by SIGINT, so it stays inflight and the notice says the interrupt
    was tried. The fixture's shutdown reaps it."""
    monkeypatch.setattr(kernel_mod, "ABANDON_S", 0.6)
    monkeypatch.setattr(kernel_mod, "ABANDON_RETRY_S", 0.2)
    code = (
        "import time\n"
        "while True:\n"
        "    try:\n"
        "        time.sleep(0.2)\n"
        "    except KeyboardInterrupt:\n"
        "        pass\n"
    )
    result = kernel.execute(code, timeout=0.5)

    assert result.status == "busy"
    assert result.timed_out is True
    assert "did not die to Ctrl+C" in result.text


@pytest.mark.asyncio
async def test_execute_tool_forwards_timeout():
    """The MCP execute tool exposes ``timeout`` and forwards it to the kernel:
    a cell that outlives the PASSED timeout comes back timed_out with the
    kernel immediately usable — the hardcoded 30s default could never have
    produced that."""
    from crow_cli.mcp.server.app import mcp
    import crow_cli.mcp.execute.main  # noqa: F401 — registers the tool
    from crow_cli.mcp.execute.main import shutdown_all

    try:
        async with Client(mcp) as client:
            result = await client.call_tool(
                "execute",
                {"code": "import time; time.sleep(30); print('done')", "timeout": 1},
                meta={"session_id": "timeout-test"},
            )
            payload = json.loads(result.content[0].text)
            assert payload["timed_out"] is True
            assert "done" not in [
                line.strip() for line in payload["output"].splitlines()
            ]

            after = await client.call_tool(
                "execute",
                {"code": "print('alive')", "timeout": 15},
                meta={"session_id": "timeout-test"},
            )
            assert "alive" in json.loads(after.content[0].text)["output"]
    finally:
        shutdown_all()
