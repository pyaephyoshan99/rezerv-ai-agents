# Agent worker image: Python 3.12, .NET SDK, Node LTS, Git. One fresh container per run.
# Holds no credentials. From M4 the worker reaches Claude only through the control service's LLM gateway.
#
# TODO(human): confirm the .NET SDK version used by rezerv-backend (BUILD_SPEC.md section 17, item 2).
# 8.0 (LTS) is an assumption made in M0.
ARG DOTNET_SDK_IMAGE=mcr.microsoft.com/dotnet/sdk:8.0-bookworm-slim
ARG NODE_IMAGE=node:24-bookworm-slim
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${DOTNET_SDK_IMAGE} AS dotnet
FROM ${NODE_IMAGE} AS node
FROM ghcr.io/astral-sh/uv:0.9.22 AS uv

FROM ${PYTHON_IMAGE}

# Runtime libraries the .NET SDK needs, plus git.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates git libicu72 libssl3 libgssapi-krb5-2 zlib1g tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=dotnet /usr/share/dotnet /usr/share/dotnet
RUN ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

COPY --from=uv /uv /usr/local/bin/uv

ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# Install rezerv-agents into a dedicated virtualenv.
WORKDIR /opt/rezerv-agents
COPY pyproject.toml uv.lock CLAUDE.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY prompts ./prompts
RUN uv sync --frozen --no-dev
ENV PATH="/opt/rezerv-agents/.venv/bin:${PATH}" \
    REZERV_PROMPTS_DIR=/opt/rezerv-agents/prompts

# Unprivileged user; workspaces live under /work.
RUN useradd --create-home --uid 10001 agent && mkdir -p /work && chown agent:agent /work
USER agent
ENV DOTNET_CLI_HOME=/home/agent NUGET_PACKAGES=/home/agent/.nuget/packages
WORKDIR /work

CMD ["rezerv-agents", "--help"]
