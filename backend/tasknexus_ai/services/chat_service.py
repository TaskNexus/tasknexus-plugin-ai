import json
import logging
from typing import Any, Optional

from ..clients import get_ai_client
from ..models import ChatMessage, ChatSession
from ..tools.definitions import get_builtin_skill_tools, get_tools
from .tool_executor import ToolExecutor

logger = logging.getLogger("django")


class ChatService:
    def __init__(
        self,
        user,
        session_id: Optional[int] = None,
        project_id: Optional[int] = None,
        model_group: Optional[str] = None,
        model_name: Optional[str] = None,
        source: str = "web",
    ):
        self.user = user
        self.session_id = session_id
        self.project_id = project_id
        self.model_group = model_group
        self.model_name = model_name
        self.source = source
        self.session = None
        self.client = None

    def process_message(
        self, user_content: Optional[str] = None, messages_payload: Optional[list] = None
    ) -> dict[str, Any]:
        new_messages = []
        result = {}
        for event in self.process_message_stream(user_content, messages_payload):
            if event.get("type") == "message":
                new_messages.append({"role": event.get("role"), "content": event.get("content")})
            elif event.get("type") == "done":
                result = {
                    "result": new_messages[-1]["content"] if new_messages else "",
                    "new_messages": new_messages,
                    "session_id": event.get("session_id"),
                    "session_title": event.get("session_title"),
                }
        return result

    def process_message_stream(
        self, user_content: Optional[str] = None, messages_payload: Optional[list] = None
    ):
        self.session = self._resolve_session(user_content)
        if user_content:
            ChatMessage.objects.create(session=self.session, role="user", content=user_content)

        pid = self.project_id or self.session.project_id
        group = self.model_group or self.session.model_group
        if not pid or not group:
            raise ValueError("初始化 AI 客户端必须提供项目 ID 与模型分组。")

        self.client = get_ai_client(int(pid), group)
        context_messages = self._build_context()

        mcp_bridge = None
        try:
            from ..mcp.tool_bridge import MCPToolBridge

            mcp_bridge = MCPToolBridge()
            skill_meta_tools, _ = mcp_bridge.get_mcp_tools_by_skill(project_id=int(pid))
            if skill_meta_tools:
                mcp_bridge.connect()
        except Exception as exc:
            logger.warning("Failed to load MCP tools: %s", exc)
            skill_meta_tools = []

        tools = get_tools(mcp_tools=skill_meta_tools)
        activated_tool_names = set()
        tool_executor = ToolExecutor(project_id=int(pid), user=self.user, mcp_bridge=mcp_bridge)

        max_iterations = 10
        iteration = 0
        final_content = ""
        request_model = self.model_name or self.session.model
        if not request_model:
            raise ValueError("未指定模型名称。")

        while iteration < max_iterations:
            response = self.client.chat_completion(
                messages=context_messages,
                model=request_model,
                tools=tools,
                tool_choice="auto",
            )
            content = response.get("content")
            tool_calls = response.get("tool_calls")

            if tool_calls:
                context_messages.append(
                    {"role": "assistant", "content": content, "tool_calls": tool_calls}
                )
                calls_detail = []
                for tool_call in tool_calls:
                    if hasattr(tool_call, "function"):
                        function_name = tool_call.function.name
                        function_args = tool_call.function.arguments
                    else:
                        function_name = tool_call.get("function", {}).get("name", "")
                        function_args = tool_call.get("function", {}).get("arguments", "{}")
                    try:
                        args_dict = (
                            json.loads(function_args)
                            if isinstance(function_args, str)
                            else (function_args or {})
                        )
                    except (json.JSONDecodeError, TypeError):
                        args_dict = {}
                    calls_detail.append({"name": function_name, "arguments": args_dict})

                call_names = [item["name"] for item in calls_detail]
                if not content:
                    ChatMessage.objects.create(
                        session=self.session,
                        role="tool",
                        content=f"[Requesting Tools: {', '.join(call_names)}]",
                    )
                else:
                    ChatMessage.objects.create(
                        session=self.session, role="assistant", content=content
                    )
                    yield {"type": "message", "role": "assistant", "content": content}

                yield {"type": "tool_call", "calls": calls_detail, "status": "calling"}

                tool_results = tool_executor.execute_calls(tool_calls)
                context_messages.extend(tool_results)

                for result_item in tool_results:
                    if result_item.get("name") == "activate_skill":
                        try:
                            activation = json.loads(result_item.get("content", "{}"))
                            if not activation.get("activated"):
                                continue
                            source = activation.get("source", "")
                            new_tools = []
                            if source == "builtin":
                                new_tools = get_builtin_skill_tools(activation.get("skill_id", "")) or []
                            elif source == "mcp" and mcp_bridge:
                                new_tools = mcp_bridge.activate_skill_tools(activation.get("tools", []))
                            for tool_def in new_tools:
                                name = tool_def.get("function", {}).get("name", "")
                                if name and name not in activated_tool_names:
                                    tools.append(tool_def)
                                    activated_tool_names.add(name)
                        except (json.JSONDecodeError, TypeError):
                            pass

                results_detail = []
                for result_item in tool_results:
                    ChatMessage.objects.create(
                        session=self.session,
                        role="tool",
                        content=f"[Tool Result for {result_item['name']}]: {result_item['content']}",
                    )
                    results_detail.append(
                        {"name": result_item["name"], "content": result_item["content"][:2000]}
                    )

                yield {"type": "tool_result", "results": results_detail}
                iteration += 1
                continue

            final_content = content
            break

        if final_content:
            ChatMessage.objects.create(
                session=self.session, role="assistant", content=final_content
            )
            yield {"type": "message", "role": "assistant", "content": final_content}

        self.session.save()
        if mcp_bridge:
            mcp_bridge.close()
        self._check_and_summarize(request_model)
        yield {
            "type": "done",
            "session_id": self.session.id,
            "session_title": self.session.title,
        }

    def _resolve_session(self, user_content: Optional[str]) -> ChatSession:
        if self.session_id:
            try:
                session = ChatSession.objects.get(id=self.session_id, user=self.user)
                if self.project_id:
                    session.project_id = self.project_id
                if self.model_group:
                    session.model_group = self.model_group
                if self.model_name:
                    session.model = self.model_name
                session.save()
                return session
            except ChatSession.DoesNotExist as exc:
                raise ValueError("对话会话不存在。") from exc
        return ChatSession.objects.create(
            user=self.user,
            project_id=self.project_id,
            model_group=self.model_group,
            model=self.model_name,
            source=self.source,
            title=user_content[:30] if user_content else "New Chat",
        )

    def _build_context(self) -> list[dict[str, Any]]:
        max_context = 20
        all_messages = self.session.messages.all().order_by("created_at")
        total = all_messages.count()
        recent_messages = all_messages[total - max_context :] if total > max_context else all_messages

        context_messages: list[dict[str, Any]] = []
        if self.session.summary:
            context_messages.append(
                {"role": "system", "content": f"Previous conversation summary: {self.session.summary}"}
            )
        context_messages.append(
            {
                "role": "system",
                "content": (
                    "你可以通过 list_skills 和 read_skill 工具发现和加载技能包(Skills)。"
                    "技能包包含工具的使用指南和最佳实践。"
                    "在使用浏览器等复杂工具前，建议先 read_skill 获取对应技能包的使用指南。"
                ),
            }
        )
        for message in recent_messages:
            role = message.role
            content = message.content
            if role == "tool":
                role = "system"
                content = f"Tool Output: {content}"
            context_messages.append({"role": role, "content": content})
        return context_messages

    def _check_and_summarize(self, model_name: str):
        max_history = 20
        all_messages = self.session.messages.order_by("created_at")
        count = all_messages.count()
        if count <= max_history:
            return
        cutoff_date = all_messages[count - max_history].created_at
        candidates = self.session.messages.filter(created_at__lt=cutoff_date).order_by("created_at")
        if self.session.last_summarized_message_id:
            candidates = candidates.filter(id__gt=self.session.last_summarized_message_id)
        if not candidates.exists():
            return

        conversation_text = "\n".join(f"{item.role}: {item.content}" for item in candidates)
        old_summary = self.session.summary or "None"
        prompt = (
            f"Current summary of conversation: {old_summary}\n\n"
            f"New lines to add to summary:\n{conversation_text}\n\n"
            "Update the summary to include the new information concisely. "
            "Keep it brief and focused on key facts and user preferences."
        )
        try:
            new_summary = self.client.generate_text(prompt, model=model_name)
            self.session.summary = new_summary
            self.session.last_summarized_message_id = candidates.last().id
            self.session.save()
        except Exception as exc:
            logger.error("Failed to summarize session %s: %s", self.session.id, exc)
