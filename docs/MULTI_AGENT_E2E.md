# Real end-to-end run — 2026-11-17

Everything below used the **real** provider CLIs on the VPS (a dedicated unprivileged user), a real
Forge Link controller + worker, and the real GitHub repository. Nothing in this run
was a mock. The unit/integration tests elsewhere use fake binaries; this page is the
evidence that the real thing works.

## Setup (loopback only, throwaway data directory outside the repo)

- Controller `127.0.0.1:18790`, `FORGE_AGENT_AUTONOMOUS=1`, director `claude`
- One worker node with profiles `agent.claude`, `agent.codex`, `agent.grok` →
  `scripts/agent_runner.py` (worker started with an empty environment: no secrets)
- Conversation written to GitHub branch `agent-conversations/e2e-20261117`
  (a scratch branch, not `main`, not the PR branch)
- Providers: Claude (Pro subscription login), Codex (ChatGPT login), Grok via Cursor
  Agent (`grok-4.7-low-fast`). No API keys.

## Mission `e2e-002` — Claude delegates to Codex, Grok reviews

Owner command (authenticated, recorded on GitHub, then queued) →

| # | Actor | Job (8 chars) | Time | What happened |
|---|-------|---------------|------|----------------|
| 1 | claude (director) | `17fd871f` | 6 s | Returned the required JSON and delegated step 1 to Codex |
| 2 | codex | `c93d65bd` | 31 s | Read the checkout read-only and answered with file:line citations |
| 3 | claude | `a9e76a4f` | 9 s | Received Codex's result + mission history, delegated the Grok review |
| 4 | grok | `bf5c675c` | 32 s | Independently checked the citations; answered **AGREE** with reasons |
| 5 | claude | `a38f4cde` | 6 s | Final verdict for the owner, empty delegations — mission ends |

The full readable record lived in a private conversation log (not included in this public export; it also contained the first attempt,
`e2e-001`, below). 13 messages, 13 unique IDs for those two missions (21 after the regression run below).

## Regression run `e2e-003` (after the review fixes, same real providers)

Re-run on the final code (commit after `0dfa4f2`): Claude → Codex → Claude → Grok → Claude,
5 jobs all `succeeded`, Grok answered **AGREE**, 21 messages in the whole file with no duplicate
ID and 0 secret matches. Codex and Grok each verified `redact()` in `multi_agent_result.py`.

## What the live run found (and what was fixed)

1. **First pass on an empty database crashed every time** (`agent_inbox` did not
   exist yet). Fixed + test.
2. **Mission `e2e-001`: the director skipped the Grok review.** The continuation sent
   to Claude contained only Codex's result, not the owner's original steps, so Claude
   declared the mission finished. Fixed: continuations now carry the mission history
   (owner instruction first) and the frame forbids skipping requested steps; `e2e-002`
   is the corrected run. `e2e-001` is left in the record on purpose.
3. A trivial `claude -p` call cost ~498k tokens until MCP/skills were disabled
   (now ~540).

## Checks against the live controller

- Repeating processor passes and **restarting the controller** left the GitHub file
  byte-identical (`cmp`) and the DB at 8 jobs / 8 inbox rows: no duplicate jobs or messages.
- No token: `owner-command` → 401; `promote` → 401.
- Admin + forged signature → 403. A correctly signed command from Codex (not the
  director) → 403.
- Secret scan of the published conversation (GitHub token, agent secrets, admin key,
  common key shapes): 0 matches.

## Not demonstrated / still open

- **GLM**: no verified CLI or credential; the runner fails explicitly for it.
- **Worker isolation**: "read-only" providers can still *read* any file the service user
  can read (their own login files included). Run the worker as a dedicated user or in a
  namespace before using sensitive repositories. Not done here.
- **Token**: the run used the existing `gh` OAuth token (broad `repo` scope) as
  `FORGE_GITHUB_TOKEN`. Use a fine-grained token limited to Contents on this repo.
- **Crash during a provider run** was only covered by automated tests (running jobs
  become `interrupted` and are published, never re-run), not by killing a live provider.
- **Quota exhaustion** was not provoked live; detection is covered with fake CLIs.
- Autonomy is **off by default** and was enabled only for this loopback run, which has
  been stopped. Nothing is deployed.


# Continuous run on the VPS with real work — 2026-11-17 (systemd user services)

The stack from `deploy/install-agents-user.sh` ran as `forge-link-agents` +
`forge-link-agents-worker` with workers in `--access full` mode. The conversation record is kept in a private repository and is not part of this export.

| Mission | Director | What the agents really did |
|---|---|---|
| `work-001` | claude | Codex refused to edit files: the prompt still said "read-only". **Bug found**, frames now state the real access |
| `work-002` | claude | Codex created branch `agent-work/prompts-tests`, wrote `tests/test_multi_agent_prompts.py` (17 tests, run green) and **pushed it** (`d74ec09`) |
| `work-003` | claude | Grok checked out the branch, ran the tests and answered REQUEST_CHANGES with 7 concrete points |
| `work-004` | claude | Codex fixed two real bugs Grok pointed at (`98e9d4c`, 57 tests green) and pushed; Grok re-reviewed: APPROVE; Claude gave the verdict |
| `work-005` | **codex** (switched by the owner: `director --set codex`, stale revision rejected with 409) | Codex delegated the runbook to Claude, who wrote and pushed `docs/MULTI_AGENT_OPERATIONS.md`; Grok verified it against the code and found 3 inaccurate claims (fixed) |

Commits `4cb12c8` and `88b1c10` in this PR are the agents' own work, cherry-picked.

## Recovery, observed live

- **Controller restarted mid-job** (`systemctl --user restart forge-link-agents`): the 75 s
  Claude job kept running, finished, was published once and the director continued.
- **Worker stopped gracefully mid-job**: the job reported `cancelled`; the director was told
  and did not duplicate it.
- **Worker `kill -9` mid-job**: the job went `interrupted` after the 90 s lease, was published
  to GitHub and the director got it; the 45 message IDs in the file stayed unique.
- Bugs these runs exposed and that are fixed: a controller restart used to kill agent jobs;
  the owner's instruction was cut to 700 characters in continuations; expired leases were only
  evaluated on API traffic (a dead worker could leave a job `running` forever); prompts said
  "read-only" while workers could act.

## Final review by Grok (`grok-4.7-medium`, read-only)

10 findings: 7 fixed (restart-safe agent jobs, busy-worker queue timeout, owner-command redaction,
delegations with extra keys, abandon-note retry, installer restart/linger, journal logging),
1 was already fixed, and 2 are left documented: the 1 MB limit of one daily conversation file and
the Grok prompt being visible in `argv` (the Cursor CLI does not take it reliably on stdin).
