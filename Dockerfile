FROM ghcr.io/astral-sh/uv:0.12.1 AS uv
FROM ubuntu:24.04

ARG TARGETARCH
ARG PUID=1000
ARG PGID=1000
ARG WINE_VERSION=11.5
# Pin the exact Box64 revision validated with Nighty on Raspberry Pi 5. Using a
# commit SHA keeps builds reproducible while avoiding the v0.4.2 Wine regression.
ARG BOX64_VERSION=c01888938978d85938205ac761327081d58d6ffd

ENV DEBIAN_FRONTEND=noninteractive

# Install minimal runtime dependencies (no distro Wine 9.0, no sudo).
# Bake self-contained static Wine 11.5 (with ICU/WoW64 support) directly into /opt/wine.
RUN set -eux; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in amd64|arm64) ;; *) echo "Unsupported Docker architecture: $arch" >&2; exit 1 ;; esac; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      ca-certificates curl wget tar xz-utils python3 xvfb \
      libx11-6 libxext6 libxrender1 libxfixes3 libxrandr2 libxcomposite1 \
      libxi6 libxcursor1 libxinerama1 libxkbregistry0 libsdl2-2.0-0 libegl1 libcups2 \
      libfreetype6 libfontconfig1; \
    mkdir -p /opt/wine; \
    curl -fsSL --retry 3 "https://github.com/Kron4ek/Wine-Builds/releases/download/${WINE_VERSION}/wine-${WINE_VERSION}-amd64-wow64.tar.xz" \
      | tar -xJ -C /opt/wine --strip-components=1; \
    test -x /opt/wine/bin/wine; \
    test -f /opt/wine/lib/wine/x86_64-windows/icuuc.dll; \
    if [ "$arch" = arm64 ]; then \
      apt-get install -y --no-install-recommends build-essential cmake; \
      mkdir -p /tmp/box64; \
      curl -fSL --retry 3 "https://github.com/ptitSeb/box64/archive/${BOX64_VERSION}.tar.gz" \
        | tar -xz -C /tmp/box64 --strip-components=1; \
      cmake -S /tmp/box64 -B /tmp/box64/build -DARM_DYNAREC=ON -DCMAKE_BUILD_TYPE=Release; \
      cmake --build /tmp/box64/build --parallel "$(nproc)"; \
      cmake --install /tmp/box64/build; \
      test -x /usr/local/bin/box64; \
      apt-get purge -y --auto-remove build-essential cmake; \
      rm -rf /tmp/box64; \
    fi; \
    rm -rf /var/lib/apt/lists/*

# Host-level binfmt registrations commonly point to /usr/bin/box64.
RUN if [ -x /usr/local/bin/box64 ]; then \
      ln -sf /usr/local/bin/box64 /usr/bin/box64; \
      test -x /usr/bin/box64; \
    fi

COPY --from=uv /uv /uvx /usr/local/bin/

# Create a dedicated non-root user for running Nighty (no sudo).
RUN set -eux; \
    test "$PUID" -gt 0; test "$PGID" -gt 0; \
    userdel -r ubuntu 2>/dev/null || true; \
    groupadd -o -g "$PGID" nighty; \
    useradd -o -u "$PUID" -g "$PGID" -m -s /bin/bash nighty

WORKDIR /app
COPY --chown=nighty:nighty scripts/ /app/scripts/
COPY --chown=nighty:nighty config/ /app/config/
COPY --chown=nighty:nighty .env.example /app/.env.example

RUN mkdir -p /data/nighty /app/dist/ws_extensions && \
    chown -R nighty:nighty /app /data

ENV WEBUI_HOST=127.0.0.1 \
    BRIDGE_HOST=0.0.0.0 \
    PATH="/opt/wine/bin:${PATH}" \
    WINE_BIN=/opt/wine/bin/wine \
    PYTHONIOENCODING=utf-8 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_DIR=/etc/ssl/certs

USER nighty

VOLUME ["/data"]

EXPOSE 8088

HEALTHCHECK --interval=15s --timeout=5s --start-period=360s --retries=4 \
  CMD curl -fsS "http://127.0.0.1:${BRIDGE_PORT:-8088}/ready" | grep -q '"ready": true' || exit 1

CMD ["bash", "scripts/docker-entrypoint.sh"]
