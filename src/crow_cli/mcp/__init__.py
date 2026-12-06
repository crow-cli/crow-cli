"""crow_cli.mcp — the crow MCP server.

One tool is served over MCP: ``execute``, the persistent IPython kernel. The
rest of the agent's surface (fs, web, memory, vision, rlm, task) lives as
subtools ambient inside that kernel, reached in-cell rather than over MCP.

The shared engines the subtools and CLI build on also live here: the editor
replacement engine (:mod:`crow_cli.mcp.editor.main`), the memory store and
query functions (:mod:`crow_cli.mcp.memory`), and the memory-trim middleware
(:mod:`crow_cli.mcp.server.memtrim`).
"""

# Tool name -> the module whose IMPORT registers that tool. Registration is the
# ``@mcp.tool`` decorator running at module scope, so this dict is the whole
# mechanism and the one source of truth for "which tools exist": ``crow-cli
# mcp --list-tools`` prints it and :func:`crow_cli.mcp.server.main.register_tools`
# imports it. Adding a tool here is what makes it served.
#
# One entry, and one entry by design. Everything else the agent needs (fs, web,
# memory, vision, rlm, task) is a subtool ambient inside the kernel, reached
# in-cell rather than over MCP, so the surface does not grow. Which is also why
# there is no ``--include-tools``: an allowlist over one tool has nothing to
# allow.
TOOL_MODULES = {"execute": "crow_cli.mcp.execute.main"}

__all__ = ["TOOL_MODULES", "tool_names"]


def tool_names() -> list[str]:
    """Every servable tool name, sorted. Reads the registry, imports nothing.

    Importing nothing is the point: ``--list-tools`` answers without paying for
    jupyter_client, ipykernel or the subtool package.
    """
    return sorted(TOOL_MODULES)
