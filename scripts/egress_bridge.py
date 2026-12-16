#!/usr/bin/env python3
"""Loopback bridge inside a network namespace with no host routes.

Listens on 127.0.0.1 and forwards each TCP connection to the job's Unix socket.
The provider process is exec'd with HTTP(S)_PROXY aimed at that loopback port.
A tool that ignores the proxy still has nowhere to route a packet.
"""
from __future__ import annotations

import os
import select
import socket
import sys
import threading


def _splice(left: socket.socket, right: socket.socket) -> None:
    pair = [left, right]
    try:
        while pair:
            readable, _, _ = select.select(pair, [], [], 30)
            if not readable:
                return
            for source in readable:
                sink = right if source is left else left
                data = source.recv(65536)
                if not data:
                    return
                sink.sendall(data)
    except OSError:
        return


def _handle(client: socket.socket, unix_path: str) -> None:
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.connect(unix_path)
        _splice(client, upstream)
    except OSError:
        pass
    finally:
        client.close()
        upstream.close()


def _serve(listener: socket.socket, unix_path: str) -> None:
    while True:
        try:
            client, _addr = listener.accept()
        except OSError:
            return
        threading.Thread(target=_handle, args=(client, unix_path), daemon=True).start()


def main(argv: list[str]) -> None:
    unix_path = argv[argv.index("--unix") + 1]
    command = argv[argv.index("--") + 1:]
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(64)
    port = listener.getsockname()[1]
    if os.fork() == 0:
        _serve(listener, unix_path)
        os._exit(0)
    listener.close()
    proxy = f"http://127.0.0.1:{port}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        os.environ[name] = proxy
    for name in ("ALL_PROXY", "all_proxy"):
        os.environ.pop(name, None)
    os.environ["NO_PROXY"] = "localhost,127.0.0.1"
    os.environ["no_proxy"] = "localhost,127.0.0.1"
    os.execvpe(command[0], command, os.environ)


if __name__ == "__main__":
    main(sys.argv)
