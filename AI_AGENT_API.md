# AI Agent 外部调用接口

底座插件 `ai`（2.0.0）把各平台 CLI Agent（Claude Code、Codex、Gemini 等，由厂商插件提供）封装成统一接口。
字段与事件的完整定义见 [docs/RUNTIME_CONTRACT.md](docs/RUNTIME_CONTRACT.md)。

## 鉴权与权限

- 外部接口只接受个人访问令牌（PAT）：`Authorization: Bearer <PAT>`。用 JWT 调用返回 401。
- 每次调用都必须带 `project_id`。发起运行需要项目权限 `agent.run`（默认 DEVELOPER）。
- 只能读取和操作自己发起的会话与运行。

## 快速开始

同步调用（最多等待 `wait_seconds`，默认 60，上限 100）：

```bash
curl -X POST "$TASKNEXUS/api/stream/public/ai/invoke/" \
  -H "Authorization: Bearer $PAT" -H "Content-Type: application/json" \
  -d '{"project_id": 3, "agent_id": "claude-main", "prompt": "总结 README", "execution_mode": "read_only", "timeout_seconds": 300, "wait_seconds": 60}'
```

- 结束：`200 {"run", "session", "message"}`。
- 超时：`202 {"run", "session"}`，之后用下面的异步接口继续获取结果。

异步调用 + 流式：

```bash
# 1. 发起
curl -X POST "$TASKNEXUS/api/public/ai/runs/" -H "Authorization: Bearer $PAT" -H "Content-Type: application/json" \
  -d '{"project_id": 3, "prompt": "修复测试", "external_session_key": "ticket-42"}'
# 2. 订阅事件（断线后带上 Last-Event-ID 续传）
curl -N "$TASKNEXUS/api/stream/public/ai/runs/<run_id>/events/" -H "Authorization: Bearer $PAT"
# 3. 查询或取消
curl "$TASKNEXUS/api/public/ai/runs/<run_id>/" -H "Authorization: Bearer $PAT"
curl -X POST "$TASKNEXUS/api/public/ai/runs/<run_id>/cancel/" -H "Authorization: Bearer $PAT"
```

## 续聊

三选一，不传则新建会话：

| 字段 | 说明 |
| :-- | :-- |
| `session_id` | TaskNexus 会话 ID |
| `external_session_key` | 调用方自己的键（如工单号）；同一用户、项目、Agent 下相同的键复用同一会话 |
| `native_session_id` | CLI 原生会话 ID；只能续接属于自己的会话 |

续聊只使用各 CLI 的原生续聊能力，不拼接历史。会话首轮之后自动锁定 Runner 内部隔离沙箱目录与 HOME。
Agent 不支持原生续聊时（`supports_native_session=false`），每次运行都是新上下文。

## 调用方运行期参数

`POST /api/public/ai/runs/` 与 `POST /api/stream/public/ai/invoke/` 均支持以下调用方可控参数：

| 字段 | 说明 |
| :-- | :-- |
| `model` | 覆盖 Agent 默认模型（受 `available_models` 白名单约束） |
| `execution_mode` | 跨厂商权限预设：`default` / `read_only` / `workspace_edit` / `auto` |
| `reasoning_effort` | 跨厂商推理强度预设：`default` / `low` / `medium` / `high` / `max`（不支持的厂商自动忽略） |
| `options` | 厂商原生运行期选项对象（仅允许 `scope="runtime"` 选项，优先级高于预设与默认值） |
| `timeout_seconds` | 单次运行超时（秒），上限受全局 `max_timeout_seconds` 约束 |
| `mcp_servers` | 按次挂载的 HTTP MCP 列表（外部 HTTP 入口需 `platform.plugin_manage` 权限） |
| `context_attachments` | 可插拔上下文附件（如 `{"knowledge": {"dataset_ids": [...], "retrieval_mode": "auto"}}`） |

## 接口一览

| 方法与路径 | 说明 |
| :-- | :-- |
| `GET /api/public/ai/agents/?project_id=` | 可用 Agent |
| `POST /api/public/ai/runs/` | 发起运行，201 `{"run", "session"}` |
| `GET /api/public/ai/runs/<id>/` | 运行状态 |
| `POST /api/public/ai/runs/<id>/cancel/` | 取消 |
| `GET /api/public/ai/sessions/?project_id=` | 会话列表 |
| `GET /api/public/ai/sessions/<id>/`、`DELETE` | 会话详情（含消息）/ 删除 |
| `GET /api/stream/public/ai/runs/<id>/events/` | SSE 事件流 |
| `POST /api/stream/public/ai/invoke/` | 同步调用 |

## SSE 事件

```
id: 5
event: delta
data: {"seq": 5, "type": "delta", "payload": {"text": "..."}}
```

事件类型：`status`、`session`、`delta`、`thought`、`tool_call`、`tool_result`、`message`、`usage`、`error`，最后是 `done`（`data: {"run": ...}`）。
没有新事件时每 15 秒发送一行 `: keepalive`。单个连接最长 1 小时，之后用 `Last-Event-ID` 重连续传。

## 错误码

统一返回 `{"error": "中文说明", "code": "..."}`：

| HTTP | code | 含义 |
| :-- | :-- | :-- |
| 400 | `invalid` | 参数错误 |
| 401 | `unauthenticated` | 未带 PAT 或 PAT 无效 |
| 403 | `forbidden` | 没有 `agent.run` 权限 |
| 404 | `not_found` | 项目、会话或运行不存在 |
| 409 | `session_busy` | 该会话已有进行中的运行 |
| 429 | `concurrency_limit` | 全局（默认 4）或个人（默认 2）并发已满 |
| 503 | `provider_unavailable` | Agent 停用或厂商插件未启用 |

## 插件服务调用

其它插件通过宿主服务注册调用，不导入底座代码：

```python
from plugin_system.sdk.services import get_service

runtime = get_service("ai.runtime")
run, session = runtime.start_run(user=user, project_id=project.id, prompt="...", source="service")
run = runtime.wait(user=user, run_id=run.id, timeout_seconds=600)
for event in runtime.iter_events(user=user, run_id=run.id):
    ...
agents = get_service("ai.agents").list_agents(user, project.id)
```

## 部署

1. 升级前备份：`pg_dump -t projects_projectpluginconfig`。2.0.0 会删除 1.x 的模型组、MCP 配置和加密的旧 API Key，不可恢复。
2. 部署 Runner：见 [runner/README.md](runner/README.md)。Runner 只在独立网络 `ai_runner` 上，仅 `celery_execute`、`backend`、`websocket` 三个服务加入该网络访问 Runner。
3. 安装厂商插件（`ai_claude`、`ai_codex`、`ai_gemini` 等），在平台设置的 AI Agent 页填写 Runner 地址与 Token、添加 Agent，并点「检测可用性」。
4. MCP：在各 CLI 自己的配置里设置，位于该 Agent 的 `home_dir`（如 `~/.claude.json`、`~/.codex/config.toml`、`~/.gemini/settings.json`）。
5. 长连接接口挂在 `/api/stream/` 下，需要宿主 nginx 把该前缀转发到 ASGI 服务（宿主 2.7.0 已内置）。
