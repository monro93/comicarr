# Stage 1: Frontend build
FROM node:22-slim AS frontend-build
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Backend build
FROM python:3.12-slim AS backend-build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock* ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --compile-bytecode
# Kindle Comic Converter CLI (kcc-c2e) without the Qt GUI / PySide6.
# CBZ for KOReader does not need Amazon kindlegen. Pin a KCC release that
# ships --keepcomicinfo and the KCS (Kindle Colorsoft) profile.
ARG KCC_VERSION=v13.0.4
ADD https://github.com/ciromattia/kcc/archive/refs/tags/${KCC_VERSION}.tar.gz /tmp/kcc.tar.gz
RUN mkdir -p /tmp/kcc \
    && tar -xzf /tmp/kcc.tar.gz -C /tmp/kcc --strip-components=1 \
    && uv pip install setuptools wheel \
    && uv pip install --no-deps /tmp/kcc \
    && uv pip install --no-cache \
        "psutil>=5.9.5" \
        "python-slugify>=1.2.1" \
        "mozjpeg-lossless-optimization>=1.2.0" \
        "natsort>=8.4.0" \
        "numpy>=1.22.4" \
        "pymupdf-lite>=2.0" \
    && rm -rf /tmp/kcc /tmp/kcc.tar.gz
# kcc-c2e imports QCoreApplication for i18n; CLI does not need Qt.
COPY docker/pyside6_stub/PySide6 /app/.venv/lib/python3.12/site-packages/PySide6
COPY . .

# Stage 3: Runtime
FROM python:3.12-slim AS runtime
ARG COMICARR_BUILD_ID
ARG COMICARR_BUILD_COMMIT
WORKDIR /opt/comicarr
# KCC on Linux extracts with 7z, then bsdtar, then unrar. p7zip often fails on
# RAR5 and Debian unrar-free cannot decode it, which left library CBRs
# unconverted. libarchive-tools provides bsdtar. Prefer rarlab unrar from
# Debian non-free; fall back to unar if that package is unavailable.
RUN set -eux; \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
      sed -i 's/Components: main/Components: main contrib non-free non-free-firmware/' \
        /etc/apt/sources.list.d/debian.sources; \
    elif [ -f /etc/apt/sources.list ]; then \
      sed -i 's/ main$/ main contrib non-free non-free-firmware/' /etc/apt/sources.list; \
    fi; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      git p7zip-full gosu libarchive-tools; \
    if ! DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends unrar; then \
      DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends unar; \
    fi; \
    command -v 7z; \
    command -v bsdtar; \
    command -v unrar || command -v unar; \
    rm -rf /var/lib/apt/lists/*
COPY --from=backend-build /app /opt/comicarr
COPY --from=frontend-build /app/frontend/dist /opt/comicarr/frontend/dist
COPY docker/entrypoint.sh /entrypoint.sh
COPY docker/kcc-convert /usr/local/bin/kcc-convert
RUN chmod +x /entrypoint.sh /usr/local/bin/kcc-convert \
    && find /opt/comicarr/.venv/bin -type f -print0 \
    | xargs -0 grep -l '^#!/app/.venv/bin/python' \
    | xargs -r sed -i '1s|^#!/app/.venv/bin/python|#!/opt/comicarr/.venv/bin/python|'
ENV COMICARR_BUILD_ID=${COMICARR_BUILD_ID} \
    COMICARR_BUILD_COMMIT=${COMICARR_BUILD_COMMIT} \
    PATH="/opt/comicarr/.venv/bin:$PATH"
EXPOSE 8090
VOLUME ["/config", "/comics"]
ENTRYPOINT ["/entrypoint.sh"]
CMD []
