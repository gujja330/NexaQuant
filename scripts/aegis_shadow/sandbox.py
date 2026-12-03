"""Private worker launch on Windows and Bubblewrap isolation on Linux."""
from pathlib import Path
import shutil
import sys


def launcher():
    if sys.platform == "win32":
        return None
    if sys.platform != "linux":
        raise RuntimeError("private workers support native Windows or Linux with Bubblewrap")
    executable = shutil.which("bwrap")
    if executable is None:
        raise RuntimeError("native worker isolation requires Bubblewrap on PATH and working Linux user namespaces")
    return Path(executable).resolve(strict=True)


def worker_command(executable, work, command):
    workspace = work.resolve(strict=True)
    if workspace.name != "work" or not any(
            parent.name == "unified" and parent.parent.name == ".aegis-local" for parent in workspace.parents):
        raise ValueError("sandbox requires a private unified attempt workspace")
    if executable is None:
        worker = workspace / "scripts/aegis_shadow/worker.py"
        if (sys.platform != "win32" or len(command) < 7 or command[:4] != [sys.executable, "-I", "-B", "-X"]
                or command[4] != "utf8" or Path(command[5]).resolve() != worker or not worker.is_file()):
            raise ValueError("native Windows stages require the private guarded Python worker")
        return list(command)
    return [str(executable), "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--ro-bind", "/", "/",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
            "--bind", str(workspace), str(workspace), "--chdir", str(workspace), "--", *command]
