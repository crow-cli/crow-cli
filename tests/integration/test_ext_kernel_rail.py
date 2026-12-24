"""The extension kernel rail, through the real agent and a real crow-mcp.

``session_new`` on the agent side loads the extension from config.yaml; the
agent's ``execute`` meta carries the active extension block to crow-mcp; the
prologue hands it to ``begin_cell(extensions=...)``; the kernel imports the
module and binds its ``kernel_tools`` into the model's namespace. Every hop is
real here — the only stand-ins are the scripted model and the extension module
itself.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import uuid

import pytest
import yaml

from acp.experimental import v2

from crow_cli.config import Config

from tests.integration.test_agent2_gate import call, gate, text, usage

pytestmark = pytest.mark.asyncio


KERNEL_MODULE = '''"""A kernel extension with one synchronous probe subtool."""


def kernel_tools(settings):
    tag = settings.get("tag", "K")

    def probe(x: str = "") -> str:
        return f"probe:{tag}:{x}"

    return {"probe": probe}
'''


def write_kernel_module(tmp_path) -> str:
    name = f"ext_kernel_gate_{uuid.uuid4().hex[:12]}"
    (tmp_path / f"{name}.py").write_text(KERNEL_MODULE)
    return name


def kernel_config(tmp_path, module: str, tag: str) -> Config:
    root = tmp_path / "config"
    root.mkdir(parents=True, exist_ok=True)
    (root / ".env").write_text("API_KEY=gate-key\n")
    (root / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "gate-provider": {
                        "api_key": "${API_KEY}",
                        "base_url": "https://gate.invalid/v1",
                    }
                },
                "models": {
                    "gate-model": {"provider": "gate-provider", "model": "gate-model-id"}
                },
                "extensions": {
                    "probe": {"module": module, "settings": {"tag": tag}}
                },
            }
        )
    )
    config = Config.load(root)
    config.db_uri = f"sqlite:///{tmp_path / 'gate.db'}"
    return config


def crow_mcp_with_path(tmp_path):
    """The real crow-mcp, given tmp_path on PYTHONPATH so its kernel can
    import the extension module by name."""
    prev = os.environ.get("PYTHONPATH", "")
    path = str(tmp_path) + (os.pathsep + prev if prev else "")
    return v2.schema.StdioMcpServer(
        name="crow-mcp",
        command=sys.executable,
        args=["-m", "crow_cli.mcp.server.main"],
        env=[v2.schema.EnvVariable(name="PYTHONPATH", value=path)],
    )


async def test_configured_extension_subtool_is_bound_in_the_real_kernel(
    tmp_path, monkeypatch
):
    """The whole rail: config.yaml -> session_new -> execute meta -> kernel."""
    module = write_kernel_module(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    config = kernel_config(tmp_path, module, "GATE")

    cell = "print(probe(\'hi\'))"
    scripts = [
        call(0, "call_ext", "execute", json.dumps({"code": cell})) + [usage(10)],
        text("ran it") + [usage(20)],
    ]
    async with gate(tmp_path, scripts, config) as g:
        await g.new_session(mcp_servers=[crow_mcp_with_path(tmp_path)])
        await g.wait_for_idle(1)
        await g.prompt(v2.schema.TextContentBlock(text="run the probe cell"))
        await g.wait_for_idle(2, timeout=120)

        streamed = b"".join(
            base64.b64decode(c["data"]) for c in g.of_kind("terminal_output_chunk")
        )
        assert b"probe:GATE:hi" in streamed
        # The model reads the stripped output in the tool message.
        second = g.llm.calls[1]["messages"]
        assert second[-1]["role"] == "tool"
        assert "probe:GATE:hi" in second[-1]["content"]
        assert g.idles()[1]["stopReason"] == "end_turn"
