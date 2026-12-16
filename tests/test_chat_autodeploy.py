"""Rehearsal of deploy/forge-chat-autodeploy.sh against a local git remote, a fake `gh`
and a loopback static server. Nothing here touches the real installation."""
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
URL = "https://github.com/example-org/forge-link.git"
ASSETS = (
    "index.html", "app.js", "style.css", "markdown.js", "manifest.webmanifest", "icon.svg",
    "fonts/ibm-plex-mono-latin-400-normal.woff2", "fonts/ibm-plex-mono-latin-500-normal.woff2",
    "fonts/ibm-plex-sans-latin-400-normal.woff2", "fonts/ibm-plex-sans-latin-500-normal.woff2",
    "fonts/ibm-plex-sans-latin-600-normal.woff2",
)

FAKE_GH = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_GH_LOG"
endpoint="${!#}"
mode="${FAKE_CI:-green}"
case "$endpoint" in
  */pulls\?*)
    [[ "${FAKE_PR:-merged}" == none ]] && { echo '[]'; exit; }
    sha="${endpoint%/pulls*}"
    sha="${sha##*/}"
    [[ "${FAKE_PR:-merged}" == wrong-sha ]] && sha="$(printf '%040d' 0)"
    printf '[{"merge_commit_sha":"%s","merged_at":"2026-01-01T00:00:00Z","base":{"ref":"main","repo":{"full_name":"example-org/forge-link"}}}]\n' "$sha"
    ;;
  */actions/workflows/ci.yml/runs\?*)
    [[ "$mode" == down ]] && exit 1
    sha="${endpoint##*head_sha=}"
    sha="${sha%%&*}"
    echo "$sha" > "$FAKE_GH_LOG.sha"
    python3 - "$sha" "$mode" <<'PY'
import json, sys
sha, mode = sys.argv[1:]
run = dict(id=123, run_attempt=2, path=".github/workflows/ci.yml", event="push",
           head_branch="main", head_sha=sha, status="completed", conclusion="success")
if mode == "pending":
    run.update(status="in_progress", conclusion=None)
if mode == "red-run":
    run["conclusion"] = "failure"
if mode == "spoofed":
    run["path"] = ".github/workflows/other.yml"
print(json.dumps({"workflow_runs": [run]}))
PY
    ;;
  */actions/runs/123/attempts/2/jobs\?*)
    python3 - "$(cat "$FAKE_GH_LOG.sha")" "$mode" <<'PY'
import json, sys
sha, mode = sys.argv[1:]
jobs = [dict(name=name, status="completed", conclusion="success", head_sha=sha, run_id=123)
        for name in ["tests (3.11)", "tests (3.12)", "chat-ui-browser"]]
if mode == "red":
    jobs[1]["conclusion"] = "failure"
if mode == "stale-head":
    jobs[1]["head_sha"] = "0" * 40
if mode == "missing":
    jobs.pop()
print(json.dumps({"jobs": jobs}))
PY
    ;;
  *) exit 1 ;;
esac
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Rig(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="autodeploy-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bare = self.tmp / "remote.git"
        self.work = self.tmp / "work"
        self.root = self.tmp / "app"
        self.state = self.tmp / "state"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.git(self.tmp, "clone", "-q", str(self.bare), str(self.work))
        self.commit({**{name: f"v1 {name}" for name in ASSETS}, "forge_chat.py": "# operational gateway\n"}, "v1")
        self.git(self.tmp, "clone", "-q", str(self.bare), str(self.root))
        self.git(self.root, "remote", "set-url", "origin", URL)
        self.script = self.bin / "forge-chat-autodeploy.sh"
        shutil.copy(DEPLOY / "forge-chat-autodeploy.sh", self.script)
        shutil.copy(DEPLOY / "exchange-chat-ui.py", self.bin / "forge-chat-exchange-ui.py")
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.port = free_port()
        self.serve_dir = self.root / "chat"
        self.start_server()

    def start_server(self):
        rig = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/health":
                    body = b'{"ok": true}'
                else:
                    name = "index.html" if self.path == "/" else self.path.lstrip("/")
                    body = (rig.serve_dir / name).read_bytes()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def git(self, cwd, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, files, message, remove=()):
        for name, content in files.items():
            path = self.work / "chat" / name if name in ASSETS or name.startswith("fonts/") else self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, tuple):  # ("symlink", target)
                path.symlink_to(content[1])
            else:
                path.write_text(content)
        for name in remove:
            (self.work / name).unlink()
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", message)
        self.git(self.work, "push", "-q", "origin", "main")
        return self.git(self.work, "rev-parse", "HEAD")

    def run_script(self, *args, **extra):
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp), "FORGE_CHAT_APP": str(self.root),
            "XDG_STATE_HOME": str(self.state), "FAKE_GH_LOG": str(self.tmp / "gh.log"), "FORGE_CHAT_PORT": str(self.port),
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{self.bare}.insteadOf", "GIT_CONFIG_VALUE_0": URL,
        }
        env.update(extra)
        return subprocess.run(["bash", str(self.script), *args], capture_output=True, text=True, env=env, timeout=60)

    def live(self, name="app.js"):
        return (self.root / "chat" / name).read_text()

    def bootstrap(self):
        sha = self.git(self.root, "rev-parse", "HEAD")
        done = self.run_script("--bootstrap", sha)
        self.assertEqual(done.returncode, 0, done.stderr)
        return sha

    def backups(self):
        return sorted(p.name for p in self.root.glob(".chat-release-backup-*"))

    @property
    def records(self):
        return self.state / "forge-chat-autodeploy"

    def deployed(self):
        return (self.records / "deployed.tsv").read_text().strip().split("\t")

    def intercept_state_write(self):
        python = self.bin / "python3"
        python.write_text(f"""#!{sys.executable}
import os, signal, sys
failure = os.environ.get("FAIL_RECORD_WRITE")
if failure and len(sys.argv) > 2 and sys.argv[1] == "-" and sys.argv[2].endswith("/deployed.tsv"):
    if failure == "killed":
        os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(1)
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""")
        python.chmod(0o755)


class Bootstrap(Rig):
    def test_poll_before_bootstrap_is_refused(self):
        done = self.run_script()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not bootstrapped", done.stderr)

    def test_bootstrap_requires_live_assets_to_equal_pinned_commit(self):
        (self.root / "chat" / "app.js").write_text("hotfix")
        done = self.run_script("--bootstrap", self.git(self.root, "rev-parse", "HEAD"))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("does not match pinned commit", done.stderr)

    def test_bootstrap_rejects_malformed_sha_and_double_bootstrap(self):
        self.assertNotEqual(self.run_script("--bootstrap", "main").returncode, 0)
        self.bootstrap()
        done = self.run_script("--bootstrap", self.git(self.root, "rev-parse", "HEAD"))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("already bootstrapped", done.stderr)

    def test_bootstrap_rejects_installed_backend_that_differs_from_pin(self):
        (self.root / "forge_chat.py").write_text("print('running backend')")
        self.git(self.root, "add", "forge_chat.py")
        done = self.run_script("--bootstrap", self.git(self.root, "rev-parse", "HEAD"))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("installed backend differs", done.stderr)

    def test_bootstrap_refuses_untracked_runtime_source(self):
        (self.root / "agent_local.py").write_text("# untracked runtime change")
        done = self.run_script("--bootstrap", self.git(self.root, "rev-parse", "HEAD"))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("unexpected untracked runtime files", done.stderr)

    def test_bootstrap_rejects_a_gateway_serving_different_bytes(self):
        stale = self.tmp / "stale"
        shutil.copytree(self.root / "chat", stale)
        (stale / "app.js").write_text("stale JS")
        self.serve_dir = stale
        done = self.run_script("--bootstrap", self.git(self.root, "rev-parse", "HEAD"))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("served asset mismatch: /app.js", done.stderr)
        self.assertFalse((self.records / "deployed.tsv").exists())

    def test_unexpected_remote_is_refused(self):
        self.git(self.root, "remote", "set-url", "origin", "https://github.com/evil/forge-link.git")
        done = self.run_script("--status")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("unexpected Git remote", done.stderr)


class Poll(Rig):
    def setUp(self):
        super().setUp()
        self.base = self.bootstrap()

    def history(self):
        return (self.state / "forge-chat-autodeploy" / "history.log").read_text().splitlines()

    def assert_blocked(self, reason, **env):
        before = self.live()
        done = self.run_script(**env)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn(reason, done.stderr)
        self.assertEqual(self.live(), before)
        self.assertEqual(self.backups(), [])

    def test_no_new_commit_is_a_noop(self):
        self.assertEqual(self.run_script().returncode, 0)

    def test_ui_only_change_is_deployed_served_and_backed_up(self):
        sha = self.commit({"app.js": "v2 app"}, "ui")
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.live(), "v2 app")
        self.assertEqual(self.deployed()[0], sha)
        [backup] = self.backups()
        self.assertEqual((self.root / backup / "app.js").read_text(), "v1 app.js")
        self.assertEqual(self.run_script().returncode, 0)  # idempotent

    def test_docs_only_change_advances_baseline_without_swapping(self):
        sha = self.commit({"docs/x.md": "note"}, "docs")
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.deployed()[0], sha)
        self.assertEqual(self.backups(), [])

    def test_backend_change_blocks_even_with_green_ci(self):
        self.commit({"app.js": "v2", "forge_chat.py": "x"}, "backend")
        self.assert_blocked("non-UI code changed")

    def test_rename_of_runtime_file_to_allowed_path_blocks(self):
        source = self.work / "forge_chat.py"
        self.commit({"app.js": "v2", "docs/old-runtime.txt": source.read_text()}, "rename runtime to docs",
                    remove=["forge_chat.py"])
        self.assert_blocked("non-UI code changed")

    def test_installed_backend_drift_blocks_after_bootstrap(self):
        self.commit({"app.js": "v2"}, "ui")
        (self.root / "forge_chat.py").write_text("# local hotfix")
        self.assert_blocked("installed backend differs")

    def test_failed_missing_or_unreadable_ci_blocks(self):
        self.commit({"app.js": "v2"}, "ui")
        for mode in ("red", "red-run", "missing", "down", "spoofed", "stale-head"):
            with self.subTest(ci=mode):
                self.assert_blocked("GitHub checks unavailable" if mode == "down" else "required CI checks are not green", FAKE_CI=mode)

    def test_ci_is_queried_for_the_new_head_and_pending_ci_waits_quietly(self):
        sha = self.commit({"app.js": "v2"}, "ui")
        before = self.live()
        done = self.run_script(FAKE_CI="pending")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("CI still running", done.stdout)
        self.assertEqual(self.live(), before)
        queried = (self.tmp / "gh.log").read_text()
        self.assertIn(f"head_sha={sha}", queried)
        self.assertNotIn(self.base, queried)

    def test_commit_without_merged_pr_blocks(self):
        self.commit({"app.js": "v2"}, "direct push")
        for mode in ("none", "wrong-sha"):
            with self.subTest(mode=mode):
                self.assert_blocked("not associated with a merged PR", FAKE_PR=mode)

    def test_live_drift_blocks(self):
        self.commit({"app.js": "v2"}, "ui")
        (self.root / "chat" / "style.css").write_text("hotfix")
        done = self.run_script()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("live assets drifted", done.stderr)
        self.assertEqual(self.live("style.css"), "hotfix")

    def test_rewritten_history_blocks(self):
        self.commit({"app.js": "v2"}, "ui")
        self.assertEqual(self.run_script().returncode, 0)
        self.git(self.work, "reset", "-q", "--hard", self.base)
        (self.work / "chat" / "app.js").write_text("rewritten")  # no longer descends from the deployed SHA
        self.git(self.work, "commit", "-q", "-am", "rewritten")
        self.git(self.work, "push", "-q", "-f", "origin", "main")
        done = self.run_script()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("diverged", done.stderr)
        self.assertEqual(self.live(), "v2")

    def test_new_static_file_blocks(self):
        self.commit({"app.js": "v2", "fonts/new.woff2": "font"}, "new asset")
        self.assert_blocked("new static files require")

    def test_symlink_in_chat_tree_blocks(self):
        self.commit({"app.js": "v2", "fonts/link": ("symlink", "/etc/passwd")}, "symlink")
        self.assert_blocked("unsafe archive entry")

    def test_missing_core_asset_blocks(self):
        filenames = ["markdown.js", "icon.svg", "fonts/ibm-plex-mono-latin-400-normal.woff2"]
        for name in filenames:
            with self.subTest(name=name):
                self.commit({}, "drop required file", remove=[f"chat/{name}"])
                self.assert_blocked(f"missing required asset {name}")
                self.commit({name: f"v1 {name}"}, "restore required file")

    def test_failed_served_validation_reverts_the_exchange(self):
        self.commit({"app.js": "v2"}, "ui")
        stale = self.tmp / "stale"
        shutil.copytree(self.root / "chat", stale)
        self.serve_dir = stale  # gateway keeps serving old bytes: served != on disk
        before = self.live()
        done = self.run_script()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("served asset mismatch", done.stderr)
        self.assertEqual(self.live(), before)
        self.assertEqual(self.backups(), [])
        self.assertEqual(list(self.root.glob(".chat-stage.*")), [])
        self.assertEqual(self.deployed()[0], self.base)

    def test_pause_rollback_and_resume(self):
        self.commit({"app.js": "v2"}, "ui")
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.live(), "v2")
        done = self.run_script("--rollback")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.live(), "v1 app.js")
        self.assertEqual(self.deployed()[0], self.base)
        self.assertEqual(self.backups(), [])
        self.assertTrue(list(self.root.glob(".chat-withdrawn-*")))
        self.assertIn("paused", self.run_script().stdout)  # poller must not redeploy the withdrawn release
        self.assertEqual(self.live(), "v1 app.js")
        self.assertNotEqual(self.run_script("--rollback").returncode, 0)  # nothing further to roll back
        self.assertEqual(self.run_script("--resume").returncode, 0)
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.live(), "v2")

    def test_rollback_still_works_after_a_docs_only_baseline_advance(self):
        self.commit({"app.js": "v2"}, "ui")
        self.assertEqual(self.run_script().returncode, 0)
        docs = self.commit({"docs/x.md": "note"}, "docs")
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.deployed()[0], docs)
        done = self.run_script("--rollback")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.live(), "v1 app.js")

    def test_rollback_refuses_when_live_assets_were_hand_edited(self):
        self.commit({"app.js": "v2"}, "ui")
        self.assertEqual(self.run_script().returncode, 0)
        (self.root / "chat" / "app.js").write_text("hotfix")
        done = self.run_script("--rollback")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("differ from the tracked release", done.stderr)
        self.assertEqual(self.live(), "hotfix")

    def test_rollback_without_previous_deployment_explains_itself(self):
        done = self.run_script("--rollback")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("nothing to roll back", done.stderr)

    def test_history_failure_does_not_invalidate_a_committed_release(self):
        history = self.records / "history.log"
        history.unlink()
        history.mkdir()
        sha = self.commit({"app.js": "v2"}, "ui")
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("history could not be appended", done.stderr)
        self.assertEqual(self.deployed()[0], sha)
        done = self.run_script("--rollback")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.live(), "v1 app.js")

    def test_failed_state_write_reverts_ui_and_preserves_the_previous_rollback(self):
        self.commit({"app.js": "v2"}, "ui v2")
        self.assertEqual(self.run_script().returncode, 0)
        before = self.deployed()
        backups = self.backups()
        self.commit({"app.js": "v3"}, "ui v3")
        self.intercept_state_write()
        failed = self.run_script(FAIL_RECORD_WRITE="failed")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("reverting interrupted deploy", failed.stderr)
        self.assertEqual(self.live(), "v2")
        self.assertEqual(self.deployed(), before)
        self.assertEqual(self.backups(), backups)
        self.assertFalse((self.records / "pending.tsv").exists())
        self.assertEqual(self.run_script("--rollback").returncode, 0)
        self.assertEqual(self.live(), "v1 app.js")

    def test_interrupted_rollback_recovers_on_next_invocation(self):
        self.commit({"app.js": "v2"}, "ui")
        self.assertEqual(self.run_script().returncode, 0)
        before = self.deployed()
        self.intercept_state_write()
        halted = self.run_script("--rollback", FAIL_RECORD_WRITE="killed")
        self.assertNotEqual(halted.returncode, 0)
        self.assertEqual(self.live(), "v1 app.js")
        self.assertEqual(self.deployed(), before)
        self.assertTrue((self.records / "pending.tsv").exists())
        recovered = self.run_script("--status")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertIn("reverting interrupted rollback", recovered.stderr)
        self.assertIn("paused", recovered.stdout)
        self.assertEqual(self.live(), "v2")
        self.assertEqual(self.deployed(), before)
        self.assertEqual(self.run_script("--rollback").returncode, 0)
        self.assertEqual(self.live(), "v1 app.js")

    def test_rollback_pauses_before_exchanging_so_a_failure_cannot_redeploy(self):
        self.commit({"app.js": "v2"}, "ui")
        self.assertEqual(self.run_script().returncode, 0)
        shutil.rmtree(self.root / self.backups()[0])  # rollback copy gone: the command must fail ...
        done = self.run_script("--rollback")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("rollback copy missing", done.stderr)
        self.assertEqual(self.live(), "v2")

    def test_operator_commands_fail_loudly_when_the_lock_is_held_but_the_timer_just_skips(self):
        lock = self.state / "forge-chat-autodeploy"
        holder = subprocess.Popen(["flock", str(lock / "deploy.lock"), "sleep", "30"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        for _ in range(50):  # wait until the holder really has the lock
            if subprocess.run(["flock", "-n", str(lock / "deploy.lock"), "true"]).returncode:
                break
            time.sleep(0.1)
        timer = self.run_script()
        self.assertEqual(timer.returncode, 0)
        self.assertIn("holds the lock", timer.stdout)
        for command in ("--pause", "--rollback", "--status"):
            done = self.run_script(command, FORGE_CHAT_LOCK_WAIT="1")
            self.assertNotEqual(done.returncode, 0, command)
            self.assertIn("command NOT executed", done.stderr)
        self.assertFalse((lock / "paused").exists())

    def test_status_reports_drift_and_history(self):
        done = self.run_script("--status")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(self.base, done.stdout)
        (self.root / "chat" / "app.js").write_text("hotfix")
        self.assertIn("WARNING", self.run_script("--status").stdout)

    def test_rebaseline_moves_the_baseline_and_clears_a_pause(self):
        self.run_script("--pause")
        new = self.commit({"app.js": "v2"}, "ui")
        self.git(self.root, "fetch", "-q", str(self.bare), "main")
        self.git(self.root, "reset", "-q", "--hard", new)  # operator released the new build by hand
        done = self.run_script("--rebaseline", new)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.state / "forge-chat-autodeploy" / "paused").exists())
        self.assertEqual(self.deployed()[0], new)
        self.assertIn("rebaseline", self.history()[-1])

    def test_backup_retention_keeps_the_newest_ten(self):
        for i in range(12):
            self.commit({"app.js": f"v{i + 2}"}, f"ui {i}")
            self.assertEqual(self.run_script().returncode, 0)
        names = self.backups()
        self.assertEqual(len(names), 10)
        self.assertEqual((self.root / names[-1] / "app.js").read_text(), "v12")  # newest rollback copy survives
        self.assertEqual(self.live(), "v13")


if __name__ == "__main__":
    unittest.main()
