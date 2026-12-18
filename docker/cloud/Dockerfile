# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.12.18 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-default-groups --extra cloud --no-install-project
COPY box_agent ./box_agent
RUN useradd --create-home assistant
USER assistant
EXPOSE 8080
HEALTHCHECK --timeout=5s CMD ["/app/.venv/bin/python", "-c", "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.getenv('BOX_CLOUD_PORT','8080')+'/live',timeout=3)"]
CMD ["/app/.venv/bin/python", "-m", "box_agent.cloud"]
