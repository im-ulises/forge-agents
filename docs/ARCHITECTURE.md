# Architecture

Forge Link has three layers. Each one works without the ones above it.

```
                          ┌─────────────────────────────────────────────┐
 Layer 3                  │ Forge Chat  (forge_chat.py, chat/)          │
 owner-facing agent chat  │ web chat → director → workers, GitHub record│
                          └──────────────┬──────────────────────────────┘
                                         │ loopback, admin token server-side
                          ┌──────────────▼──────────────────────────────┐
 Layer 2                  │ Multi-agent processor (multi_agent_*.py)     │
 delegation + gates       │ missions.py, review_gate, integration_gate,  │
                          │ github_publication                           │
                          └──────────────┬──────────────────────────────┘
                                         │ enqueues jobs of type profile:agent.*
                          ┌──────────────▼──────────────────────────────┐
 Layer 1                  │ Controller  (forge_link.py)                  │
 queue + panel + API      │ SQLite · HTTP API · web panel                │
                          └───────▲───────────────────────▲─────────────┘
                     outbound HTTPS polling      outbound HTTPS polling
                          ┌───────┴────────┐       ┌──────┴───────────┐
                          │ Worker on VPS  │       │ Worker on a PC   │
                          │ (own user)     │       │ (no inbound port)│
                          └────────────────┘       └──────────────────┘
```

## Layer 1: controller and workers

- **One process, one SQLite file.** `forge_link.py` serves the panel (`static/`), the admin API and the worker API from `http.server`. State lives in `forge.sqlite3` (tables `nodes`, `jobs`, plus those added by later layers).
- **Pull model.** Workers authenticate with a per-node token, poll for work, and send heartbeats. Nothing needs to reach the PC from the internet. A job claim sets `status=running` and a random lease string; if heartbeats stop for `LEASE_SECONDS`, the controller marks the job interrupted instead of leaving it "running" forever.
- **Job types.** `system.info`, `python.run` (opt-in per node: `grants`), and `profile:<name>`, a command template defined in the worker's local config. Job data is written to a JSON file whose path is passed in `FORGE_PAYLOAD_PATH`; it is never interpolated into command arguments.
- **Scoped credentials.** Admin key (hash stored, shown once at `init`), per-worker tokens (revocable), a write-only *reporter* token for events, and *supervisor*/*activity* tokens for the autonomy layer. `--rotate` revokes the previous one.
- **Placement.** A job can target a node explicitly or leave `target: null` for the first free node that has the tool and the requested compute (`cpu`/`gpu`). A GPU job fails with an explicit reason if the GPU disappeared; it never silently falls back to CPU.

## Layer 2: multi-agent delegation and delivery gates

- **Director/worker.** The owner talks to a *director* (one of Claude, Codex, Grok). The director answers with structured JSON delegations; the processor signs and queues them (HMAC with per-agent secrets, signed only for jobs the controller itself dispatched). Workers run provider CLIs through `scripts/agent_runner.py`. Directors are always read-only.
- **Record.** Every owner message, delegation and result is written to a daily conversation file in a GitHub repository, with SQLite as the index for the UI. Secret-looking strings are redacted before anything is published (`multi_agent_result.py`).
- **Pools and scheduling.** `job_pool.py` decides which queued job a free worker may take: different missions run in parallel, jobs of one mission run sequentially because they share one checkout.
- **Missions and gates** (`missions.py`, `review_gate.py`, `integration_gate.py`, `github_publication.py`). A mission has a versioned delivery plan, rounds and checkpoints. A pull request is "ready" only when an independent read-only reviewer approved *that exact commit* **and** CI is green on *that exact commit*; a newer commit invalidates both. Publication to GitHub is performed by the controller with scoped permissions, not by the agent process. Unattended operation requires explicit owner authorization and a lease with a fencing generation so a stale supervisor cannot act.

## Layer 3: Forge Chat

`forge_chat.py` is the only process meant to be reachable from outside (behind an HTTPS tunnel). It authenticates the owner with its own password (scrypt), keeps the controller's admin token server-side, and forwards only an explicit route allowlist. It is not a generic proxy. See [FORGE_CHAT.md](FORGE_CHAT.md).

## Sandboxing of agent jobs

Pool jobs run inside bubblewrap (`scripts/agent_sandbox.py`): read-only system mounts, the provider login mounted read-only, host network namespace unshared. Outbound traffic goes through a loopback bridge to a per-job Unix socket served by `scripts/egress_proxy.py`, which allows CONNECT to exact hostnames on port 443 only (`scripts/egress_policy.py`; IP literals rejected, suffix tricks like `api.anthropic.com.evil` do not match). Limits are listed in [SECURITY.md](SECURITY.md).

## Notifications and backup

- `notifications.py`: a durable outbox with at-least-once delivery (email via SMTP, Web Push). Duplicates are collapsed client-side by stable Message-ID/topic; the module documents what it cannot guarantee.
- `scripts/backup.py`: uses SQLite's online backup API (not a file copy), verifies, and restores only into a new directory.

## Where to start reading

1. `forge_link.py`: `Store.enqueue`, `Store.claim` (search "lease"), then the `Handler` route table.
2. `scripts/egress_policy.py` and `scripts/agent_sandbox.py` (short, security-relevant).
3. `review_gate.py` and `integration_gate.py` docstrings for the delivery rules.
4. `tests/test_hardening.py` and `tests/test_egress.py` for how the claims are checked.

## Known structural debt

`forge_link.py` (~2,300 lines) mixes the HTTP handler, the store and the CLI, and imports the multi-agent modules directly, so the layers above are not cleanly separable yet. Splitting the handler from the store and moving routes into per-feature modules is the obvious next refactor.
