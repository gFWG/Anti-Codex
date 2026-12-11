"""Launch parameters for exercising the published MCP entry point outside Antigravity."""
import json
import os
from string import Template


def worker_process(root, data):
    config = json.loads((root / "mcp_config.json").read_text(encoding="utf-8"))
    server = config["mcpServers"]["worker"]
    paths = {"PLUGIN_ROOT": str(root), "PLUGIN_DATA": str(data)}
    return {
        "command": server["command"],
        "args": [Template(arg).substitute(paths) for arg in server["args"]],
        "cwd": Template(server["cwd"]).substitute(paths) if "cwd" in server else None,
        "env": {**os.environ, **paths},
    }
