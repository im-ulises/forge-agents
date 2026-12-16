"""Database contract shared by the server and the Contabo maintenance runner."""

import sqlite3

FENCE = "contabo_deployment_fence"


def fenced(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (FENCE,)).fetchone() is not None


def protect_schema(db):
    """During a release, permit ordinary writes and forbid schema migrations.

    Old and new processes share the same database. Rollback must be able to
    reopen it without replaying a snapshot over any intervening writes.
    """
    if not fenced(db):
        return
    # SQLite authorizes CREATE TABLE IF NOT EXISTS even for an existing table.
    # Existing names are safe: SQLite then executes a no-op (or reports that
    # the object already exists). Drops and changes to sqlite_master stay denied.
    objects = set(db.execute("SELECT type, name FROM sqlite_master").fetchall())
    objects = {tuple(row) for row in objects}
    create = {
        sqlite3.SQLITE_CREATE_TABLE: "table", sqlite3.SQLITE_CREATE_INDEX: "index",
        sqlite3.SQLITE_CREATE_VIEW: "view", sqlite3.SQLITE_CREATE_TRIGGER: "trigger",
    }
    deny = {
        sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_DROP_VTABLE, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
    }

    def authorize(action, name, value, database, _source):
        if action in deny or action in create and (create[action], name) not in objects:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA and name.lower() in {
            "writable_schema", "schema_version", "user_version", "application_id",
        } and value is not None:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(authorize)
