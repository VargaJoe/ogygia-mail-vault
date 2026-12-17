# Deployment README

## Quick Start

1. Copy the environment template:
   ```bash
   cp .env.example .env
   ```

2. Edit `.env` with your preferred settings (port, data path, image tag, UID/GID).

   For reproducible deployments, set `OGYGIA_IMAGE_TAG` to a release version,
   for example `0.2.0-alpha.4`. GitHub release bundles already pin this value to
   their matching version. Use `latest` only when you intentionally want updates
   from manually published `main` builds.

   For Raspberry Pi default user (`pi`), usually keep:
   ```bash
   OGYGIA_UID=1000
   OGYGIA_GID=1000
   ```

3. Start the container:
   ```bash
   docker compose up -d
   ```

4. Open `http://localhost:<OGYGIA_PORT>` in your browser.

## Redeploy

Use `redeploy.sh` with a Docker Compose version supporting `up --wait --wait-timeout`. It pulls the configured image before replacing the running service and waits for the application health check.

```bash
chmod +x redeploy.sh
./redeploy.sh
```

If the pull fails, the running service stays up. If the health check fails, inspect `docker compose logs ogygia` before retrying.

## Troubleshooting

### 500 Error on vault creation

If you see "500 Internal Server Error" when creating a vault, the issue is usually one of:

1. **Data directory permissions / UID mismatch** — Ensure `.env` has correct:
   ```bash
   OGYGIA_UID=1000
   OGYGIA_GID=1000
   ```
   and run `redeploy.sh` again.
2. **Docker image architecture mismatch** — On ARM devices (Raspberry Pi), ensure you're using the ARM64 image:
   ```bash
   # Check your architecture
   uname -m    # Should output aarch64 (ARM 64-bit) or armv7l (ARM 32-bit)

   # If armv7l, build locally instead of pulling from hub:
   git clone https://github.com/VargaJoe/ogygia-mail-vault.git
   cd ogygia-mail-vault
   docker build -t ogygia-local .
   # Then edit docker-compose.yml: image: ogygia-local
   docker compose up -d
   ```

3. **Enable verbose logging** — Add to `.env`:
   ```bash
   OGYGIA_LOG_LEVEL=DEBUG
   ```
   Then check logs:
   ```bash
   docker compose logs -f
   ```

## Updating

Before upgrading, create an encrypted whole-vault backup in the old app's
Archive & Recovery settings and preserve its password. Alpha.4 uses vault
schema 21. An older app cannot safely open a migrated vault; a downgrade needs
a separate pre-upgrade backup. Preserve the existing data directory, service
identity and encrypted key sidecars. Never replace a live data directory with
the contents of a release package.

See `ALPHA-TESTING.md` in the versioned bundle for the tested scope, synthetic
SMTP smoke and deferred device checks. Only publish SMTP listener ports you
explicitly configured; the default Compose mapping exposes HTTP alone.

Pull the configured image and recreate the container:

```bash
docker compose pull
docker compose up -d
```

Or use the convenience script:

```bash
./redeploy.sh
```

Keep LICENSE, licenses/Ogygia-artwork.txt and THIRD_PARTY_NOTICES.md with the deployment files. The image includes project terms and dependency notices under /app and /app/notices. See the terms for source delivery when sharing copies.
