FROM node:22-bookworm-slim AS pot-provider-builder
ARG BGUTIL_POT_PROVIDER_VERSION=2.0.2

ENV DEBIAN_FRONTEND=noninteractive \
    GIT_SSL_CAINFO=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates git python3 make g++ pkg-config \
    libcairo2-dev libpango1.0-dev libjpeg-dev libgif-dev librsvg2-dev \
    && update-ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN git config --system http.sslCAInfo /etc/ssl/certs/ca-certificates.crt \
    && git clone --depth 1 --branch "${BGUTIL_POT_PROVIDER_VERSION}" \
        https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git \
        /opt/bgutil-ytdlp-pot-provider

WORKDIR /opt/bgutil-ytdlp-pot-provider/server
RUN npm ci && npx tsc && rm -rf /opt/bgutil-ytdlp-pot-provider/.git

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OMP_THREAD_LIMIT=1 \
    MALLOC_ARENA_MAX=2 \
    NODE_OPTIONS="--max-old-space-size=128" \
    YTDL_POT_PROVIDER_URL=http://127.0.0.1:4416 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc build-essential ffmpeg ca-certificates libstdc++6 libgcc-s1 libatomic1 \
    libcairo2 libpango-1.0-0 libjpeg62-turbo libgif7 librsvg2-2 tesseract-ocr tesseract-ocr-eng \
    && update-ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 10001 waguri

COPY --from=pot-provider-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=pot-provider-builder /opt/bgutil-ytdlp-pot-provider/server /opt/bgutil-ytdlp-pot-provider/server

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /app/data && chown -R waguri:waguri /app
USER waguri

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:' + __import__('os').environ.get('PORT', '8080') + '/health', timeout=3)" || exit 1

CMD ["sh", "-c", "if [ \"$ENABLE_BGUTIL_SERVER\" = \"1\" ]; then node /opt/bgutil-ytdlp-pot-provider/server/build/main.js --host 127.0.0.1 --port 4416 & echo BGUTIL_PROVIDER_PID=$!; sleep 1; else echo BGUTIL_DISABLED_LOW_RAM=1; fi; echo CONTAINER_STARTED; exec python -u main.py"]
