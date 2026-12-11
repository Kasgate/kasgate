# KasGate GateKeeper (testnet-10 only): paid 402 API + 24/7 canary on 127.0.0.1:8403.
# Build from apps/gatekeeper:  docker build -t kasgate-gatekeeper .
# Only the gatekeeper/ package is copied; no tests, data, keys or tokens end up in the image.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/srv \
    GATEKEEPER_DATA_DIR=/data

WORKDIR /srv

RUN useradd --create-home --uid 10001 gatekeeper \
    && mkdir -p /data \
    && chown gatekeeper:gatekeeper /data

# Same runtime pins as the gateway image (apps/gateway/requirements.txt) plus what PR 1's package declares.
RUN pip install \
    "fastapi>=0.115,<1.0" \
    "uvicorn[standard]>=0.32,<1.0" \
    "pydantic>=2.9,<3.0" \
    "pydantic-settings>=2.6,<3.0" \
    "httpx>=0.28,<1.0" \
    "kaspa==2.1.0"

COPY --chown=gatekeeper:gatekeeper gatekeeper ./gatekeeper

USER gatekeeper

EXPOSE 8403
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8403/healthz', timeout=3).status == 200 else 1)"]

# One worker on purpose: each process runs its own canary loop, and the spend ledger is shared through SQLite.
CMD ["python", "-m", "uvicorn", "gatekeeper.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8403", "--workers", "1", "--no-access-log", "--no-server-header"]
