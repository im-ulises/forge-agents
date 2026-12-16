"""HTTP CONNECT proxy bound to a job-private Unix socket.

The sandbox has no host network. Its loopback bridge is the only client that
can reach this socket. TLS bytes are copied through and never logged. The
proxy adds no credentials of its own.
"""
from __future__ import annotations

import os
import select
import socket
import tempfile
import threading
from pathlib import Path

from egress_policy import destination, public_address


def public_dial(host: str, port: int) -> socket.socket:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos or any(not public_address(item[4][0]) for item in infos):
        raise PermissionError("destination is not a public address")
    error = None
    for family, socktype, proto, _canon, sockaddr in infos:
        stream = socket.socket(family, socktype, proto)
        stream.settimeout(10)
        try:
            stream.connect(sockaddr)
            stream.settimeout(None)
            return stream
        except OSError as exc:
            error = exc
            stream.close()
    raise OSError(error or "connection failed")


class EgressProxy:
    def __init__(self, allowed: frozenset[str], dialer=None):
        self.allowed = allowed
        self.dialer = dialer or public_dial
        self.events: list[tuple[str, int, str]] = []
        self.path: Path | None = None
        self._directory = None
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self, directory: Path | None = None) -> Path:
        if directory is None:
            # AF_UNIX limits the host path to 107 bytes on Linux.
            self._directory = tempfile.TemporaryDirectory(prefix="forge-egress-", dir="/tmp")
            directory = Path(self._directory.name)
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / ".forge-egress.sock"
        if path.is_symlink() or path.exists():
            if path.is_dir() and not path.is_symlink():
                raise ValueError("egress socket path is a directory")
            path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(path))
            os.chmod(path, 0o600)
            listener.listen(64)
        except OSError:
            listener.close()
            if self._directory is not None:
                self._directory.cleanup()
            raise
        self.path = path
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, name="forge-egress", daemon=True)
        self._thread.start()
        return path

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        if self.path is not None and (self.path.is_symlink() or self.path.exists()):
            self.path.unlink(missing_ok=True)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        if self._directory is not None:
            self._directory.cleanup()

    def _serve(self) -> None:
        listener = self._listener
        while listener is self._listener and listener is not None:
            try:
                client, _addr = listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _record(self, host: str, port: int, decision: str) -> None:
        with self._lock:
            if len(self.events) < 50:
                self.events.append((host[:253], port, decision))

    def _handle(self, client: socket.socket) -> None:
        upstream = None
        try:
            client.settimeout(10)
            buffer = b""
            while b"\r\n\r\n" not in buffer and len(buffer) < 8192:
                chunk = client.recv(1024)
                if not chunk:
                    return
                buffer += chunk
            header, separator, rest = buffer.partition(b"\r\n\r\n")
            if not separator:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                return
            line = header.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            parts = line.split(" ")
            if len(parts) < 2 or parts[0] != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
                return
            target, _, port_text = parts[1].rpartition(":")
            try:
                port = int(port_text)
            except ValueError:
                port = 0
            name = destination(target, port, self.allowed)
            if name is None:
                self._record(target, port, "deny")
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            try:
                upstream = self.dialer(name, port)
            except (OSError, PermissionError):
                self._record(name, port, "deny")
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            self._record(name, port, "allow")
            if rest:
                upstream.sendall(rest)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            client.settimeout(None)
            _splice(client, upstream)
        except OSError:
            return
        finally:
            for stream in (client, upstream):
                if stream is not None:
                    stream.close()


def _splice(left: socket.socket, right: socket.socket) -> None:
    pair = [left, right]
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
