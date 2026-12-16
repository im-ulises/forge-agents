#!/usr/bin/env python3
"""Rebuild Forge Chat's message index from the conversation files on GitHub.

    FORGE_GITHUB_TOKEN=... python3 scripts/import_conversations.py --data DIR \
        --repo owner/name --branch conversation-branch

Safe to repeat: messages are indexed once by ID. Reads only; never writes to GitHub.
"""
import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from forge_link import Store  # noqa: E402
from github_conversation_store import GitHubStore  # noqa: E402
from multi_agent_views import import_document  # noqa: E402


def conversation_files(repo: str, branch: str, token: str) -> list[str]:
    url = f"https://api.github.com/repos/{repo}/git/trees/{urllib.parse.quote(branch, safe='')}?recursive=1"
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                                                   "User-Agent": "forge-chat-import"})
    with urllib.request.urlopen(request, timeout=20) as response:
        tree = json.load(response)["tree"]
    return sorted(i["path"] for i in tree if i["type"] == "blob" and i["path"].startswith("conversations/") and i["path"].endswith(".md")
                  and i["path"] != "conversations/README.md")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--branch", required=True)
    args = parser.parse_args()
    token = os.environ["FORGE_GITHUB_TOKEN"]
    store = Store(Path(args.data) / "forge.sqlite3")
    github = GitHubStore(args.repo, args.branch, token)
    total = 0
    for path in conversation_files(args.repo, args.branch, token):
        snapshot = github.read(path)
        if snapshot:
            with store.db() as db:
                total += import_document(db, snapshot.content)
    print(f"Indexed {total} messages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
