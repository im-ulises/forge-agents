#!/usr/bin/env bash
# Installs only an isolated, loopback-bound ForgeLink preview, never production.
set -euo pipefail
umask 077

SHA='859c4a7b152721397a02d9ead49cac16df0d8dc1'
PORT='18789'
REPO="${1:-$(pwd)}"
BASE="$HOME/.local/share/forge-link-preview"
RELEASE="$BASE/releases/$SHA"
DATA="$BASE/data"
UNIT="$HOME/.config/systemd/user/forge-link-preview.service"

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
for tool in git python3 tailscale systemctl curl tar; do
  command -v "$tool" >/dev/null || fail "Falta $tool. No se hicieron cambios en ForgeLink."
done
[[ -f "$REPO/forge_link.py" && -f "$REPO/agent_events.py" ]] || fail 'Indica la ruta a una copia local del repositorio forge-link.'
[[ ! -e "$UNIT" ]] || fail "Ya existe $UNIT. No se reemplaza ninguna instalación sin revisión."
[[ ! -e "$DATA/controller.json" ]] || fail "Ya existe una configuración preview. No se regenera ni se sobrescribe."
[[ "$HOME" != *' '* ]] || fail 'La ruta HOME con espacios requiere una unidad systemd personalizada.'
python3 -c 'import sys; assert sys.version_info >= (3,11), "Se requiere Python 3.11 o posterior"' || exit 1
if ! git -C "$REPO" cat-file -e "$SHA^{commit}" 2>/dev/null; then
  fail "El commit $SHA no está en esta copia. Primero ejecuta: git -C '$REPO' fetch origin feat/phase-2-agent-activity"
fi

# Tailscale must already be connected. We never enable Funnel or change ACLs.
DNS="$(tailscale status --json | python3 -c '
import json,sys,re
name=(json.load(sys.stdin).get("Self") or {}).get("DNSName", "").rstrip(".")
if not re.fullmatch(r"[a-zA-Z0-9.-]+\.ts\.net", name):
    raise SystemExit("La VPS debe estar conectada a Tailscale con un nombre .ts.net")
print(name)
')" || fail 'No se encontró un nombre DNS privado válido de Tailscale.'
PUBLIC_URL="https://$DNS:$PORT"

# Never replace an existing Serve endpoint or listener, including unrelated apps.
SERVE_STATUS="$(tailscale serve status --json 2>/dev/null || printf '{}')"
if printf '%s' "$SERVE_STATUS" | python3 -c '
import json,sys
try: data=json.load(sys.stdin)
except ValueError: raise SystemExit(1)
if "18789" in (data.get("TCP") or {}): raise SystemExit(0)
raise SystemExit(1)
'; then
  fail 'Tailscale ya está sirviendo HTTPS en 18789; no se modifica.'
fi
python3 - <<'PY' || fail 'El puerto local 18789 está ocupado. No se modifica ningún servicio.'
import socket
with socket.socket() as sock:
    sock.bind(('127.0.0.1',18789))
PY

mkdir -p "$BASE/releases" "$HOME/.config/systemd/user"
chmod 700 "$BASE" "$BASE/releases"
if [[ ! -d "$RELEASE" ]]; then
  mkdir -m 700 "$RELEASE"
  git -C "$REPO" archive --format=tar "$SHA" | tar -xf - -C "$RELEASE"
fi
python3 -m compileall -q "$RELEASE/forge_link.py" "$RELEASE/agent_events.py" "$RELEASE/notifications.py"
# This initializes a fresh controller and prints an admin token ONCE, locally.
python3 "$RELEASE/forge_link.py" init --data "$DATA" --url "$PUBLIC_URL"

PYTHON="$(command -v python3)"
cat > "$UNIT" <<UNITFILE
[Unit]
Description=ForgeLink isolated private preview (not production)
After=network-online.target
[Service]
Type=simple
WorkingDirectory=$RELEASE
ExecStart=$PYTHON -s -E $RELEASE/forge_link.py server --data $DATA --host 127.0.0.1 --port $PORT
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true
[Install]
WantedBy=default.target
UNITFILE
chmod 600 "$UNIT"
systemctl --user daemon-reload
systemctl --user enable --now forge-link-preview.service
sleep 2
systemctl --user is-active --quiet forge-link-preview.service || fail 'El servicio preview no está activo. Revisa journalctl --user -u forge-link-preview.service.'
curl --fail --silent --show-error --max-time 5 "http://127.0.0.1:$PORT/health" | python3 -c 'import json,sys; assert json.load(sys.stdin)["ok"] is True'

# Serve only on its own HTTPS port; do not touch existing Tailscale routes.
if tailscale serve --bg --https="$PORT" "http://127.0.0.1:$PORT"; then
  printf '\nPREVIEW PRIVADA PREPARADA: %s\n' "$PUBLIC_URL"
  printf 'El iPhone debe usar Tailscale en la misma tailnet y la clave admin mostrada arriba.\n'
else
  printf '\nPreview local activa, pero Tailscale Serve requiere permisos/activación.\n' >&2
  printf 'Comando manual (no ejecutado con sudo): sudo tailscale serve --bg --https=%s http://127.0.0.1:%s\n' "$PORT" "$PORT" >&2
  exit 2
fi
if command -v loginctl >/dev/null && [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)" != 'yes' ]]; then
  printf 'ATENCIÓN: Linger no está confirmado; al cerrar SSH la unidad de usuario podría detenerse.\n'
  printf 'Un administrador puede habilitarlo con: sudo loginctl enable-linger %s\n' "$USER"
fi
printf 'Servicio: systemctl --user status forge-link-preview.service\n'
printf 'No se tocó forge-link-trial, producción, ni los agentes Codex/Claude.\n'