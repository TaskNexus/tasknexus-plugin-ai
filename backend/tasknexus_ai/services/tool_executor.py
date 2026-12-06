import inspect
import json
import logging
from typing import Any

from ..tools.handlers import available_functions

logger = logging.getLogger("django")


class ToolExecutor:
    def __init__(self, project_id: int, user: Any, mcp_bridge=None):
        self.project_id = project_id
        self.user = user
        self.functions = available_functions
        self.mcp_bridge = mcp_bridge

    def execute_calls(self, tool_calls: list[Any]) -> list[dict[str, Any]]:
        results = []
        for tool_call in tool_calls:
            if hasattr(tool_call, "function"):
                function_name = tool_call.function.name
                arguments_str = tool_call.function.arguments
                tool_call_id = tool_call.id
            elif isinstance(tool_call, dict):
                function_name = tool_call.get("function", {}).get("name")
                arguments_str = tool_call.get("function", {}).get("arguments")
                tool_call_id = tool_call.get("id")
            else:
                logger.error("Unknown tool call format: %s", tool_call)
                continue

            try:
                function_args = (
                    json.loads(arguments_str)
                    if isinstance(arguments_str, str)
                    else (arguments_str or {})
                )
            except json.JSONDecodeError:
                function_args = {}

            response_content = self._execute_single(function_name, function_args)
            results.append(
                {
                    "tool_call_id": tool_call_id,
                    "role": "tool",
                    "name": function_name,
                    "content": str(response_content),
                }
            )
        return results

    def _execute_single(self, function_name: str, args: dict[str, Any]) -> str:
        if "__" in function_name and self.mcp_bridge:
            server_id, tool_name = function_name.split("__", 1)
            if self.user:
                args["session_id"] = f"user_{self.user.id}"
            return self.mcp_bridge.call_tool(server_id, tool_name, args)

        function_to_call = self.functions.get(function_name)
        if not function_to_call:
            return f"错误：未找到工具 {function_name}"

        sig = inspect.signature(function_to_call)
        if "project_id" in sig.parameters:
            args["project_id"] = self.project_id
        if "user" in sig.parameters:
            args["user"] = self.user
        if "mcp_bridge" in sig.parameters:
            args["mcp_bridge"] = self.mcp_bridge

        try:
            result = function_to_call(**args)
            if hasattr(result, "values") and not isinstance(result, dict):
                result = list(result.values("id", "name", "description"))
            return json.dumps(result, default=str)
        except Exception as exc:
            logger.exception("Tool execution failed: %s", function_name)
            return f"执行工具失败: {exc}"
