"""Contabo adapter. All commands, working paths, and service names are local policy."""

import base64
from contextlib import closing, contextmanager
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

from policy import REMOTE, Hold, release_sha, require

# Installed beside the pinned controller, using the same relative paths as in Git.
DEPLOY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOY))
exchange = import_module("exchange-chat-ui").exchange
sys.path[:0] = [str(DEPLOY.parent), str(DEPLOY.parent / "scripts")]
from backup import connect_readonly, copy_database  # noqa: E402
from forge_chat_deploy_health import PATH as DEPLOY_HEALTH_PATH, health_token, valid_password_hash  # noqa: E402

CONTROLLER_URL = "http://127.0.0.1:18790"
CHAT_URL = "http://127.0.0.1:18791"

CONTROLLER = "forge-link-agents.service"
CHAT = "forge-chat.service"
TUNNEL = "forge-chat-tunnel.service"
SUPERVISOR = "forge-link-supervisor.service"
LEGACY = "forge-chat-autodeploy"
WORKER = "forge-link-agents-worker.service"
INSTANCE = re.compile(r"forge-link-agents-worker@([A-Za-z0-9_-]+)\.service")
CHAT_ASSETS = {
    "/": "index.html", "/app.js": "app.js", "/style.css": "style.css",
    "/markdown.js": "markdown.js", "/manifest.webmanifest": "manifest.webmanifest",
    "/icon.svg": "icon.svg", "/apple-touch-icon.png": "apple-touch-icon.png.b64",
    **{f"/fonts/{name}": f"fonts/{name}" for name in (
        "ibm-plex-mono-latin-400-normal.woff2", "ibm-plex-mono-latin-500-normal.woff2",
        "ibm-plex-sans-latin-400-normal.woff2", "ibm-plex-sans-latin-500-normal.woff2",
        "ibm-plex-sans-latin-600-normal.woff2",
    )},
}
FENCE = "contabo_deployment_fence"
# Abort rather than IGNORE: legacy read/modify/write callers return the lease
# they just constructed, even when an UPDATE is ignored by SQLite.
GUARDS = (
    ("jobs", "INSERT", "NEW.status = 'running'"),
    ("jobs", "UPDATE", "NEW.status = 'running' AND OLD.status <> 'running'"),
    ("agent_inbox", "INSERT", "NEW.state = 'leased'"),
    ("agent_inbox", "UPDATE", "NEW.state = 'leased' AND (OLD.state <> 'leased' OR NEW.attempts <> OLD.attempts)"),
    ("missions", "INSERT", "NEW.status = 'running'"),
    ("missions", "UPDATE", "NEW.status = 'running' AND (OLD.status <> 'running' OR NEW.claim_generation <> OLD.claim_generation)"),
)
GUARD_NAMES = tuple(f"contabo_deployment_{table}_{op.lower()}" for table, op, _ in GUARDS)
RUN_ID = re.compile(r"[0-9a-f]{32}")


def checked(args, *, timeout=45, allowed=(0,), env=None):
    result = subprocess.run(args, capture_output=True, timeout=timeout, check=False, env=env)
    require(result.returncode in allowed, f"{Path(args[0]).name} failed with exit {result.returncode}")
    return result


def git(path, *args, allowed=(0,), network=False):
    # Never inherit a Git override from the calling environment or load user's
    # filter/hook configuration when materializing the verified tree.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    flags = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false",
             "-c", "protocol.allow=never", "-c", "protocol." + ("https" if network else "file") + ".allow=always"]
    if network:
        flags += ["-c", "credential.helper=!/usr/bin/gh auth git-credential"]
    return checked(["/usr/bin/git", *flags, "-C", str(path), *args],
                   timeout=60, allowed=allowed, env=env)


def system(*args):
    return checked(["/usr/bin/systemctl", "--user", *args]).stdout.decode()


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(root):
    require(root.is_dir() and not root.is_symlink(), "static root is not a directory")
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink() and (path.is_file() or path.is_dir()), "unsafe static entry")
        if path.is_file():
            h.update(os.fsencode(path.relative_to(root)) + b"\0")
            h.update(bytes.fromhex(sha256(path)))
    return h.hexdigest()


def read_json(path):
    return json.loads(path.read_text())


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(base, path, *, token=None, expected=200, raw=False):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=5) as response:
            require(response.status == expected, f"unexpected HTTP status on {path}")
            data = response.read(20_000_001)
            require(len(data) <= 20_000_000, f"oversized response on {path}")
            return data if raw else json.loads(data)
    except urllib.error.HTTPError as exc:
        with exc:
            require(exc.code == expected, f"HTTP {exc.code} on {path}")
        return None
    except OSError:
        raise Hold(f"request failed on {path}") from None


class Runtime:
    def __init__(self, home, state):
        self.home, self.state = home, state
        self.root = home / "forge-agents"
        self.app = self.root / "app"
        self.units = home / ".config/systemd/user"
        self.db = self.root / "data/forge.sqlite3"
        self.mirror = state / "repo.git"

    def legacy_inactive(self):
        for unit in (LEGACY + ".timer", LEGACY + ".service"):
            active = system("show", unit, "-p", "ActiveState", "--value").strip()
            require(active in {"inactive", "failed"}, "legacy UI timer or service is still active")
        legacy = self.home / ".local/state/forge-chat-autodeploy/pending.tsv"
        require(not legacy.exists(), "legacy UI transaction still needs recovery")

    def main(self):
        self.legacy_inactive()
        if not self.mirror.exists():
            git(self.state, "init", "--bare", "--template=", str(self.mirror))
        git(self.mirror, "fetch", "--quiet", "--no-tags", REMOTE, "+refs/heads/main:refs/heads/main", network=True)
        return self.head(self.mirror, "refs/heads/main")

    def head(self, path, ref="HEAD"):
        return release_sha(git(path, "rev-parse", "--verify", ref).stdout.decode().strip())

    def main_commits(self, previous, target):
        commits = git(self.mirror, "rev-list", "--first-parent", f"{previous}..{target}").stdout.decode().splitlines()
        require(commits and self.head(self.mirror, release_sha(commits[-1]) + "^1") == previous,
                "candidate is not a first-parent fast-forward of the live release")
        return commits

    def changed(self, old, new):
        output = git(self.mirror, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", old, new, "--").stdout
        return [os.fsdecode(path) for path in output.split(b"\0") if path]

    def inspect_tree(self, sha, *, ui=False):
        args = ("--", "chat") if ui else ()
        entries = git(self.mirror, "ls-tree", "-rlz", sha, *args).stdout.split(b"\0")
        files = {}
        for entry in filter(None, entries):
            header, name = entry.split(b"\t", 1)
            mode, kind, oid, size = header.split()
            path = os.fsdecode(name)
            require(mode in {b"100644", b"100755"} and kind == b"blob", "release contains a symlink or submodule")
            require(not any(part.lower() in {".git", ".", ".."} for part in path.split("/")),
                    "unsafe release path")
            files[path] = (oid.decode(), int(size))
        require(files and len(files) <= 10_000 and sum(size for _, size in files.values()) < 150_000_000,
                "release tree size or file count exceeded")
        return files

    def chat_stage(self, target, stage):
        files = self.inspect_tree(target, ui=True)
        require(sum(size for _, size in files.values()) <= 20_000_000, "static tree exceeds 20 MB")
        stage.mkdir(mode=0o700)
        # Copy only regular blobs selected by the fixed chat/ prefix. Git's
        # checkout filters and PR-supplied scripts are never used for this path.
        for name, (oid, size) in files.items():
            path = stage / Path(name).relative_to("chat")
            path.parent.mkdir(parents=True, exist_ok=True)
            data = git(self.mirror, "cat-file", "blob", oid).stdout
            require(len(data) == size, "incomplete static blob")
            path.write_bytes(data)

    def stage(self, mode, target, stage):
        if mode == "ui":
            self.chat_stage(target, stage)
            live_names = {file.relative_to(self.app / "chat") for file in (self.app / "chat").rglob("*")
                          if file.is_file()}
            new_names = {file.relative_to(stage) for file in stage.rglob("*") if file.is_file()}
            require(new_names == live_names, "static file inventory changed; review gateway compatibility")
            return fingerprint(stage)
        self.inspect_tree(target)
        stage.mkdir(mode=0o700)
        git(stage, "init", "--quiet", "--template=")
        git(stage, "fetch", "--quiet", "--no-tags", str(self.mirror), target)
        git(stage, "checkout", "--quiet", "--detach", target)
        git(stage, "remote", "add", "origin", REMOTE)
        require(self.head(stage) == target, "staged checkout SHA mismatch")
        return fingerprint(stage / "chat")

    def check_live(self, release):
        require(self.head(self.app) == release["backend"], "production checkout SHA drift")
        for args in [("--cached",), (release["backend"], "--", ".", ":(exclude,top)chat")]:
            require(git(self.app, "diff", "--quiet", "--no-ext-diff", *args, allowed=(0, 1)).returncode == 0,
                    "local tracked files differ from the verified backend")
        paths = git(self.app, "ls-files", "--others", "-z").stdout.split(b"\0")
        require(all(any(part == b"__pycache__" for part in path.split(b"/"))
                    or re.fullmatch(rb"\.(?:chat-release-backup-[0-9TZ]+-[0-9a-f]{12}|contabo-ui-[0-9a-f]{32})/.+",
                                    path, re.DOTALL) for path in paths if path),
                "unexpected untracked files in the production checkout")
        require(fingerprint(self.app / "chat") == release["ui"], "live static assets drifted")

    def service(self, unit):
        props = system("show", unit, "-p", "ActiveState", "-p", "MainPID", "-p", "ControlGroup", "-p", "InvocationID")
        return dict(line.split("=", 1) for line in props.splitlines())

    def inventory(self):
        names = system("list-units", "--all", "--plain", "--no-legend", "--type=service",
                       "forge-link-agents-worker*.service")
        result = {}
        for line in names.splitlines():
            unit = line.split()[0]
            match = INSTANCE.fullmatch(unit)
            require(unit == WORKER or match, "unrecognized worker unit")
            path = self.root / ("worker.json" if unit == WORKER else f"workers/{match[1]}.json")
            result[unit] = path
        require(bool(result), "no installed production worker units")
        return result

    def config_paths(self, workers):
        return [self.root / path for path in (
            "agents.env", "admin.token", "data/controller.json", "chat/chat-auth.json",
        )] + list(workers.values()) + [self.units / unit for unit in (
            CONTROLLER, CHAT, TUNNEL, *sorted({WORKER if unit == WORKER else
                                               "forge-link-agents-worker@.service" for unit in workers}),
        )]

    def config_digest(self, workers):
        paths = self.config_paths(workers)
        for path in paths:
            require(path.is_file() and not path.is_symlink(), "production config missing or a symlink")
        return {str(path.relative_to(self.home)): sha256(path) for path in paths}

    @contextmanager
    def db_write(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=rw", uri=True, timeout=5)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def assert_unfenced(self):
        with closing(connect_readonly(self.db)) as conn:
            require(not conn.execute("SELECT 1 FROM sqlite_master WHERE name IN "
                                     "('b2_maintenance', ?, 'b2_fence_insert', 'b2_fence_running')", (FENCE,)).fetchone(),
                    "production DB already has a maintenance fence")

    def fence(self, owner):
        with self.db_write() as conn:
            conn.execute(f"CREATE TABLE {FENCE} (owner TEXT PRIMARY KEY)")
            conn.execute(f"INSERT INTO {FENCE} VALUES (?)", (owner,))
            for name, (table, operation, condition) in zip(GUARD_NAMES, GUARDS):
                conn.execute(f"CREATE TRIGGER {name} BEFORE {operation} ON {table} WHEN {condition} "
                             "BEGIN SELECT RAISE(ABORT, 'deployment maintenance'); END")

    def unfence(self, owner):
        with self.db_write() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (FENCE,)).fetchone():
                return
            require(conn.execute(f"SELECT owner FROM {FENCE}").fetchall() == [(owner,)], "maintenance owner mismatch")
            for name in GUARD_NAMES:
                conn.execute(f"DROP TRIGGER {name}")
            conn.execute(f"DROP TABLE {FENCE}")

    def check_fence(self, owner, conn):
        require(conn.execute(f"SELECT owner FROM {FENCE}").fetchall() == [(owner,)], "maintenance owner mismatch")
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        require(set(GUARD_NAMES) <= names, "maintenance triggers missing")

    def activity(self, owner):
        with closing(connect_readonly(self.db)) as conn:
            conn.execute("BEGIN")
            self.check_fence(owner, conn)
            checks = (
                ("running job", "SELECT 1 FROM jobs WHERE status='running' LIMIT 1"),
                ("active inbox lease", "SELECT 1 FROM agent_inbox WHERE state='leased' AND lease_until>unixepoch() LIMIT 1"),
                ("active mission lease", "SELECT 1 FROM missions WHERE status='running' OR lease_expires>unixepoch() LIMIT 1"),
                ("unpublished result", "SELECT 1 FROM agent_job_links l JOIN jobs j ON j.id=l.job_id "
                 "WHERE l.state='submitted' AND j.status NOT IN ('queued','running') LIMIT 1"),
            )
            for description, query in checks:
                if conn.execute(query).fetchone():
                    return description
        return None

    def busy(self, owner, workers, *, recovering=False):
        if reason := self.activity(owner):
            return reason
        if int(self.service(SUPERVISOR)["MainPID"]):
            return "supervisor process still running"
        for unit, path in workers.items():
            service = self.service(unit)
            pid = int(service["MainPID"])
            group = service["ControlGroup"]
            work = path.parent / Path(read_json(path)["work_dir"])
            if not work.is_dir() or any(work.glob("*.outbox.json")):
                return "worker work directory unavailable or unacknowledged local result"
            if recovering and not pid and not group:
                continue
            require(group.startswith("/user.slice/") and group.endswith("/" + unit),
                    "worker service not in its expected cgroup")
            cgroup = Path("/sys/fs/cgroup" + group)
            procs = {int(item) for file in cgroup.rglob("cgroup.procs") for item in file.read_text().split()}
            if procs != ({pid} if pid else set()) or not pid and not recovering:
                return "worker process or unacknowledged local result"
        return None

    def database_identity(self, owner):
        stat = self.db.stat()
        with closing(connect_readonly(self.db)) as conn:
            conn.execute("BEGIN")
            self.check_fence(owner, conn)
            schema = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        return {"device": stat.st_dev, "inode": stat.st_ino,
                "schema": hashlib.sha256(json.dumps(schema).encode()).hexdigest()}

    def backup(self, owner, before, workers, config):
        dest = self.state / "backups" / owner
        dest.mkdir(mode=0o700, parents=True)
        snapshot = dest / "forge.sqlite3"
        with closing(connect_readonly(self.db)) as src:
            self.check_fence(owner, src)
            copy_database(src, snapshot)
        # Rehearse opening a restored standalone copy at a temporary path. The
        # production DB is never replaced by this snapshot during rollback.
        restored = dest / "restore-check.sqlite3"
        with closing(connect_readonly(snapshot)) as src:
            copy_database(src, restored)
        restored.unlink()
        config_archive = dest / "configuration.tar"
        with tarfile.open(config_archive, "w") as package:
            for name in config:
                package.add(self.home / name, arcname=name, recursive=False)
            sessions = self.root / "chat/chat-sessions.json"
            if sessions.is_file() and not sessions.is_symlink():
                package.add(sessions, arcname=str(sessions.relative_to(self.home)), recursive=False)
        with tarfile.open(config_archive, "r") as package:
            for name, digest in config.items():
                with package.extractfile(name) as handle:
                    require(hashlib.file_digest(handle, "sha256").hexdigest() == digest, "backup of configuration differs")
        files = [snapshot, config_archive]
        manifest = dest / "manifest.json"
        manifest.write_text(json.dumps({"release": before, "files": {p.name: sha256(p) for p in files}}) + "\n")
        for path in [*files, manifest]:
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        fsync_dir(dest)
        fsync_dir(dest.parent)
        fsync_dir(self.state)

    def restart(self, services):
        # systemd waits for each job. Dependencies and installed unit files are
        # controlled locally. Never run an install script from the staged tree.
        for unit in services:
            require(unit in {CONTROLLER, CHAT, WORKER} or INSTANCE.fullmatch(unit),
                    "refusing a restart outside the production unit allowlist")
            old = self.service(unit)["InvocationID"]
            system("restart", unit)
            new = self.service(unit)["InvocationID"]
            require(new and new != old, f"no new invocation for {unit}")

    def health(self, workers, config, *, maintenance=False):
        controller, chat = CONTROLLER_URL, CHAT_URL
        require(request(chat, "/health").get("ok") is True, "Forge Chat health is false")
        root = self.app / "chat"
        for route, name in CHAT_ASSETS.items():
            path = root / name
            if name.endswith(".b64") and not path.exists():
                continue  # older approved revisions predate this optional route
            expected = path.read_bytes()
            if name.endswith(".b64"):
                expected = base64.b64decode(expected.strip(), validate=True)
            require(request(chat, route, raw=True) == expected, f"served static bytes differ on {route}")
        for unit in (CONTROLLER, CHAT, TUNNEL, *workers):
            require(self.service(unit)["ActiveState"] == "active", f"unit not active: {unit}")
        require(request(controller, "/health").get("ok") is True, "controller health is false")
        request(controller, "/api/state", expected=401)
        request(chat, "/api/chat/state", expected=401)
        token = (self.root / "admin.token").read_text().strip()
        state = request(controller, "/api/state", token=token)
        status = request(controller, "/api/multi-agent/status", token=token)
        require(status["autonomous"] and not status["problem"] and isinstance(status["inbox"], dict)
                and isinstance(status["results"], dict) and isinstance(state["jobs"], list),
                "controller queue or multi-agent processing is unavailable")
        expected = {read_json(path)["node_id"] for path in workers.values()}
        nodes = {node["id"]: node for node in state["nodes"] if not node["revoked_at"]}
        require(len(expected) == len(workers) and expected <= nodes.keys()
                and all(nodes[node]["online"] is True for node in expected),
                "managed worker identity or heartbeat differs")
        require(not maintenance or all(job["status"] != "running" for job in state["jobs"]),
                "job found running during maintenance")
        require(self.config_digest(workers) == config, "production configuration changed")
        require(request(chat, "/api/chat/session").get("authenticated") is False,
                "anonymous Forge Chat session reported authenticated")
        auth = read_json(self.root / "chat/chat-auth.json")
        verifier = auth.get("password_hash") if isinstance(auth, dict) else None
        require(valid_password_hash(verifier), "invalid Forge Chat password verifier")
        # B2 predates the private probe. Bootstrap and rollback still check
        # anonymous session isolation and authenticated controller queue access.
        # A checkout that ships the probe must answer it, even on rollback.
        if (self.app / "forge_chat_deploy_health.py").is_file():
            canary = request(chat, DEPLOY_HEALTH_PATH, token=health_token(token, verifier))
            require(canary.get("ok") is True, "Forge Chat authentication or queue is unavailable")

    def health_retry(self, workers, config, *, maintenance=False):
        deadline = time.monotonic() + 25
        while True:
            try:
                return self.health(workers, config, maintenance=maintenance)
            except (Hold, KeyError, ValueError, OSError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)

    def process_cwd(self, unit):
        pid = int(self.service(unit)["MainPID"])
        return Path(f"/proc/{pid}/cwd").readlink()

    def sync_stage(self, stage):
        checked(["/usr/bin/sync", "-f", str(stage)])
