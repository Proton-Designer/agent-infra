"""MCP adapter. Wiring (hub/app.py): `app.state.mcp = McpHub(); app.state.mcp.mount(app)` and in
the lifespan `async with app.state.mcp.run(): yield`."""

from hub.mcp.hub import McpHub

__all__ = ["McpHub"]
