FROM python:3.15-slim AS base

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Settings, schedules, uploads and logs. Mount a volume here to keep them when
# the container is replaced.
ENV HYPERDECK_DATA_DIR=/data \
    HYPERDECK_LOG_DIR=/data/logs \
    PYTHONUNBUFFERED=1
VOLUME /data

EXPOSE 8008 8009

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD ["python", "scripts/healthcheck.py"]

CMD ["python", "run_both.py"]
