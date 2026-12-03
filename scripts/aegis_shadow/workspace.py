"""Private daily workspaces that exclude published output and disposable caches."""
import os
from pathlib import Path
import shutil

from scripts.aegis_local_state import Attempt, _output, contained, digest


def baseline_files(root, market):
    checksums = {}
    for folder, directories, names in os.walk(root, followlinks=False):
        directory = Path(folder)
        directories[:] = [name for name in directories
                          if name not in {".aegis-local", ".aegis-tmp", ".git", ".venv", ".shadow-runtime"}
                          and not (directory == root / "reports" and name == "unified")
                          and not getattr(directory / name, "is_junction", lambda: False)()]
        for name in names:
            relative = (directory / name).relative_to(root)
            if _output(relative, market):
                path = contained(root, relative)
                if path.is_file():
                    checksums[relative] = digest(path)
    return checksums


class PrivateAttempt(Attempt):
    def _stage(self):
        scratch = {".aegis-local", ".aegis-tmp", ".git", ".shadow-runtime", ".venv",
                   "__pycache__", ".pytest_cache", "node_modules"}

        def check(path):
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                raise ValueError(f"linked path in private workspace source: {path}")

        def ignore(folder, names):
            directory = Path(folder)
            ignored = {name for name in names if name in scratch or name.startswith(".env")}
            if directory.relative_to(self.root) == Path("reports"):
                ignored.add("unified")
            for name in names:
                if name not in ignored:
                    check(directory / name)
            return ignored

        def copy(source, target):
            check(Path(source))
            return shutil.copy2(source, target)

        shutil.copytree(self.root, self.workspace, ignore=ignore, copy_function=copy)
        return baseline_files(self.workspace, self.scope)
