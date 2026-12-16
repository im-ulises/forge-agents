#!/usr/bin/env python3
"""Timer entry point and recoverable release transaction for Forge Link on Contabo."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from policy import Hold, classify, release_sha, require, verify_ci, verify_main
from runtime import CHAT, CONTROLLER, RUN_ID, Runtime, exchange, fingerprint, fsync_dir, read_json


def write_json(path, info):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(info, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        fsync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def remove(path):
    path.unlink(missing_ok=True)
    fsync_dir(path.parent)


def event(result, **fields):
    print(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "result": result, **fields}), flush=True)


@contextmanager
def lock(path, *, create=True):
    if not create and not path.parent.exists():
        yield True
        return
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def release(sha, backend, digest):
    return {"sha": release_sha(sha), "backend": release_sha(backend), "ui": digest}


def describe(exc):
    # Operational errors have fixed messages. Other exceptions can include
    # secrets or remote content in their arguments, so emit only their class.
    return str(exc) if isinstance(exc, Hold) else type(exc).__name__


class Releases:
    def __init__(self, runtime, verify_provenance=verify_main, verify_checks=verify_ci):
        self.host = runtime
        self.state = runtime.state
        self.current = self.state / "release.json"
        self.pending = self.state / "transaction.json"
        self.paused = self.state / "paused.json"
        self.reject = self.state / "rejected.json"
        self.provenance = verify_provenance
        self.checks = verify_checks

    def verify(self, target, commits):
        self.checks(target, self.provenance(target, commits))

    def bootstrap(self, sha, *, reconcile=False):
        sha = release_sha(sha)
        if reconcile:
            require(self.current.exists() and self.paused.exists(), "pause the existing timer state before reconciliation")
        else:
            require(not self.current.exists(), "release state already exists")
        target = self.host.main()
        backend = self.host.head(self.host.app)
        if backend != target:
            self.host.main_commits(backend, target)
        if sha != target:
            self.host.main_commits(sha, target)
        if backend != sha:
            self.host.main_commits(backend, sha)
        require(classify(self.host.changed(backend, sha)) <= {"ui"},
                "bootstrap SHA and checkout differ outside the safe UI path")
        self.host.assert_unfenced()
        with tempfile.TemporaryDirectory(dir=self.state) as staging:
            candidate = Path(staging) / "chat"
            self.host.chat_stage(sha, candidate)
            current = release(sha, backend, fingerprint(candidate))
        self.host.check_live(current)
        workers = self.host.inventory()
        self.host.health_retry(workers, self.host.config_digest(workers))
        write_json(self.current, {"live": current, "previous": None})
        event("reconciled" if reconcile else "bootstrapped", sha=sha, backend=backend)

    def staging(self, mode, identifier):
        require(isinstance(identifier, str) and RUN_ID.fullmatch(identifier), "invalid staged release ID")
        if mode == "ui":
            return self.host.app / (".contabo-ui-" + identifier)
        require(mode == "full", "invalid transaction mode")
        return self.host.root / (".contabo-release-" + identifier)

    def log(self, transaction, result, **fields):
        event(result, transaction=transaction["id"],
              before=transaction["before"]["live"]["sha"], after=transaction["after"]["live"]["sha"],
              services=transaction["services"], duration_seconds=round(max(0, time.time() - transaction["started"]), 2),
              **fields)

    def exchange(self, transaction):
        stage = self.staging(transaction["mode"], transaction["source"])
        live = self.host.app / "chat" if transaction["mode"] == "ui" else self.host.app
        exchange(live, stage)
        fsync_dir(live.parent)

    def assert_staged(self, transaction, release):
        stage = self.staging(transaction["mode"], transaction["source"])
        if transaction["mode"] == "full":
            require(self.host.head(stage) == release["backend"], "staged backend identity changed")
        ui = stage if transaction["mode"] == "ui" else stage / "chat"
        require(fingerprint(ui) == release["ui"], "staged static identity changed")

    def is_live(self, release):
        return (self.host.head(self.host.app) == release["backend"]
                and fingerprint(self.host.app / "chat") == release["ui"])

    def recover(self):
        if not self.pending.exists():
            return
        txn = read_json(self.pending)
        current = read_json(self.current)
        old, new = txn["before"]["live"], txn["after"]["live"]
        full = txn["mode"] == "full"
        discard_stage = False
        if current == txn["after"]:
            self.host.check_live(new)
            self.log(txn, "committed_recovered")
        else:
            require(current == txn["before"], "release file does not match pending transaction")
            if txn["phase"] == "cutover":
                if full:
                    require(self.host.database_identity(txn["id"]) == txn["database"],
                            "database identity or schema changed; preserve the live DB for operator recovery")
                if self.is_live(new):
                    self.assert_staged(txn, old)
                    self.exchange(txn)
                self.host.check_live(old)
                if full:
                    self.drain(txn["id"], self.host.inventory(), recovering=True)
                    self.host.restart(txn["services"])
                self.host.health_retry(self.host.inventory(), txn["config"], maintenance=full)
                if not txn["manual"]:
                    write_json(self.reject, {"sha": new["sha"]})
                txn["phase"] = "rolled_back_verified"
                write_json(self.pending, txn)
            self.host.check_live(old)
            result = "rolled_back" if txn["phase"] == "rolled_back_verified" else "deferred"
            self.log(txn, result, reason=txn.get("failure", "interrupted deployment"))
            discard_stage = not txn["manual"]
        if full:
            self.host.unfence(txn["id"])
        # Never delete a recovery copy while a durable journal still refers to it.
        remove(self.pending)
        if discard_stage:
            self.cleanup_stage(self.staging(txn["mode"], txn["source"]))
            if txn["phase"] == "prepared":
                self.cleanup_stage(self.state / "backups" / txn["id"])

    @staticmethod
    def cleanup_stage(path):
        if path.is_dir() and not path.is_symlink():
            try:
                shutil.rmtree(path)
            except OSError:
                event("cleanup_pending")

    def drain(self, owner, workers, *, recovering=False):
        deadline = time.monotonic() + 30
        while reason := self.host.busy(owner, workers, recovering=recovering):
            require(time.monotonic() < deadline, reason + "; release deferred until the next timer tick")
            time.sleep(1)

    def change(self, before, after, *, mode, source, services, manual=False, recheck=None):
        identifier = uuid.uuid4().hex
        workers = self.host.inventory()
        config = self.host.config_digest(workers)
        txn = {"id": identifier, "source": source, "mode": mode, "manual": manual,
               "phase": "prepared", "before": before, "after": after,
               "services": services, "started": time.time(), "config": config}
        self.host.check_live(before["live"])
        self.assert_staged(txn, after["live"])
        self.host.assert_unfenced()
        write_json(self.pending, txn)
        self.log(txn, "prepared")
        try:
            if mode == "full":
                self.host.fence(identifier)
                self.drain(identifier, workers)
            if recheck:
                recheck()
            if mode == "full":
                self.host.backup(identifier, before["live"], workers, config)
                txn["database"] = self.host.database_identity(identifier)
            self.host.check_live(before["live"])
            self.assert_staged(txn, after["live"])
            if mode == "full":
                require(not self.host.busy(identifier, workers), "new operational activity while preparing release")
            txn["phase"] = "cutover"
            write_json(self.pending, txn)
            self.exchange(txn)
            self.host.check_live(after["live"])
            if mode == "full":
                self.host.restart(services)
            self.host.health_retry(workers, config, maintenance=mode == "full")
            if mode == "full":
                require(self.host.database_identity(identifier) == txn["database"],
                        "database identity or schema changed during the update")
                require(not self.host.busy(identifier, workers), "unexpected activity before releasing maintenance")
            write_json(self.current, after)
        except Exception as exc:
            txn["failure"] = describe(exc)
            # An fsync error may occur after replacing the record; use the
            # observed committed file to decide whether to undo the exchange.
            write_json(self.pending, txn)
            self.log(txn, "failed", reason=txn["failure"])
            self.recover()
            raise
        if mode == "full":
            self.host.unfence(identifier)
        remove(self.pending)
        self.log(txn, "deployed" if not manual else "manual_rollback")
        try:
            self.prune(after)
        except (OSError, Hold, KeyError, ValueError, subprocess.TimeoutExpired):
            event("cleanup_pending")

    def prune(self, current):
        # A selectively restarted service can still hold a cwd from a previous
        # whole-tree exchange. Keep that tree even beyond the rolling window.
        units = (CONTROLLER, CHAT, *self.host.inventory())
        cwd = {self.host.process_cwd(unit) for unit in units}
        retained = current["previous"]["source"] if current["previous"] else None
        for directory, prefix in ((self.host.root, ".contabo-release-"), (self.host.app, ".contabo-ui-"),
                                  (self.state / "backups", "")):
            if not directory.is_dir():
                continue
            copies = sorted((p for p in directory.glob(prefix + "*") if p.is_dir() and not p.is_symlink()
                             and RUN_ID.fullmatch(p.name.removeprefix(prefix))),
                            key=lambda p: p.stat().st_mtime_ns, reverse=True)
            for old in copies[5:]:
                if old.name.removeprefix(prefix) != retained and not any(path.is_relative_to(old) for path in cwd):
                    shutil.rmtree(old)

    def poll(self):
        require(self.current.exists(), "bootstrap the verified production release before polling")
        if self.paused.exists():
            event("paused")
            return
        before = read_json(self.current)
        self.host.check_live(before["live"])
        target = self.host.main()
        old = before["live"]
        if target == old["sha"]:
            event("up_to_date", sha=target)
            return
        if self.reject.exists() and read_json(self.reject)["sha"] == target:
            event("quarantined", sha=target)
            return
        commits = self.host.main_commits(old["sha"], target)
        event("candidate", before=old["sha"], after=target)
        self.verify(target, commits)
        changes = classify(self.host.changed(old["sha"], target))
        require("operator" not in changes, "packaging or unit change requires coordinated operator installation")
        if not changes:
            write_json(self.current, {**before, "live": release(target, old["backend"], old["ui"])})
            event("baseline_advanced", before=old["sha"], after=target, services=[])
            return
        ui_only = changes == {"ui"}
        mode, source = ("ui" if ui_only else "full"), uuid.uuid4().hex
        stage = self.staging(mode, source)
        services = []
        if "controller" in changes:
            services.append(CONTROLLER)
        if "chat" in changes:
            services.append(CHAT)
        if "workers" in changes:
            services.extend(sorted(self.host.inventory()))
        try:
            digest = self.host.stage(mode, target, stage)
            self.host.sync_stage(stage)
            after = {"live": release(target, old["backend"] if ui_only else target, digest),
                     "previous": {"live": old, "mode": mode, "source": source, "services": services}}
            self.change(before, after, mode=mode, source=source, services=services,
                        recheck=lambda: self.verify(target, commits))
        except Exception:
            if not self.pending.exists() and stage.is_dir() and self.is_live(old):
                self.cleanup_stage(stage)
            raise

    def rollback(self):
        self.host.legacy_inactive()
        current = read_json(self.current)
        previous = current["previous"]
        require(previous is not None, "no automated release to roll back")
        write_json(self.paused, {"reason": "manual rollback"})
        after = {"live": previous["live"], "previous": {**previous, "live": current["live"]}}
        self.change(current, after, mode=previous["mode"], source=previous["source"],
                    services=previous["services"], manual=True)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for command in ("bootstrap", "reconcile"):
        commands.add_parser(command).add_argument("sha")
    for command in ("poll", "status", "recover", "pause", "resume", "rollback"):
        commands.add_parser(command)
    args = parser.parse_args()
    os.umask(0o077)
    home = Path.home()
    state = home / ".local/state/forge-link-autodeploy"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not state.is_symlink() and state.stat().st_mode & 0o077 == 0, "deployment state directory is not private")
    runtime = Runtime(home, state)
    releases = Releases(runtime)
    with lock(state / "deploy.lock") as ours, lock(home / "forge-deploy/b2-deploy.lock", create=False) as b2, \
            lock(home / ".local/state/forge-chat-autodeploy/deploy.lock", create=False) as legacy:
        if not (ours and b2 and legacy):
            event("deferred", reason="another maintenance process holds the deployment lock")
            return 0 if args.action in {"poll", "recover"} else 1
        releases.recover()
        if args.action in {"bootstrap", "reconcile"}:
            releases.bootstrap(args.sha, reconcile=args.action == "reconcile")
        elif args.action == "poll":
            releases.poll()
        elif args.action == "status":
            event("status", release=read_json(releases.current), paused=releases.paused.exists(),
                  rejected=read_json(releases.reject) if releases.reject.exists() else None,
                  checkout=runtime.head(runtime.app))
        elif args.action == "pause":
            write_json(releases.paused, {"reason": "operator pause"})
            event("paused")
        elif args.action == "resume":
            remove(releases.paused)
            remove(releases.reject)
            event("resumed")
        elif args.action == "rollback":
            releases.rollback()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(cli())
    except (Hold, sqlite3.Error, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as exc:
        event("held", reason=describe(exc))
        sys.exit(1)
