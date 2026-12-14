# TaskNexus AI Agent Runner
#
# 构建（默认安装 Claude Code / Codex / Gemini CLI）：
#   docker build -t tasknexus-ai-agent-runner:2.0.0 tasknexus-plugin-ai/runner
# 只构建 Runner 本身：
#   docker build --build-arg INSTALL_CLAUDE=0 --build-arg INSTALL_CODEX=0 --build-arg INSTALL_GEMINI=0 ...
# Node 24：DeepSeek dsh 要求 Node >= 24.9；其它 CLI 在 Node 24 上同样可用
FROM node:24-bookworm-slim

# 第一批 CLI（默认安装）
ARG INSTALL_CLAUDE=1
ARG INSTALL_CODEX=1
ARG INSTALL_GEMINI=1
ARG CLAUDE_CODE_VERSION=latest
ARG CODEX_VERSION=latest
ARG GEMINI_CLI_VERSION=latest
# 第二批 CLI（默认不安装以控制镜像体积：Cursor 约 540 MB、Kiro 约 220 MB；需要时设为 1）
ARG INSTALL_CURSOR=0
ARG INSTALL_KIRO=0
ARG INSTALL_CODEBUDDY=0
ARG INSTALL_DSH=0
ARG INSTALL_AGY=0
# 若默认版本已下架，构建时用 --build-arg 覆盖（Cursor 新版本号见 https://cursor.com/install 脚本）
ARG CURSOR_AGENT_VERSION=2026.12.04-3564be9
ARG KIRO_CLI_VERSION=3.0.0
ARG CODEBUDDY_VERSION=2.190.0
ARG DSH_VERSION=0.2.2-rc.5

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 git ca-certificates tini curl unzip \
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
    if [ "$INSTALL_CODEBUDDY" = "1" ]; then packages="$packages @tencent-ai/codebuddy-code@${CODEBUDDY_VERSION}"; fi; \
    if [ "$INSTALL_DSH" = "1" ]; then packages="$packages @deepseek-ai/dsh@${DSH_VERSION}"; fi; \
    if [ -n "$packages" ]; then \
        npm install -g --no-fund --no-audit $packages; \
        npm cache clean --force; \
    fi; \
    if [ "$INSTALL_CODEBUDDY" = "1" ]; then codebuddy --version; fi; \
    if [ "$INSTALL_DSH" = "1" ]; then dsh --version; fi

# Cursor CLI：官方脚本会装进安装者自己的 ~/.local，agent 用户访问不到，因此直接解压官方 tarball 到 /opt
RUN set -eux; \
    if [ "$INSTALL_CURSOR" = "1" ]; then \
        case "$(dpkg --print-architecture)" in amd64) arch=x64;; arm64) arch=arm64;; *) echo "unsupported arch" >&2; exit 1;; esac; \
        mkdir -p /opt/cursor-agent; \
        curl -fsSL "https://downloads.cursor.com/lab/${CURSOR_AGENT_VERSION}/linux/${arch}/agent-cli-package.tar.gz" \
            | tar --strip-components=1 -xzf - -C /opt/cursor-agent; \
        ln -sf /opt/cursor-agent/cursor-agent /usr/local/bin/cursor-agent; \
        cursor-agent --version; \
    fi

# Kiro CLI：官方安装脚本，全局安装到 /usr/local/bin/kiro-cli（安装时临时目录需约 2 GiB 空间）
RUN set -eux; \
    if [ "$INSTALL_KIRO" = "1" ]; then \
        curl -fsSL https://cli.kiro.dev/install -o /tmp/kiro-install.sh; \
        Q_INSTALL_GLOBAL=1 bash /tmp/kiro-install.sh --no-modify-path --version "${KIRO_CLI_VERSION}"; \
        rm -f /tmp/kiro-install.sh; \
        kiro-cli --version; \
    fi

# Antigravity CLI：官方安装脚本，支持通过 --dir 直接安装到 /usr/local/bin/agy
ARG AGY_CACHE_BUST=1
RUN set -eux; \
    if [ "$INSTALL_AGY" = "1" ]; then \
        curl -fsSL https://antigravity.google/cli/install.sh -o /tmp/agy-install.sh; \
        bash /tmp/agy-install.sh --dir /usr/local/bin; \
        rm -f /tmp/agy-install.sh; \
        rm -rf /root/.cache/antigravity /root/.local/bin/agy; \
        agy --version; \
    fi

COPY server.py landlock_exec.py /opt/runner/
RUN chmod 600 /opt/runner/server.py \
    && chmod 644 /opt/runner/landlock_exec.py

ENV RUNNER_BIND=0.0.0.0:8790 \
    RUNNER_RUN_AS_UID=10001 \
    RUNNER_RUN_AS_GID=10001 \
    RUNNER_ENABLE_PATH_ISOLATION=true

VOLUME ["/data/home", "/data/workspaces"]
EXPOSE 8790

# 服务以 root 运行（用于切换到 agent 用户、创建并 chown 目录）；CLI 一律以 agent 运行
USER root
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD ["python3", "/opt/runner/server.py", "--healthcheck"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "/opt/runner/server.py"]
