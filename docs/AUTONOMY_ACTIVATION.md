# Local activation (block H)

This integration combines reviewed G `146a231` with the current preview `0f0e491`.
G remains closed after three rounds. H adds native signals and user-manager deployment;
it does not change G's authority, round accounting, controller or approval mechanisms.
The owner's instruction to finish covers this integration/activation. Future mission
candidates still require the owner's approval before integration or deployment.

`scripts/native_signals.py collect --config <private-file>` reads local lifecycle
evidence and the existing structured subscription snapshot, and reports via a scoped
activity token. Configuration and diagnostics are private0600, directories0700. It
never calls a model, reads OAuth credentials or submits prompts/transcripts to ForgeLink.
The existing usage collector remains the sole provider quota reader (every120 seconds).
The new signal timer samples every60 seconds; the supervisor polls every45 minutes.
Manual idle45 minutes is separate from polling and is not a quota reserve.

## What local coverage means

Codex0.166.0 journals use explicit `task_started`, `task_complete`, `turn_aborted`
events correlated by session/turn. An explicit root completion may finish its named
children (the installed exec version uses that pattern). A different completion never
closes unrelated turns. Open turns remain busy through silence. Missing, partial,
unreadable, oversized or incompatible records are unknown. A previously open journal
disappearing is unknown; no timeout turns it idle.

Claude2.1.309 registry statuses are checked against kernel namespace, inner PID and
exact process start tick. This host's long-running registry cached an older boot-prefix
while its live PID/start tick/namespace still match; that opaque prefix is not treated
as kernel identity. Current kernel identity, not that cached string, is checked. A
Remote Control broker is covered only through a registered live child; every other
unregistered Claude process blocks. Busy/waiting/shell are occupied. A busy session that
disappears needs an explicit subsequent transcript `end_turn`; death alone is not idle.
Terminal transcript content is parsed locally; messages are never logged by this bridge.

Coverage includes this account on this VPS: local CLI, IDE/app-server and Remote Control
clients whose execution happens here. It does not cover execution or conversations on
another host, separate CLI homes, ephemeral/unpersisted Codex runs or unrelated web-only
sessions. Those need a registered collector before a mission depending on their global
availability is authorized. The installed lifecycle/registry formats are observed local
interfaces, not stable compatibility promises; incompatible data fails closed.

Automatic runtime isolation is enforced before the controller runs any claimed plan:
roles use pinned native noninteractive `claude -p` or `codex exec --json`; resume,
interactive input and Remote Control modes are refused. Runtime mounts cannot overlap
the manual histories or control sockets. Mount credential files individually, or an
independent private runtime authenticated to the existing account. Whole manual CLI
homes are refused. This keeps automatic journals/sockets outside the manual stores.
The manual journal scanner never excludes a session or a turn, even if an old record
labels it automatic; manual resumes therefore stay visible. Only currently live kernel
process descendants of the identity-checked supervisor are exempt from the Claude
unregistered-process guard. No persistent session exclusions or stdout identity parser
remain. A manual client using the separate automatic CLI home would be a new uncovered
channel and requires its own collector; do not share those homes.

Executable identity is pinned in operator-owned private `native_profiles_file`: exact
absolute argv0, native source path and SHA256. A source cannot be a symlink, hardlink
or group/world-writable. A sandbox executable outside `/usr` requires its exact read-only
file mount; overlapping/writable mounts that could replace a pin are refused. Profile
arguments are parsed with a supported option/arity allowlist after model/effort
substitution, not a denylist. Basename copies, resume aliases, remote/teleport modes,
unknown options, duplicate/conflicting settings, injected config keys and flag-shaped
model values are refused. A hash mismatch blocks before controller dispatch.

The installed Codex launcher points into `/opt`, outside G's minimal root. Activation
therefore copies its installed native ELF (without credentials) to a private0500 file,
pins the matching hash, mounts it read-only at `/home/agent/bin/codex`, and checks its
`--version` inside real bwrap without networking. Claude uses pinned `/usr/bin/claude`.
This neither installs a new provider nor changes an account. Native profile options are
restricted deliberately; new options require a reviewed profile update. The outer
bwrap remains the actual isolation even if a Codex profile explicitly bypasses its own
nested CLI sandbox; no host sandbox is bypassed.

Every supervisor tick synchronously refreshes signals before polling or claiming. A
refresh transport/configuration failure refuses the tick rather than relying on the
previous idle record. The minute timer continues observing between controller phases.

## Capacity and unknown health

Only structured provider windows/percentages/resets are forwarded. The exact snapshot
`observed_at` is preserved; null/stale/future/malformed observations are never renewed
by reading a file. This snapshot field is the existing collector's local sampling time
after its successful provider query, not a timestamp supplied by the provider. File
mtime and local receipt time are not substituted. `remaining_percent = 100-used_percent`
is the explicitly derived complement of a reported percentage, not a token estimate.
Snapshot replays retain a stable report ID and original receipt time. Rejections are
sticky in G; a reset passing does not clear one. No operational-cap fallback is installed.
Provider/model-specific windows are preserved; G's gate is conservatively per provider.
A snapshot must include a short and a generic long window; partial windows are unknown.
The deployed authority capacity freshness is explicitly300 seconds to match this bridge.

Unknown signal or quota health is reported as unknown in local diagnostics and as busy
to G's existing two-state activity protocol. This immediately refuses dispatch without
fabricating a provider rejection. Recovery requires fresh evidence and a new quiet
period; it may conservatively delay dispatch45 minutes. Known provider rejection is
forwarded as rejection and remains blocked until strictly later provider evidence.

## Service isolation

`deploy/user` is a user-manager profile for the existing account. On this host, enabling
any user-manager filesystem namespace (PrivateTmp/ProtectSystem/ProtectHome) on the
supervisor prevents the controller from creating its bwrap namespace. This was
reproduced independently per property. The supervisor therefore uses NoNewPrivileges,
LockPersonality and RestrictSUIDSGID without a second filesystem namespace. Its code
and approved plans are trusted host code. Untrusted developers, read-only reviewers
and deterministic verifiers still run in the controller's actual minimal-root bwrap
sandboxes; verifiers have no network and agents cannot alter the controller's Git.
The service does not claim a filesystem boundary around trusted supervisor host code.
The stronger dedicated-system-user templates from G are retained for hosts with that
provisioning. No existing web, usage or notification protections are removed.

The signal collector can use the existing read-only filesystem service restrictions
because it never creates an agent sandbox. Only its private signal-state directory is
writable. No public endpoint, Cloudflare setting or existing provider account changes.

## Operations and authority

All objectives/contracts/authorization stay in ForgeLink SQLite/API, not a second local
queue. The local policy pins project source and approved plan hashes, never arbitrary
commands from a remote response. An empty queue is a valid idle cycle and invokes no
model. No Client phase or new scope is invented to consume quota; its mission needs a
specific authorized contract. Register it with the G admin CLI, then approve the exact
plan hash in the local policy. Unknown project/plan is refused. API human actions
(including physical-device checks) remain supported; their dashboard is deferred.

Before activation: complete tests including real engine/bwrap under this exact unit
profile; make a consistent SQLite/config/unit backup; create distinct scoped tokens
using `--output` without printing them; switch to the reviewed immutable release;
register both collectors; configure45-minute intervals and300-second signal freshness;
start signals and inspect its diagnosis before enabling the supervisor timer. Do not
mistake skipped namespace tests for an execution check. Store actual activation SHA,
service/timer status, empty-queue/no-model result, backup and rollback in the private
activation report. No physical iPhone/PWA or accepted-delivery improvement is claimed.

Sources inspected: [OpenAI App Server](https://learn.chatgpt.com/docs/app-server),
[Claude lifecycle](https://code.claude.com/docs/en/hooks), installed local schemas and
fixture tests. Changing format/version requires these checks again. Evaluate future
missions by accepted deliveries, time until acceptance and later defects; this setup
and a green test suite alone do not establish a productivity benefit.
