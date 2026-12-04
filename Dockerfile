FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BEARING_DB_PATH=/app/data/bearing_ledger.sqlite3 \
    BEARING_AUDIT_DIR=/app/data/audit_snapshots \
    BEARING_CONFIG_DIR=/app/configs \
    BEARING_HOST=0.0.0.0 \
    BEARING_PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data/audit_snapshots

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

CMD ["python3", "-m", "bearing_alias_search", "serve", "--host", "0.0.0.0", "--port", "8000"]
