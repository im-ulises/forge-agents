# Unattended delivery with ForgeLink (block G)

Status: **implemented in this branch, NOT activated.** No unit has been installed, enabled or
started. No physical tablet test has happened. No human approval has been recorded for any
candidate. Native Codex/Claude desktop, web and IDE activity coverage is **not** implemented:
until a collector exists for each such channel, the gate fails closed. Requirements:
the original requirements document (not included in this public export).

## Summary (files, behavior, limitations)

| File | Role |
| --- | --- |
| `missions.py` | Authoritative store and rules. Objectives, missions (full delivery plan, versioned), unattended authorization, priorities, per-block rounds/status/checkpoints, cancellation, human actions, per-session activity, capacity history with evidence ordering, leases with fencing generation, dispatch grants. Additive SQLite schema. |
| `forge_link.py` | Routes and scoped credentials: `/api/autonomy/*` (admin), `/api/supervisor/*` (supervisor token), `/api/activity/*` (activity token). `supervisor-token` / `activity-token` commands with the existing `--rotate` protection. |
| `scripts/delivery_workflow.py` | The existing controller. Two optional hooks, inactive when `authority=None` (standalone mode unchanged). `before_dispatch` runs under the dispatch mutex, after the runtime lease and the local cancellation/provider gates, immediately before `Popen`. `after_result` publishes each call's structured quota under the same mutex, before the runtime lease is released. |
| `scripts/forge_autonomy.py` | Supervisor tick and the `ForgeLinkAuthority` adapter (grant per execution, heartbeat thread, monotonic sync). Also: the durable `CapacityOutbox`, local project policy, claim outbox, collector/wrapper CLI, capacity CLI and admin CLI. |
| `deploy/forge-link-supervisor.{service,timer}` | Templates only. |
| `deploy/autonomy/*.example.json` | Example supervisor config, local policy and collector config. |
| `tests/test_autonomy.py`, `tests/test_autonomy_integration.py`, `tests/fixtures/agent_fixture.py` | Real HTTP/SQLite tests. Integrated tests run deterministic fixture agents in bwrap through the real controller. |

Behavior: an admin creates an objective and a mission whose contract is the full delivery
plan, then authorizes that exact `version` + `plan_hash` with `unattended: true`. At most
every 45 min (30..45) the supervisor polls ForgeLink. It stops without launching anything
when there is no executable authorized mission or any gate fails. Otherwise it atomically
claims one mission (new generation + random lease token). It checks the local operator
policy (repo + approved plan hash) and runs the real controller. Every controller execution
is granted by ForgeLink at the dispatch boundary. Developer grants increment the
authoritative round counter before the process starts. On completion only bounded
references are published (state sha256, candidate SHA, acceptance-packet sha256) and an
admin-only `merge_approval` human action is created.

Limitations (honest):
- Activity coverage is only as good as the configured collectors. The supplied collector is
  a **wrapper** for CLI commands (`activity wrap`). Desktop app, web and IDE sessions are
  **not** covered and remain pending. Each must get its own registered collector before
  activation; until then the owner's manual work in those channels is invisible. Do not
  activate with incomplete coverage.
- Capacity is known only from structured quota input: `rate_limit_event`-style stream events
  parsed by the controller's allowlist, or explicit structured reports. A provider or CLI
  version that emits no such structured data (no claim is made about every current Codex
  version) can only run under an explicit operational cap, which is **not a guaranteed
  quota reserve**.
- Revocation is linearized at the grant (see below), not instantaneous. A process already
  granted runs to completion; it is never killed for normal owner priority.
- The bwrap-based integration tests need a host where unprivileged user namespaces work. In
  the nested development sandbox used for this round, namespace creation is denied, so they
  are skipped there with that exact reason. That says nothing about the deployment host.
- No dashboard/UI (deferred by the owner). Human actions are API/CLI only.

## Authority model

- Mission authority (`objectives`, `missions`, `mission_blocks`, `human_actions`) is separate
  from `agent_events` (derived telemetry, never consulted for decisions) and from worker `jobs`.
- Mission states: `idle` → `running` (claimed) → `idle` | `awaiting_human_approval` |
  `blocked` | `cancelled`; `running` → `recovery_required` when the lease expires;
  `awaiting_human_approval` → `human_approved` | `human_rejected` (admin only).
- Executable = `idle` + authorized for the current version + not cancelled + objective active
  + at least one runnable block. A block is runnable when it is not terminal/blocked, has no
  failed ancestor and has no pending human action on an ancestor. The integration becomes
  runnable once every block is technically approved.
- **Grant linearization boundary.** The dispatch grant is the commit of the `dispatch`
  transaction. The controller requests it under its dispatch mutex, after acquiring the
  runtime lease and passing its local cancellation and provider-rejection checks, and starts
  the process (`Popen`) immediately afterwards. Anything committed **before** the grant
  refuses it: revocation, cancellation, plan change, manual-busy/yield, an unresolved human
  hold, or a capacity rejection. Waiting for a runtime lease therefore never launches against
  stale authority. Changes committed **after** the grant do not stop that already-granted
  process. They reach the executor through its next heartbeat (`stop`) and refuse every
  later grant. A refused grant leaves the attempt metadata as `refused` without a PID,
  consumes no round and keeps the phase/round.
- Plan change → `version+1`, authorization removed, pending merge approval superseded. A live
  claim can only heartbeat (gets `stop`) and release.
- Lease expiry → `recovery_required`; never requeued. `POST .../recover` needs
  `{"generation": N, "confirm": "executor-stopped"}`. Old tokens stay fenced. Rounds and
  checkpoints are kept.
- Rounds: at most 3 developer grants per block, keyed by `run_id:local_round`. Each grant is
  requested exactly once, at the dispatch boundary. A resumed round in the same run
  directory is not recounted. A new run directory continues from the authoritative count
  (the local state is seeded). The 4th is refused and the block becomes `max_rounds_reached`.
- Technical approval never becomes human acceptance. The supervisor cannot create or resolve
  `merge_approval`, authorize, or change settings.
- Human actions on block X hold only X's dependents and the integration. A mission-level
  action holds everything.

## Engineering role contract (`plan.engineering_roles`, prepared only)

An optional, versioned field names who may do what in an engineering plan. It is validated when a plan is
created or revised (`missions.check_engineering_roles`) and persisted in `prepared_engineering_contracts`.
Plans without the field, and missions stored before it existed, keep their meaning untouched.

| Version | Director | Executor | Auxiliary | Reviewer |
| --- | --- | --- | --- | --- |
| 1 (historical, still accepted) | Claude Opus | Codex (profiles) | none | Codex (profiles) |
| 2 (current) | Claude Opus | Claude Sonnet, the only `developer` in every profile | Claude Haiku, `access: read_only` | Codex, `access: read_only`, the only `reviewer` in every profile and in integration |

In v2 the four logical identities must be different, the plan's developer identity and model must match the
declared executor, and the plan's reviewers must be the declared reviewer. Version 2 uses the existing
`claude-worker` identity for Sonnet; the auxiliary is declared logically and has no runtime identity yet.

The contract grants nothing. GitHub writes stay with the controller, and a mission with a prepared contract
(any version) still answers 409 to unattended authorization until the engineering cycle (director dispatch,
executor provenance, independent review by SHA, CI and correction rounds) is connected and its gates pass.

## Gates (all evaluated server-side)

### Activity (both `codex` and `claude`, always)

- Each agent needs ≥1 registered collector. Each collector has one collector-level row
  (heartbeat: `idle`/`busy`, `last_active_at`) and **one row per wrapped session** (`busy`
  heartbeats, then `ended`). Concurrent sessions never overwrite each other.
- Positive idle requires all of the following:
  - a collector-level report with a **known** `observed_at`;
  - both that observation and its receipt within `activity_stale_seconds` (default 300);
  - a known last activity;
  - manual idle time ≥ `manual_idle_minutes` (default 45, separate from the timer period).
    It is measured from the latest of: `last_active_at`, the last busy receipt and each
    ended session's end.
- A missing, untimed (`observed_at: null`), old (e.g. freshly imported history) or stale
  observation is **unknown** and blocks. Receipt time is never substituted for observation
  time.
- A busy session with a stale heartbeat is unknown and blocks. A periodic idle heartbeat
  never hides it, and an abandoned session keeps blocking until it ends or the operator
  removes/re-registers the collector.
- Ordering: a report replaces the stored one only if its known `observed_at` is later than
  the stored observation. For an untimed stored report, the comparison uses its receipt
  time, which bounds the observation from above. Older or untimed idle/ended reports are
  ignored (`"ignored": "out_of_order"`). A `busy` report is always applied (conservative),
  but never resurrects an ended session.
- `busy` sets `yield_requested` on running automatic missions: heartbeat `stop`, every later
  grant refused, in-flight work finishes normally. Automatic work is represented only by
  mission leases (`automatic_work` in the status), never by collector input.
- No inference from silence, process absence, `agent_events` telemetry or an unavailable GUI.

### Capacity (per provider of the plan at claim; per role provider at each grant)

- Inputs: `windows: [{window, status, resets_at|null, remaining_percent|null}]`. Windows are
  unique per report: `five_hour|primary` (short) and
  `seven_day|seven_day_opus|seven_day_sonnet|secondary` (long). Booleans, NaN, infinities
  and out-of-range values are rejected with 400.
- `observed_at` stays null when unknown; `received_at` is recorded separately. The supervisor
  may add `dispatch_id` (its own live grant). That link is refused on the activity route and
  verified against the grant's provider.
- Evidence bounds, all on the server clock or from the reported value:
  - lower bound = `observed_at`, else the time of the linked dispatch grant, else unknown;
  - upper bound = `observed_at`, else the receipt time.
- A rejection stays **active** until an allowed report for the same window has a lower bound
  strictly after the rejection's upper bound. So an older or untimed allowed report can
  never clear a newer rejection, and a reported reset time passing never clears it. Every
  known short and long rejection blocks independently.
- One-shot probe: an operator grant (`providers/<p>/probe`) made after the rejection was
  received. It is usable only once every active rejection reports a reset in the past. It is
  consumed by exactly one grant, which records `probe_id` (auditable). That call's own live
  report, linked by `dispatch_id`, is the later evidence that can clear the rejection.
  There is no timer-based probing.
- Remaining capacity is used only from the window's latest **timed** report. That report
  must be allowed, carry `remaining_percent`, have a known future `resets_at` and be younger
  than `capacity_max_age_seconds`, and the window must have no active rejection. The value
  must exceed `reserve_percent[provider]` when configured. Basis
  `reported_remaining[_above_reserve]` needs such a report for both a short and a long
  window.
- Otherwise remaining capacity is unknown. Only an explicit
  `operational_caps[provider] = {max_active_missions, max_dispatches_per_24h}` can then
  admit work (basis `operational_cap_not_guaranteed_quota_reserve`), and it never overrides
  an active rejection. Unknown capacity with no cap is blocked.
- **Report identity and idempotency.** A controller live report is keyed by its
  authenticated grant (`dispatch:<id>`, one provider call). Other reports may carry
  `report_id` (`report:<id>`). Reports with neither are anonymous historic imports: no
  dedup, no proof. Each key is stored once in `capacity_receipts` with a content hash and
  its **first** receipt time, inside one `BEGIN IMMEDIATE` transaction.
  - An identical replay (e.g. after a lost acknowledgment) returns `duplicate: true` with
    the original `received_at` and inserts nothing. It cannot resurrect an old rejection,
    re-consume a probe or change chronology.
  - The same key with different content returns 409.
- **`unreported` window.** A rejection that names no known window becomes the explicit
  `unreported` window instead of disappearing. It never supplies remaining capacity. It is
  cleared only by allowed evidence in any window whose lower bound is strictly later than
  its upper bound.
- Live normalization is sticky: if any event of one call rejected a window, a later event of
  the same call cannot turn that window back to allowed.
- **Acknowledgment proof** (`POST /api/supervisor/capacity/status {report_key}`): says
  whether the key is known and returns its content hash, its rejected windows, whether
  exactly those rejections are superseded by strictly later allowed evidence, and whether
  an operator probe was granted after its receipt.

## Execution bridge

- Local policy (`policy.json`, 0600, operator-owned) per project: `source`, `run_root`,
  `approved_plan_hashes`. Nothing runs unless the plan hashes to the claimed hash, that hash
  is locally approved, `source` matches and the full `delivery_workflow.validate()` passes.
- Run directory `<run_root>/<mission>/<plan_hash[:16]>`. If `state.json` exists, the
  controller resumes with `--resume` semantics.
- Live capacity: the `after_result` hook builds an allowlisted report (windows/status/reset
  only, linked to the call's grant). It appends the report durably to
  `state_dir/capacity-outbox.json` together with the call's local artifact name (the
  identity of any local rejection record). This happens before delivery, under the dispatch
  mutex and before the runtime lease is released.
  - Private JSON writes fsync the file and then the parent directory after the rename.
- Outbox states:
  - `pending`: blocks every later grant until delivered. Network failure keeps the item
    and the adapter offline.
  - `acknowledged[artifact]`: stored only when the reply carries the **expected**
    `report_key` and a content hash. This is the only accepted proof that this report
    reached ForgeLink. Counters or an empty outbox prove nothing.
  - `quarantined`: a 400/409 refusal (e.g. a restored backend without the referenced grant)
    or an unverifiable receipt. Quarantined items are kept on disk and block every claim
    and grant (`capacity_reconciliation_required`, exit 2) until the operator runs
    `capacity-quarantine --release` after manual reconciliation. Released items are kept
    under `operator_released` for audit.
  - Legacy round-2 `rejected` entries are migrated into the quarantine.
- Each tick first reconciles local controller rejections that have no receipt, pending or
  quarantined entry (legacy runs, lost outbox, restored backend):
  - each is rebuilt only from the structured quotas the controller persisted;
  - `observed_at: null`, source `controller-reconciled`, keyed `report:artifact-<sha256>`;
  - it is queued and delivered before any claim. Untimed, it blocks the provider until
    strictly later live evidence or an operator probe.
- Restart after a local rejection: the controller's one-shot local probe
  (`probe_providers`) is passed only for a provider that meets all of these:
  - there is a durable receipt for **that exact local rejection artifact**;
  - ForgeLink's acknowledgment proof confirms the same key and content hash;
  - ForgeLink states that this report's rejections are superseded by strictly later
    allowed evidence, or that an operator probe was granted after its receipt.
  Older positive server state, absence of the report, or an empty outbox never count.
- ForgeLink offline: grants refused ("no new phases"), the in-flight process finishes, local
  state persists, and release/heartbeat payloads stay in the claim outbox
  (`state_dir/claims/<mission>.json`). A late write rejected because the lease expired is
  kept under `rejected` and the claim is marked superseded until the operator recovers it.
- Outcomes (tick status / CLI exit / mission status):
  | Tick status | Exit | Mission status |
  | --- | --- | --- |
  | `awaiting_human_approval` (technical candidate only) | 0 | `awaiting_human_approval` |
  | `yielded`, `deferred`, `idle`, `finished` | 0 | `idle` |
  | `blocked` (infrastructure/verification/baseline failure) | 2 | `blocked` (error lists blocks) |
  | `exhausted` (max rounds) | 2 | `blocked` |
  | `waiting_capacity` | 2 | `idle`, blocks `waiting_capacity` |
  | `policy_rejected` | 2 | `blocked` |
  | `capacity_reconciliation_required` | 2 | unchanged (nothing claimed) |
  | `offline` | 3 | unchanged |
  | `lease_lost` / `recovery_required` | 4 | `recovery_required` |

  A blocked block is not retried until `blocks/<id>/unblock` (which also returns a
  `blocked` mission to `idle`).
- Published: block status/phase/round/commit SHA, a short error (credential-like text
  redacted), state sha256, candidate SHA, packet sha256 and capacity windows. Logs, prompts,
  stdout and provider tokens stay in the run directory.

## Local setup (exact commands; do not run until the owner decides to activate)

All token/config/policy files must be regular files owned by the reading user, mode 0600,
not symlinks.

```sh
# 1. Credentials (controller data dir owner). Printed once; store them as the consuming user:
python3 forge_link.py supervisor-token --data /var/lib/forge-link
python3 forge_link.py activity-token   --data /var/lib/forge-link
#    as forge-supervisor: install -m 600 /dev/stdin /var/lib/forge-supervisor/secrets/supervisor.token
#    as the owner:        install -m 600 /dev/stdin ~/.config/forge-link/activity.token
#    restart the controller so it loads the new hashes. Rotation: same command + --rotate.

A="python3 scripts/forge_autonomy.py admin --url http://127.0.0.1:8787 --token-file $HOME/.config/forge-link/admin.token"

# 2. Settings (interval 30..45; idle threshold separate; caps are NOT quota reserves)
echo '{"supervisor_interval_minutes":45,"manual_idle_minutes":45,
       "operational_caps":{"codex":{"max_active_missions":1,"max_dispatches_per_24h":20}}}' > s.json
$A settings --json s.json

# 3. Activity coverage for BOTH agents: one collector per channel that can carry manual work.
#    CLI wrappers are provided; desktop/web/IDE collectors are NOT and must exist before activation.
echo '{"id":"claude-cli-wrapper","agent":"claude","description":"activity wrap around claude CLI"}' > c1.json
echo '{"id":"codex-cli-wrapper","agent":"codex","description":"activity wrap around codex CLI"}' > c2.json
$A collector-add --json c1.json; $A collector-add --json c2.json

# 4. Manual CLI sessions go through the wrapper (each gets its own session row);
#    a collector-level idle heartbeat (e.g. a user timer every 2 min) supplies observed idle.
python3 scripts/forge_autonomy.py activity wrap --config ~/.config/forge-link/collector.json \
    --collector claude-cli-wrapper --agent claude -- claude
python3 scripts/forge_autonomy.py activity report --config ~/.config/forge-link/collector.json \
    --collector claude-cli-wrapper --agent claude --state idle

# 5. Objective, mission (plan may be given as a path in the "plan" field), authorization
$A objective-create --json objective.json          # {"id":"client-phase3","title":"...","priority":0}
$A mission-create --json mission.json              # {"id":"...","objective_id":"...","project":"client","title":"...","plan":"/path/plan.json"}
$A mission --id <mission>                          # read version + plan_hash
$A mission-authorize --id <mission> --json auth.json   # {"version":1,"plan_hash":"<hash>","unattended":true}

# 6. Local policy approval on the supervisor host (as forge-supervisor)
python3 scripts/forge_autonomy.py policy-approve --policy /var/lib/forge-supervisor/policy.json \
    --project client --plan /path/plan.json

# 7. One manual tick (what the timer would run)
python3 scripts/forge_autonomy.py supervise --config /etc/forge-link/supervisor.json

# Operations
$A status
$A mission-revoke --id <m>; $A mission-cancel --id <m>; $A objective-cancel --id <o>
$A mission-recover --id <m> --json r.json          # {"generation":N,"confirm":"executor-stopped"}
$A block-unblock --id <m> --block <b>
$A human-action --id <m> --json t.json             # {"block_id":"ui","kind":"tablet_test","instructions":"...","expected_result":"...","evidence_required":"..."}
$A human-resolve --id <action> --json done.json    # {"status":"completed","evidence_ref":"..."}
$A provider-probe --id claude                      # one explicit probe after a reported reset
$A collector-remove --id <collector>               # also clears its (possibly abandoned) sessions
python3 scripts/forge_autonomy.py capacity --config collector.json --provider claude --stream stream.jsonl
python3 scripts/forge_autonomy.py capacity-quarantine --config /etc/forge-link/supervisor.json            # inspect
python3 scripts/forge_autonomy.py capacity-quarantine --config /etc/forge-link/supervisor.json --release  # after manual reconciliation
```

Before installing the templates in `deploy/`, run the bwrap integration tests on the target
host. Do not enable the timer before step 3 covers every manual channel.

## Local checkout observation (#61)

`forge_autonomy.py checkout-observe --policy <private-policy> --project <project> --plan <plan.json>`
observes the checkout of a locally approved plan. It uses the approved `source` from the
operator policy, verifies the Git worktree root, a single GitHub `origin` and the current
commit, and emits only the project, plan hash, repository, commit and observation time.
Git runs locally with optional locks and remote transports disabled. Use
`checkout-submit --config <supervisor-config> --project <project> --mission <id>`
to submit that observation against the current linked plan and snapshot. The supervisor
uses the same scoped credential as the existing authority API. Submission needs no
lease and grants no authorization. The receipt is valid for fifteen minutes and only
for that plan and snapshot. The Roadmap panel displays its observed commit and time.
After a requirements change, update the authority plan via its existing plan endpoint.
Send its expected version together with `expected_plan_hash` and
`roadmap_snapshot_hash` from the reviewed evidence. Then confirm the link from
the Roadmap panel. The controller checks all three references during the update
and checks them again when recording the revalidation. A revalidated link holds
new dispatches until a current checkout observation is recorded and the owner
authorizes that plan separately. On its regular tick, the supervisor checks pending
observations for locally approved plans before claiming new work or resuming a saved
lease. A tick reports any verification or refusal and checks at most four checkouts.
An expired observation holds new work again.


## Threat model

| Threat | Control |
| --- | --- |
| Supervisor token stolen | Can only poll/claim/heartbeat/dispatch/release/report capacity for authorized missions. It cannot authorize, change plans/settings, resolve human actions or record a merge approval. Execution additionally needs the local policy hash. It could post false capacity reports; it cannot clear a rejection with older or untimed evidence. |
| Malicious/compromised ForgeLink sends a plan | Nothing runs unless the exact plan hash is in the operator's local policy and `source` matches; full controller validation still applies. |
| Reporter/worker/cookie impersonation | Supervisor/activity routes are bearer-only with distinct hashes. A token matching any other configured hash is refused. Cookie POSTs to admin routes need Origin (CSRF). |
| Forged or stale idle | Only registered collectors; positive idle needs a fresh known observation; out-of-order idle ignored; per-session rows. Incomplete channel coverage is the residual risk (documented, fail-closed only for registered collectors). |
| Revocation racing a waiting call | Grant requested after the runtime lease, under the dispatch mutex, immediately before `Popen`. |
| Lost quota rejection during outage | Durable capacity outbox, written before delivery; undelivered reports refuse all later grants; no auto-probe on restart. |
| Duplicate ticks / two executors | flock per supervisor + atomic `BEGIN IMMEDIATE` claim + `max_running_missions`; fencing generation + token on every write. |
| Executor presumed dead | Expiry → `recovery_required`, explicit operator confirmation only. |
| Round-limit bypass via new run dir/recovery | Server-side counter keyed by `run_id:round`, incremented at the grant. |
| Hostile JSON | strict JSON, bounded depth/size/numbers, typed enum membership, duplicate-window checks → 400/409, never 500. |
| Token leakage | Tokens only from private files; redirects refused; no proxy; HTTP only on loopback. |

## Dependency traversal

`missions.ancestors` and `delivery_workflow.ancestors` memoize completed nodes and track
the current path. Each dependency list is read once: O(nodes + edges) for shared DAGs.
Cycle and unknown-dependency rejection are unchanged.

## Verification matrix (round 3 additions)

Run in the nested development sandbox (bwrap namespaces denied there). The reviewer reports
that six real engine/bwrap/HTTP tests passed on the host for round-2 code; round 3 did not
change their paths except the `after_result` signature and the outbox format.

| Behavior | Status |
| --- | --- |
| 18-node Fibonacci DAG: ≤18 dependency-list reads in backend and controller (counting list, hard limit 500); cycles/unknown deps/diamond unchanged | Verified |
| Lost-ack replay at t+20 after a later allowed report at t+10 (patched clock): gate stays open, one row, first `received_at` kept; same key + different content → 409 | Verified (Store) |
| 8 concurrent identical HTTP posts: one receipt, one row set, one stable `received_at`; conflict 409; acknowledgment-proof endpoint | Verified (HTTP) |
| No receipt + older positive server history + legacy `delivered` counter → `local_probes` returns `[]` | Verified (reviewer mechanics + real client) |
| Unreported local rejection reconciled before any claim; untimed; idempotent; local probe only after an explicit grant | Verified (real tick + HTTP) |
| Permanent refusal (restored backend, missing grant) → quarantine; tick and CLI exit 2; nothing claimed; explicit operator release | Verified |
| Unverifiable receipt → quarantine, no acknowledgment | Verified (stub client) |
| Sticky rejection per call; windowless rejection → `unreported`; `unreported` cleared only by strictly later evidence | Verified |
| Real engine/bwrap host tests (5 + reviewer's boundary regression) on round-3 code | Pending host re-run (skipped here) |

## Verification matrix (round 2)

Development environment: a nested sandbox where bwrap cannot create user namespaces.
Independent host evidence reported by the reviewer after round 1: the three
ControllerIntegrationTests pass on the host when enabled.

| Behavior | Status in this environment |
| --- | --- |
| Scopes, CSRF, strict validation incl. unhashable enums/deps, migration | Verified (HTTP tests) |
| Empty queue / unauthorized → no claim, no grant, no run dir | Verified |
| Activity: untimed/old/stale observations unknown; out-of-order idle ignored; busy then older idle stays busy; Store-level reviewer reproduction | Verified |
| Two concurrent wrapped sessions (real processes): one ends, the other still blocks; idle heartbeat cannot hide it; stale session unknown | Verified |
| Capacity: untimed history never current; older allowed never clears newer rejection; short+long rejections independent; reset passing never clears; probe one-shot + auditable `probe_id`; live linked report clears; reserve; post-reset remaining ignored; cap never overrides rejection; duplicate/boolean/NaN rejected | Verified |
| Rejection during outage: durable outbox, two queued phases refused, flush on restart with `dispatch_id` and null `observed_at`, no auto-probe without grant | Verified (real HTTP + adapter) |
| Claims/leases/recovery/fencing, max 3 rounds, human holds, merge approval admin-only, plan-change supersession | Verified |
| Deterministic infrastructure failure through the real controller (test-scoped invalid bwrap command): honest `blocked`, exit 2, mission `blocked`, phase kept, no round, explicit unblock | Verified |
| Standalone controller mode | Verified |
| Real fixture agents in bwrap through the real controller: composition → pending human approval; tablet hold/resume; yield + new run dir round count | **Skipped here** (namespaces denied in this sandbox); reported passing on the host by the reviewer for round 1 code; must be re-run on the host for round 2 |
| Revocation inside runtime lease before `Popen` (real engine + HTTP): no file, no PID, no round | **New, host-only**; skipped here for the same reason |
| Live rejection published before the next phase; no second provider call; no auto-probe next tick | **New, host-only**; skipped here |
| systemd templates | `systemd-analyze verify` clean (round 1); not installed/enabled |
| Native desktop/web/IDE activity coverage, real provider reports, live tablet test, human acceptance | Pending |
| Dashboard | Out of scope (deferred) |

## Continuity

- Authoritative state: the ForgeLink SQLite DB (included in `scripts/backup.py` copies).
- Supervisor local state:
  - `state_dir/claims/*.json`: lease credentials and claim outbox, 0600;
  - `state_dir/capacity-outbox.json`: pending/rejected structured quota reports;
  - `state_dir/last-tick.json`;
  - run directories under each project's `run_root` (`forgelink-run.json` holds the `run_id`).
- After a crash: the next tick flushes the capacity outbox, then the claim outbox, then
  heartbeats the pending claim. If the lease is valid it resumes the same run directory.
  Before the first local run, it can recover the hash-pinned plan from the private claim record;
  otherwise it reports `recovery_required`/`lease_lost` and waits for `mission-recover`.
- Never delete a run directory to "retry": rounds are not refunded. Technically approved
  blocks whose local checkpoints are lost make the supervisor release `blocked` for review.
