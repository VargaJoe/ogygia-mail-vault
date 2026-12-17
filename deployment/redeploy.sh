#!/bin/bash
# Redeploy script for Ogygia Mail Vault
# Handles: folder creation, permissions, image pull, and container recreation

set -e
cd -- "$(dirname -- "$0")"

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Ogygia Mail Vault – Redeploy Script"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# Check if user can run docker without sudo
if ! docker ps &> /dev/null; then
    echo ""
    echo "⚠️  Cannot run docker commands without sudo."
    echo "Add your user to the docker group:"
    echo "  sudo usermod -aG docker \$USER"
    echo "  newgrp docker"
    echo ""
    exit 1
fi

# Check if .env exists
if [ ! -f .env ]; then
    echo ""
    echo "⚠️  .env file not found. Creating from template..."
    cp .env.example .env
    # Convert CRLF to LF
    sed -i 's/\r$//' .env
    echo "✓ Created .env – please edit with your settings"
    exit 1
fi

# Convert CRLF to LF (in case .env was copied from Windows)
sed -i 's/\r$//' .env

# Load selected variables from .env without executing arbitrary shell code
while IFS='=' read -r key value; do
    # Skip empty lines and comments
    if [[ -z "$key" || "$key" =~ ^[[:space:]]*# ]]; then
        continue
    fi
    # Trim whitespace from key
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    case "$key" in
        OGYGIA_*)
            # Trim leading/trailing whitespace from value
            value="${value#"${value%%[![:space:]]*}"}"
            value="${value%"${value##*[![:space:]]}"}"
            # Strip surrounding double quotes, if present
            if [[ "$value" == \"* && "$value" == *\" ]]; then
                value="${value%\"}"
                value="${value#\"}"
            fi
            export "$key=$value"
            ;;
    esac
done < <(grep -Ev '^[[:space:]]*($|#)' .env || true)

# Default values if not set in .env
DATA_PATH="${OGYGIA_DATA_PATH:-./data}"
PORT="${OGYGIA_PORT:-8000}"
IMAGE="$(docker compose config --images ogygia)"

echo ""
echo "Configuration:"
echo "  Data path:   $DATA_PATH"
echo "  Port:        $PORT"
echo "  Image:       $IMAGE"
echo ""

# Resolve the same image as Compose and keep an existing instance running if the pull fails.
echo "Pulling configured Docker image..."
docker compose pull ogygia

# Create data directory
echo "Creating data directory..."
mkdir -p "$DATA_PATH" 2>/dev/null || sudo mkdir -p "$DATA_PATH"

# Fix permissions (use sudo only if needed)
if [ -w "$DATA_PATH" ]; then
    chmod 755 "$DATA_PATH"
else
    echo "  (Fixing permissions with sudo...)"
    sudo chmod 755 "$DATA_PATH"
    sudo chown "$USER:$USER" "$DATA_PATH" 2>/dev/null || true
fi
echo "✓ Directory ready at $DATA_PATH"

# Compose replaces the running service only after the new image is available.
echo "Starting container and waiting for the application health check..."
docker compose up -d --force-recreate --wait --wait-timeout 120 ogygia

# Show access info
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "✓ Redeploy complete!"
echo ""
echo "Access the application at:"
echo "  http://localhost:$PORT"
echo ""
echo "View logs:"
echo "  docker compose logs -f"
echo ""
echo "Stop:"
echo "  docker compose down"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
