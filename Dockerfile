# Build the bgutil PO-token HTTP provider with Node 22. Keep its version in sync
# with the Python plugin pinned in requirements.txt.
FROM node:22-bookworm-slim AS pot-provider-builder
ARG BGUTIL_POT_PROVIDER_VERSION=2.0.2

# The slim image may not have a usable CA bundle for Git's HTTPS verification.
# Install the public CA certificates and explicitly tell Git which bundle to use.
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

# Python application image.
FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    YTDL_POT_PROVIDER_URL=http://127.0.0.1:4416 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc build-essential ffmpeg ca-certificates libstdc++6 libgcc-s1 libatomic1 \
    libcairo2 libpango-1.0-0 libjpeg62-turbo libgif7 librsvg2-2 \
    && update-ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Copy the Node 22 runtime and the compiled bgutil server into this container.
COPY --from=pot-provider-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=pot-provider-builder /opt/bgutil-ytdlp-pot-provider/server /opt/bgutil-ytdlp-pot-provider/server

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# The provider is intentionally bound to loopback: it is unauthenticated and
# must never be exposed as a public Railway port. Waguri and the provider share
# this container, so yt-dlp reaches it at 127.0.0.1:4416.
CMD ["sh", "-c", "node /opt/bgutil-ytdlp-pot-provider/server/build/main.js --host 127.0.0.1 --port 4416 & echo BGUTIL_PROVIDER_PID=$!; sleep 1; echo CONTAINER_STARTED; exec python -u main.py"]
