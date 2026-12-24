"""The execute tool's extension rail, seen from the MCP client.

``meta["extensions"]`` is what the agent injects; here the test injects it
directly through a real in-process fastmcp Client, so the assertion is about
what the kernel process actually bound, not about what the server meant to
bind.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest
from fastmcp import Client

pytestmark = pytest.mark.asyncio


KERNEL_MODULE = '''"""A kernel extension with one probe subtool."""


def kernel_tools(settings):
    tag = settings.get("tag", "K")

    def probe(x: str = "") -> str:
        return f"probe:{tag}:{x}"

    return {"probe": probe}
'''


@pytest.fixture
def mcp_app():
    from crow_cli.mcp.server.app import mcp
    import crow_cli.mcp.execute.main  # noqa: F401 — registers the tool

    return mcp


@pytest.fixture(autouse=True)
def _cleanup_kernels():
    yield
    from crow_cli.mcp.execute.main import shutdown_all

    shutdown_all()


async def _call(mcp_app, code, session_id, extra_meta=None):
    async with Client(mcp_app) as client:
        meta = {"session_id": session_id, **(extra_meta or {})}
        result = await client.call_tool("execute", {"code": code}, meta=meta)
    return json.loads(result.content[0].text)


def write_module(tmp_path) -> str:
    name = f"ext_kernel_mcp_{uuid.uuid4().hex[:12]}"
    (tmp_path / f"{name}.py").write_text(KERNEL_MODULE)
    return name


async def test_meta_extensions_bind_subtools_in_the_kernel(mcp_app, tmp_path, monkeypatch):
    """The same meta the agent sends binds the extension's tools."""
    module = write_module(tmp_path)
    monkeypatch.setenv(
        "PYTHONPATH",
        str(tmp_path)
        + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
    )
    payload = {"probe": {"module": module, "settings": {"tag": "MCP"}}}
    out = await _call(
        mcp_app,
        "print(probe('hi'))",
        session_id=f"ext-bind-{uuid.uuid4().hex[:8]}",
        extra_meta={"extensions": payload},
    )
    assert out["exit_code"] == 0
    assert "probe:MCP:hi" in out["output"]


async def test_no_extensions_meta_binds_nothing(mcp_app, tmp_path):
    """Presence in config is the switch: no rail, no import, no subtool."""
    out = await _call(
        mcp_app,
        "print('probe' in globals())",
        session_id=f"ext-none-{uuid.uuid4().hex[:8]}",
    )
    assert out["exit_code"] == 0
    assert out["output"].strip() == "False"


async def test_a_broken_extension_fails_open(mcp_app, tmp_path):
    """A module that cannot be imported must not take the kernel down with it."""
    out = await _call(
        mcp_app,
        "print('alive', 'probe' in globals())",
        session_id=f"ext-broken-{uuid.uuid4().hex[:8]}",
        extra_meta={
            "extensions": {
                "bad": {
                    "module": f"no_such_ext_module_{uuid.uuid4().hex[:8]}",
                    "settings": {},
                }
            }
        },
    )
    assert out["exit_code"] == 0
    assert out["output"].splitlines()[0].strip() == "alive False"
    assert "extension activation failed" in out["output"]
