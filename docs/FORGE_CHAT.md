# Forge Chat

**Long messages:** the composer never truncates pasted text. Owner messages up to 100,000 Unicode characters are accepted; the gateway and the controller enforce technical limits and reject excess input explicitly. The draft is kept if sending fails. Full messages are stored in the GitHub record; summaries of agent results have their own limits. On top of the 100,000-character cap there is a **250 KB UTF-8** cap (emoji-heavy text takes 4 bytes per character) applied identically by the composer and the gateway; the controller bounds each job at **1 MB of real UTF-8**. When a conversation continues, the director receives the **complete original brief** (never trimmed) plus the owner's latest turns (up to 8,000 characters each, with a notice of how many were omitted); a late worker receives the instruction for **its own stage**, not the newest one. Grok (Cursor Agent) receives the prompt as a command-line argument and explicitly rejects tasks over 120 KB; Claude and Codex receive it on stdin without that cap. A model provider may reject a context that exceeds its window: that must surface as an error and never silently alter the instruction.

A web chat for the owner to run the multi-agent system: write a request, the current
director coordinates Claude, Codex and Grok, and the conversation, activity and results
stay visible and recorded on GitHub. It sits **on top of** the existing controller; it
does not run agents itself.

```
browser ──HTTPS tunnel──▶ forge_chat.py (127.0.0.1:18791, owner password)
                                │  admin token, server-side only
                                ▼
                    controller (127.0.0.1:18790) ─ processor ─ worker ─ claude | codex | grok
                                │
                                └──▶ GitHub conversation record (+ SQLite index for the UI)
```

## Security model

- Only `forge_chat.py` is meant to be reachable from outside. The controller and its admin
  port stay on loopback. The gateway refuses to bind to anything but loopback.
- The owner logs in with a password of their own (scrypt hash in `chat/chat-auth.json`, 0600).
  The session is an opaque random ID in an `HttpOnly; SameSite=Strict` cookie (`Secure` behind
  HTTPS); only its SHA-256 is stored. Failed logins are throttled per client address
  (5 free tries, then a growing delay). POSTs also check `Origin`/`Sec-Fetch-Site`.
- The admin token lives in a 0600 file read by the gateway. It is never sent to the browser,
  never in JavaScript, `localStorage` or `sessionStorage` (a test checks the shipped files).
- The gateway is **not** a proxy: it exposes only `session, login, logout, state, missions
  (list/create), missions/<id> (read), missions/<id>/messages, missions/<id>/halt, director`.
- Agents cannot change the director: the change is an admin-only controller route, driven here
  only from the owner's session, with the revision check (a stale revision is a 409).
- Agent text is rendered by a small Markdown renderer that escapes everything first and only
  emits `http(s)` links; the CSP forbids inline scripts.

## What the UI shows (all from real data)

- **Missions**: list with search, state and recency; open, continue, stop, retry.
- **Project selector**: choose one allowed code repository before creating a mission. The
  repository is immutable for that conversation; each new mission uses its own clone and
  Git branch. See [Multi-repository missions](MULTI_REPO_MISSIONS.md).
- **Thread**: owner messages, and each agent's messages with who they were sent to.
  A delegation is a card ("Claude → Codex"); a result carries its job status; errors and
  quota exhaustion are highlighted.
- **Live state**: En cola, Pensando (a director job is running), Delegando, Trabajando
  (a worker job is running, with the agent), Completado, Interrumpido, Fallido, Detenida.
  They are derived from the controller's jobs and inbox; there is no progress percentage.
  The page polls (2 s while active, slower otherwise).
- **Team panel**: director, real availability of each provider (worker online / busy /
  not configured), director change with confirmation, the job timeline with durations,
  results (final summary, commits and branches **verified against GitHub**, links to the
  daily conversation file).
- **Stop** cancels queued jobs, asks the worker to kill running ones and blocks later
  delegation from that mission. **Retry** re-sends the last owner message. A new message
  continues a stopped mission.
- A new message in an existing conversation gives the (stateless) director the earlier
  turns, so context is kept. A conversation is one controller "mission"; the per-mission
  task cap (`FORGE_AGENT_MAX_TASKS_PER_MISSION`, 60 on the VPS) bounds each owner-authorized stage. A fresh authenticated owner message starts another bounded stage in the SAME conversation. In-flight results remain tied to the stage that created them; they cannot spend the new budget.

## Controller additions (admin-only)

`GET /api/multi-agent/overview`, `GET /api/multi-agent/missions[?q=]`,
`GET /api/multi-agent/missions/<id>`, `POST /api/multi-agent/missions/<id>/halt`.
Everything published to GitHub is also indexed in SQLite (`agent_messages`);
`scripts/import_conversations.py` rebuilds that index from the GitHub record.

## Install on the VPS

```sh
# after deploy/install-agents-user.sh
FORGE_AGENTS_REF=<branch> bash deploy/install-chat-user.sh
cat ~/forge-agents/chat/initial-password.txt     # then change it:
python3 ~/forge-agents/app/forge_chat.py set-password --data ~/forge-agents/chat --generate
systemctl --user restart forge-chat
```

Service: `forge-chat.service` (user unit, `Restart=always`, loopback 18791).

## HTTPS from anywhere

The gateway speaks HTTP on loopback by design; HTTPS comes from a tunnel in front of **port
18791 only**. On the VPS that is a Cloudflare *Quick Tunnel* (`deploy/install-chat-tunnel-user.sh`,
user unit `forge-chat-tunnel.service`, `Restart=always`): outbound only, no account, no open
ports, no sudo.

- Current URL: `bash deploy/chat-url.sh` (random `https://<words>.trycloudflare.com`).
- **The URL changes whenever the tunnel restarts** (service restart, VPS reboot). Quick Tunnels are
  best-effort by Cloudflare. For a stable address use a named tunnel on your own domain
  (needs Cloudflare credentials) or Tailscale Serve; point either at 127.0.0.1:18791 only.
- Behind the tunnel the session cookie is `__Host-forge_chat_session; Secure; HttpOnly;
  SameSite=Strict`, and the controller routes (`/api/state`, `/api/multi-agent/*`, `/api/jobs`) answer 404.

Password: initial value in `~/forge-agents/chat/initial-password.txt` (0600). Rotate with
`python3 ~/forge-agents/app/forge_chat.py set-password --data ~/forge-agents/chat --generate`
(this also revokes every session) and `systemctl --user restart forge-chat`.

## Verification

- `python -m unittest tests.test_forge_chat tests.test_multi_agent_views`, `node --test tests/test_chat_markdown.mjs`.
- Real runs against the deployed stack and real agents: `tests/e2e/` (needs Playwright; not in CI).
  Raw evidence and screenshots are not included in this public export.
- Browser coverage: Chromium with desktop and iPhone-sized/user-agent emulation. **Real Safari
  (WebKit) was not available on this VPS**; the CSS avoids unsupported features
  (`dvh`, `color-mix`, safe-area insets, `visualViewport` are all Safari 16+), but a check on a
  physical iPhone is still pending.
