"""The FastMCP instance — the single crow MCP server.

One tool is served over MCP: ``execute``, the persistent IPython kernel. The
rest of the agent's surface (fs, web, memory, vision, rlm, task) lives as
subtools ambient inside that kernel, reached in-cell rather than over MCP, so
a spawned agent is handed ``execute`` and nothing else.

Lives in its own leaf module so a single facade (e.g. the memory telemetry
functions, also surfaced directly on the CLI) can be imported without paying
the import cost of the kernel (jupyter_client, ipykernel, the subtool package).
"""

from fastmcp import FastMCP

from crow_cli.mcp.server.memtrim import MemoryTrimMiddleware

mcp = FastMCP(
    name="crow-mcp",
    instructions="""
        The crow agent tool surface.

            - execute
            Run one cell in this session's persistent IPython kernel. Output
            arrives twice: as raw terminal bytes for the client to render, and
            as ANSI-stripped text for the model.

        File, web, memory, vision and delegation work happens through the
        subtools ambient in the kernel (fs, web, memory, vision, rlm), not
        through separate MCP tools.
    """,
)

# Long-lived HTTP server: RSS is an allocator high-water mark, not a live
# count. Trim freed heap back to the OS on a cadence so the footprint tracks
# the live set instead of ratcheting to every transient peak.
mcp.add_middleware(MemoryTrimMiddleware(every=10))
