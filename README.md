# Forge Link

A small, self-hosted job controller and multi-agent coordination layer, written with the Python standard library only.

One controller keeps a job queue in SQLite and serves a web panel and an HTTP API. Workers on any machine (a VPS, a desktop PC) poll the controller over outbound HTTPS, run the jobs they are allowed to run, and report output. On top of that sits **Forge Chat**: a web chat where one "director" model (Claude, Codex, Grok) plans work and delegates to worker agents that run in a sandbox, with every step recorded and human approval gates before anything is merged.

> **Status: personal infrastructure project, published for review.** It was built for a single owner running a few machines. It is not a product, it has not been security-audited by a third party, and the user interface strings are in Spanish (code, comments, tests and these docs are in English). See [What this is not](#what-this-is-not).

## Why it exists

I wanted to run long AI-agent jobs on machines I own without exposing those machines to the internet, and to have a record of what each agent did and who approved it. Most existing tools were either hosted services or heavyweight orchestrators. This one is deliberately small enough to read.

## Try it in two minutes (no VPS, no dependencies)

Requirements: Python 3.11+, `curl`, `bash`.

```bash
git clone https://github.com/im-ulises/forge-agents
cd forge-agents
bash examples/quickstart.sh
```

The script creates a throwaway controller on `127.0.0.1`, registers a local worker through the API, submits a Python job, waits for it and prints the job record, then deletes everything. Read `examples/quickstart.sh`; it is about 40 lines and shows the whole flow.

To use the web panel instead:

```bash
python3 forge_link.py init --data ./forge-data --url http://127.0.0.1:8787   # prints the admin key once
python3 forge_link.py server --data ./forge-data
# open http://127.0.0.1:8787 and sign in with the admin key
```

## What is in here

| Area | Where to look | What it demonstrates |
| --- | --- | --- |
| Controller, queue, HTTP API | `forge_link.py` | SQLite job queue, leases, cancellation, scoped credentials (admin / worker / reporter / supervisor) |
| Auth and web hardening | `forge_link.py`, `tests/test_hardening.py` | Hashed credentials with constant-time compare, `HttpOnly; SameSite=Strict` sessions, Origin and Fetch-Metadata checks on browser mutations |
| Worker agents | `forge_link.py worker`, `scripts/agent_runner.py` | Pull-based execution, profiles without argument interpolation, per-job working directories |
| Sandbox and egress control | `scripts/agent_sandbox.py`, `scripts/egress_proxy.py`, `scripts/egress_policy.py` | bubblewrap namespaces, no host network, allowlisted CONNECT proxy over a per-job Unix socket |
| Multi-agent orchestration | `multi_agent_*.py`, `forge_chat.py` | Director/worker delegation, signed commands, conversation record on GitHub |
| Delivery gates | `review_gate.py`, `integration_gate.py`, `github_publication.py`, `missions.py` | Independent review per PR commit, CI + review required for the same commit, owner approval, fencing/leases |
| Notifications | `notifications.py` | Durable outbox, at-least-once delivery, email and Web Push |
| Backup | `scripts/backup.py` | Online SQLite backup, verify, restore to a new directory |
| Deployment templates | `deploy/` | systemd units with separate controller/worker users, example tunnel config |
| Tests | `tests/` (~980 test cases) | Real HTTP and SQLite tests, no mocks of the controller |

Start with [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), then [docs/SECURITY.md](docs/SECURITY.md).

## Run the tests

```bash
python3 -m unittest discover -s tests          # ~5 minutes
node --test tests/test_chat_markdown.mjs tests/test_sw.cjs tests/test_mission_route.cjs tests/test_mobile_ui.cjs tests/test_reset_countdown.cjs
```

Some tests exercise the bubblewrap sandbox. They need `bwrap` installed and a `/usr/bin/python3` that is not a symlink into `/etc/alternatives` (see [SECURITY.md](docs/SECURITY.md), limit 5); without that they are skipped or fail depending on the test. CI (`.github/workflows/ci.yml`) runs on Python 3.11 and 3.12 and installs pinned, hash-verified dependencies for the optional notification features.

Core features need no third-party packages. Web Push encryption and some notification paths use the pinned packages in `requirements-notifications.lock.txt`.

## How this was built

See [docs/HOW_THIS_WAS_BUILT.md](docs/HOW_THIS_WAS_BUILT.md). Short version: it was developed over about six weeks with AI coding assistants doing a large share of the typing, and the tests and design constraints are what I used to keep that honest.

## What this is not

- **Not audited.** The security notes in [docs/SECURITY.md](docs/SECURITY.md) list what is tested and what is a known limit.
- **Single owner.** There is one admin identity; there are no user accounts or roles.
- **Not Windows-verified here.** The worker is plain Python and meant to run on Windows, but the automated tests run on Linux.
- **Spanish UI.** The panel and chat strings are Spanish; there is no i18n layer yet.
- **Provider integrations are brittle by nature.** Claude, Codex and Grok CLIs change; the egress allowlists and login-file locations are documented in code and may need updating.

## License

MIT, see [LICENSE](LICENSE). IBM Plex fonts in `chat/fonts/` are under their own license (`chat/fonts/LICENSE-IBM-Plex.txt`). Provider logos in `chat/app.js` belong to their owners and are used only to label which model is speaking.
