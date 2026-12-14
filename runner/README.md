# AI Agent Runner

Runner 是一个独立容器，负责在隔离环境里执行各厂商的编码 CLI（Claude Code、Codex、Gemini CLI 等），
底座插件通过 HTTP 调用它。协议与安全规则以 [`../docs/RUNTIME_CONTRACT.md`](../docs/RUNTIME_CONTRACT.md) 第 3 节为准。

| 文件 | 说明 |
| :-- | :-- |
| `server.py` | Runner 服务，只依赖 Python 标准库（`ThreadingHTTPServer`），仅支持 Linux |
| `landlock_exec.py` | Linux Landlock V1 按次路径隔离执行包装器（纯标准库 `ctypes`） |
| `Dockerfile` | 基于 `node:24-bookworm-slim`（dsh 要求 Node ≥ 24.9），装 python3 / git / tini / curl 和选定的 CLI |
| `docker-compose.runner.yml` | 主仓 `docker-compose.yml` 的叠加文件 |
| `tests/` | 标准库 unittest：Runner 本身和底座的 Transport |

## 部署

1. **升级到底座 2.0.0 之前先备份旧配置**。迁移 `0005_cleanup_legacy_ai_config` 会删除旧的模型组、MCP 配置和加密的 API Key，
   而且反向迁移不会恢复它们：

   ```bash
   docker compose exec -T db pg_dump -U postgres -d tasknexus -t projects_projectpluginconfig \
     > backup_projectpluginconfig_$(date +%Y%m%d).sql
   ```

2. 生成 Runner Token，写进主仓根目录的 `.env`（compose 会自动读取）：

   ```bash
   python -c "import secrets; print('AI_RUNNER_TOKEN=' + secrets.token_urlsafe(32))" >> .env
   ```

3. 在主仓根目录构建并启动：

   ```bash
   docker compose -f docker-compose.yml -f tasknexus-plugin-ai/runner/docker-compose.runner.yml up -d --build
   ```

   为了少打字，可以在 `.env` 里写 `COMPOSE_FILE`，之后直接用 `docker compose ...`：

   ```bash
   # Linux / macOS 用冒号分隔；Windows 用分号，或者再设置 COMPOSE_PATH_SEPARATOR=:
   COMPOSE_FILE=docker-compose.yml:tasknexus-plugin-ai/runner/docker-compose.runner.yml
   ```

   下文的 `docker compose` 命令都假设已经这样配置，或者自行加上两个 `-f`。

4. 在 TaskNexus「系统设置 → AI」的全局配置里填写：
   - 执行模式：`remote_runner`
   - Runner 地址：`http://ai-agent-runner:8790`
   - Runner Token：与 `AI_RUNNER_TOKEN` 相同

5. 按下文「CLI 登录」为每个 Agent 登录一次，然后在设置页点击「检测可用性」。

### 可调参数

`.env` 中的变量（括号内为默认值）：

| 变量 | 说明 |
| :-- | :-- |
| `AI_RUNNER_TOKEN`（必填） | Runner 的 Bearer Token，为空时 compose 拒绝启动，Runner 本身也拒绝启动 |
| `AI_RUNNER_MAX_CONCURRENCY`（4） | 同时运行的 CLI 数量上限，超过返回 429 |
| `AI_RUNNER_MAX_TIMEOUT_SECONDS`（7200） | 单次运行超时上限，请求超时取二者较小值 |
| `AI_RUNNER_ALLOWED_EXECUTABLES`（8 个 CLI 名） | 可执行文件白名单，逗号分隔，写名字（在 `RUNNER_PATH` 中解析）或绝对路径 |
| `AI_RUNNER_ENABLE_PATH_ISOLATION`（`true`） | 开启 Linux Landlock 按次路径隔离（内核 ≥ 5.13）；不支持时 fail-closed（退出码 `125`），设 `false` 可显式关闭 |
| `AI_RUNNER_INSTALL_CLAUDE` / `_CODEX` / `_GEMINI`（1） | 构建时是否安装对应 CLI |
| `AI_RUNNER_INSTALL_CURSOR` / `_KIRO` / `_CODEBUDDY` / `_DSH` / `_AGY`（0） | 扩展 CLI，默认不装（Cursor 约 540 MB、Kiro 约 220 MB） |

Runner 自身读取的全部环境变量见契约第 3 节，另外支持 `RUNNER_SHELL`（`/bin/bash`）和 `RUNNER_LOG_LEVEL`（`INFO`）。
构建时可以用 `--build-arg CLAUDE_CODE_VERSION=x.y.z`（以及 `CODEX_VERSION`、`GEMINI_CLI_VERSION`、`CURSOR_AGENT_VERSION`、`KIRO_CLI_VERSION`、`CODEBUDDY_VERSION`、`DSH_VERSION`）锁定 CLI 版本。

第二批 CLI 的登录方式（都在 `docker exec -it -u agent -e HOME=/data/home/<agent_id> <runner> ...` 里执行）：

| CLI | 登录 | 也可用的密钥 |
| :-- | :-- | :-- |
| Cursor | `cursor-agent login`（加 `-e NO_OPEN_BROWSER=1`），`cursor-agent status` 确认 | `CURSOR_API_KEY` |
| Kiro | `kiro-cli login --use-device-flow`，`kiro-cli whoami` 确认 | `KIRO_API_KEY` |
| CodeBuddy | 运行 `codebuddy` 后输入 `/login`（容器内能否完成未验证） | `CODEBUDDY_API_KEY`（中国版另设 `CODEBUDDY_INTERNET_ENVIRONMENT=internal`） |
| DeepSeek dsh | 无登录步骤 | `DEEPSEEK_API_KEY`；建议在 Agent `env` 设 `DSH_TELEMETRY_MODE=DISABLED` 关闭遥测 |
| Antigravity (`agy`) | 运行 `agy` 按远程 OAuth 链接与回填码完成登录，或设 `AGY_ADC_AUTH=true` 使用 GCP ADC | `GEMINI_API_KEY`（需在 Agent 全局选项将 `model_provider` 设为 `gemini`，可选 `GOOGLE_GEMINI_BASE_URL`） |
构建机需要代理时，Docker 会自动传入 `HTTP_PROXY` / `HTTPS_PROXY` 构建参数。

## 安全模型

- **独立网络**：Runner 只加入 `ai_runner` 网络，不映射任何端口。主 compose 中需要调用 Runner 的服务同时加入
  `default` 和 `ai_runner`：
  - `celery_execute`：执行 `execute_agent_run`（消费默认队列 `celery`），并在心跳里转发取消；
  - `backend`：「检测可用性」（`POST /check`）和取消运行（`POST /runs/<id>/cancel`）；
  - `websocket`：`run_plugin_workers` 里的 `ai_run_reaper` 回收运行时通知 Runner 终止。

  `db`、`redis` 只在 `default` 网络上，Runner 里的 CLI 访问不到数据库和 Redis。CLI 能访问 `backend:8000` 和
  `websocket:8001`，这两个端口本来就映射到宿主机，不会多暴露什么。
  `celery_beat`、`celery_schedule` 不调用 Runner，没有加入。
- **Token**：所有接口（包括 `/health`）都要求 `Authorization: Bearer <RUNNER_TOKEN>`，Token 为空时拒绝启动。
- **uid 隔离**：Runner 服务以 root 运行，CLI 一律以 `agent` 用户（uid/gid 10001，不带附加组）运行，
  读不到 Runner 的环境变量（包括 Token），也不能给 Runner 发信号。容器设置了 `no-new-privileges`，
  并且只保留 `CHOWN`、`DAC_OVERRIDE`、`FOWNER`、`KILL`、`SETGID`、`SETUID` 这几项能力。
  Runner 不以 root 运行时不会切换用户，只打印警告（仅用于开发）。
- **按次路径隔离（Linux Landlock）**：默认启用 `RUNNER_ENABLE_PATH_ISOLATION=true`。每次运行由 `landlock_exec.py` 施加 Linux Landlock V1 规则后 `execve` 到 CLI，只允许读写本次 `home`、`cwd`（`TMPDIR`/`TMP`/`TEMP` 指向 `cwd`）及 `/dev/{null,zero,urandom,random,tty}`，只读系统目录与 CLI 安装目录（不包含 `/opt/runner`），阻止跨 Agent `home` 与跨项目 `cwd` 互访。若内核不支持 Landlock，默认 fail-closed（退出码 `125`）。
- **白名单**：
  - `argv[0]` 必须在 `RUNNER_ALLOWED_EXECUTABLES` 中。名字只在固定的 `RUNNER_PATH` 中查找，绝对路径必须原样出现在白名单里。
  - `cwd` 必须位于 `/data/workspaces` 下（根目录属主 `root:root 755` 只读），`home` 必须位于 `/data/home` 下。路径先做 `realpath` 再校验，
    因此符号链接和 `..` 都无法跳出白名单。不存在的目录由 Runner 创建，属主设为 agent；`home` 每次运行都会强制改回 700。
  - 请求里的 `env` 不能设置 `PATH`、`HOME`、`NODE_OPTIONS`、`LD_*` 等键（完整清单见契约）。
    CLI 的环境从空白构造，不会继承 Runner 容器的任何环境变量。
- **进程控制**：每次运行都是一个新会话（进程组）。超时、取消或客户端断开时，先向整个进程组发 SIGTERM，5 秒后发 SIGKILL。
  CLI 主进程退出后，Runner 会清理进程组里残留的子进程。
- **日志**：只记录 `run_id`、`argv[0]`、退出码、终止原因和耗时，不记录 env 的值、stdin 和完整 argv。

## CLI 登录

登录状态和原生会话都保存在每个 Agent 自己的 HOME 里（默认 `/data/home/<agent_id>`，即全局配置里该 Agent 的 `home_dir`）。
登录时必须用 `agent` 用户、并把 `HOME` 指向这个目录，否则凭证会写到别处，或者变成 root 所有、CLI 读不到。

如果目录还不存在，先在设置页对该 Agent 点一次「检测可用性」（Runner 会创建它），或者手动创建：

```bash
docker compose exec ai-agent-runner install -d -o agent -g agent -m 700 /data/home/claude-main
```

下面以 Agent ID `claude-main`、`codex-main`、`gemini-main` 为例。需要代理时，在命令里加上
`-e HTTPS_PROXY=http://host.docker.internal:7890`。

### Claude Code

```bash
docker compose exec -it -u agent -e HOME=/data/home/claude-main -w /data/home/claude-main ai-agent-runner claude auth login
```

终端会打印登录链接，在浏览器里完成登录，再把页面上显示的代码粘贴回终端。也可以运行 `claude` 进入交互界面，执行 `/login`。
不想交互登录时有两种做法：在另一台机器上运行 `claude setup-token` 生成长期 Token，把它填进该 Agent 的
`secret_env.CLAUDE_CODE_OAUTH_TOKEN`；或者直接填 `secret_env.ANTHROPIC_API_KEY`。

### Codex

```bash
docker compose exec -it -u agent -e HOME=/data/home/codex-main -w /data/home/codex-main ai-agent-runner codex login --device-auth
```

容器里没有浏览器，默认的 `codex login` 需要回调 `localhost:1455`，在容器里走不通，所以用设备码登录（`--device-auth`）。
使用 API Key 时可以执行 `printenv OPENAI_API_KEY | codex login --with-api-key`，或者把 Key 填进该 Agent 的 `secret_env.OPENAI_API_KEY`。

### Gemini CLI

```bash
docker compose exec -it -u agent -e HOME=/data/home/gemini-main -e NO_BROWSER=true -w /data/home/gemini-main ai-agent-runner gemini
```

在交互界面里选择 Google 账号登录，按提示打开链接并粘贴授权码，完成后退出。
使用 API Key 时，把 Key 填进该 Agent 的 `secret_env.GEMINI_API_KEY` 即可，不需要登录。

### 代理与其他环境变量

CLI 的环境从空白构造，**不会**继承 Runner 容器的 `HTTP_PROXY` 等变量。
- **k8s 部署（推荐）**：部署独立的 `ai-agent-runner-vpn`（带 mihomo TUN sidecar，见主仓 `docs/ai-runner-vpn-egress.md` 与 `ops/ai-runner/k8s-ai-runner-vpn-deployment.yaml`），在全局配置中将该 Agent 的「出网方式」设为 `vpn`，CLI、git、npm 与 Node fetch 等全部流量自动经 VPN 出口出网。切换完成后请清理该 Agent `env` 中旧的内网 `HTTPS_PROXY` / `HTTP_PROXY` 变量。
- **本地 compose 或未部署 VPN Runner**：可在全局配置里给该 Agent 的 `env` 加上 `HTTPS_PROXY`、`HTTP_PROXY`、`NO_PROXY`。

Claude Code 的自动更新在容器里会失败（agent 用户没有写 `/usr/local` 的权限），可以在 `env` 里设置 `DISABLE_AUTOUPDATER=1`。
升级 CLI 的方式是重新构建镜像。

## MCP 配置

底座 2.0.0 不再管理 MCP，需要在各 CLI 自己的配置文件里设置。配置文件位于该 Agent 的 `home_dir` 下：

| CLI | 配置文件 |
| :-- | :-- |
| Claude Code | `~/.claude.json`（也可以在项目目录放 `.mcp.json`） |
| Codex | `~/.codex/config.toml` 中的 `[mcp_servers.<name>]` |
| Gemini CLI | `~/.gemini/settings.json` 中的 `mcpServers` |

修改时也要用 agent 用户，例如：

```bash
docker compose exec -it -u agent -e HOME=/data/home/claude-main ai-agent-runner claude mcp add ...
```

MCP 服务进程同样以 agent 用户运行，只能访问 `ai_runner` 网络和外网。

## 工作目录

Agent 的 `working_dir` 默认是 `/data/workspaces/{project_id}`，项目级只能改成 `/data/workspaces/<project_id>/` 下的子目录。
代码需要事先放进这个目录，例如：

```bash
docker compose exec -u agent -e HOME=/data/home/claude-main ai-agent-runner \
  git clone https://example.com/group/repo.git /data/workspaces/3/repo
```

## 多实例

Claude、Gemini 等 CLI 按工作目录保存原生会话，续聊（`--resume`）必须能读到首轮写下的会话文件。
部署多个 Runner 实例时，所有实例必须共享同一个 `/data/home` 卷（以及 `/data/workspaces`），否则请求落到另一个实例时会找不到会话。

## 已知限制

- **路径隔离范围**：默认开启 Linux Landlock 后，已阻断跨 Agent `home`、跨项目 `cwd` 及 `/opt/runner` 的文件系统访问；但在同一容器内核/PID 命名空间下共享进程视图与外网出口。若需强网络或内核级多租户隔离，建议按安全域部署独立 Runner 实例。
- 所有用户共用 Runner 上登录的 CLI 账号，计费和额度也共用。底座的 `AgentRun` 会记录发起人，用于审计。
- 如果把 `execute_agent_run` 路由到 `celery_execute` 以外的队列或 worker，需要把那个 worker 也加入 `ai_runner` 网络。
- 第二批 CLI（Cursor、Kiro、CodeBuddy、DeepSeek `dsh`）的安装步骤已按实测写入 Dockerfile，但开启全部 CLI 的完整镜像还没有构建验证过。

## 测试

Runner 依赖 POSIX，在 Windows 上用 Docker 运行：

```bash
docker run --rm -v D:\tasknexus\tasknexus-plugin-ai:/src -w /src python:3.11-slim \
  sh -c "pip install -q requests && python -m unittest discover -s runner/tests -v"
```

以 root 运行时会额外覆盖切换到 uid 10001，以及以 nobody 身份启动 Runner、不切换用户的情况。
装了 gevent（`pip install requests gevent`）时，还会覆盖 LocalTransport 在 gevent monkeypatch 下的行为。
