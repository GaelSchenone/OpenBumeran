FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    OPENBUMERAN_STATE_FILE=/data/state.json \
    OPENBUMERAN_PROFILE_DIR=/data/chromium-profile \
    PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium xvfb fonts-liberation ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencias fijadas por uv.lock (mismas versiones que en desarrollo).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

ENV PATH="/app/.venv/bin:$PATH"

COPY bumeran.py login_browser.py server.py ./

VOLUME ["/data"]
EXPOSE 8000

# Chromium se ejecuta headed dentro de Xvfb: Turnstile lo trata como navegador real.
CMD ["xvfb-run", "-a", "-s", "-screen 0 1366x900x24", "python", "server.py"]
