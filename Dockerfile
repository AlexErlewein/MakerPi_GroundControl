FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 TZ=Europe/Berlin
WORKDIR /app

# uv for dependency install (multi-arch: amd64 + arm64)
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Dependency layer (cached)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# App code
COPY . .
RUN uv sync --frozen --no-dev

# Runtime dirs (config/ may be bind-mounted over)
RUN mkdir -p config data

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/status', timeout=4)"

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]