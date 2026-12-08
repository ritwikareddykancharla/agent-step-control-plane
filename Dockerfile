# Not built or tested on the development machine (Docker was not installed there).
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    ASCP_DATA_DIR=/data

# Dependencies first, so that source changes do not invalidate this layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

# The dataset (tasks the API can start), the results file and the static UI.
COPY bench ./bench
COPY ui ./ui

VOLUME /data
EXPOSE 8000

CMD ["uv", "run", "--frozen", "--no-dev", "uvicorn", "agent_step_control.main:app", "--host", "0.0.0.0", "--port", "8000"]
