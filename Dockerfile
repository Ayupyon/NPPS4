ARG PYTHON_VERSION=3.15

FROM python:${PYTHON_VERSION}-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /bin/uv
ENV UV_LINK_MODE=copy UV_NO_PROGRESS=1

WORKDIR /build
COPY requirements.txt .
# main.py uses Gunicorn on Linux when launched with more than one worker.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /opt/venv \
    && uv pip install --python /opt/venv/bin/python --only-binary :all: -r requirements.txt gunicorn

FROM python:${PYTHON_VERSION}-slim AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tini util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /config /runtime /keys /app/data

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    NPPS4_CONFIG=/config/config.toml

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY . .

ENTRYPOINT ["/usr/bin/tini", "-g", "--"]
CMD ["/opt/venv/bin/python", "/app/main.py", "-H", "0.0.0.0", "-p", "51376", "-w", "1"]
