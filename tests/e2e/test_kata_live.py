"""Live Kata integration end to end: real provider, real agent, real daemon.

The point of this file is not Kata's correctness (``tests/unit/test_kata_ext.py``
covers the decisions against a scripted MCP client) — it is the LLM-facing
half: given ONLY the extension context the prompt template renders and the
kernel subtools the extension binds, can a real model discover the plan, claim
an issue, comment, and close it with the evidence Kata demands?

Optional by construction: skipped when the ``kata`` binary is not installed or
no live model is configured. When it does run it asserts on Kata's own state
(``kata show --json``), not on anything the model said.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml

from acp.experimental import v2
from acp.stdio import spawn_stdio_transport

from crow_cli.agent.llm import configure_llm
from crow_cli.config import Config

from tests.e2e.test_agent2_live import (
    PREFERRED_MODEL,
    UpdateClient,
    idles,
    updates,
    wait_for_idle,
)

LIVE_TURN_TIMEOUT = 300.0


async def _model_answers(config: Config, name: str) -> bool:
    """A one-token real call: is this provider/model serving right now? A
    quota-exhausted provider is an environmental skip, not a test failure."""
    model = config.llm.models[name]
    provider = config.llm.providers.get(model.provider_name)
    if provider is None:
        return False
    try:
        client = configure_llm(
            provider=provider, debug=False, logger=logging.getLogger(__name__)
        )
        try:
            await asyncio.wait_for(
                client.chat.completions.create(
                    model=model.model_id,
                    messages=[{"role": "user", "content": "ping"}],
                    max_tokens=1,
                ),
                timeout=30.0,
            )
        finally:
            await client.close()
        return True
    except Exception:
        return False


async def kata_model_or_skip() -> str:
    config = Config.load()
    if not config.is_configured:
        pytest.skip("No LLM provider configured")
    override = os.environ.get("CROW_E2E_MODEL")
    candidates = [override] if override else [PREFERRED_MODEL, "deepseek-flash"]
    for name in candidates:
        if name and name in config.llm.models and await _model_answers(config, name):
            return name
    pytest.skip(f"no live model answered among {candidates}")


def kata_binary_or_skip() -> Path:
    for candidate in (Path("/home/thomas/.local/kata/kata"),):
        if candidate.exists():
            return candidate
    found = shutil.which("kata")
    if found:
        return Path(found)
    pytest.skip("kata binary not installed")


async def run_cmd(args: list, cwd: Path, env: dict, timeout: float = 60.0) -> str:
    proc = await asyncio.create_subprocess_exec(
        *[str(a) for a in args],
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise AssertionError(f"{args} timed out after {timeout}s")
    if proc.returncode != 0:
        raise AssertionError(
            f"{args} failed ({proc.returncode}):\n{err.decode(errors='replace')}"
        )
    return out.decode(errors="replace")


def system_prompt_with_extension_context(tmp_path: Path) -> Path:
    """The configured prompt (or the default) plus the extension block."""
    base = Config.load()
    if base.system_prompt_path and base.system_prompt_path.exists():
        template = base.system_prompt_path.read_text(encoding="utf-8")
    else:
        template = base.system_prompt
    block = (
        "{% if extension_context %}\n"
        "<EXTENSION_CONTEXT>\n"
        "{{ extension_context }}\n"
        "</EXTENSION_CONTEXT>\n"
        "{% endif %}\n\n"
    )
    anchor = "<HARNESS>"
    if anchor in template:
        template = template.replace(anchor, block + anchor, 1)
    else:
        template = template + "\n" + block
    path = tmp_path / "system_prompt.jinja2"
    path.write_text(template, encoding="utf-8")
    return path


@asynccontextmanager
async def live_agent_with_override(tmp_path: Path, model: str, override: Path):
    """Spawn agent2 as a subprocess with the test's override file."""
    stderr: list[str] = []
    wire: list = []
    async with spawn_stdio_transport(
        sys.executable,
        "-m",
        "crow_cli.agent2.main",
        "--model",
        model,
        "--config-file",
        str(override),
        cwd=str(tmp_path),
    ) as (reader, writer, process):

        async def drain() -> None:
            assert process.stderr is not None
            while True:
                line = await process.stderr.readline()
                if not line:
                    return
                stderr.append(line.decode(errors="replace"))

        drainer = asyncio.create_task(drain())
        conn = v2.ClientSideConnection(
            UpdateClient(), writer, reader, observers=[wire.append]
        )
        try:
            yield conn, wire, stderr
        finally:
            await conn.close()
            drainer.cancel()
            if process.returncode is None:
                process.kill()


async def test_a_live_agent_uses_the_kata_plan_and_closes_an_issue(tmp_path):
    kata = kata_binary_or_skip()
    model = await kata_model_or_skip()

    kata_home = tmp_path / "kata-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {**os.environ, "KATA_HOME": str(kata_home)}

    project = f"crow-e2e-{uuid.uuid4().hex[:8]}"
    await run_cmd(["git", "init", "-q"], workspace, env)
    await run_cmd([kata, "init", "--project", project, "--agent"], workspace, env)

    title = f"Ship the flux capacitor {uuid.uuid4().hex[:8]}"
    created = await run_cmd(
        [
            kata,
            "create",
            title,
            "--body",
            "Acceptance: add a comment noting the work, then close as done.",
            "--idempotency-key",
            f"e2e-{uuid.uuid4().hex}",
            "--json",
        ],
        workspace,
        env,
    )
    ref = json.loads(created)["issue"]["short_id"]

    prompt_path = system_prompt_with_extension_context(tmp_path)
    override = tmp_path / "override.yaml"
    override.write_text(
        yaml.safe_dump(
            {
                "db_uri": f"sqlite:///{tmp_path / 'live.db'}",
                "system_prompt_path": str(prompt_path),
                "extensions": {
                    "kata": {
                        "module": "crow_cli.ext.kata",
                        "settings": {
                            "command": str(kata),
                            "actor": "thomas",
                            "project": project,
                            "workspace": str(workspace),
                            "env": {"KATA_HOME": str(kata_home)},
                        },
                    }
                },
            }
        )
    )

    ask = (
        "Your extension context carries a kata plan for this session. Using the "
        "todo tools it describes, do this now without asking questions:\n"
        f"1. Find the open issue titled \"{title}\".\n"
        "2. Claim it.\n"
        "3. Add a comment saying you are working on it.\n"
        "4. Close it as done, with a message of at least 40 characters and a "
        "test evidence command (you can use `true`).\n"
        "Do everything through your kernel tools."
    )

    try:
        async with live_agent_with_override(tmp_path, model, override) as (
            conn,
            wire,
            stderr,
        ):
            await conn.initialize(
                protocol_version=v2.PROTOCOL_VERSION,
                info=v2.schema.Implementation(name="kata-e2e", version="2.0.0"),
            )
            new = await conn.new_session(
                cwd=str(tmp_path), mcp_servers=[]
            )
            await wait_for_idle(wire, stderr, 1)
            await conn.prompt(
                session_id=new.session_id,
                prompt=[v2.schema.TextContentBlock(text=ask)],
            )
            await wait_for_idle(wire, stderr, 2, timeout=LIVE_TURN_TIMEOUT)

            idle = idles(wire)[1]
            kinds_seen = [u["update"]["sessionUpdate"] for u in updates(wire)]
            payload = [u["update"] for u in updates(wire)]
            assert idle["stopReason"] == "end_turn", (
                f"stop={idle['stopReason']} kinds={kinds_seen}\n"
                f"updates={json.dumps(payload, default=str)[-4000:]}\n"
                f"agent stderr:\n{''.join(stderr)}"
            )
            updates_json = json.dumps(
                [u["update"] for u in updates(wire)], default=str
            )
            assert "todo" in updates_json, (
                "the model never touched the kata todo tools; agent stderr:\n"
                + "".join(stderr)
            )

            shown = json.loads(
                await run_cmd([kata, "show", ref, "--json"], workspace, env)
            )
            issue = shown["issue"]
            assert issue["status"] == "closed", shown
            comments = shown.get("comments") or []
            assert len(comments) >= 1, shown
    finally:
        try:
            await run_cmd([kata, "daemon", "stop"], workspace, env, timeout=30)
        except Exception:
            pass
