#!/usr/bin/env python3
"""Consistent, private backups of a Forge Link data directory.

    backup.py backup  --data /var/lib/forge-link --dest /var/backups/forge-link [--keep 14]
    backup.py verify  FILE
    backup.py restore --backup FILE --to NEW_DIRECTORY

backup   Copies forge.sqlite3 with SQLite's online backup API (never a file copy), so
         committed rows still in the WAL are included and the controller can keep
         writing. The source is opened read-only (mode=ro): a missing database is an
         error, never a new empty file. The copy is integrity-checked, converted to a
         single self-contained file, fsynced and renamed into place with mode 0600.
         controller.json (URL and credential hashes, no plaintext tokens) is saved
         next to it under the same timestamp. Only files whose names this script
         generates are ever pruned, and only inside --dest.
verify   Read-only integrity check and schema summary of a backup (no row contents).
restore  Rebuilds a data directory at a NEW path that must not exist yet. It never
         writes over a live database: stop the controller and switch paths yourself.

Output lists paths, sizes and row counts only. Exit status: 0 success, 1 failure.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import time
import urllib.parse
from pathlib import Path

DATABASE = "forge.sqlite3"
CONFIG = "controller.json"
SIDECARS = ("", "-wal", "-shm", "-journal")
NAME = re.compile(r"forge-(\d{8}T\d{6}Z)\.sqlite3")
COMPANION = "forge-{}.controller.json"
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
MAX_CONFIG = 64 * 1024
MAX_KEEP = 365


class BackupError(Exception):
    pass


def fail(message, path=None):
    raise BackupError(message + (": " + str(path) if path is not None else ""))


def owned(st, path, kind=stat.S_ISREG):
    if stat.S_ISLNK(st.st_mode):
        fail("Se rechaza un enlace simbólico", path)
    if not kind(st.st_mode):
        fail("Tipo de fichero inesperado", path)
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        fail("Pertenece a otro usuario", path)
    return st


def private_dir(path, create=False):
    """Absolute path of an existing (or newly created 0700) directory owned by us,
    without group/other access. Symlinks are refused, even for the last component."""
    path = Path(os.path.abspath(path))
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if not create:
            fail("No existe el directorio", path)
        os.mkdir(path, 0o700)  # Parent must exist: no surprise trees.
        st = os.lstat(path)
    owned(st, path, stat.S_ISDIR)
    if stat.S_IMODE(st.st_mode) & 0o077:
        fail("El directorio permite acceso de grupo u otros (usa chmod 700)", path)
    return path


def fsync_dir(path):
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def connect_readonly(path):
    st = owned(os.lstat(path), path)
    if st.st_size == 0:
        fail("La base de datos está vacía", path)
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    c = sqlite3.connect(uri, uri=True, timeout=20)
    try:
        c.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError:
        c.close()
        fail("No es una base SQLite legible", path)
    return c


def integrity(c):
    rows = [r[0] for r in c.execute("PRAGMA integrity_check")]
    return rows == ["ok"], rows[:5]


def summary(c):
    tables = [r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    counts = {t: c.execute('SELECT count(*) FROM "' + t.replace('"', '""') + '"').fetchone()[0] for t in tables}
    columns = lambda t: {r[1] for r in c.execute('PRAGMA table_info("' + t.replace('"', '""') + '")')}
    features = {
        "jobs.compute": "jobs" in counts and "compute" in columns("jobs"),
        "nodes.revoked_at": "nodes" in counts and "revoked_at" in columns("nodes"),
        "agent_events": "agent_events" in counts,
        "agent_missions": "agent_missions" in counts,
    }
    return counts, features


def new_private_file(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
    os.close(fd)


def copy_database(source, target):
    """Online-backup source into a fresh private target file, then check it."""
    new_private_file(target)
    dst = sqlite3.connect(str(target))
    try:
        source.backup(dst)
        # The copied header says WAL; a standalone backup must not need sidecars.
        dst.execute("PRAGMA journal_mode=DELETE")
        ok, detail = integrity(dst)
        if not ok:
            fail("integrity_check falló en la copia: " + "; ".join(map(str, detail)))
        counts, features = summary(dst)
    finally:
        dst.close()
    for suffix in SIDECARS[1:]:
        if os.path.lexists(str(target) + suffix):
            fail("La copia dejó un fichero auxiliar inesperado", str(target) + suffix)
    fd = os.open(target, os.O_RDONLY | NOFOLLOW)
    try:
        os.fsync(fd)
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return counts, features


def read_config(path):
    """controller.json bytes, validated as a JSON object, without following links."""
    fd = os.open(path, os.O_RDONLY | NOFOLLOW)
    try:
        owned(os.fstat(fd), path)
        data = os.read(fd, MAX_CONFIG + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_CONFIG:
        fail("controller.json es demasiado grande", path)
    try:
        if not isinstance(json.loads(data), dict):
            raise ValueError
    except ValueError:
        fail("controller.json no es un objeto JSON válido", path)  # Never echo its contents.
    return data


def write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(temporary, final):
    """Atomic, never-overwriting rename: link() fails if final already exists."""
    try:
        os.link(temporary, final, follow_symlinks=False)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


@contextlib.contextmanager
def exclusive(dest):
    if os.name == "nt":
        yield
        return
    import fcntl
    fd = os.open(dest / ".backup.lock", os.O_RDWR | os.O_CREAT | NOFOLLOW, 0o600)
    try:
        owned(os.fstat(fd), dest / ".backup.lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("Otra copia está en curso en", dest)
        yield
    finally:
        os.close(fd)


def prune(dest, keep, protect):
    """Delete the oldest generated backups beyond `keep`. Only exact generated names,
    only regular files we own, only directly inside dest. Anything else is left alone."""
    stamps = []
    for entry in os.scandir(dest):
        m = NAME.fullmatch(entry.name)
        if m and entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_uid == os.getuid():
            stamps.append(m.group(1))
    removed = 0
    for stamp in sorted(stamps)[:-keep] if len(stamps) > keep else []:
        if stamp == protect:
            continue
        for name in ("forge-" + stamp + ".sqlite3", COMPANION.format(stamp)):
            target = dest / name
            with contextlib.suppress(FileNotFoundError):
                st = os.lstat(target)
                if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                    os.unlink(target)
                    removed += 1
    if removed:
        fsync_dir(dest)
    return removed


def do_backup(data, dest, keep):
    if not 1 <= keep <= MAX_KEEP:
        fail("--keep debe estar entre 1 y %d" % MAX_KEEP)
    data = private_dir(data)
    real_data, real_dest = Path(os.path.realpath(data)), Path(os.path.realpath(dest))
    if real_data == real_dest or real_data in real_dest.parents or real_dest in real_data.parents:
        fail("El destino no puede ser ni contener el directorio de datos", dest)  # Checked before creating it.
    dest = private_dir(dest, create=True)
    if same_file(data, dest):
        fail("El destino no puede ser el directorio de datos", dest)
    source_path = data / DATABASE
    if not os.path.lexists(source_path):
        fail("No existe la base de datos", source_path)
    with exclusive(dest):
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        final = dest / ("forge-" + stamp + ".sqlite3")
        companion = dest / COMPANION.format(stamp)
        for path in (final, companion):
            if os.path.lexists(path):
                fail("Ya existe una copia con esa marca de tiempo; reintenta en un segundo", path)
            for suffix in SIDECARS:
                if same_file(path, str(source_path) + suffix):
                    fail("El destino coincide con la base activa", path)
        temporary = dest / (".tmp-" + stamp + "-" + secrets.token_hex(4) + ".sqlite3")
        source = connect_readonly(source_path)
        try:
            counts, features = copy_database(source, temporary)
            publish(temporary, final)
        finally:
            source.close()
            for suffix in SIDECARS:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(str(temporary) + suffix)
        config = data / CONFIG
        if os.path.lexists(config):
            write_private(companion, read_config(config))
        fsync_dir(dest)
        removed = prune(dest, keep, stamp)
    print("Copia creada:", final, "(%d bytes)" % os.path.getsize(final))
    print("Filas:", ", ".join("%s=%d" % kv for kv in sorted(counts.items())))
    print("Esquema:", ", ".join(k for k, v in features.items() if v) or "sin tablas de Forge Link")
    if os.path.lexists(companion):
        print("Configuración:", companion)
    else:
        print("Aviso: no había controller.json en", data)
    print("Copias antiguas eliminadas:", removed)
    return final


def do_verify(path):
    path = Path(os.path.abspath(path))
    c = connect_readonly(path)
    try:
        ok, detail = integrity(c)
        if not ok:
            fail("integrity_check falló: " + "; ".join(map(str, detail)), path)
        counts, features = summary(c)
    finally:
        c.close()
    print("Integridad correcta:", path)
    print("Filas:", ", ".join("%s=%d" % kv for kv in sorted(counts.items())))
    print("Esquema:", ", ".join("%s=%s" % (k, "sí" if v else "no") for k, v in features.items()))
    return counts, features


def do_restore(backup, target):
    backup = Path(os.path.abspath(backup))
    target = Path(os.path.abspath(target))
    if os.path.lexists(target):
        fail("El destino ya existe; restaura siempre a un directorio nuevo", target)
    m = NAME.fullmatch(backup.name)
    companion = backup.parent / COMPANION.format(m.group(1)) if m else None
    config = read_config(companion) if companion and os.path.lexists(companion) else None
    source = connect_readonly(backup)
    try:
        ok, detail = integrity(source)
        if not ok:
            fail("integrity_check falló en la copia: " + "; ".join(map(str, detail)), backup)
        private_dir(target, create=True)
        counts, features = copy_database(source, target / DATABASE)
    finally:
        source.close()
    if config is not None:
        write_private(target / CONFIG, config)
    fsync_dir(target)
    print("Restaurado en:", target)
    print("Filas:", ", ".join("%s=%d" % kv for kv in sorted(counts.items())))
    print("Esquema:", ", ".join("%s=%s" % (k, "sí" if v else "no") for k, v in features.items()))
    if config is None:
        print("Aviso: no se encontró", COMPANION.format("<marca>"), "junto a la copia; falta controller.json")
    print("No se ha tocado ninguna instalación activa. Detén el controlador antes de cambiar de directorio.")
    return target


def main(argv=None):
    if sys.version_info < (3, 11):
        raise SystemExit("Necesitas Python 3.11 o posterior")
    p = argparse.ArgumentParser(description="Copias de seguridad de Forge Link")
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup", help="Copia en línea de la base y de controller.json")
    b.add_argument("--data", required=True)
    b.add_argument("--dest", required=True)
    b.add_argument("--keep", type=int, default=14)
    v = sub.add_parser("verify", help="Comprobar la integridad de una copia")
    v.add_argument("file")
    r = sub.add_parser("restore", help="Restaurar en un directorio nuevo")
    r.add_argument("--backup", required=True)
    r.add_argument("--to", required=True)
    args = p.parse_args(argv)
    if os.name != "nt":
        os.umask(0o077)
    try:
        if args.command == "backup":
            do_backup(args.data, args.dest, args.keep)
        elif args.command == "verify":
            do_verify(args.file)
        else:
            do_restore(args.backup, args.to)
    except BackupError as exc:
        print("Error:", exc, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as exc:
        # Type and errno only: never echo SQL values or file contents.
        print("Error:", type(exc).__name__, getattr(exc, "errno", "") or "", getattr(exc, "filename", "") or "",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
