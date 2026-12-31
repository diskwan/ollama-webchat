FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BIND_HOST=127.0.0.1 \
    PORT=8080 \
    OLLAMA_HOST=http://127.0.0.1:11434 \
    OCHAT_DATA_DIR=/data \
    ALLOWED_CIDRS=127.0.0.0/8,::1/128

WORKDIR /app

COPY app.py /app/app.py
COPY static /app/static

RUN groupadd --gid 10001 ochat \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /sbin/nologin ochat \
    && mkdir -p /data /config \
    && chown -R ochat:ochat /app /data /config

USER ochat

EXPOSE 8080

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import os, urllib.request; port = os.environ.get('PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=3)" || exit 1

CMD ["python3", "/app/app.py"]
