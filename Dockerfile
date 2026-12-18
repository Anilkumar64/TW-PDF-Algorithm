FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 APP_ENV=production HOST=0.0.0.0 PORT=8000 HEALTH_PORT=8001 PATH="/opt/venv/bin:$PATH"
FROM base AS builder
COPY requirements.lock requirements-lambda.lock /tmp/
RUN python -m venv /opt/venv && pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock -r /tmp/requirements-lambda.lock
FROM base
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY main.py server.py settings.py ./
COPY adapters/ ./adapters/
COPY core/ ./core/
COPY api/ ./api/
COPY models/ ./models/
COPY services/ ./services/
COPY config/ ./config/
COPY templates/ ./templates/
RUN chmod -R a-w /app
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=4s --start-period=30s CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+(os.environ.get('HEALTH_PORT') or os.environ['PORT'])+'/health',timeout=3).close()"]
CMD ["python", "server.py"]
