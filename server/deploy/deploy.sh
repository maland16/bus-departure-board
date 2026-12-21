#!/usr/bin/env bash
# Copy server/ to the host, install dependencies, and (re)start the service.
# Usage: server/deploy/deploy.sh user@host     (or BUSBOARD_HOST=user@host)
#        BUSBOARD_CONFIG=server/config.vps.toml server/deploy/deploy.sh busboard@<vps>
set -euo pipefail

TARGET="${1:-${BUSBOARD_HOST:-}}"
if [ -z "$TARGET" ]; then
  echo "Usage: $0 user@host   (or BUSBOARD_HOST=user@host; BUSBOARD_CONFIG picks the config to upload)" >&2
  exit 2
fi
HERE="$(cd "$(dirname "$0")/.." && pwd)"
# The config isn't in git (it holds the board tokens and Grafana credentials). Each host can have its own
# (e.g. only one of them forwards to Grafana); it lands on the host as config.toml.
CONFIG="${BUSBOARD_CONFIG:-$HERE/config.toml}"

if [ ! -f "$CONFIG" ]; then
  echo "$CONFIG not found. Start from the template: cp server/config.example.toml server/config.toml" >&2
  exit 1
fi

# From the newest server-vX.Y.Z tag; the server reports it (docs/versioning.md)
VERSION="$("$HERE/../tools/version.sh" server)"
echo "Deploying busboard $VERSION to $TARGET"

rsync -a --delete \
  --exclude '.venv/' --exclude 'data/' --exclude 'data-pi/' --exclude 'data-vps/' --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --include 'config.example.toml' --exclude 'config.toml' --exclude 'config.*.toml' \
  "$HERE/" "$TARGET:busboard/"
rsync -a "$CONFIG" "$TARGET:busboard/config.toml"
# The host has no git checkout to get the version from. After the copy, whose --delete removes the last deploy's.
echo "$VERSION" | ssh "$TARGET" "cat > busboard/VERSION"

ssh "$TARGET" bash -s <<'EOF'
set -euo pipefail
if [ ! -x ~/.local/bin/uv ]; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
fi
# A user service must keep running after logout (a fresh VPS user doesn't linger by default)
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
  loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER" || true
fi
cd ~/busboard
~/.local/bin/uv sync --frozen --no-dev
mkdir -p ~/.config/systemd/user
cp deploy/busboard.service ~/.config/systemd/user/busboard.service
systemctl --user daemon-reload
systemctl --user enable busboard.service >/dev/null
systemctl --user restart busboard.service
sleep 2
systemctl --user --no-pager status busboard.service | head -5
EOF
