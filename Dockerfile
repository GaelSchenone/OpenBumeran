FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENBUMERAN_STATE_FILE=/data/state.json \
    OPENBUMERAN_PROFILE_DIR=/data/chromium-profile \
    PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium xvfb fonts-liberation ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir \
        "curl_cffi>=0.7" \
        "fastapi>=0.110" \
        "uvicorn[standard]>=0.29" \
        "playwright>=1.40"

COPY bumeran.py login_browser.py server.py ./

VOLUME ["/data"]
EXPOSE 8000

# Chromium se ejecuta headed dentro de Xvfb: Turnstile lo trata como navegador real.
CMD ["xvfb-run", "-a", "-s", "-screen 0 1366x900x24", "python", "server.py"]
