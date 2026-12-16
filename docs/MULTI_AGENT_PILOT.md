# Multi-agent operation (disabled by default)

Forge Link can run Claude, Codex and Grok (GLM is contemplated, not available)
as a director plus workers. The owner talks to the **director**; the director
delegates; workers run their provider CLI; every message and result is written
to the daily GitHub conversation `conversations/YYYY/MM/YYYY-MM-DD.md`.

## How it fits together

```
owner ──(admin token)──▶ POST /api/multi-agent/owner-command
        records the command on GitHub, then queues it in SQLite (agent_inbox)
processor (FORGE_AGENT_AUTONOMOUS=1) ─▶ job profile:agent.<name> on the configured worker
worker ─▶ scripts/agent_runner.py ─▶ claude | codex | cursor-agent (Grok), read-only
processor ─▶ result → GitHub; director's valid delegations → signed commands → inbox;
             a worker's result → a follow-up task for the director
```

- **Identities.** Owner: the controller's admin credential. Agents: HMAC signatures
  with a per-agent secret (`FORGE_AGENT_SECRET_<NAME>`); the processor signs on an
  agent's behalf only for jobs that the controller itself dispatched to that agent.
  Provider processes never see a secret.
- **Permissions.** Only the owner or the active director can create commands; the
  director cannot delegate to itself; recipients must be enabled (secret **and**
  worker target). Only the *director's* reply can delegate, and only through a
  strict JSON contract; a worker's text is never parsed for orders. GitHub text is
  a record, never an input: editing the file executes nothing.
- **Director.** Stored in SQLite with a revision. Only the authenticated owner can
  change it (`GET/POST /api/multi-agent/director`, stale revisions are rejected).
  `FORGE_AGENT_DIRECTOR` is just the initial value.
- **Duplicates.** Inbox key `(message_id, agent)`, job ID = hash(message, agent),
  result ID = hash(job, source message), GitHub append-once with SHA retry. Repeating
  any step after a crash, restart or GitHub outage cannot run or publish twice.
- **Loops.** At most `FORGE_AGENT_MAX_TASKS_PER_MISSION` (default 12) tasks per owner-authorized stage,
  at most 2 delegations per director reply, bounded dispatch attempts.
- **Recovery.** Results that fail to publish are retried each pass; a controller
  restart marks running jobs `interrupted` (never re-run) and that outcome is
  published to the director.

## Continuous operation on the VPS (experimental machine)

`deploy/install-agents-user.sh` installs everything sudo-free as systemd **user** services
(`forge-link-agents`, `forge-link-agents-worker`, loopback port 18790, own data under
`~/forge-agents`, `Restart=always`, linger enabled). Workers run with `--access full`:
Claude, Codex and Grok get a shell and a shared git workspace with the VPS user's own
permissions and credentials, and `FORGE_AGENT_ACCESS=full` makes the prompts say so. A
*director* job is always read-only (it only plans). This is deliberate for a recoverable
experimental machine; do not reuse the settings on a machine with data that cannot be lost.
Day-to-day commands: `MULTI_AGENT_OPERATIONS.md`. Real runs: `MULTI_AGENT_E2E.md`.
`FORGE_AGENT_JOB_TIMEOUT` (default 1800 s) bounds one provider run.

## Enable (private test controller)

Never put these in Git.

```sh
export FORGE_AGENT_AUTONOMOUS=1            # off unless exactly "1"
export FORGE_AGENT_DIRECTOR=claude         # initial value only
export FORGE_AGENT_SECRET_CLAUDE=… FORGE_AGENT_SECRET_CODEX=… FORGE_AGENT_SECRET_GROK=…
export FORGE_AGENT_TARGET_CLAUDE=<worker-id> FORGE_AGENT_TARGET_CODEX=<worker-id> FORGE_AGENT_TARGET_GROK=<worker-id>
export FORGE_GITHUB_TOKEN=…                # fine-grained, Contents: read/write on this repo only
export FORGE_GITHUB_REPOSITORY=example-org/forge-link FORGE_GITHUB_BRANCH=<non-main branch>
python forge_link.py server --data DIR     # prints why it is idle if something is missing
```

Worker (`forge-link worker --config …`) needs a node with grants
`profile:agent.claude`, `profile:agent.codex`, `profile:agent.grok` and profiles such as

```json
"profiles": {
  "agent.claude": {"argv": ["python3", "/abs/scripts/agent_runner.py", "claude"]},
  "agent.codex":  {"argv": ["python3", "/abs/scripts/agent_runner.py", "codex", "--workdir", "/abs/read-only-checkout"]},
  "agent.grok":   {"argv": ["python3", "/abs/scripts/agent_runner.py", "grok",  "--workdir", "/abs/read-only-checkout"]}
}
```

## Owner commands

```sh
export FORGE_URL=http://127.0.0.1:8787 FORGE_ADMIN_TOKEN=…
python multi_agent_pilot_cli.py director                                  # show
python multi_agent_pilot_cli.py director --set claude --expected-revision 0
python multi_agent_pilot_cli.py owner-command --to claude --mission m-1 --text "…"
```

`owner-command` prints the generated message to stderr; resend that exact file with
`--message FILE` to retry idempotently.

## Seeing why nothing happens

`GET /api/multi-agent/status` (admin) returns the director, enabled agents, the exact
configuration problem if the processor is idle, and inbox/result state counts.
A result that cannot be published is retried with exponential backoff (transient
GitHub/IO errors) or marked `publish_failed` with a note on GitHub (permanent ones);
tasks that cannot be dispatched are reported to GitHub and the director before they
are dropped; a job whose worker never claims it is cancelled after
`FORGE_AGENT_QUEUE_TIMEOUT` seconds (default 1800) and reported the same way.

## Manual, step-by-step routes (kept from the pilot)

`/api/multi-agent/promote` (signed agent command), `/publish` (signed message → GitHub),
`/publish-result` (finished job → GitHub), `/dispatch` (needs `FORGE_AGENT_MANUAL_DISPATCH=1`),
`/github-webhook` (signed push events are only quarantined; nothing executes).
All are admin-only; `/dispatch` and `/publish-result` answer 409 while the processor is enabled.

## Tests

```sh
python -m unittest discover -s tests -p 'test_multi_agent*.py' -v
python -m unittest tests.test_agent_runner
```

The automated tests use fake provider binaries and a fake GitHub transport; the run
with the real providers and the real GitHub repository is in `MULTI_AGENT_E2E.md`.
