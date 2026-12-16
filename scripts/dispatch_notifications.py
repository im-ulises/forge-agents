#!/usr/bin/env python3
"""Send queued Forge Link notifications, independently of the HTTP server.

    python3 scripts/dispatch_notifications.py --data /var/lib/forge-link --once
    python3 scripts/dispatch_notifications.py --data /var/lib/forge-link --interval 30

Several dispatchers may run at once; leases prevent concurrent double sends. Output
contains counts and status only, never addresses, endpoints, payloads or errors from
providers.
"""
from __future__ import annotations

import argparse
import functools
import os
import signal
import stat
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notifications  # noqa: E402


def check_private_data(data: Path) -> Path:
    """The data directory must be ours and private, and the database must already exist
    (the controller creates it); the dispatcher never creates or follows links to it."""
    if os.name != "nt":
        st = os.stat(data, follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise SystemExit(str(data) + " debe ser un directorio privado (0700) de este usuario.")
    database = data / "forge.sqlite3"
    try:
        st = os.stat(database, follow_symlinks=False)
    except FileNotFoundError:
        raise SystemExit("No existe " + str(database) + ". Inicia el controlador primero.") from None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (os.name != "nt" and st.st_uid != os.geteuid()):
        raise SystemExit(str(database) + " no es un fichero normal de este usuario.")
    return database


def main() -> int:
    if sys.version_info < (3, 11):
        raise SystemExit("Necesitas Python 3.11 o posterior")
    parser = argparse.ArgumentParser(description="Forge Link · envío de notificaciones")
    parser.add_argument("--data", default="./forge-data")
    parser.add_argument("--config", help="Por defecto DATA/notifications.json")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="Procesar la cola una vez y salir")
    mode.add_argument("--interval", type=int, metavar="SEGUNDOS", help="Repetir cada N segundos (mínimo 5)")
    parser.add_argument("--limit", type=int, default=100, help="Máximo de envíos por pasada")
    args = parser.parse_args()
    if args.interval is not None and not 5 <= args.interval <= 3600:
        parser.error("--interval debe estar entre 5 y 3600")
    if not 1 <= args.limit <= 1000:
        parser.error("--limit debe estar entre 1 y 1000")
    if os.name != "nt":
        os.umask(0o077)
    data = Path(args.data).resolve()
    database = check_private_data(data)
    config_path = Path(args.config).resolve() if args.config else data / "notifications.json"
    db = functools.partial(notifications.connect, database)
    with db() as conn:
        notifications.create_schema(conn)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while True:
        # Reload every pass: configuration and secrets can change without a restart.
        config = notifications.load_config(config_path)
        dispatcher = notifications.Dispatcher(db, config)
        counts = dispatcher.run_once(args.limit)
        blocked = {c: r for c, r in (("email", dispatcher.email_reason), ("push", dispatcher.push_reason)) if r}
        summary = " ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "sin envíos"
        notes = " ".join(f"{c}:bloqueado({r})" for c, r in sorted(blocked.items()))
        print("Notificaciones ·", summary, notes, flush=True)
        if args.once or stop.wait(args.interval):
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
