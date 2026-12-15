FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    can-utils \
    ffmpeg \
    gpiod \
    iproute2 \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Install third-party dependencies first so code edits in src/ reuse this layer.
COPY pyproject.toml README.md ./
RUN mkdir -p src/robokube_node_agent \
    && touch src/robokube_node_agent/__init__.py \
    && uv pip install --system --no-cache ".[all]" "gpiod>=2.2.0" "setuptools>=68" \
    && rm -rf src

COPY src ./src
RUN pip install --no-deps --no-build-isolation .

ENTRYPOINT ["node-agent"]

