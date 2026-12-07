# FastAPI & ML Worker Dockerfile
# Multi-stage build standardized on Python 3.11 + uv (matches CI Python 3.11)

FROM python:3.11-slim-bookworm AS builder

WORKDIR /app

# Install system build dependencies for scientific packages (hmmlearn, arch, psycopg2)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    cmake \
    make \
    libpq-dev \
    gfortran \
    libopenblas-dev \
    && rm -rf /var/lib/apt/lists/*

# Install uv for fast, deterministic dependency resolution
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY requirements-docker.txt .

RUN uv venv /app/venv && \
    uv pip install --python /app/venv/bin/python --no-cache cython numpy && \
    uv pip install --python /app/venv/bin/python --no-cache -r requirements-docker.txt

# Production stage
FROM python:3.11-slim-bookworm

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    libgomp1 \
    libopenblas0 \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /app/venv /app/venv
ENV PATH="/app/venv/bin:$PATH"
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

COPY . .

RUN useradd -m -u 1001 appuser && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=5 \
    CMD curl -f -X GET http://127.0.0.1:8000/health || exit 1

CMD ["/app/venv/bin/uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--timeout-keep-alive", "30", "--limit-concurrency", "10"]
