# AI Agent 外部调用接口

底座插件 `ai`（3.0.0）将各平台 CLI Agent（Claude Code、Codex、Gemini 等，由厂商插件提供）通过 **TaskNexus Agent**（构建机）封装为统一接口。所有 CLI 均在构建机本地直连厂商（或走构建机本机 `vpn.mihomo` 代理），平台不再提供服务端 Runner 或中转网关。
完整契约见 [docs/RUNTIME_CONTRACT.md](docs/RUNTIME_CONTRACT.md)。

## 鉴权与前置条件

- 外部接口只接受个人访问令牌（PAT）：`Authorization: Bearer <PAT>`。用 JWT 调用返回 401。
- 每次调用都必须带 `project_id`。发起运行需要项目权限 `agent.run`（默认 DEVELOPER）。
- 目标项目必须在「项目设置 → AI 配置」中配置至少一台可用的 **AI 执行 Agent 池**（`execution_agent_ids`）构建机；该构建机需在线、开启 `ai` 功能、已同步对应厂商模块 `ai.<provider>`，并在「平台设置 → AI Agent → 构建机账号」中配置好该厂商账号（若选择 `vpn` 出口，还需本机 `vpn.mihomo` 健康）。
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

## 续聊与构建机绑定

三选一，不传则新建会话：

| 字段 | 说明 |
| :-- | :-- |
| `session_id` | TaskNexus 会话 ID |
| `external_session_key` | 调用方自己的键（如工单号）；同一用户、项目、Agent 下相同的键复用同一会话 |
| `native_session_id` | CLI 原生会话 ID；只能续接属于自己的会话 |

续聊只使用各 CLI 的原生续聊能力，不拼接历史。首轮运行会自动从项目 AI 执行 Agent 池中选取负载最低的构建机，并将 `client_agent_id` 固定写入会话；后续轮次始终路由回该构建机的独立沙箱目录 `ai-sandbox/s_<session_id>`。若绑定的构建机离线，续聊返回 `503 agent_offline`。
升级自 2.x 服务端 Runner 的旧会话会被自动标记为 `legacy=true`，仅支持只读查看，请新建会话。

## 调用方运行期参数

`POST /api/public/ai/runs/` 与 `POST /api/stream/public/ai/invoke/` 均支持以下调用方可控参数：

| 字段 | 说明 |
| :-- | :-- |
| `model` | 覆盖 Agent 默认模型（受 `available_models` 白名单约束） |
| `execution_mode` | 跨厂商权限预设：`default` / `read_only` / `workspace_edit` / `auto`（使用 `auto` 需项目开启 `allow_workspace_dangerous_mode`） |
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
| 400 | `invalid` | 参数错误或旧版只读会话 |
| 400 | `account_missing` | 目标构建机未配置对应厂商的 AI 账号 |
| 400 | `execution_target_switch_forbidden` | 多轮对话期间尝试切换执行目标或构建机 |
| 401 | `unauthenticated` | 未带 PAT 或 PAT 无效 |
| 403 | `forbidden` | 没有 `agent.run` 权限 |
| 403 | `workspace_dangerous_mode_forbidden` | 项目未开启高权限模式开关，拒绝使用 `auto` 或危险选项 |
| 404 | `not_found` | 项目、会话或运行不存在 |
| 409 | `session_busy` | 该会话已有进行中的运行 |
| 429 | `concurrency_limit` | 全局、个人、自动化池或构建机账号并发已满 |
| 503 | `provider_unavailable` | Agent 停用或厂商插件未启用 |
| 503 | `no_execution_agent` | 项目 AI 执行 Agent 池中没有可用的在线构建机 |
| 503 | `agent_offline` | 会话绑定或工作区所在的构建机离线 |
| 503 | `module_not_ready` | 构建机尚未安装或未就绪对应 `ai.<provider>` 模块 |
| 503 | `vpn_unavailable` | 账号配置为 `vpn` 出口，但构建机本机 VPN 不可用 |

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

## 3.0.0 升级与部署说明

1. **破坏性升级**：3.0.0 移除了服务端 Runner、AI 中转网关（`AiVirtualKey` / `AiGatewayUsageLog`）以及全局/项目级 API Key。升级前请按需备份数据库，执行迁移后 2.x Runner 会话将变为只读 `legacy=true`。
2. **注册构建机**：在宿主配置 `TASKNEXUS_AGENT_SIGNING_KEY` 并执行迁移，使用注册令牌将 TaskNexus Agent（≥ 0.3.0）重新注册到平台，为需要执行 AI 的构建机开启 `ai` 功能。
3. **同步模块制品**：在「平台设置 → Agent 模块仓库」离线上传或通过 `agent_modules` 队列自动镜像 `runtime.node` 与各厂商 `ai.<provider>` 制品，在 AI 插件全局配置设置 `node_version` 并在各厂商插件（≥ 2.0.0）设置 `cli_version`。
4. **配置账号与执行池**：在「平台设置 → AI Agent → 构建机账号」为每台构建机配置对应厂商的 API Key 或发起远程 PTY 登录；在「项目设置 → AI 配置」选择 `execution_agent_ids`。
5. **长连接转发**：`/api/stream/` 前缀仍需宿主 nginx 转发到 ASGI 服务；若需在流水线节点挂载平台 MCP，请先在平台设置中配置对外 `site_url`。
