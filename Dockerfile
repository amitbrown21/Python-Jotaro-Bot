FROM python:3.12-slim

# Bake the git SHA into the image so the MUSIC_BUILD log line proves which build runs.
ARG GIT_COMMIT=unknown

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    YTDLP_PLAYER_CLIENT=android_vr,tv,ios,mweb \
    GIT_COMMIT=$GIT_COMMIT

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    libopus0 \
    unzip \
    && rm -rf /var/lib/apt/lists/*

# Deno is yt-dlp's JS runtime for YouTube challenge solving; keep it in PATH.
ARG DENO_VERSION=2.9.9
ARG TARGETARCH
RUN case "${TARGETARCH}" in \
      amd64) DENO_ARCH=x86_64 ;; \
      arm64) DENO_ARCH=aarch64 ;; \
      *) echo "unsupported arch ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/deno.zip "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-${DENO_ARCH}-unknown-linux-gnu.zip" \
    && unzip -q /tmp/deno.zip -d /usr/local/bin \
    && chmod +x /usr/local/bin/deno \
    && rm /tmp/deno.zip \
    && deno --version

# Explicit UID so TrueNAS host mounts can chown 1000:1000
RUN useradd -u 1000 --create-home --shell /bin/bash botuser
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# YouTube breaks old yt-dlp often. Always pull the newest release at build time, even when the
# requirements layer is cached. Force a refresh with: docker build --build-arg YTDLP_REFRESH=$(date +%s) .
ARG YTDLP_REFRESH=0
RUN echo "yt-dlp refresh token: ${YTDLP_REFRESH}" \
    && pip install --no-cache-dir -U "yt-dlp[default]>=2026.12.12" \
    && python -c "import yt_dlp.version as v; print('yt-dlp', v.__version__)"

COPY --chown=botuser:botuser *.py ./
RUN mkdir -p /app/.yt_cache && chown botuser:botuser /app/.yt_cache

USER botuser
CMD ["python", "main.py"]
