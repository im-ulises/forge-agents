#!/usr/bin/env bash
# Installs Forge Chat (gateway + UI) next to the multi-agent stack from
# install-agents-user.sh, as a systemd USER service on 127.0.0.1 only. It reuses that
# controller and its admin token; it never opens a port to the network.
#   FORGE_AGENTS_HOME  same root as the agents installer (default ~/forge-agents)
#   FORGE_CHAT_PORT    loopback port of the gateway   (default 18791)
set -euo pipefail
ROOT=${FORGE_AGENTS_HOME:-$HOME/forge-agents}
PORT=${FORGE_CHAT_PORT:-18791}
export PATH=$HOME/.local/bin:$PATH
umask 077
[ -f "$ROOT/admin.token" ] || { echo "Run deploy/install-agents-user.sh first" >&2; exit 1; }
mkdir -p "$ROOT/chat" "$HOME/.config/systemd/user"
cd "$ROOT"
REF=${FORGE_AGENTS_REF:-$(git -C app rev-parse --abbrev-ref HEAD)}
git -C app fetch -q origin "$REF" && git -C app checkout -q -B "$REF" "origin/$REF"
if [ ! -f chat/chat-auth.json ]; then
  python3 app/forge_chat.py set-password --data chat --generate | tail -1 > chat/initial-password.txt
  echo "Initial chat password saved to $ROOT/chat/initial-password.txt (0600). Change it with: python3 app/forge_chat.py set-password --data $ROOT/chat"
fi
# Mission cap is per conversation here: a chat spans many turns.
grep -q '^FORGE_AGENT_MAX_TASKS_PER_MISSION=' agents.env || echo 'FORGE_AGENT_MAX_TASKS_PER_MISSION=60' >> agents.env
# Rebuild the message index from the GitHub record (safe to repeat).
set -a; . ./agents.env; set +a
python3 app/scripts/import_conversations.py --data data --repo "$FORGE_GITHUB_REPOSITORY" --branch "$FORGE_GITHUB_BRANCH" || echo "Import skipped (GitHub unreachable)"

cat > "$HOME/.config/systemd/user/forge-chat.service" <<UNIT
[Unit]
Description=Forge Chat gateway (owner web chat, loopback only)
After=forge-link-agents.service
Wants=forge-link-agents.service

[Service]
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
WorkingDirectory=$ROOT/app
ExecStart=/usr/bin/python3 $ROOT/app/forge_chat.py serve --data $ROOT/chat --port $PORT --admin-token-file $ROOT/admin.token
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
UNIT
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
  loginctl enable-linger "$USER" || { echo "Cannot enable linger" >&2; exit 1; }
fi
systemctl --user daemon-reload
systemctl --user enable forge-chat.service
systemctl --user restart forge-link-agents.service forge-chat.service
echo "Forge Chat listening on http://127.0.0.1:$PORT (loopback). Put an HTTPS tunnel in front of port $PORT only."
