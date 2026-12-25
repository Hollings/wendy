# syntax=docker/dockerfile:1
# Keep this build independent of the production image and its personal config.
FROM node:24-bookworm-slim AS node
WORKDIR /app/services/colibri
COPY services/colibri/package.json services/colibri/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund --omit=dev
RUN npm install --prefix /opt/claude --global --no-audit --no-fund \
    --allow-scripts=@anthropic-ai/claude-code @anthropic-ai/claude-code@2.1.354

FROM python:3.12-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git jq ripgrep sqlite3 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=node /usr/local/bin/node /usr/local/bin/
COPY --from=node /opt/claude /opt/claude
ENV PATH="/app/bin:/opt/claude/bin:${PATH}" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN useradd --create-home --uid 1000 --shell /bin/bash wendy \
    && echo '{"hasCompletedOnboarding":true}' > /home/wendy/.claude.json \
    && chown wendy:wendy /home/wendy/.claude.json \
    && claude --version

COPY --from=node /app/services/colibri/ services/colibri/
COPY services/colibri/host.mjs services/colibri/connector.mjs services/colibri/
RUN node --input-type=module -e "import './services/colibri/connector.mjs'"
COPY --chmod=0755 bin/msg bin/msgs bin/react bin/history-search bin/wake bin/
RUN sed -i 's/\r$//' /app/bin/*
COPY memory_protocol/__init__.py memory_protocol/
COPY wendy/ wendy/
ENTRYPOINT ["python", "-m", "wendy"]
