# ── Build stage ────────────────────────────────────────────────────────
FROM python:3.12-slim-trixie AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libsqlcipher-dev \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── Runtime stage ─────────────────────────────────────────────────────
FROM python:3.12-slim-trixie AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
        libsqlcipher1 \
    && rm -rf /var/lib/apt/lists/*

# Copy installed packages from builder
COPY --from=builder /install /usr/local

RUN groupadd -r ogygia && useradd -r -g ogygia -d /app -s /sbin/nologin ogygia

WORKDIR /app
LABEL org.opencontainers.image.licenses="LicenseRef-Ogygia-Mail-Vault-2.0 AND LicenseRef-Ogygia-Mail-Vault-Artwork-1.0"
COPY LICENSE THIRD_PARTY_NOTICES.md pyproject.toml package.json package-lock.json requirements.txt ./
COPY licenses/Ogygia-artwork.txt licenses/
COPY packaging/licenses/ packaging/licenses/

FROM runtime AS assembly
COPY build.py ./
COPY scripts/assemble_release_notices.py scripts/distribution_terms.py scripts/check_sqlcipher_runtime.py scripts/
COPY ogygia/ ogygia/

RUN python scripts/assemble_release_notices.py --output /app/notices
RUN python build.py

# Development files stay in the disposable test target.
FROM assembly AS regression
COPY . .

FROM assembly AS compiled
COPY scripts/build_docker_runtime.py scripts/
RUN python scripts/build_docker_runtime.py /compiled

FROM runtime AS production
COPY --from=compiled /compiled/ ./
COPY --from=assembly /app/notices/ notices/
COPY --from=assembly /app/ogygia/static/ ogygia/static/
RUN python scripts/distribution_terms.pyc --image && python scripts/check_sqlcipher_runtime.pyc

RUN mkdir -p /data && chmod 777 /data

# Vault data volume
VOLUME ["/data"]
ENV OGYGIA_VAULT_PATH=/data/ogygia.cbox
ENV OGYGIA_VAULT_DIR=/data
ENV OGYGIA_HOST=0.0.0.0
ENV OGYGIA_PORT=8000
ENV OGYGIA_NO_BROWSER=1

EXPOSE 8000

USER ogygia

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4)" || exit 1

CMD ["python", "-m", "ogygia.main"]
