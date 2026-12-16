FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV UV_LINK_MODE=copy
ENV PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

ARG SOURCE_REVISION=unknown
LABEL org.opencontainers.image.revision=$SOURCE_REVISION
ENV BUILD_REVISION=$SOURCE_REVISION

RUN apt-get update && \
    apt-get upgrade -y --with-new-pkgs --no-install-recommends && \
    apt-get install -y --no-install-recommends libstdc++6 && \
    rm -rf /var/lib/apt/lists/*

COPY . /app
RUN python -m pip install --no-cache-dir uv==0.13.13 && \
    rm -rf /app/.venv /app/.pytest_cache /app/.ruff_cache /app/.mypy_cache && \
    uv sync --frozen --no-dev && \
    /usr/local/bin/python -m pip uninstall -y uv && \
    rm -rf /root/.cache/uv

# Image-local paths are writable without making code or dependencies writable.
# Bind mounts must be provisioned for this UID/GID before deployment.
RUN install -d -o 10001 -g 10001 -m 0700 /home/etrader /app/data/ib-bridge /data/ib-bridge
ENV HOME=/home/etrader
USER 10001:10001

EXPOSE 8040 8041

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8040"]
