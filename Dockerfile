FROM python:3.14.11-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project --no-cache

FROM python:3.14.11-slim-trixie AS runtime
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1
WORKDIR /app
RUN groupadd --gid 10001 monitor && useradd --uid 10001 --gid monitor --no-create-home monitor \
    && install -d -o monitor -g monitor -m 0750 /data
COPY --from=build /app/.venv .venv
COPY app app
COPY migrations migrations
COPY alembic.ini .
USER monitor
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec python -m app.main"]
