#!/usr/bin/env bash
# Polls merged, CI-green main commits and exchanges *only* Forge Chat static assets.
# One-time owner-authorized bootstrap is mandatory. No controller/worker restarts.
#
#   forge-chat-autodeploy.sh [poll]                 timer entry point
#   forge-chat-autodeploy.sh --bootstrap SHA        first-time baseline (live chat/ must equal SHA)
#   forge-chat-autodeploy.sh --rebaseline SHA       same, after an owner-approved backend release
#   forge-chat-autodeploy.sh --rollback             restore the previous UI and pause the poller
#   forge-chat-autodeploy.sh --pause | --resume     stop / resume automatic releases
#   forge-chat-autodeploy.sh --status               print the tracked state
set -euo pipefail
umask 077

SELF="$(readlink -f "${BASH_SOURCE[0]}")"
# The exchange helper is installed next to this script and reviewed with it. It is
# never taken from the live checkout, which may be on any branch and stale.
HELPER="$(dirname "$SELF")/forge-chat-exchange-ui.py"
ROOT="$HOME/forge-agents/app"
STATE_ROOT="$HOME/.local/state"
if [[ -n "${FORGE_CHAT_APP:-}" ]]; then ROOT="$FORGE_CHAT_APP"; fi
if [[ -n "${XDG_STATE_HOME:-}" ]]; then STATE_ROOT="$XDG_STATE_HOME"; fi
STATE="$STATE_ROOT/forge-chat-autodeploy"
REPO="example-org/forge-link"
PORT="${FORGE_CHAT_PORT:-18791}"
KEEP_BACKUPS=10
# Paths whose change never requires a backend release.
runtime_paths=(. ':(exclude,top)chat' ':(exclude,top)docs' ':(exclude,top)tests'
  ':(exclude,top)deploy' ':(exclude,top).github' ':(exclude,top)README.md')
required_assets=(index.html app.js style.css markdown.js manifest.webmanifest icon.svg
  fonts/ibm-plex-mono-latin-{400,500}-normal.woff2 fonts/ibm-plex-sans-latin-{400,500,600}-normal.woff2)
MODE="${1:-poll}"
PIN="${2:-}"
die() { echo "forge-chat-autodeploy: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "missing required command $1"; }
for cmd in git gh python3 tar flock curl sha256sum; do need "$cmd"; done
[[ -f "$HELPER" ]] || die "exchange helper missing next to the script: $HELPER"
[[ -d "$ROOT/.git" && -d "$ROOT/chat" ]] || die "expected installed Forge Chat at $ROOT"
[[ ! -L "$ROOT/chat" ]] || die "chat is a symlink; refusing"
mkdir -p "$STATE"
chmod 700 "$STATE"
exec 9>"$STATE/deploy.lock"
if [[ "$MODE" == "poll" ]]; then
  # The timer never queues behind a running poll, but says so instead of vanishing.
  flock -n 9 || { echo "forge-chat-autodeploy: another run holds the lock; skipping this tick"; exit 0; }
else
  # An operator command that did not run must never look like it succeeded.
  flock -w "${FORGE_CHAT_LOCK_WAIT:-30}" 9 || die "another run holds the lock; command NOT executed"
fi

gitc() { timeout 120 git -C "$ROOT" "$@"; }
ghapi() { timeout 60 gh api -H 'Accept: application/vnd.github+json' "$1"; }
# Raw configured URL: `git remote get-url` expands insteadOf rewrites and would hide a redirect.
remote="$(gitc config --get remote.origin.url)" || die "origin remote is not configured"
case "$remote" in
  https://github.com/example-org/forge-link|https://github.com/example-org/forge-link.git|git@github.com:example-org/forge-link.git) ;;
  *) die "unexpected Git remote; refusing (URL withheld)" ;;
esac

# Output a stable digest of every regular file's path and content (not just app.js).
fingerprint() {
  python3 - "$1" <<'PY'
import hashlib, pathlib, sys
root=pathlib.Path(sys.argv[1])
h=hashlib.sha256()
for path in sorted(root.rglob('*')):
    if path.is_symlink():
        raise SystemExit('symlink in chat tree')
    if path.is_file():
        name=path.relative_to(root).as_posix().encode()
        h.update(len(name).to_bytes(4, 'big')+name)
        blob=path.read_bytes()
        h.update(len(blob).to_bytes(8, 'big')+blob)
print(h.hexdigest())
PY
}

# Compare bytes served by the *running* gateway (not only files on disk) with the live tree.
verify_served() {
  python3 - "$ROOT/chat" "$PORT" "${required_assets[@]}" <<'PY'
import json, pathlib, sys, urllib.request
root=pathlib.Path(sys.argv[1]); port=int(sys.argv[2])
origin=f'http://127.0.0.1:{port}'
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
http=urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
for filename in sys.argv[3:]:
    url='/' if filename=='index.html' else '/'+filename
    expected=(root/filename).read_bytes()
    with http.open(origin+url, timeout=5) as response:
        observed=response.read(len(expected)+1)
    if observed!=expected: raise SystemExit('served asset mismatch: '+url)
with http.open(origin+'/health', timeout=5) as response:
    if json.loads(response.read(4096)).get('ok') is not True: raise SystemExit('gateway unhealthy')
PY
}

staging=""
archive=""

stage_ref() {
  local revision="$1"
  staging="$(mktemp -d "$ROOT/.chat-stage.XXXXXXXX")"
  archive="$(mktemp "$STATE/.chat-archive.XXXXXXXX")"
  gitc archive --format=tar "$revision" chat/ > "$archive" || die "unable to archive chat tree"
  # Reject symlinks, path traversal, special files and unbounded archives BEFORE extracting.
  python3 - "$archive" "$staging" <<'PY'
import pathlib, sys, tarfile
dest=pathlib.Path(sys.argv[2])
with tarfile.open(sys.argv[1], 'r:') as package:
    entries=package.getmembers()
    if sum(e.size for e in entries) > 20_000_000: raise SystemExit('chat archive exceeds 20 MB')
    for e in entries:
        p=pathlib.PurePosixPath(e.name)
        if p.is_absolute() or not p.parts or p.parts[0]!='chat' or '..' in p.parts:
            raise SystemExit('invalid archive path')
        if not (e.isfile() or e.isdir()): raise SystemExit('unsafe archive entry')
    for e in entries:
        p=pathlib.PurePosixPath(e.name)
        relative=p.parts[1:]
        if not relative: continue
        target=dest.joinpath(*relative)
        if e.isdir():
            target.mkdir(parents=True,exist_ok=True)
        else:
            target.parent.mkdir(parents=True,exist_ok=True)
            with package.extractfile(e) as source:
                target.write_bytes(source.read())
PY
  rm -f -- "$archive"
  archive=""
  for name in "${required_assets[@]}"; do
    [[ -f "$staging/$name" ]] || die "missing required asset $name"
  done
  fingerprint "$staging" >/dev/null || die "unsafe staged files"
}

read_state() {
  [[ -f "$STATE/deployed.tsv" ]] || die "not bootstrapped: use --bootstrap <commit> after manual release verification"
  IFS=$'\t' read -r OLD_SHA OLD_DIGEST PREV_SHA PREV_DIGEST PREV_BACKUP < "$STATE/deployed.tsv"
  valid_release "$OLD_SHA" "$OLD_DIGEST" || die "invalid deployed state"
  if [[ "$PREV_BACKUP" == "-" ]]; then
    [[ "$PREV_SHA" == "-" && "$PREV_DIGEST" == "-" ]] || die "invalid previous release"
  else
    valid_release "$PREV_SHA" "$PREV_DIGEST" && valid_backup "$PREV_BACKUP" || die "invalid previous release"
  fi
}
valid_release() { [[ "$1" =~ ^[0-9a-f]{40}$ && "$2" =~ ^[0-9a-f]{64}$ ]]; }
valid_backup() { [[ "$1" =~ ^\.chat-release-backup-[0-9TZ]+-[0-9a-f]{12}$ ]]; }

write_record() {
  python3 - "$STATE/$1.tsv" "${@:2}" <<'PY'
import os, pathlib, sys, tempfile
path=pathlib.Path(sys.argv[1])
fd, temporary=tempfile.mkstemp(dir=path.parent, prefix=f'.{path.stem}-')
try:
    with os.fdopen(fd, 'w') as record:
        record.write('\t'.join(sys.argv[2:])+'\n')
        record.flush()
        os.fsync(record.fileno())
    os.replace(temporary, path)
    directory=os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
finally:
    pathlib.Path(temporary).unlink(missing_ok=True)
PY
}

# The record precedes the exchange. If interrupted, the live digest and committed
# state tell us whether to undo the exchange or finish it. Neither directory is
# discarded if the observed bytes do not match the transaction.
recover_swap() {
  [[ -f "$STATE/pending.tsv" ]] || return 0
  local operation before before_digest after after_digest source withdrawal live
  IFS=$'\t' read -r operation before before_digest after after_digest source withdrawal < "$STATE/pending.tsv" || return 1
  valid_release "$before" "$before_digest" && valid_release "$after" "$after_digest" && valid_backup "$source" || return 1
  case "$operation" in
    deploy) [[ "$withdrawal" == "-" ]] || return 1 ;;
    rollback) [[ "$withdrawal" =~ ^\.chat-withdrawn-[0-9TZ]+-[0-9a-f]{12}$ ]] || return 1 ;;
    *) return 1 ;;
  esac
  read_state
  live="$(fingerprint "$ROOT/chat")" || return 1
  if [[ "$OLD_SHA" == "$after" && "$OLD_DIGEST" == "$after_digest" && "$live" == "$after_digest" ]]; then
    if [[ "$operation" == rollback && ! -e "$ROOT/$withdrawal" ]]; then
      [[ -d "$ROOT/$source" && ! -L "$ROOT/$source" && "$(fingerprint "$ROOT/$source")" == "$before_digest" ]] || return 1
      mv -T -- "$ROOT/$source" "$ROOT/$withdrawal" || return 1
    elif [[ "$operation" == rollback ]]; then
      [[ ! -e "$ROOT/$source" && -d "$ROOT/$withdrawal" && ! -L "$ROOT/$withdrawal" &&
         "$(fingerprint "$ROOT/$withdrawal")" == "$before_digest" ]] || return 1
    else
      [[ -d "$ROOT/$source" && ! -L "$ROOT/$source" && "$(fingerprint "$ROOT/$source")" == "$before_digest" ]] || return 1
    fi
  elif [[ "$OLD_SHA" == "$before" && "$OLD_DIGEST" == "$before_digest" ]]; then
    if [[ "$live" == "$after_digest" ]]; then
      [[ -d "$ROOT/$source" && ! -L "$ROOT/$source" && "$(fingerprint "$ROOT/$source")" == "$before_digest" ]] || return 1
      echo "forge-chat-autodeploy: reverting interrupted $operation" >&2
      python3 "$HELPER" "$ROOT/chat" "$ROOT/$source" || return 1
    else
      [[ "$live" == "$before_digest" ]] || return 1
    fi
    if [[ "$operation" == deploy && -e "$ROOT/$source" ]]; then
      [[ -d "$ROOT/$source" && ! -L "$ROOT/$source" && "$(fingerprint "$ROOT/$source")" == "$after_digest" ]] || return 1
      rm -rf -- "$ROOT/$source" || return 1
    fi
  else
    return 1
  fi
  rm -f -- "$STATE/pending.tsv"
}

cleanup() {
  local status=$?
  trap - EXIT
  # Once recorded, recovery owns the staged directory, including the retained backup.
  if [[ -f "$STATE/pending.tsv" ]]; then staging=""; fi
  if ! recover_swap; then
    printf '%s\n' "paused: pending swap could not be recovered; inspect $STATE/pending.tsv" > "$STATE/paused" || true
    echo "forge-chat-autodeploy: pending swap could not be recovered; both UI copies were retained" >&2
    status=1
    staging=""
  fi
  if [[ -n "$staging" && -d "$staging" ]]; then rm -rf -- "$staging"; fi
  if [[ -n "$archive" && -f "$archive" ]]; then rm -f -- "$archive"; fi
  exit "$status"
}
recover_swap || die "pending swap could not be recovered; inspect $STATE/pending.tsv"
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# One tab-separated line per release: time, kind, previous sha, previous digest, new sha, backup directory.
log_history() {
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$@" >> "$STATE/history.log" ||
    echo "forge-chat-autodeploy: release state saved but history could not be appended" >&2
}

fetch_main() {
  gitc fetch --quiet --no-tags origin '+refs/heads/main:refs/remotes/origin/main' || die "unable to fetch main"
  HEAD_SHA="$(gitc rev-parse refs/remotes/origin/main)"
  [[ "$HEAD_SHA" =~ ^[0-9a-f]{40}$ ]] || die "invalid main SHA"
}

# The installed backend (the checkout the services run from) must equal the pinned
# commit outside the UI-only paths; otherwise "UI-only" would be judged against a
# backend that is not the one actually running.
backend_matches_installed() {
  local revision="$1" untracked
  gitc diff --quiet --no-renames "$revision" -- "${runtime_paths[@]}" ||
    die "installed backend differs from $revision (runtime files changed or could not be read): release the backend first"
  untracked="$(gitc ls-files --others --exclude-standard -- "${runtime_paths[@]}" \
    ':(exclude,top,glob).chat-stage.*/**' ':(exclude,top,glob).chat-backup-*/**' \
    ':(exclude,top,glob).chat-release-backup-*/**' ':(exclude,top,glob).chat-withdrawn-*/**')" ||
    die "cannot inspect untracked files in the installed backend"
  [[ -z "$untracked" ]] || die "installed backend has unexpected untracked runtime files"
}

baseline() {
  [[ -n "$PIN" && "$PIN" =~ ^[0-9a-f]{40}$ ]] || die "provide exact verified deployed commit SHA"
  fetch_main
  gitc merge-base --is-ancestor "$PIN" "$HEAD_SHA" || die "bootstrap SHA is not an ancestor of main"
  backend_matches_installed "$PIN"
  stage_ref "$PIN"
  [[ "$(fingerprint "$staging")" == "$(fingerprint "$ROOT/chat")" ]] || die "live UI does not match pinned commit; deploy and verify it manually first"
  live_digest="$(fingerprint "$ROOT/chat")" || die "cannot fingerprint live chat"
  verify_served
  write_record deployed "$PIN" "$live_digest" - - -
  rm -f "$STATE/paused"
  log_history "$1" "-" "-" "$PIN" "-"
  echo "forge-chat-autodeploy: baseline set to $PIN"
}

case "$MODE" in
  --bootstrap)
    [[ ! -e "$STATE/deployed.tsv" ]] || die "already bootstrapped; use --rebaseline after an approved backend release"
    baseline bootstrap
    exit 0 ;;
  --rebaseline)
    [[ -e "$STATE/deployed.tsv" ]] || die "not bootstrapped yet; use --bootstrap"
    baseline rebaseline
    exit 0 ;;
  --pause)
    printf '%s\n' "paused at $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$STATE/paused"
    echo "forge-chat-autodeploy: automatic releases paused"
    exit 0 ;;
  --resume)
    rm -f "$STATE/paused"
    echo "forge-chat-autodeploy: automatic releases resumed"
    exit 0 ;;
  --status)
    read_state
    echo "deployed sha:    $OLD_SHA"
    echo "deployed digest: $OLD_DIGEST"
    live_digest="$(fingerprint "$ROOT/chat")" || die "cannot fingerprint live chat"
    echo "live digest:     $live_digest"
    [[ "$live_digest" == "$OLD_DIGEST" ]] || echo "WARNING:         live assets differ from the tracked release"
    [[ -e "$STATE/paused" ]] && echo "state:           $(cat "$STATE/paused")" || echo "state:           active"
    [[ -f "$STATE/history.log" ]] && { echo "last releases:"; tail -n 5 "$STATE/history.log"; }
    exit 0 ;;
  --rollback)
    read_state
    [[ "$PREV_BACKUP" != "-" ]] || die "no automated deployment since the baseline; nothing to roll back"
    live_digest="$(fingerprint "$ROOT/chat")" || die "cannot fingerprint live chat"
    [[ "$live_digest" == "$OLD_DIGEST" ]] || die "live assets differ from the tracked release; refusing to exchange them"
    backup="$ROOT/$PREV_BACKUP"
    [[ -d "$backup" && ! -L "$backup" ]] || die "rollback copy missing: $PREV_BACKUP"
    [[ "$(fingerprint "$backup")" == "$PREV_DIGEST" ]] || die "rollback copy no longer matches its recorded digest"
    # Pause first: from here on the poller must not redeploy what is being withdrawn, even if we fail midway.
    printf '%s\n' "paused by rollback at $(date -u +%Y-%m-%dT%H:%M:%SZ); run --resume once main is fixed" > "$STATE/paused" || die "cannot write the pause marker"
    withdrawn=".chat-withdrawn-$(date -u +%Y%m%dT%H%M%S%NZ)-${OLD_SHA:0:12}"
    write_record pending rollback "$OLD_SHA" "$OLD_DIGEST" "$PREV_SHA" "$PREV_DIGEST" "$PREV_BACKUP" "$withdrawn"
    python3 "$HELPER" "$ROOT/chat" "$backup" || die "atomic UI exchange failed (poller left paused)"
    verify_served || die "restored UI failed validation (poller left paused)"
    [[ "$(fingerprint "$ROOT/chat")" == "$PREV_DIGEST" ]] || die "restored UI digest changed (poller left paused)"
    target="$PREV_SHA"
    write_record deployed "$target" "$PREV_DIGEST" - - -
    log_history rollback "$OLD_SHA" "$OLD_DIGEST" "$target" "$withdrawn"
    recover_swap || die "rollback state saved, but the withdrawn release could not be finalized"
    echo "forge-chat-autodeploy: rolled back to $target (withdrawn release kept at $ROOT/$withdrawn); poller paused"
    exit 0 ;;
  poll) ;;
  *) die "usage: forge-chat-autodeploy.sh [poll | --bootstrap SHA | --rebaseline SHA | --rollback | --pause | --resume | --status]" ;;
esac

read_state
if [[ -e "$STATE/paused" ]]; then echo "forge-chat-autodeploy: paused; skipping"; exit 0; fi
[[ "$(fingerprint "$ROOT/chat")" == "$OLD_DIGEST" ]] || die "live assets drifted; do not overwrite a hotfix"
fetch_main
[[ "$OLD_SHA" != "$HEAD_SHA" ]] || exit 0
gitc merge-base --is-ancestor "$OLD_SHA" "$HEAD_SHA" || die "main history diverged since last deployed SHA"
backend_matches_installed "$OLD_SHA"

# Backend changes require a separately approved runtime release. A UI-only
# rollout must never serve a frontend built for an uninstalled backend.
gitc diff --quiet --no-renames "$OLD_SHA" "$HEAD_SHA" -- "${runtime_paths[@]}" ||
  die "non-UI code changed or could not be compared; manual compatibility review required"

# A direct push to an unprotected main must not become an automatic release.
# For squash/merge/rebase strategies GitHub associates the resulting commit with its PR.
pulls="$(ghapi "repos/$REPO/commits/$HEAD_SHA/pulls?per_page=100")" || die "cannot verify merged pull request"
printf '%s' "$pulls" | python3 -c '
import json,sys
items=json.load(sys.stdin)
sha,repo=sys.argv[1:]
if not isinstance(items,list) or not any(
    p.get("merged_at") and p.get("merge_commit_sha")==sha and
    (p.get("base") or {}).get("ref")=="main" and
    ((p.get("base") or {}).get("repo") or {}).get("full_name")==repo
    for p in items
):
    raise SystemExit("main head is not associated with a merged PR")
' "$HEAD_SHA" "$REPO" || die "main commit is not associated with a merged PR"

# Validate the latest attempt of the canonical push workflow on main. Other
# workflows or older attempts cannot satisfy required jobs with the same names.
workflow="$(ghapi "repos/$REPO/actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=$HEAD_SHA&per_page=1")" ||
  die "GitHub checks unavailable; refusing deployment"
ci_status=0
run_key="$(printf '%s' "$workflow" | python3 -c '
import json,sys
runs=json.load(sys.stdin).get("workflow_runs") or []
if len(runs)!=1:
    raise SystemExit("CI workflow run is missing")
run=runs[0]
if (run.get("path"),run.get("head_branch"),run.get("event"),run.get("head_sha"))!=(".github/workflows/ci.yml","main","push",sys.argv[1]):
    raise SystemExit("CI workflow run has an unexpected origin")
if run.get("status")!="completed":
    sys.exit(2)
if run.get("conclusion")!="success":
    raise SystemExit("CI workflow run did not succeed")
run_id,attempt=run.get("id"),run.get("run_attempt")
if type(run_id)!=int or run_id<1 or type(attempt)!=int or attempt<1:
    raise SystemExit("CI workflow run has an invalid identifier")
print(f"{run_id}/attempts/{attempt}")
' "$HEAD_SHA")" || ci_status=$?
if [[ "$ci_status" == 2 ]]; then echo "forge-chat-autodeploy: CI still running for $HEAD_SHA; will retry"; exit 0; fi
[[ "$ci_status" == 0 ]] || die "required CI checks are not green"
checks="$(ghapi "repos/$REPO/actions/runs/$run_key/jobs?per_page=100")" ||
  die "GitHub checks unavailable; refusing deployment"
printf '%s' "$checks" | python3 -c '
import json,sys
sha,run_id=sys.argv[1:]
jobs=json.load(sys.stdin).get("jobs",[])
for name in ("tests (3.11)", "tests (3.12)", "chat-ui-browser"):
    matches=[j for j in jobs if j.get("name")==name]
    if len(matches)!=1 or (matches[0].get("head_sha"),str(matches[0].get("run_id")),
                           matches[0].get("status"),matches[0].get("conclusion"))!=(sha,run_id,"completed","success"):
        raise SystemExit("Required CI check missing or failed: "+name)
' "$HEAD_SHA" "${run_key%%/*}" || die "required CI checks are not green"

if gitc diff --quiet "$OLD_SHA" "$HEAD_SHA" -- chat; then
  write_record deployed "$HEAD_SHA" "$OLD_DIGEST" "$PREV_SHA" "$PREV_DIGEST" "$PREV_BACKUP"
  log_history advance "$OLD_SHA" "$OLD_DIGEST" "$HEAD_SHA" "-"
  echo "forge-chat-autodeploy: no UI assets changed; advanced verified baseline"
  exit 0
fi
stage_ref "$HEAD_SHA"
# The running gateway has an explicit static URL allowlist. A newly added asset
# may be unservable without a backend release; refuse rather than ship a broken UI.
python3 - "$ROOT/chat" "$staging" <<'PY'
import pathlib,sys
old,new=(pathlib.Path(p) for p in sys.argv[1:])
def names(root):
    return {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}
added=names(new)-names(old)
if added:
    raise SystemExit('new static files require a gateway compatibility review: '+', '.join(sorted(added)))
PY
NEW_DIGEST="$(fingerprint "$staging")"
if [[ "$NEW_DIGEST" == "$OLD_DIGEST" ]]; then
  write_record deployed "$HEAD_SHA" "$OLD_DIGEST" "$PREV_SHA" "$PREV_DIGEST" "$PREV_BACKUP"
  log_history advance "$OLD_SHA" "$OLD_DIGEST" "$HEAD_SHA" "-"
  echo "forge-chat-autodeploy: equivalent UI bytes; advanced baseline"
  exit 0
fi

backup_name=".chat-release-backup-$(date -u +%Y%m%dT%H%M%S%NZ)-${OLD_SHA:0:12}"
mv -T -- "$staging" "$ROOT/$backup_name"
staging="$ROOT/$backup_name"
write_record pending deploy "$OLD_SHA" "$OLD_DIGEST" "$HEAD_SHA" "$NEW_DIGEST" "$backup_name" -
staging=""
python3 "$HELPER" "$ROOT/chat" "$ROOT/$backup_name" || die "atomic UI exchange failed"
# Check actual bytes served by the existing, unrestarted gateway, not only files on disk.
verify_served
[[ "$(fingerprint "$ROOT/chat")" == "$NEW_DIGEST" ]] || die "live file digest differs from expected release"
write_record deployed "$HEAD_SHA" "$NEW_DIGEST" "$OLD_SHA" "$OLD_DIGEST" "$backup_name"
log_history deploy "$OLD_SHA" "$OLD_DIGEST" "$HEAD_SHA" "$backup_name"
recover_swap || die "release state saved, but the backup could not be finalized"
# Keep the newest releases' rollback copies; the one just written is always among them.
ls -1d "$ROOT"/.chat-release-backup-* 2>/dev/null | sort | head -n "-$KEEP_BACKUPS" | while read -r old; do rm -rf -- "$old"; done
echo "forge-chat-autodeploy: deployed $HEAD_SHA (previous UI retained at $ROOT/$backup_name)"
