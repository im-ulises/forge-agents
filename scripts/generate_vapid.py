#!/usr/bin/env python3
"""Create the server's VAPID key pair for Web Push. Explicit and one-time:

    .venv/bin/python scripts/generate_vapid.py --output /var/lib/forge-link/secrets/vapid-private.pem

The private key is written as PKCS#8 PEM with mode 0600 into a private directory
and is never printed. The public key (not secret) is printed for verification; the
controller serves it to the PWA. An existing file is never overwritten: replacing the
key invalidates every browser subscription, so rotation is a deliberate manual step.
Requires the optional dependencies in requirements-notifications.txt.
"""
from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> int:
    parser = argparse.ArgumentParser(description="Forge Link · generar clave VAPID")
    parser.add_argument("--output", required=True, help="Ruta absoluta del fichero PEM privado")
    args = parser.parse_args()
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError:
        raise SystemExit("Falta cryptography. Instala requirements-notifications.lock.txt en un entorno virtual.") from None
    import notifications

    output = Path(args.output)
    if not output.is_absolute():
        raise SystemExit("Usa una ruta absoluta para --output")
    parent = output.parent
    if os.name != "nt":
        try:
            st = os.stat(parent, follow_symlinks=False)
        except FileNotFoundError:
            raise SystemExit("No existe " + str(parent) + ". Créalo con: install -d -m 700 " + str(parent)) from None
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise SystemExit(str(parent) + " debe ser un directorio privado (0700) de este usuario.")
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(output, flags, 0o600)
    except FileExistsError:
        raise SystemExit("Ya existe " + str(output) + ". No se sobrescribe: cambiar la clave invalida "
                         "todas las suscripciones. Bórrala a mano solo si quieres rotarla.") from None
    if os.name != "nt":
        os.fchmod(fd, 0o600)  # A permissive umask cannot widen it; a restrictive one is fine.
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
        f.flush()
        os.fsync(f.fileno())
    print("Clave VAPID privada creada en", output, "(0600)")
    print("Clave pública (no es secreta):", notifications.public_key_b64(key))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
