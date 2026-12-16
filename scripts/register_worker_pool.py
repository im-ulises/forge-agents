#!/usr/bin/env python3
"""Register independent agent workers (one node per worker process) for the multi-agent pool.

    register_worker_pool.py --root ~/forge-agents --port 18790 --workers claude=2,codex=2,grok=1 \
        --allowed-repos a/b,c/d [--grok-model grok-4.7-medium-fast]

Each provider has its own independent N, with no hardcoded maximum (N is any whole number >= 0; 0 registers
nothing for that provider). Counts come from ``--workers`` (alias ``--spec``) and/or ``FORGE_WORKERS_<PROVIDER>``
environment variables (e.g. ``FORGE_WORKERS_CLAUDE=12``); the command line wins over the environment for the same
provider. Providers are any lowercase name, so future providers need no code change here. Only malformed values
(non-integers, negatives, repeated providers) are rejected. This registers and configures; it launches nothing.

Every worker gets its own node (token, grants limited to ONE provider profile), its own
config file ``workers/<name>.json`` (0600) and its own ``work/<name>`` directory, so its
heartbeat, lease, cancellation and scratch files are independent of every other worker.
Re-running preserves node credentials and refreshes the worker's execution settings.
Prints one worker name per line; the installer starts ``forge-link-agents-worker@<name>``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from forge_link import Store  # noqa: E402
from job_pool import POOL_GRANT  # noqa: E402

ENV_PREFIX = "FORGE_WORKERS_"
PROVIDER_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")
ENTRY = re.compile(r"^([a-z][a-z0-9_-]{0,30})=([0-9]+)$")
WORKER_NAME = re.compile(r"^agents-([a-z][a-z0-9_-]*)-([0-9]+)$")


def _count(provider: str, raw: str, where: str) -> int:
    raw = raw.strip()
    if not raw.isascii() or not raw.isdigit():
        raise SystemExit(f"invalid worker count {where}{provider}={raw!r}: use a whole number >= 0")
    try:
        return int(raw)
    except ValueError:  # only for absurdly long digit strings
        raise SystemExit(f"invalid worker count {where}{provider}: number too long") from None


def parse_spec(text: str) -> dict[str, int]:
    """``claude=12,codex=32`` -> {"claude": 12, "codex": 32}. Any provider, any count >= 0, once per provider."""
    spec: dict[str, int] = {}
    for part in (p.strip() for p in text.split(",") if p.strip()):
        match = ENTRY.match(part)
        if not match or match.group(1) in spec:
            raise SystemExit(f"invalid worker spec {part!r}: use provider=N (N a whole number >= 0), once per provider")
        spec[match.group(1)] = _count(match.group(1), match.group(2), "")
    if not spec:
        raise SystemExit("empty worker spec")
    return spec


def parse_env(environ=None) -> dict[str, int]:
    """``FORGE_WORKERS_<PROVIDER>=N`` -> {provider: N}. Empty values are ignored; bad ones are errors."""
    spec: dict[str, int] = {}
    for key, value in sorted((os.environ if environ is None else environ).items()):
        if not key.startswith(ENV_PREFIX) or not value.strip():
            continue
        provider = key[len(ENV_PREFIX):].lower()
        if not PROVIDER_NAME.match(provider):
            raise SystemExit(f"invalid provider in environment variable {key}")
        spec[provider] = _count(provider, value, ENV_PREFIX.lower())
    return spec


def resolve_spec(text: str | None, environ=None) -> dict[str, int]:
    """Command-line spec overrides the environment for the same provider; providers stay independent."""
    spec = parse_env(environ)
    if text is not None:
        spec.update(parse_spec(text))
    if not spec:
        raise SystemExit("no worker counts: pass --workers provider=N and/or set FORGE_WORKERS_<PROVIDER>")
    return spec


def worker_name(provider: str, index: int) -> str:
    return f"agents-{provider}-{index}"


def worker_sort_key(name: str):
    """Numeric order of worker ids: agents-claude-2 < agents-claude-10 (not lexicographic)."""
    match = WORKER_NAME.match(name)
    return (match.group(1), int(match.group(2)), name) if match else (name, 0, name)


def register(root: Path, port: str, spec: dict[str, int], allowed: str, grok_model: str, github_read_config=None) -> list[str]:
    store = Store(root / "data" / "forge.sqlite3")
    runner = str(root / "app" / "scripts" / "agent_runner.py")
    workers = root / "workers"
    workers.mkdir(mode=0o700, exist_ok=True)
    names = []
    for provider, count in spec.items():
        for index in range(1, count + 1):
            name = worker_name(provider, index)
            names.append(name)
            config_path = workers / f"{name}.json"
            profile = f"profile:agent.{provider}"
            grants = [profile, POOL_GRANT]
            if config_path.exists():
                config = json.loads(config_path.read_text(encoding="utf-8"))
                node = store.authenticate_node(config["node_id"], config["token"])
                if node["name"] != name or set(json.loads(node["grants"])) != set(grants):
                    raise ValueError(f"unexpected identity or grants for {name}")
                node_id, token = config["node_id"], config["token"]
            else:
                node = store.add_node({"name": name, "kind": "vps", "grants": grants})
                node_id, token = node["id"], node["token"]
            argv = ["python3", runner, provider, "--access", "full", "--isolate",
                    "--timeout", "1740", "--projects-root", str(root / "projects"), "--allowed-repos", allowed]
            if provider == "grok":
                argv += ["--model", grok_model]
            if github_read_config:
                argv += ["--github-read-config", str(github_read_config)]
            config = {"url": f"http://127.0.0.1:{port}", "node_id": node_id, "token": token, "name": name,
                      "work_dir": str(root / "work" / name), "profiles": {f"agent.{provider}": {"argv": argv}}}
            fd, temporary = tempfile.mkstemp(prefix=f".{name}-", dir=workers)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(config, handle, ensure_ascii=False)
                os.replace(temporary, config_path)
            finally:
                Path(temporary).unlink(missing_ok=True)
    return names


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--port", required=True)
    parser.add_argument("--workers", "--spec", dest="workers",
                        help="per-provider counts, e.g. claude=12,codex=32,grok=5 (or FORGE_WORKERS_<PROVIDER>)")
    parser.add_argument("--allowed-repos", required=True)
    parser.add_argument("--grok-model", default="grok-4.7-medium-fast")
    parser.add_argument("--github-read-config", type=Path)
    args = parser.parse_args(argv)
    config = args.github_read_config.absolute() if args.github_read_config else None
    for name in register(args.root.resolve(), args.port, resolve_spec(args.workers), args.allowed_repos, args.grok_model, config):
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
