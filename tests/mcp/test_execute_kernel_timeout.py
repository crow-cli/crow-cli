"""The execute kernel's timeout path — regression for EXECUTE_TODO B2/B3/B4/B5.

A cell that outlives its timeout returns an honest "(kernel busy: …)" notice
instead of a bare, traceback-less ``Error:`` (an unhandled ``queue.Empty``
whose ``str()`` is empty), and the cell is NOT killed — it stays inflight.
v2 refuses a second real cell while one is running (two readers on one ZMQ
socket abort the process), so the abandoned cell's output is collected with
EMPTY code, drained under its own ``parent_header.msg_id``; only then does the
next real cell run, returning ITS OWN output rather than the stale cell's.
Before the fix, a timed-out cell left its iopub messages (including its final
``status:idle``) queued, so the next execute drained those and broke on the
STALE idle, returning the PREVIOUS cell's output and desyncing attribution by
one until a kernel reset.

Plus the MCP tool's ``timeout`` argument (B2): the caller can raise the
ceiling for a long-running process, and it actually reaches the kernel.
"""

import json
import sys

import pytest
from fastmcp import Client

from crow_cli.mcp.execute.kernel import CrowKernel


@pytest.fixture
def kernel():
    k = CrowKernel(python_path=sys.executable)
    try:
        yield k
    finally:
        k.shutdown()


def test_long_cell_returns_busy_not_bare_error(kernel):
    """B3/B5: a cell that outlives the timeout yields the honest busy notice,
    not an empty ``Error:``/exception — and the kernel survives it (still
    usable once the abandoned cell's output is collected, not wedged, not
    killed)."""
    out = kernel.execute("import time; time.sleep(3); print('slept')", timeout=1).text
    assert "kernel busy" in out
    # v2 refuses a second real cell while one is inflight; collect the
    # abandoned cell's output with empty code, then the kernel is free again.
    collected = kernel.execute("", timeout=15).text
    assert "slept" in collected
    assert kernel.execute("print('alive')", timeout=15).text.strip() == "alive"


def test_next_cell_resyncs_after_a_timeout(kernel):
    """B4: after a timeout, the abandoned cell's output is collected under ITS
    OWN msg_id, and the next real cell returns ITS OWN output — never the stale
    'LATE'. msg_id filtering keeps attribution honest with no kernel reset."""
    busy = kernel.execute("import time; time.sleep(3); print('LATE')", timeout=1).text
    assert "kernel busy" in busy
    # Collect the abandoned cell: its output is LATE, attributed to IT.
    collected = kernel.execute("", timeout=15).text
    assert "LATE" in collected
    # The next real cell returns its OWN output, not the stale LATE.
    out = kernel.execute("print('SECOND')", timeout=15).text
    assert "SECOND" in out
    assert "LATE" not in out


@pytest.mark.asyncio
async def test_execute_tool_forwards_timeout():
    """B2: the MCP execute tool exposes ``timeout`` and forwards it to the
    kernel — a cell that outlives the PASSED timeout comes back busy, which
    the hardcoded 30s default could never have produced."""
    from crow_cli.mcp.server.app import mcp
    import crow_cli.mcp.execute.main  # noqa: F401 — registers the tool
    from crow_cli.mcp.execute.main import shutdown_all

    try:
        async with Client(mcp) as client:
            result = await client.call_tool(
                "execute",
                {"code": "import time; time.sleep(3); print('done')", "timeout": 1},
                meta={"session_id": "timeout-test"},
            )
        text = json.loads(result.content[0].text)["output"]
        assert "kernel busy" in text
        assert "done" not in text
    finally:
        shutdown_all()
