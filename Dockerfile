# syntax=docker/dockerfile:1
# Multi-stage headless JMeter AI Agent image (Java 17 + Apache JMeter 5.6.3 + FastAPI MCP backend)

FROM python:3.11.11-slim-bookworm AS builder

ARG JMETER_VERSION=5.6.3
ARG JMETER_SHA512=5978a1a35edb5a7d428e270564ff49d2b1b257a65e17a759d259a9283fc17093e522fe46f474a043864aea6910683486340706d745fcdf3db1505fd71e689083

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Download and verify Apache JMeter 5.6.3 against Apache's published SHA-512 checksum
RUN curl -fsSL "https://archive.apache.org/dist/jmeter/binaries/apache-jmeter-${JMETER_VERSION}.tgz" -o /tmp/jmeter.tgz \
    && echo "${JMETER_SHA512}  /tmp/jmeter.tgz" | sha512sum -c - \
    && mkdir -p /opt/jmeter \
    && tar -xzf /tmp/jmeter.tgz -C /opt/jmeter --strip-components=1 \
    && rm -f /tmp/jmeter.tgz

# Install Python dependencies into an isolated virtual environment
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY jmeter-agent-backend/requirements.txt /build/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /build/requirements.txt


FROM python:3.11.11-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:/opt/jmeter/bin:$PATH" \
    JMETER_HOME="/opt/jmeter" \
    DATABASE_URL="sqlite+aiosqlite:////app/data/jmeter_agent.db" \
    DEPLOY_MODE="headless" \
    AUTO_ANALYSIS_ENABLED="false" \
    HOST="0.0.0.0" \
    PORT="8000" \
    AI_MODELS_CONFIG_FILE="/app/data/ai_models_config.json"

RUN apt-get update && apt-get install -y --no-install-recommends \
        openjdk-17-jre-headless \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 jmeter \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin jmeter

WORKDIR /app

COPY --from=builder /opt/jmeter /opt/jmeter
COPY --from=builder /opt/venv /opt/venv
COPY --chown=jmeter:jmeter jmeter-agent-backend /app
COPY --chmod=755 deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# /app itself stays root-owned. The non-root jmeter user must still be able to
# create the rotating log and the model-config temp file (.ai_models_*).
RUN mkdir -p /app/data /app/reports /app/test_plans /app/test_data /app/capacity_searches /app/logs \
    && chown -R jmeter:jmeter /app/data /app/reports /app/test_plans /app/test_data /app/capacity_searches /app/logs

# Mount persistent volumes for SQLite DB, reports, test plans, CSV test data, and capacity searches
VOLUME ["/app/data", "/app/reports", "/app/test_plans", "/app/test_data", "/app/capacity_searches"]

USER jmeter

EXPOSE 8000

# Stay uid 10001. The entrypoint only checks that volume directories are writable
# and exits with a chown hint; it does not switch to root.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=3)" || exit 1

CMD ["sh", "-c", "exec uvicorn app.main:app --host \"${HOST:-0.0.0.0}\" --port \"${PORT:-8000}\""]
