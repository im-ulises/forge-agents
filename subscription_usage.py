"""Read subscription quotas without model requests, purchases or account changes.

Run separately from the HTTP server: only this collector needs CLI credentials.
The controller reads a small allowlisted snapshot, never OAuth tokens.

Grok has no quota source: its CLI `status` only proves that a session exists.
Connection (`connection`, `connection_checked_at`) is therefore kept apart from
quota (`windows`, `observed_at`), which stays empty unless a provider reports it.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
import urllib.error
import urllib.request
import uuid

PROVIDERS = ("claude", "codex", "grok")
MAX_AGE = 600
PLANS = {"pro", "max", "plus", "team", "business", "enterprise", "edu", "free"}
STATUSES = ("ok", "auth_required", "unavailable", "unsupported")
CONNECTIONS = ("connected", "auth_required", "unknown")
SOURCES = {"claude": "Claude · suscripción", "codex": "Codex · cuenta de ChatGPT",
           "grok": "Grok · estado de sesión del CLI"}
GROK_TIMEOUT = 20
# Whole-line allowlists on the CLI's status text (ANSI removed); anything else is
# "unknown". Only the confirmed real format proves a session: words such as
# "logged in" or "authenticated" inside another sentence never do.
GROK_SIGNED_IN = re.compile(r"✓ Logged in as \S(?:.*\S)?")
GROK_SIGNED_OUT = re.compile(r"(?:[✗✘×] )?(?:Not (?:currently )?logged in|Not authenticated|Logged out)"
                             r"(?:[.:;,] .*|\.)?", re.I)
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class UsageUnavailable(Exception):
    pass


def number(value, maximum=1e12):
    return (type(value) in (int, float) and 0 <= value <= maximum
            and math.isfinite(value))


def reset_time(value):
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if value.tzinfo is None:
                return None
            value = value.timestamp()
        except (ValueError, OverflowError):
            return None
    return value if number(value) else None


def window(key, label, used, resets, minutes):
    return {"id": key, "label": label,
            "used_percent": used if number(used, 100) else None,
            "resets_at": reset_time(resets), "duration_minutes": minutes}


def claude_usage():
    from forge_link import read_private_json
    auth = read_private_json(Path.home() / ".claude" / ".credentials.json")["claudeAiOauth"]
    request = urllib.request.Request("https://api.anthropic.com/api/oauth/usage", headers={
        "Authorization": "Bearer " + auth["accessToken"],
        "anthropic-beta": "oauth-2025-04-20", "User-Agent": "forge-link/0.3"})
    # Do not follow redirects with an OAuth bearer token.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
            data = json.loads(response.read(65537))
    except urllib.error.HTTPError as exc:
        raise UsageUnavailable("auth_required" if exc.code in (401, 403) else "unavailable") from None
    windows = []
    for key, label, minutes in (("five_hour", "5 horas", 300), ("seven_day", "Semanal", 10080),
                                ("seven_day_opus", "Semanal · Opus", 10080),
                                ("seven_day_sonnet", "Semanal · Sonnet", 10080)):
        value = data.get(key)
        if isinstance(value, dict):
            windows.append(window(key, label, value.get("utilization"), value.get("resets_at"), minutes))
    if not windows:
        raise UsageUnavailable("unavailable")
    return {"plan": auth.get("subscriptionType"), "windows": windows,
            "source": "Claude · consulta de suscripción"}


def codex_usage():
    # No thread/start or turn/start: these RPCs only read account metadata.
    process = subprocess.Popen(["codex", "app-server", "--stdio"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    def send(value):
        process.stdin.write((json.dumps(value) + "\n").encode())
        process.stdin.flush()
    try:
        send({"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "forge_link_usage", "version": "0.1.0"}, "capabilities": {}}})
        deadline, buffer = time.monotonic() + 35, b""
        while time.monotonic() < deadline:
            if not selector.select(min(1, max(0, deadline - time.monotonic()))):
                continue
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            buffer += chunk
            if len(buffer) > 1_000_000:
                break
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                message = json.loads(line)
                if message.get("id") == 1:
                    if "error" in message:
                        raise UsageUnavailable("unavailable")
                    send({"method": "initialized"})
                    send({"id": 2, "method": "account/rateLimits/read"})
                elif message.get("id") == 2:
                    if "error" in message:
                        raise UsageUnavailable("auth_required")
                    return parse_codex(message["result"])
        raise UsageUnavailable("unavailable")
    finally:
        selector.close()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdin.close()
        process.stdout.close()


def parse_codex(data):
    buckets = data.get("rateLimitsByLimitId") or {}
    quota = buckets.get("codex") or data.get("rateLimits") or {}
    windows = []
    for key in ("primary", "secondary"):
        value = quota.get(key)
        if not isinstance(value, dict):
            continue
        minutes = value.get("windowDurationMins")
        minutes = minutes if number(minutes, 525600) else None
        label = {300: "5 horas", 10080: "Semanal"}.get(minutes, "Ventana principal" if key == "primary" else "Ventana secundaria")
        windows.append(window(key, label, value.get("usedPercent"), value.get("resetsAt"), minutes))
    if not windows:
        raise UsageUnavailable("unavailable")
    return {"plan": quota.get("planType"), "windows": windows,
            "source": "Codex · cuenta de ChatGPT"}


def parse_grok_status(returncode, output):
    """Authentication only. The text is never stored: no email, plan or quota is read."""
    text = ANSI.sub("", output[:65536].decode("utf-8", "replace") if isinstance(output, bytes) else "")
    lines = [line.strip() for line in text.replace("\r", "\n").split("\n")]
    signed_in = sum(1 for line in lines if GROK_SIGNED_IN.fullmatch(line))
    signed_out = any(GROK_SIGNED_OUT.fullmatch(line) for line in lines)
    # Contradictory or repeated answers are not a clear state either.
    if signed_out and not signed_in:
        return "auth_required"
    return "connected" if returncode == 0 and signed_in == 1 and not signed_out else "unknown"


def grok_status(cli, home=None, config_dir=None):
    """Run exactly `<cli> status`: no prompt (-p), model, login/logout or purchase.

    The environment is rebuilt so API keys of the service never reach the CLI.
    `config_dir` is passed as CURSOR_CONFIG_DIR, the CLI's own setting for a private
    session directory, while HOME stays the operating one. `home` replaces HOME only
    when the operator asks for it explicitly.
    """
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "HOME": str(home or os.environ.get("HOME") or Path.home()),
           "LANG": "C.UTF-8", "NO_COLOR": "1", "TERM": "dumb"}
    if config_dir:
        env["CURSOR_CONFIG_DIR"] = str(config_dir)
    try:
        result = subprocess.run([str(cli), "status"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env, cwd=env["HOME"],
                                timeout=GROK_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return parse_grok_status(result.returncode, result.stdout)


def public_snapshot(data, now=None):
    """Allowlist public fields, including when a snapshot is damaged or edited."""
    now = time.time() if now is None else now
    result = {}
    for provider in PROVIDERS:
        entry = data.get(provider, {}) if isinstance(data, dict) else {}
        if not isinstance(entry, dict):
            entry = {}
        observed = entry.get("observed_at")
        observed = observed if number(observed) and observed <= now + 60 else None
        checked = entry.get("checked_at")
        checked = checked if number(checked) and checked <= now + 60 else None
        plan = entry.get("plan")
        windows = []
        raw_windows = entry.get("windows")
        for raw in (raw_windows[:6] if isinstance(raw_windows, list) else []):
            if not isinstance(raw, dict):
                continue
            labels = {"five_hour": "5 horas", "seven_day": "Semanal", "seven_day_opus": "Semanal · Opus",
                      "seven_day_sonnet": "Semanal · Sonnet", "primary": "Ventana principal", "secondary": "Ventana secundaria"}
            key = raw.get("id")
            if not isinstance(key, str) or key not in labels:
                continue
            minutes = raw.get("duration_minutes")
            minutes = minutes if number(minutes, 525600) else None
            label = {300: "5 horas", 10080: "Semanal"}.get(minutes, labels[key]) if key in ("primary", "secondary") else labels[key]
            windows.append(window(key, label, raw.get("used_percent"), raw.get("resets_at"), minutes))
        status = entry.get("status")
        status = status if status in STATUSES else "unsupported" if provider == "grok" else "unavailable"
        if provider == "grok":
            # Recorded by the collector from `status`; never deduced from quota fields.
            connection = entry.get("connection")
            connection = connection if connection in CONNECTIONS else "unknown"
            connected_at = entry.get("connection_checked_at")
            connected_at = connected_at if number(connected_at) and connected_at <= now + 60 else None
        else:
            # A quota read with the stored session is itself the proof of authentication.
            connection = {"ok": "connected", "auth_required": "auth_required"}.get(status, "unknown")
            connected_at = checked
        if connected_at is None:
            connection = "unknown"
        result[provider] = {"plan": plan if isinstance(plan, str) and plan in PLANS else None,
                            "windows": windows if observed else [], "observed_at": observed,
                            "checked_at": checked, "status": status,
                            "stale": observed is None or now - observed > MAX_AGE or status != "ok",
                            "connection": connection, "connection_checked_at": connected_at,
                            "connection_stale": connected_at is None or now - connected_at > MAX_AGE,
                            "source": SOURCES[provider]}
    return result


def read_snapshot(path, now=None):
    from forge_link import read_private_json
    try:
        data = read_private_json(path)
    except (OSError, ValueError, RuntimeError):
        data = {}
    return public_snapshot(data, now)


def collect(path, grok_cli=None, grok_home=None, grok_config_dir=None):
    """`grok_cli` is opt-in: without it Grok's last entry is kept and not checked."""
    from forge_link import secure_write, durable_replace, lock_file
    path = Path(path)
    lock = lock_file(path.with_suffix(".lock"))
    try:
        previous = read_snapshot(path)
        # Independent providers: one failed login must not hide the other's quota.
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futures = {provider: pool.submit(fn) for provider, fn in
                       (("claude", claude_usage), ("codex", codex_usage))}
            if grok_cli:
                futures["grok"] = pool.submit(grok_status, grok_cli, grok_home, grok_config_dir)
            for provider, future in futures.items():
                if provider == "grok":
                    value = previous[provider]
                    try:
                        connection = future.result()
                    except Exception:
                        connection = "unknown"
                    # Session check only: quota windows, observed_at and status are untouched.
                    value.update(connection=connection, connection_checked_at=time.time(),
                                 checked_at=time.time())
                    previous[provider] = value
                    continue
                try:
                    value = future.result()
                    value.update(status="ok", observed_at=time.time(), checked_at=time.time())
                except Exception as exc:
                    value = previous[provider]
                    value.update(status=str(exc) if isinstance(exc, UsageUnavailable) else "unavailable", checked_at=time.time())
                previous[provider] = value
        snapshot = public_snapshot(previous)
        # A durable tracker is independent of this replaceable cache file. No Store
        # initialization here: it would rebuild unrelated agent mission projections.
        database = path.parent / "forge.sqlite3"
        if database.exists():
            from forge_link import protect_database
            from notifications import connect, create_schema
            from subscription_alerts import observe
            protect_database(database)
            with connect(database) as conn:
                create_schema(conn)
                observe(conn, snapshot)
        temporary = path.with_name(".usage-" + uuid.uuid4().hex + ".tmp")
        try:
            secure_write(temporary, snapshot)
            durable_replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return snapshot
    finally:
        os.close(lock)


def main(argv=None):
    from forge_link import private_directory
    parser = argparse.ArgumentParser(description="Actualizar cuotas de suscripción sin generar respuestas de IA")
    parser.add_argument("--data", required=True)
    parser.add_argument("--grok-cli", help="Ruta absoluta al CLI de Grok; solo se ejecuta «status». "
                        "Sin esta opción Grok no se comprueba.")
    parser.add_argument("--grok-config-dir", help="Directorio privado con la sesión ya iniciada del CLI; "
                        "se pasa como CURSOR_CONFIG_DIR sin cambiar HOME.")
    parser.add_argument("--grok-home", help="Sustituye HOME del CLI solo si la sesión está en otro HOME.")
    args = parser.parse_args(argv)
    for option, value in (("--grok-config-dir", args.grok_config_dir), ("--grok-home", args.grok_home)):
        if value and not args.grok_cli:
            parser.error(option + " requiere --grok-cli")
        if value and not (os.path.isabs(value) and os.path.isdir(value)):
            parser.error(option + " debe ser un directorio absoluto existente")
    if args.grok_cli and not (os.path.isabs(args.grok_cli) and os.path.isfile(args.grok_cli)
                              and os.access(args.grok_cli, os.X_OK)):
        parser.error("--grok-cli debe ser la ruta absoluta de un ejecutable")
    os.umask(0o077)
    directory = Path(args.data).resolve()
    private_directory(directory)
    snapshot = collect(directory / "subscription-usage.json", args.grok_cli, args.grok_home,
                       args.grok_config_dir)
    # Never log provider bodies, account IDs or exception text.
    print(json.dumps({key: value["status"] if key != "grok" else value["connection"]
                      for key, value in snapshot.items()}))


if __name__ == "__main__":
    main()
