# The FastAPI backend. Built by GitHub Actions (.github/workflows/deploy.yml) and run on EC2 by
# deploy/docker-compose.yml, behind the nginx container. See docs/deploy.md.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, so a code-only change reuses this layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app/ app/
COPY scripts/ scripts/
COPY seed/ seed/

# Accounts (data/genie.db) and the session secret (data/session_secret) live in /app/data, which
# docker-compose.yml mounts as a named volume so they survive redeploys. A new named volume takes
# its owner from this directory.
RUN useradd --system --uid 10001 --no-create-home genie \
    && mkdir -p /app/data \
    && chown genie:genie /app/data
USER genie

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

# --proxy-headers: take the client IP and scheme from nginx's X-Forwarded-For/-Proto, so the per-IP
# rate limits see each visitor rather than nginx. Only senders in FORWARDED_ALLOW_IPS are believed;
# from anyone else the headers are ignored and the real peer address is used. uvicorn's default is
# this container itself (127.0.0.1), and docker-compose.yml sets it to the subnet of the network the
# backend shares with nginx alone. Never set it to "*": X-Forwarded-For is what the editor's
# "this machine only" check and the per-IP rate limits rely on.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
