"""Filesystem and network boundary for pool jobs.

The provider login is mounted read-only. ``--unshare-net`` keeps the host
network, including host loopback, out of the job. When ``egress_socket`` is
set, a loopback bridge inside that namespace forwards only to the job's
allowlisted CONNECT proxy. Tools that open their own sockets have no route.
"""
from pathlib import Path
import shutil


LOGIN_FILES = {
    "claude": ".claude/.credentials.json",
    "codex": ".codex/auth.json",
    "grok": ".config/cursor/auth.json",
}
SYSTEM_MOUNTS = ("/usr", "/bin", "/lib", "/lib64", "/etc/ssl", "/etc/resolv.conf", "/etc/hosts",
                 "/etc/nsswitch.conf", "/etc/passwd", "/etc/group")


def host_mounts(provider, home, binary):
    paths = [Path(path) for path in SYSTEM_MOUNTS if Path(path).exists()]
    node_runtime = Path("/opt/node-lts")
    if node_runtime.is_dir():
        paths.append(node_runtime.resolve())
    if provider == "grok":
        paths.append(Path(binary).resolve().parent)
    return (*paths, home / LOGIN_FILES[provider])


def command(argv, *, provider, home, job_dir, workdir, writable, readonly=(), codex_sessions=None,
            egress_socket=None):
    bwrap = shutil.which("bwrap", path="/usr/bin:/bin")
    if not bwrap:
        raise ValueError("pool workers require bubblewrap")
    login = home / LOGIN_FILES[provider]
    if login.is_symlink() or not login.is_file():
        raise ValueError(f"{provider} has no file-based subscription login on this worker")
    flags = [bwrap, "--die-with-parent", "--unshare-user", "--disable-userns",
             "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net",
             "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for path in host_mounts(provider, home, argv[0]):
        flags += ["--ro-bind", str(path), str(path)]
    node_runtime = Path("/opt/node-lts")
    if node_runtime.is_dir():
        resolved = str(node_runtime.resolve())
        if node_runtime.is_symlink():
            flags += ["--symlink", resolved, str(node_runtime)]
    if provider == "grok":
        argv = [str(Path(argv[0]).resolve()), *argv[1:]]
    if egress_socket is not None:
        socket_path = Path(egress_socket)
        if socket_path.is_symlink() or not socket_path.is_socket():
            raise ValueError("egress endpoint must be a Unix socket")
        bridge = Path(__file__).resolve().with_name("egress_bridge.py")
        sandbox_socket = "/tmp/forge-egress.sock"
        flags += ["--ro-bind", str(bridge), "/tmp/forge-egress-bridge.py",
                  "--ro-bind", str(socket_path), sandbox_socket]
        argv = ["/usr/bin/python3", "/tmp/forge-egress-bridge.py", "--unix", sandbox_socket, "--", *argv]
    flags += ["--bind", str(job_dir), str(job_dir)]
    if workdir != job_dir:
        flags += ["--bind" if writable else "--ro-bind", str(workdir), str(workdir)]
    for source, target in readonly:
        if source != target and source.is_relative_to(job_dir):
            flags += ["--ro-bind", str(source), str(source)]
        flags += ["--ro-bind", str(source), str(target)]
    if codex_sessions is not None:
        flags += ["--bind", str(codex_sessions), str(home / ".codex" / "sessions")]
    return flags + ["--setenv", "TMPDIR", "/tmp", "--chdir", str(workdir), "--", *argv]
