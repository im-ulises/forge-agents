"""Run real loopback gateway/controller with synthetic data and offline publication."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from unittest.mock import patch
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import forge_chat
from forge_link import Controller, Store, digest
from github_conversation_store import GitHubStore


def snapshot(url):
    assets = (*forge_chat.STATIC, *(
        "/fonts/" + font.name for font in (ROOT / "chat/fonts").glob("*.woff2")
    ))
    hashes = {}
    for name in assets:
        with urlopen(url + name, timeout=5) as response:
            hashes[name] = hashlib.sha256(response.read()).hexdigest()
    return hashes


def main(backup, browser_env):
    env = {
        "FORGE_AGENT_DIRECTOR": "claude",
        "FORGE_AGENT_SECRET_CLAUDE": "fixture-claude-secret",
        "FORGE_AGENT_SECRET_CODEX": "fixture-codex-secret",
        "FORGE_AGENT_REPOSITORIES": "example/other",
        "FORGE_GITHUB_REPOSITORY": "example/forge",
        "FORGE_GITHUB_BRANCH": "fixture",
        "FORGE_GITHUB_TOKEN": "fixture-token",
    }
    with tempfile.TemporaryDirectory(dir=ROOT / ".git") as tmp, patch.dict(os.environ, env, clear=True):
        data = Path(tmp)
        live = data / "chat"
        staged = data / "candidate"
        shutil.copytree(backup, live)
        shutil.copytree(ROOT / "chat", staged)
        forge_chat.ROOT = live
        token = "fixture-admin"
        config = {"url": "", "admin_hash": digest(token)}
        store = Store(data / "fixture.sqlite3")
        with Controller(("127.0.0.1", 0), store, config) as controller:
            config["url"] = f"http://127.0.0.1:{controller.server_port}"
            client = forge_chat.Controller(config["url"], token)
            with forge_chat.Gateway(("127.0.0.1", 0), client,
                                    forge_chat.hash_password("fixture-password"),
                                    forge_chat.Sessions(data / "sessions.json")) as gateway:
                for server in (controller, gateway):
                    Thread(target=server.serve_forever, daemon=True).start()
                url = f"http://127.0.0.1:{gateway.server_port}"
                print(f"Gateway {url}, controller {config['url']}", flush=True)
                swap = [sys.executable, ROOT / "deploy/exchange-chat-ui.py", live, staged]
                before = snapshot(url)
                subprocess.run(swap, check=True)
                try:
                    deployed = snapshot(url)
                    assert deployed != before, "Candidate did not change served bytes"
                    for path, checksum in deployed.items():
                        name = forge_chat.STATIC[path][0] if path in forge_chat.STATIC else path.lstrip("/")
                        assert checksum == hashlib.sha256((ROOT / "chat" / name).read_bytes()).hexdigest()
                    print(f"PASS atomic swap, {len(deployed)} served assets match candidate", flush=True)
                    with patch.object(GitHubStore, "append", return_value=True) as publish:
                        subprocess.run(["node", ROOT / "tests/e2e/forge_chat_phase1.cjs", url],
                                       check=True, env=browser_env)
                        assert publish.call_count == 2, publish.call_count
                finally:
                    subprocess.run(swap, check=True)
                    assert snapshot(url) == before, "Rollback changed served bytes"
                    print(f"PASS atomic rollback, {len(before)} served assets restored on same gateway", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), os.environ.copy())
