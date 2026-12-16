#!/usr/bin/env python3
"""Post a non-secret mission event to Forge Link from a trusted VPS process.

Usage: FORGE_LINK_URL=https://... FORGE_LINK_REPORTER_TOKEN=... \
       python3 scripts/emit_agent_event.py event.json

The reporter token is never sent anywhere except the exact base URL: redirects of
any kind (301/302/303/307/308) are refused, never followed. scripts/import_pilot.py
imports base_url, strict_loads and post_event so both publishers share these rules.

Exit status: 0 accepted (or identical duplicate), 1 configuration or local error,
2 rejected by the controller (do not retry unchanged), 3 temporary failure (retry
later with the same event ID).
"""
import ipaddress
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_EVENT = 16_384


def base_url(raw):
    """Same rules as the controller's check_url: scheme://host[:port] only."""
    p = urllib.parse.urlsplit(raw)
    try:
        p.port
    except ValueError:
        return None
    if ("@" in p.netloc or p.query or p.fragment or p.path not in ("", "/") or not p.hostname
            or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", p.netloc)):
        return None
    loopback = p.hostname == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(p.hostname).is_loopback
    except ValueError:
        pass
    if p.scheme == "https" or (p.scheme == "http" and loopback):
        return p.scheme + "://" + p.netloc
    return None


def strict_loads(text):
    """Standard JSON only, like the controller: no NaN/Infinity constants and no
    float literal that overflows to infinity (1e400), at any nesting level."""
    def reject(name):
        raise ValueError("Constante JSON no permitida")
    def finite(raw):
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("Número JSON fuera de rango")
        return value
    return json.loads(text, parse_constant=reject, parse_float=finite)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib then raises HTTPError with the 3xx status.


def post_event(url, token, data, timeout=10):
    """POST one event. Returns (exit_status, reply or None, http_status or None).
    Never returns or prints the response body of an error: a misconfigured proxy may
    echo secrets."""
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_EVENT:
        return 1, None, None
    req = urllib.request.Request(
        url + "/api/agent-events", payload,
        {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    handlers = [NoRedirect()]
    if url.startswith("http:"):
        handlers.append(urllib.request.ProxyHandler({}))  # Never hand a plaintext token to a proxy.
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as response:
            reply = strict_loads(response.read(65_536).decode("utf-8"))
            return 0, reply if isinstance(reply, dict) else {}, response.status
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            return 2, None, exc.code
        return (3 if exc.code == 429 or exc.code >= 500 else 2), None, exc.code
    except (OSError, ValueError):
        return 3, None, None


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Uso: python3 scripts/emit_agent_event.py evento.json")
    url = base_url(os.getenv("FORGE_LINK_URL", ""))
    token = os.getenv("FORGE_LINK_REPORTER_TOKEN", "")
    if not token or not url:
        raise SystemExit("Configura FORGE_LINK_URL (URL base HTTPS, sin credenciales, ruta ni parámetros; "
                         "HTTP solo en localhost) y FORGE_LINK_REPORTER_TOKEN")
    try:
        data = strict_loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise SystemExit("No se pudo leer el evento como JSON estándar") from None
    if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > MAX_EVENT:
        raise SystemExit("El evento es demasiado grande")
    status, reply, code = post_event(url, token, data)
    if status == 0:
        print(reply)
    elif code is not None and 300 <= code < 400:
        print(f"Redirección rechazada (HTTP {code}); la credencial no se reenvió", file=sys.stderr)
    elif code is not None:
        print(f"Evento rechazado (HTTP {code})", file=sys.stderr)
    else:
        print("Controlador no disponible", file=sys.stderr)
    sys.exit(status)


if __name__ == "__main__":
    main()
