# Forge Chat — missions in CLIENT, Beta and other GitHub repositories

This feature is **not deployed automatically by merging**. The VPS must fetch the
new Forge Link version and rerun the multi-agent installer (with an explicit ref
during PR testing). All existing Forge Chat credentials/data are preserved.

## What the owner can do

In Forge Chat, start a **new** conversation, select a GitHub repository from the
project dropdown and ask Claude to inspect issues/PRs, delegate implementation to
Codex, request a Grok review, run tests, and open a PR. Each mission binds to one
repository on the authenticated controller; it cannot be moved later. Opening an
existing conversation shows its repository and disables the selector.

The displayed projects are an explicit allowlist, not arbitrary Git URLs. Initial
configuration for this deployment includes:

- `example-org/forge-link` (the original default)
- `example-org/client-ops`
- `example-org/beta-chief`
- `example-org/beta-marketing-agent`
- `example-org/beta-os`

Set `FORGE_AGENT_REPOSITORIES` in `~/forge-agents/agents.env` to change the allowed
set, using comma-separated `owner/repo` slugs. `FORGE_GITHUB_REPOSITORY` (the audit
log repository) is always the first/default option. Never give the UI arbitrary
clone URLs. If configuration changes, rerun the installer to update **both** the
controller's environment and worker profile allowlist.

## Execution architecture

- The owner-selected repository is persisted in
  `agent_mission_projects(mission_id, repository, branch)` in the controller SQLite.
- Director/worker jobs inherit the immutable repository and branch in their payload.
- A worker with `--projects-root` and `--allowed-repos` verifies the repository
  against its own allowlist, validates the deterministic mission branch, and runs
  agents in `~/forge-agents/projects/<owner>/<repo>/<mission-hash>`.
- The checkout is cloned once using the authenticated `gh` CLI (or `git` as a
  fallback) into a `<hash>.staging` directory, switched to its own
  `agent-work/forge-<hash>` branch, given the "Forge Link Agents" git identity and
  only then renamed into place, so a worker killed mid-clone never leaves a
  half-made workspace. It is reused across handoffs and later messages.
- Every new mission has a **separate checkout and branch**, even if two missions
  target the same repository. The worker refuses a checkout whose `origin` is
  another repository. Agents have a shell and may switch branches themselves
  (for example to open a PR); that is tolerated, the repository identity is what
  is enforced.
- Jobs of one mission take an execution lock on the checkout. Waiting for it, and
  cloning, count against the job's timeout; a busy checkout fails the job with a
  clear message instead of hanging.
- The **director** of a repository-bound mission runs inside the checkout in
  read-only mode with `Read/Grep/Glob` and only `gh issue|pr list|view`,
  `gh pr diff` and a few harmless `git` queries. It still cannot edit, commit or
  delegate to itself: tasks that need to act are delegated to Codex or Grok (or to
  Claude when another agent is the director).
- A binding created for a message that GitHub then failed to record is removed, so
  the owner can retry with another repository.
- Pre-feature conversations without a binding continue using the legacy shared
  `~/forge-agents/workspace` rather than switching workspace mid-mission.
- Conversation Markdown remains in Forge Link's configured GitHub audit branch;
  commits and branches shown under Results link to the *selected code repository*.

## Important permissions and limits

Agents use the VPS user's existing GitHub login. Confirm `gh auth status` and
that `gh repo clone example-org/client-ops` (and the relevant Beta repo) would
be permitted. Do **not** run a clone into a valuable existing directory.

The worker runs with broad VPS permissions as previously authorized by the owner.
Repository and branch scope is enforced when choosing the checkout; shell agents
still technically can reach other paths using their credentials. To guarantee
that default branches cannot be modified, configure GitHub branch protection and
limit the credential's repositories/permissions. The prompts instruct agents to
work on the mission branch and leave PR merging to the owner.

There is no new central issue-planner UI. Use a normal chat instruction naming
issues or PRs. Agents can use `gh issue list`, `gh issue view`, `gh pr view`,
`git`, tests and `gh pr create` where the VPS user is authorized. Creating an
actual PR depends on those provider tools and permissions, not just on selecting
a repository.

## Deploy safely after review

```sh
# After merge (only when no missions are actively executing):
git -C ~/forge-agents/app fetch origin
git -C ~/forge-agents/app switch -C main origin/main
cd ~/forge-agents/app
FORGE_AGENTS_REF=main bash deploy/install-agents-user.sh
FORGE_AGENTS_REF=main bash deploy/install-chat-user.sh
systemctl --user status forge-link-agents forge-link-agents-worker forge-chat
```

To test the unmerged PR instead, switch the app checkout to
`feature/multi-repo-missions` from `origin/feature/multi-repo-missions`
and use `FORGE_AGENTS_REF=feature/multi-repo-missions` for both installers.
Never update the experimental agent stack mid-mission.

The agents installer now defaults to `main`. It restarts the experimental
controller and worker, so schedule the update between active jobs. It does not
change other Forge Link services on ports 18787/18789.

## Validation

- Run `python3 -m unittest tests.test_multi_agent_projects
  tests.test_multi_agent_views tests.test_forge_chat`.
- Verify `GET /api/multi-agent/overview` lists the approved repositories.
- Start one real CLIENT issue-only mission in the chat, then one Beta issue-only
  mission. Confirm two different checkout paths, correct `origin` and branches.
- In a third real mission, request a tiny fix, tests, push and a PR. Verify that
  the PR is in the selected repo and **nothing** was pushed to its default branch.
- Confirm older Forge Chat conversations can still continue.

The checklist above was executed on the Contabo VPS on 2026-11-18 with real Claude,
Codex and Grok agents; the raw evidence stays in the private repository. Real Safari/WebKit was **not** available and
is untested.

## Known limits

- One worker runs jobs one at a time: missions in different repositories interleave
  rather than run in parallel.
- Shell agents run with the VPS user's permissions; checkouts are isolated by working
  directory, not by sandbox. Use branch protection and a repository-scoped credential.
- If a provider's own sub-processes survive a timeout kill they can still touch the
  checkout after the lock is released (the runner only kills its direct child).
- A director that delegates to two agents in parallel may re-delegate to one of them
  when it is woken by the first result (seen once in the E2E run); this is director
  behaviour from the multi-agent design, not repository binding.
- Missions created before this feature show the audit repository as their project and
  keep using `~/forge-agents/workspace`.
