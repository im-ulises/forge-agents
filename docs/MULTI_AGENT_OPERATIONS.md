# Multi-agent operations runbook (systemd user services)

Applies to the stack installed by `deploy/install-agents-user.sh`. Background and
design: `MULTI_AGENT_PILOT.md`. Commands below assume the default install root
`~/forge-agents` (`FORGE_AGENTS_HOME`) and port `18790` (`FORGE_AGENTS_PORT`).

## Units

| Unit | Runs |
|---|---|
| `forge-link-agents.service` | controller: `forge_link.py server --data ~/forge-agents/data --port 18790` (host default `127.0.0.1`), plus the multi-agent processor thread |
| `forge-link-agents-worker.service` | worker: `forge_link.py worker --config ~/forge-agents/worker.json` (runs Claude/Codex/Grok jobs) |

The worker `Wants=`/starts after the controller. Both are `enable`d and the script
enables user lingering, so they survive SSH logout.

## Check status

```sh
systemctl --user status forge-link-agents forge-link-agents-worker
journalctl --user -u forge-link-agents -u forge-link-agents-worker -n 100 --no-pager
journalctl --user -u forge-link-agents -f            # follow
curl -s -H "Authorization: Bearer $(cat ~/forge-agents/admin.token)" \
     http://127.0.0.1:18790/api/multi-agent/status
```

`/api/multi-agent/status` (owner/admin only) returns `autonomous`, `director`,
`enabled` agents, `problem` (the exact configuration reason the processor is idle,
or null) and state counts for `inbox` and `results`. When idle the controller also
logs `multi-agent processor idle: ...` to stderr (visible in journalctl).

## Restart

```sh
systemctl --user restart forge-link-agents forge-link-agents-worker
```

Environment is read from `agents.env` only when the controller process starts, so
restart after any edit to it. Re-running the install script also restarts both
units and updates `~/forge-agents/app` to `FORGE_AGENTS_REF`.

## Configuration and secrets

Under `~/forge-agents` (the directory is `0700`). Only `agents.env`, `admin.token` and `worker.json` hold secrets (mode `0600`); never commit or print them:

- `agents.env` – systemd `EnvironmentFile` of the controller: `FORGE_AGENT_AUTONOMOUS`,
  `FORGE_AGENT_ACCESS`, `FORGE_AGENT_DIRECTOR`, `FORGE_AGENT_SECRET_{CLAUDE,CLAUDE_WORKER,CODEX,GROK}`,
  `FORGE_AGENT_TARGET_*`, `FORGE_GITHUB_REPOSITORY`, `FORGE_GITHUB_BRANCH`,
  `FORGE_GITHUB_TOKEN` (rotate by editing this file, then restart).
- `admin.token` – owner credential (used as the Bearer token / `FORGE_ADMIN_TOKEN`).
- `worker.json` – worker node token and agent profiles.
- `data/` controller data (SQLite, `0700`); `workspace/` the agents' git checkout and `app/` the code checkout are not secrets.

To inspect without exposing values: `cut -d= -f1 ~/forge-agents/agents.env`
(names only) or `stat -c '%a %n' ~/forge-agents/{agents.env,admin.token,worker.json}`.

## Claude worker identity (Sonnet)

`claude-worker` is a worker-only identity that runs on the Claude CLI and is pinned to Sonnet; the `claude`
director (Opus) may delegate to it. It is a separate identity with its own secret, so its signatures can
never be used as the director's. It shares the Claude worker pool and profile: it adds no unit and no extra
Claude capacity.

Deploy (no new unit, no data migration):

1. Update the checkout and re-run the install script as usual. It appends `FORGE_AGENT_SECRET_CLAUDE_WORKER`
   (random, never printed) to `agents.env` **only if the key is missing**; an existing value is never replaced.
   `FORGE_AGENT_TARGET_CLAUDE_WORKER` is optional and defaults to `FORGE_AGENT_TARGET_CLAUDE`.
2. Restart as described in "Restart" (drain running jobs first when the worker restarts).
3. Check: `cut -d= -f1 ~/forge-agents/agents.env | grep CLAUDE_WORKER` (name only). The controller refuses to
   process if two identities share the same secret (it names the variables, not the values) or if the active
   director cannot hold the director role.

Without the secret the identity is simply disabled and the director's delegations to it are dropped with the
note "disabled". The director's own identity can never be a delegation target ("self-delegation").

Rollback: remove the `FORGE_AGENT_SECRET_CLAUDE_WORKER` line (and `FORGE_AGENT_TARGET_CLAUDE_WORKER` if set)
from `agents.env` and restart the controller. Jobs and results already recorded for `claude-worker` stay valid
history; nothing queued for it is picked up after the rollback until the secret is restored, and no other
identity, signature or job id changes.

## Owner commands and director

Run from the app checkout (the CLI imports sibling modules):

```sh
cd ~/forge-agents/app
export FORGE_URL=http://127.0.0.1:18790 FORGE_ADMIN_TOKEN="$(cat ~/forge-agents/admin.token)"
python3 multi_agent_pilot_cli.py director                        # show director + revision
python3 multi_agent_pilot_cli.py director --set codex --expected-revision <rev>
python3 multi_agent_pilot_cli.py owner-command --to claude --mission m-1 --text "..."
```

`--set` requires `--expected-revision` (a stale revision is rejected). Valid names:
claude, codex, grok, glm; only enabled agents are usable. `owner-command` prints the
generated message JSON to stderr; resend it with `--message FILE` to retry without
duplicating. `FORGE_AGENT_DIRECTOR` is only the initial value; the stored director
(SQLite) wins afterwards.

## Restart / crash behavior

- Both units use `Restart=always`, `RestartSec=5`.
- On controller start, running non-agent jobs are marked `interrupted` (not published). Agent
  jobs (`profile:agent.*`) stay running so a live worker can finish them. If the worker is gone
  too, the processor interrupts the job once 90 s pass without a heartbeat (it checks every pass).
  An interrupted agent job is never re-run; its outcome is published to GitHub and a worker's
  result goes back to the director (the director's own result is addressed to the owner).
- Inbox, job and result IDs are idempotent, so repeated steps after a crash do not
  run or publish twice. Unpublished results are retried each pass.
- A queued job is cancelled (and reported) after `FORGE_AGENT_QUEUE_TIMEOUT` (default 1800 s) only if its worker is not busy with another job.

## Stop autonomy

The processor runs only if `FORGE_AGENT_AUTONOMOUS` is exactly `1`.

```sh
sed -i 's/^FORGE_AGENT_AUTONOMOUS=.*/FORGE_AGENT_AUTONOMOUS=0/' ~/forge-agents/agents.env
systemctl --user restart forge-link-agents
```

Then `GET /api/multi-agent/status` shows `"autonomous": false`. To stop everything:
`systemctl --user stop forge-link-agents-worker forge-link-agents`. Note: a re-run of
the install script keeps an existing `agents.env`, so it does not re-enable autonomy.
