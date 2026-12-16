#!/usr/bin/env bash
# HTTPS access to Forge Chat through a Cloudflare Quick Tunnel (outbound only, no account,
# no open ports, no sudo). The tunnel points ONLY at the gateway port; never at the
# controller. The public URL is random and changes when the tunnel restarts:
#   deploy/chat-url.sh prints the current one.
set -euo pipefail
PORT=${FORGE_CHAT_PORT:-18791}
CLOUDFLARED=$(command -v cloudflared) || { echo "cloudflared is not installed" >&2; exit 1; }
cat > "$HOME/.config/systemd/user/forge-chat-tunnel.service" <<UNIT
[Unit]
Description=HTTPS quick tunnel to the Forge Chat gateway (port $PORT only)
After=forge-chat.service
Wants=forge-chat.service

[Service]
ExecStart=$CLOUDFLARED tunnel --no-autoupdate --url http://127.0.0.1:$PORT
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable forge-chat-tunnel.service
systemctl --user restart forge-chat-tunnel.service
for _ in $(seq 1 30); do
  URL=$("$(dirname "$0")/chat-url.sh" 2>/dev/null || true)
  [ -n "$URL" ] && { echo "Forge Chat: $URL"; exit 0; }
  sleep 2
done
echo "Tunnel started but no URL yet; run deploy/chat-url.sh" >&2
