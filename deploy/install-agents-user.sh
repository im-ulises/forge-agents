#!/usr/bin/env bash
# Idempotent, sudo-free install of the multi-agent stack as systemd USER services
# (controller + worker) for an experimental VPS. It never touches other Forge Link
# services: own directory, own port, own units.
#   FORGE_AGENTS_HOME  install root            (default ~/forge-agents)
#   FORGE_AGENTS_PORT  loopback port           (default 18790)
#   FORGE_AGENTS_REF   git ref of the app      (default the current PR branch)
#   FORGE_AGENTS_CONV_BRANCH  GitHub branch that receives the conversation
#   FORGE_GROK_MODEL   Cursor model used for Grok (default grok-4.7-medium-fast)
#   FORGE_AGENT_WORKERS  optional pool of independent workers, e.g. claude=2,codex=2,grok=1 (any N per provider, no ceiling)
#   FORGE_GITHUB_READ_CONFIG  optional private GitHub App configuration file for the pool
#                        (each is its own node/process; also becomes FORGE_PROVIDER_LIMITS unless that is set)
#   FORGE_AGENTS_RESTART all (default, previous behaviour) | controller | none.
#                        Restarting the worker kills the job it is running: drain first, see docs/DEPLOYMENT.md
set -euo pipefail
RESTART_MODE=${FORGE_AGENTS_RESTART:-all}
case "$RESTART_MODE" in
  all|controller|none) ;;
  *) echo "FORGE_AGENTS_RESTART must be all, controller or none" >&2; exit 1 ;;
esac
ROOT=${FORGE_AGENTS_HOME:-$HOME/forge-agents}
PORT=${FORGE_AGENTS_PORT:-18790}
REF=${FORGE_AGENTS_REF:-main}
CONV=${FORGE_AGENTS_CONV_BRANCH:-agent-conversations/vps}
REPO_SLUG=${FORGE_GITHUB_REPOSITORY:-example-org/forge-link}
GROK_MODEL=${FORGE_GROK_MODEL:-grok-4.7-medium-fast}
export PATH=$HOME/.local/bin:$PATH
umask 077
mkdir -p "$ROOT" "$HOME/.config/systemd/user"
cd "$ROOT"

# Application checkout (separate from any development tree) and the agents' workspace.
[ -d app/.git ] || git clone -q "https://github.com/$REPO_SLUG.git" app
# Two separate commands: in an && list a failed fetch would not stop `set -e` and a stale checkout would be installed.
git -C app fetch -q origin "$REF"
git -C app checkout -q -B "$REF" "origin/$REF"
[ -d workspace/.git ] || git clone -q "https://github.com/$REPO_SLUG.git" workspace
git -C workspace config user.name "Forge Link Agents"
git -C workspace config user.email "agents@users.noreply.github.com"

# Controller data, owner credential and agent identities (all 0600, generated once).
if [ ! -f data/controller.json ]; then
  python3 app/forge_link.py init --data data --url "http://127.0.0.1:$PORT" | tail -1 | tr -d '\n' > admin.token
fi
if [ ! -f agents.env ]; then
  python3 - "$REPO_SLUG" "$CONV" > agents.env <<'PY'
import secrets, sys
print("FORGE_AGENT_AUTONOMOUS=1\nFORGE_AGENT_ACCESS=full\nFORGE_AGENT_DIRECTOR=claude")
for n in ("CLAUDE", "CODEX", "GROK"):
    print(f"FORGE_AGENT_SECRET_{n}={secrets.token_hex(24)}")
print(f"FORGE_GITHUB_REPOSITORY={sys.argv[1]}\nFORGE_GITHUB_BRANCH={sys.argv[2]}")
PY
fi
# Worker node + config, registered once.
if [ ! -f worker.json ]; then
  PYTHONPATH=app python3 - "$ROOT" "$PORT" "$GROK_MODEL" >> agents.env <<'PY'
import json, sys
from pathlib import Path
from forge_link import Store
root, port, grok = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
store = Store(root / "data" / "forge.sqlite3")
grants = [f"profile:agent.{n}" for n in ("claude", "codex", "grok")]
node = store.add_node({"name": "agents-vps", "kind": "vps", "grants": grants})
runner = str(root / "app" / "scripts" / "agent_runner.py")
common = ["--access", "full", "--workdir", str(root / "workspace"), "--timeout", "1740"]
profiles = {n: {"argv": ["python3", runner, n, *common, *(["--model", grok] if n == "grok" else [])]}
            for n in ("claude", "codex", "grok")}
profiles = {f"agent.{n}": p for n, p in profiles.items()}
cfg = {"url": f"http://127.0.0.1:{port}", "node_id": node["id"], "token": node["token"], "name": "agents-vps",
       "work_dir": str(root / "work"), "profiles": profiles}
(root / "worker.json").write_text(json.dumps(cfg))
for n in ("CLAUDE", "CODEX", "GROK"):
    print(f"FORGE_AGENT_TARGET_{n}={node['id']}")
PY
  chmod 600 worker.json
fi
# Existing installs: add the access flag the prompts must match.
grep -q '^FORGE_AGENT_ACCESS=' agents.env || echo 'FORGE_AGENT_ACCESS=full' >> agents.env
# claude-worker (Sonnet) identity: its own secret, distinct from CLAUDE's, generated only when the key is missing
# (new and existing installs). An existing value is never replaced and nothing is printed. Without it the
# identity stays disabled; its target defaults to FORGE_AGENT_TARGET_CLAUDE.
# --- claude-worker secret begin
if ! grep -q '^FORGE_AGENT_SECRET_CLAUDE_WORKER=' agents.env; then
  [ -z "$(tail -c1 agents.env)" ] || echo >> agents.env
  python3 -c 'import secrets; print("FORGE_AGENT_SECRET_CLAUDE_WORKER=" + secrets.token_hex(24))' >> agents.env
fi
# --- claude-worker secret end
# Repositories permitted for owner-selected missions. The audit repo is always allowed.
grep -q '^FORGE_AGENT_REPOSITORIES=' agents.env || echo 'FORGE_AGENT_REPOSITORIES=example-org/client-ops,example-org/beta-chief,example-org/beta-marketing-agent,example-org/beta-os' >> agents.env
# Worker profiles must enforce their own allowlist, not trust a job payload.
python3 - "$ROOT" <<'PY'
import json, os, sys
from pathlib import Path
root = Path(sys.argv[1])
cfgpath = root / "worker.json"
cfg = json.loads(cfgpath.read_text())
env = {k.strip(): v.strip().strip("\"'") for k, v in (line.split("=", 1) for line in (root / "agents.env").read_text().splitlines()
       if "=" in line and not line.startswith("#"))}  # systemd strips quotes from EnvironmentFile values too
# Same normalisation as the controller (strip, drop empties): both must authorise the same names.
names = [env.get("FORGE_GITHUB_REPOSITORY", ""), *env.get("FORGE_AGENT_REPOSITORIES", "").split(",")]
allowed = ",".join(dict.fromkeys(n.strip() for n in names if n.strip()))
updated = 0
for name, profile in cfg.get("profiles", {}).items():
    if not name.startswith("agent.") or not isinstance(profile.get("argv"), list):
        continue
    updated += 1
    args = profile["argv"]
    for flag in ("--projects-root", "--allowed-repos"):
        while flag in args:
            pos = args.index(flag)
            del args[pos:pos + 2]
    args.extend(["--projects-root", str(root / "projects"), "--allowed-repos", allowed])
tmp = cfgpath.with_suffix(".tmp")
tmp.write_text(json.dumps(cfg, ensure_ascii=False))
os.chmod(tmp, 0o600)
os.replace(tmp, cfgpath)
if not updated:
    sys.exit("worker.json has no agent.* profile with an argv list: nothing was configured for multi-repository missions")
print(f"worker allowlist configured on {updated} profiles", file=sys.stderr)
PY
# The GitHub token that records the conversation (rotate by editing agents.env).
grep -q '^FORGE_GITHUB_TOKEN=' agents.env || echo "FORGE_GITHUB_TOKEN=$(gh auth token)" >> agents.env
chmod 600 agents.env admin.token worker.json

# Optional pool of independent workers. Registers nodes only; nothing is restarted here.
POOL=""
if [ -n "${FORGE_AGENT_WORKERS:-}" ] || compgen -e | grep -q '^FORGE_WORKERS_'; then
  ALLOWED=$(python3 -c 'import json,sys
argv=next(p["argv"] for n,p in json.load(open(sys.argv[1]))["profiles"].items() if n.startswith("agent."))
print(argv[argv.index("--allowed-repos")+1])' worker.json)
  POOL_ARGS=()
  if [ -n "${FORGE_GITHUB_READ_CONFIG:-}" ]; then
    POOL_ARGS+=(--github-read-config "$FORGE_GITHUB_READ_CONFIG")
  fi
  WORKER_SPEC_ARGS=()
  if [ -n "${FORGE_AGENT_WORKERS:-}" ]; then
    WORKER_SPEC_ARGS+=(--workers "$FORGE_AGENT_WORKERS")
  fi
  POOL=$(python3 app/scripts/register_worker_pool.py --root "$ROOT" --port "$PORT" "${WORKER_SPEC_ARGS[@]}" \
         --allowed-repos "$ALLOWED" --grok-model "$GROK_MODEL" "${POOL_ARGS[@]}")
  python3 - "${FORGE_AGENT_WORKERS:-}" "${FORGE_PROVIDER_LIMITS:-}" <<'PY'
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, "app")
from job_pool import parse_limits
from scripts.register_worker_pool import resolve_spec
spec = resolve_spec(sys.argv[1] or None)
limits = sys.argv[2] or ",".join(f"{provider}={count}" for provider, count in spec.items() if count)
parse_limits(limits)
path = Path("agents.env")
keys = {f"FORGE_AGENT_TARGET_{provider.upper()}" for provider in spec}
keep = [line for line in path.read_text().splitlines()
        if line.partition("=")[0] not in keys | {"FORGE_PROVIDER_LIMITS"}]
legacy = json.loads(Path("worker.json").read_text())["node_id"]
keep += [f"FORGE_AGENT_TARGET_{provider.upper()}=" + ("auto" if count else legacy)
         for provider, count in spec.items()]
keep.append("FORGE_PROVIDER_LIMITS=" + limits)
temp = path.with_suffix(".tmp")
temp.write_text("\n".join(keep) + "\n")
os.chmod(temp, 0o600)
os.replace(temp, path)
PY
  chmod 600 agents.env
fi

UNITS=$HOME/.config/systemd/user
cat > "$UNITS/forge-link-agents.service" <<UNIT
[Unit]
Description=Forge Link multi-agent controller (experimental VPS)
After=network-online.target

[Service]
EnvironmentFile=$ROOT/agents.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
WorkingDirectory=$ROOT/app
ExecStart=/usr/bin/python3 $ROOT/app/forge_link.py server --data $ROOT/data --port $PORT
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
cat > "$UNITS/forge-link-agents-worker.service" <<UNIT
[Unit]
Description=Forge Link multi-agent worker (runs Claude, Codex and Grok jobs)
After=forge-link-agents.service
Wants=forge-link-agents.service

[Service]
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
WorkingDirectory=$ROOT
ExecStart=/usr/bin/python3 $ROOT/app/forge_link.py worker --config $ROOT/worker.json
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
cat > "$UNITS/forge-link-agents-worker@.service" <<UNIT
[Unit]
Description=Forge Link pool worker %i (one independent agent session at a time)
After=forge-link-agents.service
Wants=forge-link-agents.service

[Service]
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
WorkingDirectory=$ROOT
ExecStart=/usr/bin/python3 $ROOT/app/forge_link.py worker --config $ROOT/workers/%i.json
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
# Services must outlive the SSH session, and a re-run must load the freshly checked-out code.
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
  loginctl enable-linger "$USER" || { echo "Cannot enable linger: services would stop at logout" >&2; exit 1; }
fi
systemctl --user daemon-reload
systemctl --user enable forge-link-agents.service forge-link-agents-worker.service
for name in $POOL; do systemctl --user enable "forge-link-agents-worker@$name.service"; done
case "$RESTART_MODE" in
  all) systemctl --user restart forge-link-agents.service forge-link-agents-worker.service ;;
  controller) systemctl --user restart forge-link-agents.service ;;
  none) echo "Services left as they are. Apply configuration and start/restart pool workers after draining." ;;
esac
if [ "$RESTART_MODE" != "none" ]; then
  for name in $POOL; do systemctl --user start "forge-link-agents-worker@$name.service"; done
fi
echo "Installed under $ROOT. Owner credential: $ROOT/admin.token (0600). Status: systemctl --user status forge-link-agents"
