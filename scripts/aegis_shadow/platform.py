"""Confine Linux coordinator writes and check the native Windows interpreter."""
import os
from pathlib import Path
import subprocess
import sys

from scripts.aegis_shadow.sandbox import launcher


def coordinator_command(executable, root, mounts, command):
    arguments = [str(executable), "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
                 "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--ro-bind", "/", "/",
                 "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run"]
    for path in mounts:
        arguments.extend(("--bind", str(path), str(path)))
    return [*arguments, "--chdir", str(root), "--", *command]


def private_mount(root, *parts):
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"private mount must be a physical directory: {path}")
        path.mkdir(exist_ok=True)
    return path


def coordinator(root, markets, arguments, *, mode):
    executable = launcher()
    if len(root.parts) < 2 or root.parts[1] in {"tmp", "run"}:
        raise ValueError("use a persistent Linux checkout outside /tmp and /run")
    mounts = []
    for market in markets:
        if mode == "daily":
            mounts.extend((private_mount(root, ".aegis-local", "unified", "daily", market),
                           private_mount(root, ".aegis-local", "unified", "history", market),
                           private_mount(root, "reports", "unified", market)))
        elif mode == "research":
            mounts.append(private_mount(root, ".aegis-local", "unified", "research", "intelligence", market))
        else:
            mounts.append(private_mount(root, ".aegis-local", "unified", "state", market))
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "TZ") if name in os.environ}
    for name in ("HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "MPLCONFIGDIR"):
        env[name] = "/tmp"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["AEGIS_NEW_COORDINATOR"] = "1"
    if mode == "daily":
        for name in ("AEGIS_NEW_TELEGRAM_BOT_TOKEN", "AEGIS_NEW_TELEGRAM_CHAT_ID"):
            if name in os.environ:
                env[name] = os.environ[name]
    code = subprocess.call(coordinator_command(executable, root, mounts, [
        sys.executable, "-u", str(root / "scripts/aegis_run_new.py"), *arguments,
    ]), env=env)
    return code if code >= 0 else 128 - code


def probe(root):
    executable = launcher()
    if sys.platform == "win32":
        if not Path(sys.executable).is_file():
            raise RuntimeError("Windows Python executable is unavailable")
        print("Windows native preflight | private workspaces and Python write guards")
        return
    check = [sys.executable, "-B", "-c",
             "import os; assert os.statvfs('.').f_flag & os.ST_RDONLY"]
    nested = coordinator_command(executable, root, (), check)
    result = subprocess.run(coordinator_command(executable, root, (), nested), capture_output=True,
                            text=True, timeout=15)
    if result.returncode:
        raise RuntimeError(f"Bubblewrap coordinator/worker namespace probe exited {result.returncode}: {result.stderr.strip()}")


def coordinator_active(root):
    return (sys.platform == "linux" and os.environ.get("AEGIS_NEW_COORDINATOR") == "1"
            and bool(os.statvfs(root).f_flag & os.ST_RDONLY))
