FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV UV_LINK_MODE=copy
ENV PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl libstdc++6 && \
    rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv==0.11.22

COPY . /app
RUN rm -rf /app/.venv /app/.pytest_cache /app/.ruff_cache /app/.mypy_cache && \
    uv sync --frozen --no-dev

# Image-local paths are writable without making code or dependencies writable.
# Bind mounts must be provisioned for this UID/GID before deployment.
RUN install -d -o 10001 -g 10001 -m 0700 /home/etrader /app/data/ib-bridge /data/ib-bridge
ENV HOME=/home/etrader
USER 10001:10001

EXPOSE 8040 8041

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8040"]
