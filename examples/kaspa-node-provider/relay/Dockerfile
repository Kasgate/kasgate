FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
RUN useradd --system --uid 10001 relay && install -d -o relay -g relay -m 700 /srv/keys
USER relay
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import os,sys,urllib.request,urllib.error\nr=urllib.request.Request('http://127.0.0.1:8080/v1/info',headers={'X-KasGate-Origin-Secret':os.environ['RELAY_ORIGIN_SECRET']})\ntry:\n    urllib.request.urlopen(r,timeout=4)\nexcept urllib.error.HTTPError as e:\n    sys.exit(1 if e.code in (401,404) else 0)\nexcept Exception:\n    sys.exit(1)"]
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-server-header"]
