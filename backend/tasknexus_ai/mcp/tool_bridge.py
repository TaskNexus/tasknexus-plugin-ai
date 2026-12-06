import json
import logging
import time
from typing import Any

from ..config_schema import get_project_mcp_servers
from .mcp_client import MCPClient

logger = logging.getLogger("django")

_tools_cache: dict[str, dict[str, Any]] = {}
_CACHE_TTL = 300


class MCPToolBridge:
    SKILL_META_TOOLS = {"read_skill"}

    def __init__(self):
        self._server_configs: dict[str, dict] = {}
        self._connected_clients: dict[str, MCPClient] = {}
        self._content_tools_pool: dict[str, dict[str, Any]] = {}
        self._is_connected = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def get_mcp_tools(self, project_id: int) -> list[dict[str, Any]]:
        mcp_servers = get_project_mcp_servers(project_id, enabled_only=True)
        all_tools: list[dict[str, Any]] = []
        now = time.time()

        for server_config in mcp_servers:
            server_id = str(server_config.get("id") or "")
            server_url = str(server_config.get("url") or "")
            if not server_id or not server_url:
                continue
            self._server_configs[server_id] = server_config
            try:
                cached = _tools_cache.get(server_url)
                if cached and cached["expire"] > now:
                    mcp_tools = cached["tools"]
                else:
                    client = MCPClient(server_url)
                    mcp_tools = client.list_tools()
                    _tools_cache[server_url] = {
                        "tools": mcp_tools,
                        "expire": now + _CACHE_TTL,
                    }
                all_tools.extend(self._to_openai_format(mcp_tools, server_id))
            except Exception as exc:
                logger.error("Failed to load tools from MCP server '%s': %s", server_id, exc)

        return all_tools

    def get_mcp_tools_by_skill(self, project_id: int):
        all_tools = self.get_mcp_tools(project_id)
        meta_tools = []
        content_pool = {}
        for tool_def in all_tools:
            func_name = tool_def.get("function", {}).get("name", "")
            base_name = func_name.split("__", 1)[1] if "__" in func_name else func_name
            if base_name in self.SKILL_META_TOOLS:
                meta_tools.append(tool_def)
            else:
                content_pool[func_name] = tool_def
        self._content_tools_pool = content_pool
        return meta_tools, content_pool

    def activate_skill_tools(self, tool_names: list) -> list[dict[str, Any]]:
        activated = []
        for full_name, tool_def in self._content_tools_pool.items():
            base_name = full_name.split("__", 1)[1] if "__" in full_name else full_name
            if base_name in tool_names:
                activated.append(tool_def)
        return activated

    def connect(self):
        for server_id, config in self._server_configs.items():
            if not config.get("enabled", True):
                continue
            try:
                client = MCPClient(config["url"])
                client.connect()
                self._connected_clients[server_id] = client
            except Exception as exc:
                logger.error("Failed to connect to MCP server '%s': %s", server_id, exc)
        self._is_connected = True

    def close(self):
        for server_id, client in self._connected_clients.items():
            try:
                client.close()
            except Exception as exc:
                logger.debug("Error closing MCP client '%s': %s", server_id, exc)
        self._connected_clients.clear()
        self._is_connected = False

    def call_tool(self, server_id: str, tool_name: str, arguments: dict[str, Any]) -> str:
        connected_client = self._connected_clients.get(server_id)
        if connected_client:
            try:
                return connected_client.call_tool_connected(tool_name, arguments)
            except Exception as exc:
                logger.warning("Persistent MCP call failed for '%s': %s", server_id, exc)
        config = self._server_configs.get(server_id)
        if not config:
            return json.dumps({"error": f"MCP 服务 '{server_id}' 不存在"})
        client = MCPClient(config["url"])
        return client.call_tool(tool_name, arguments)

    def _to_openai_format(
        self, mcp_tools: list[dict[str, Any]], server_id: str
    ) -> list[dict[str, Any]]:
        openai_tools = []
        for tool in mcp_tools:
            tool_name = tool.get("name", "")
            if not tool_name:
                continue
            input_schema = tool.get("inputSchema", {})
            if not isinstance(input_schema, dict):
                input_schema = {"type": "object", "properties": {}, "required": []}
            properties = dict(input_schema.get("properties", {}))
            properties.pop("session_id", None)
            required = [item for item in input_schema.get("required", []) if item != "session_id"]
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": f"{server_id}__{tool_name}",
                        "description": tool.get("description", ""),
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": required,
                        },
                    },
                }
            )
        return openai_tools
