# TaskNexus AI Agent Runner
#
# 构建（默认安装 Claude Code / Codex / Gemini CLI）：
#   docker build -t tasknexus-ai-agent-runner:2.0.0 tasknexus-plugin-ai/runner
# 只构建 Runner 本身：
#   docker build --build-arg INSTALL_CLAUDE=0 --build-arg INSTALL_CODEX=0 --build-arg INSTALL_GEMINI=0 ...
FROM node:22-bookworm-slim

# 第一批 CLI（默认安装）
ARG INSTALL_CLAUDE=1
ARG INSTALL_CODEX=1
ARG INSTALL_GEMINI=1
ARG CLAUDE_CODE_VERSION=latest
ARG CODEX_VERSION=latest
ARG GEMINI_CLI_VERSION=latest
# 第二批 CLI（默认不安装，安装步骤在第二批实测后补全）
ARG INSTALL_CURSOR=0
ARG INSTALL_KIRO=0
ARG INSTALL_CODEBUDDY=0
ARG INSTALL_DSH=0

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 git ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

# CLI 以 agent 用户（uid/gid 10001）运行；HOME 由 Runner 按 Agent 指定，这里故意不给默认家目录
RUN groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /bin/bash agent \
    && mkdir -p /data/home /data/workspaces /opt/runner \
    && chown root:root /data/home /data/workspaces \
    && chmod 755 /data/home /data/workspaces

RUN set -eux; \
    packages=""; \
    if [ "$INSTALL_CLAUDE" = "1" ]; then packages="$packages @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"; fi; \
    if [ "$INSTALL_CODEX" = "1" ]; then packages="$packages @openai/codex@${CODEX_VERSION}"; fi; \
    if [ "$INSTALL_GEMINI" = "1" ]; then packages="$packages @google/gemini-cli@${GEMINI_CLI_VERSION}"; fi; \
    if [ -n "$packages" ]; then \
        npm install -g --no-fund --no-audit $packages; \
        npm cache clean --force; \
    fi

# 第二批 CLI 安装占位：第二批实测后补全（确认官方安装方式、可执行文件名、版本号后再启用）。
# 现在把开关设为 1 会直接构建失败，避免误以为已经装好。
#   Cursor CLI      -> 可执行文件 cursor-agent
#   Kiro CLI        -> 可执行文件 kiro-cli
#   CodeBuddy CLI   -> 可执行文件 codebuddy（npm 包 @tencent-ai/codebuddy-code，待实测）
#   DeepSeek dsh    -> 可执行文件 dsh
RUN set -eu; \
    for item in "CURSOR:$INSTALL_CURSOR" "KIRO:$INSTALL_KIRO" "CODEBUDDY:$INSTALL_CODEBUDDY" "DSH:$INSTALL_DSH"; do \
        name="${item%%:*}"; value="${item#*:}"; \
        if [ "$value" = "1" ]; then \
            echo "INSTALL_${name}=1：该 CLI 的安装步骤尚未实现（第二批实测后补全）" >&2; \
            exit 1; \
        fi; \
    done

COPY server.py /opt/runner/server.py
RUN chmod 644 /opt/runner/server.py

ENV RUNNER_BIND=0.0.0.0:8790 \
    RUNNER_RUN_AS_UID=10001 \
    RUNNER_RUN_AS_GID=10001

VOLUME ["/data/home", "/data/workspaces"]
EXPOSE 8790

# 服务以 root 运行（用于切换到 agent 用户、创建并 chown 目录）；CLI 一律以 agent 运行
USER root
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD ["python3", "/opt/runner/server.py", "--healthcheck"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "/opt/runner/server.py"]
