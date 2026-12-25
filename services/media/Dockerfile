# Independent of the conversation runtime. Build from services/media only.
FROM node:22-bookworm-slim AS cli
RUN npm install -g @openai/codex@0.179.0 \
    && codex --version \
    && find /usr/local/lib/node_modules/@openai/codex -type f -name codex -executable -exec cp {} /usr/local/bin/media-codex \; \
    && /usr/local/bin/media-codex --version

FROM python:3.12-slim
COPY --from=cli /usr/local/bin/media-codex /usr/local/bin/codex
ENV HOME=/tmp CODEX_HOME=/login PYTHONDONTWRITEBYTECODE=1
RUN install -d -m 0700 -o 1000 -g 1000 /login && codex --version
WORKDIR /tmp
USER 1000:1000
COPY runner.py /opt/media/runner.py
ENTRYPOINT ["python", "-I", "/opt/media/runner.py"]
