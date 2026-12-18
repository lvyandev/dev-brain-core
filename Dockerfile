FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEV_BRAIN_HOST=0.0.0.0 \
    DEV_BRAIN_PORT=3440 \
    DEV_BRAIN_DATA_DIR=/data \
    DEV_BRAIN_KB_DIR=/kb \
    DEV_BRAIN_AUTH_MODE=static \
    DEV_BRAIN_PANEL_MODE=token

RUN useradd --create-home --uid 10001 devbrain \
    && mkdir -p /app /data /kb \
    && chown -R devbrain:devbrain /app /data /kb

WORKDIR /app

COPY --chown=devbrain:devbrain server/ /app/server/
COPY --chown=devbrain:devbrain kb-template/ /app/kb-template/
COPY --chown=devbrain:devbrain scripts/docker-entrypoint.sh /app/docker-entrypoint.sh

RUN chmod +x /app/docker-entrypoint.sh /app/server/dev_mcp_server.py /app/server/backup.py

EXPOSE 3440

VOLUME ["/data", "/kb"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3440/healthz', timeout=3)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
