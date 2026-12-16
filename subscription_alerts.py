"""Durable quota rollovers. A deadline alone never confirms a provider reset."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time

KIND = "subscription.reset"


def create_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS subscription_windows (
            provider TEXT NOT NULL, window_id TEXT NOT NULL,
            resets_at REAL, used_percent REAL NOT NULL,
            observed_at REAL NOT NULL, armed INTEGER NOT NULL,
            PRIMARY KEY(provider, window_id)
        );
        CREATE TABLE IF NOT EXISTS subscription_resets (
            id TEXT PRIMARY KEY, provider TEXT NOT NULL, window_id TEXT NOT NULL,
            reset_at REAL NOT NULL, confirmed_at REAL NOT NULL,
            notification_targets TEXT NOT NULL DEFAULT '[]',
            notification_pending INTEGER NOT NULL DEFAULT 0
        );
    """)


def event_for(row):
    return {"id": row["id"], "project": "subscriptions", "kind": KIND,
            "mission_id": row["provider"] + "-" + row["window_id"],
            "agent": row["provider"], "occurred_at": row["confirmed_at"]}


def observe(conn, snapshot, now=None):
    """Caller owns transaction. Seed silently; notify only a later fresh rollover.

    The deadline must have been seen before it elapsed. Confirm with a new deadline
    (not small timestamp corrections), or an inactive zero-use window. Repeated,
    failed and out-of-order reads cannot create new notifications.
    """
    import notifications as n
    from subscription_usage import public_snapshot, number
    now = time.time() if now is None else now
    n.begin(conn)
    added = 0
    for provider, entry in public_snapshot(snapshot, now).items():
        if entry["stale"] or entry["status"] != "ok":
            continue
        observed = entry["observed_at"]
        for window in entry["windows"]:
            used, reset, key = window["used_percent"], window["resets_at"], window["id"]
            if not number(used, 100):
                continue
            old = conn.execute("SELECT * FROM subscription_windows WHERE provider=? AND window_id=?",
                               (provider, key)).fetchone()
            if old and observed <= old["observed_at"]:
                continue
            same_window = bool(old and reset is not None and old["resets_at"] is not None
                               and abs(reset - old["resets_at"]) <= 60)
            advanced = bool(old and old["resets_at"] is not None and reset is not None
                            and reset > old["resets_at"] + 60 and reset > observed)
            inactive = bool(old and reset is None and used == 0)
            confirmed = bool(old and old["armed"] and old["resets_at"] <= observed
                             and (advanced or inactive))
            if confirmed:
                identity = f'{provider}:{key}:{old["resets_at"]:.6f}'
                event_id = "quota-" + hashlib.sha256(identity.encode()).hexdigest()[:40]
                row = {"id": event_id, "provider": provider, "window_id": key,
                       "reset_at": old["resets_at"], "confirmed_at": observed}
                event = event_for(row)
                targets = n.snapshot_targets(conn, event, now) if now - old["resets_at"] <= n.MAX_AGE else []
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO subscription_resets "
                    "(id,provider,window_id,reset_at,confirmed_at,notification_targets,notification_pending) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (event_id, provider, key, old["resets_at"], observed,
                     json.dumps(targets, separators=(",", ":")), int(bool(targets)))).rowcount
                added += inserted
                if inserted and targets:
                    try:
                        n.enqueue(conn, event, now=now, targets=targets, strict=True)
                    except sqlite3.DatabaseError:
                        print("Aviso de restablecimiento pendiente de recuperación", file=sys.stderr)
                    else:
                        conn.execute("UPDATE subscription_resets SET notification_pending=0 WHERE id=?", (event_id,))
            armed = bool(reset is not None and observed < reset)
            if same_window:
                armed = armed or bool(old["armed"])
            conn.execute(
                "INSERT INTO subscription_windows VALUES (?,?,?,?,?,?) ON CONFLICT(provider,window_id) "
                "DO UPDATE SET resets_at=excluded.resets_at,used_percent=excluded.used_percent,"
                "observed_at=excluded.observed_at,armed=excluded.armed",
                (provider, key, reset, used, observed, int(armed)))
    return added


def recover_pending(conn, now=None, limit=100):
    import notifications as n
    now = time.time() if now is None else now
    completed = 0
    for row in conn.execute("SELECT * FROM subscription_resets WHERE notification_pending=1 "
                            "ORDER BY confirmed_at,id LIMIT ?", (limit,)).fetchall():
        if row["confirmed_at"] >= now - n.MAX_AGE:
            try:
                n.enqueue(conn, event_for(row), now=now,
                          targets=json.loads(row["notification_targets"]), strict=True)
            except sqlite3.DatabaseError:
                continue
        conn.execute("UPDATE subscription_resets SET notification_pending=0 WHERE id=?", (row["id"],))
        completed += 1
    return completed


def remove_targets(conn, channel, device=None):
    """Opting in again must never revive a previously cancelled intent."""
    for row in conn.execute("SELECT id,notification_targets FROM subscription_resets "
                            "WHERE notification_pending=1").fetchall():
        targets = json.loads(row["notification_targets"])
        kept = [t for t in targets if not (t[0] == channel and (device is None or t[1] == device))]
        if kept != targets:
            conn.execute("UPDATE subscription_resets SET notification_targets=?,notification_pending=? WHERE id=?",
                         (json.dumps(kept, separators=(",", ":")), int(bool(kept)), row["id"]))


def recent(conn, limit=10):
    return [dict(row) for row in conn.execute(
        "SELECT id,provider,window_id,reset_at,confirmed_at FROM subscription_resets "
        "ORDER BY confirmed_at DESC,id DESC LIMIT ?", (limit,))]
