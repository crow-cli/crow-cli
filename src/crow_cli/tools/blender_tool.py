"""blender — run bpy script FILES in the blender-harness venv, as processes.

The kernel holds no Blender state. A script is a file you author with
``write`` and refine with ``edit`` (sparse updates, diffable, committed);
each run is a fresh process whose durable state is the ``.blend`` it saves
and the renders it writes. That is the whole workflow: edit the file, run
the file, look at the output, edit again — nothing is lost to a kernel
reset, and a long render can be handed to ``wake_on`` instead of blocked on.

``blender.run(...)`` blocks and returns the script's output and exit code;
``blender.start(...)`` detaches (same contract as ``proc.start``) and returns
``.pid``/``.log`` for ``proc.log`` / ``wake_on``. Both shell out through
the proc subtool to ``uv --project <project> run python <script>``, so the
bpy version is whatever the project's lock pins (5.3.0 today — the release
with native 3DGS ``.ply`` import via ``bpy.ops.wm.ply_import``).

Scripts should save their own state: end with
``bpy.ops.wm.save_as_mainfile(filepath=...)`` and re-open it at the top of
the next script (``bpy.ops.wm.open_mainfile``) — incremental passes over a
saved scene, not one monolithic build.

Verified live:
    # author once, then iterate with edit()
    await write("scenes/desk/parts/desk.py", script_text)
    r = await blender.run("scenes/desk/parts/desk.py")
    print(r.returncode, r.text)
    p = await blender.start("scenes/desk/render_hero.py")
    await wake_on(pid=p.pid, note="hero render done: inspect renders/")
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path

from .proc_tool import proc
from .register import subtool
from .results import ToolError, ToolResult

#: The uv project whose venv owns bpy. Override per call with project=.
DEFAULT_PROJECT = "/home/thomas/src/blender-harness"

#: How much of a run's output the rendered text shows; .output keeps it all.
_WINDOW = 4000


class BlenderError(ToolError):
    """A blender run could not start, and the message says what to fix."""


@dataclass
class BlenderResult(ToolResult):
    """One blender script run: its file, its exit status, its output.

    ``returncode`` is None for a detached start (nobody is blocked on it);
    ``pid``/``log`` are set only for a start, and are the handles for
    ``proc.log``, ``proc.wait`` and ``wake_on``.
    """

    script: str
    returncode: int | None = None
    output: str = ""
    pid: int | None = None
    log: str = ""

    result_kind = "execute"

    def acp_payload(self) -> dict:
        return {"content": "text", "text": self.text, "subject": self.script}

    @property
    def text(self) -> str:
        if self.pid is not None:
            return f"{self.script}: started pid {self.pid}, log {self.log}"
        head = f"{self.script}: exit {self.returncode}"
        out = self.output.strip()
        if len(out) > _WINDOW:
            out = "…" + out[-_WINDOW:]
        return f"{head}\n{out}" if out else head


def _script_cmd(script: str, project: str, args: tuple[str, ...]) -> tuple[Path, str]:
    path = Path(script).expanduser()
    if not path.is_file():
        raise BlenderError(
            f"{path} does not exist — write the script to a file first "
            "(write/edit), then run the file; state lives in files and .blend"
        )
    cmd = shlex.join(["uv", "--project", str(project), "run", "python", str(path), *args])
    return path, cmd


class Blender:
    """Run bpy script files in the blender-harness venv, via proc.

    ``blender.run(script)`` blocks and returns output + exit code;
    ``blender.start(script)`` detaches and returns ``.pid``/``.log`` for
    ``proc.log`` / ``proc.wait`` / ``wake_on``.
    """

    @staticmethod
    @subtool(tool="blender", mode="run")
    async def run(
        script: str,
        project: str = DEFAULT_PROJECT,
        timeout: float = 120.0,
        args: tuple[str, ...] = (),
    ) -> BlenderResult:
        """Block on a bpy script file; return its output and exit code.

        Args:
            script: path to the .py file to run. Must exist — author it with
                write/edit first; this tool deliberately takes no inline code.
            project: uv project whose venv owns bpy.
            timeout: seconds to block.
            args: extra argv passed to the script.

        Returns:
            BlenderResult — .returncode/.output.

        Raises:
            BlenderError: the script file does not exist.
        """
        path, cmd = _script_cmd(script, project, args)
        r = await proc.run(cmd, timeout=timeout)
        return BlenderResult(script=str(path), returncode=r.returncode, output=r.text)

    @staticmethod
    @subtool(tool="blender", mode="start")
    async def start(
        script: str,
        project: str = DEFAULT_PROJECT,
        args: tuple[str, ...] = (),
    ) -> BlenderResult:
        """Detach a bpy script file; return pid/log for proc.log/wait and wake_on.

        Args:
            script: path to the .py file to run. Must exist.
            project: uv project whose venv owns bpy.
            args: extra argv passed to the script.

        Returns:
            BlenderResult — .pid/.log.

        Raises:
            BlenderError: the script file does not exist.
        """
        path, cmd = _script_cmd(script, project, args)
        r = await proc.start(cmd)
        return BlenderResult(script=str(path), pid=r.pid, log=r.log)


blender = Blender
