"""Read and test supplied project files within the unprivileged REPL process."""

import shutil
from pathlib import Path


class ProjectCheckMixin:
    @staticmethod
    def _workspace_dir() -> Path:
        """Root supplied by the sandbox SDK."""
        return Path("/workspace")

    def check_project(self, path: str, commands=None, timeout=30):
        """Inspect a delivered archive/tree. Runs explicit argv only inside this sandbox."""
        import ast
        import hashlib
        import subprocess
        import tempfile
        import zipfile

        root = self._workspace_dir().resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root):
            raise ValueError("Project is outside workspace")
        if not target.exists():
            raise FileNotFoundError(path)
        result = dict(files=[], syntax=[], imports=[], runs=[], archive=None)
        with tempfile.TemporaryDirectory() as tmp:
            base = target
            if target.is_file():
                result["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
                if zipfile.is_zipfile(target):
                    base = Path(tmp)
                    with zipfile.ZipFile(target) as z:
                        if any(
                            not (base / n).resolve().is_relative_to(base)
                            for n in z.namelist()
                        ):
                            raise ValueError("invalid archive path")
                        if (
                            sum(m.file_size for m in z.infolist())
                            > shutil.disk_usage(tmp).free
                        ):
                            raise ValueError("insufficient space")
                        z.extractall(base)
                        result["archive"] = "extracted"
            dependencies = set()
            for f in [base] if base.is_file() else sorted(base.rglob("*")):
                if not f.is_file() or not f.resolve().is_relative_to(base):
                    continue
                name = str(f.relative_to(base)) if base != f else f.name
                result["files"].append(name)
                if f.suffix == ".py":
                    try:
                        src = f.read_bytes()
                        compile(src, name, "exec")
                        tree = ast.parse(src)
                        for node in ast.walk(tree):
                            if isinstance(node, ast.Import):
                                dependencies.update(
                                    a.name.split(".")[0] for a in node.names
                                )
                            elif (
                                isinstance(node, ast.ImportFrom)
                                and node.module
                                and not node.level
                            ):
                                dependencies.add(node.module.split(".")[0])
                        result["syntax"].append(dict(file=name, ok=True))
                    except (SyntaxError, ValueError) as exc:
                        result["syntax"].append(
                            dict(file=name, ok=False, error=str(exc))
                        )
            result["imports"] = sorted(dependencies)
            for argv in commands or []:
                if (
                    not isinstance(argv, list)
                    or not all(isinstance(a, str) for a in argv)
                    or not argv
                ):
                    raise ValueError("Use lists of arguments")
                try:
                    proc = subprocess.run(
                        argv,
                        cwd=base if base.is_dir() else base.parent,
                        stdin=subprocess.DEVNULL,
                        stderr=subprocess.STDOUT,
                        stdout=subprocess.PIPE,
                        timeout=timeout,
                    )
                    result["runs"].append(
                        dict(
                            argv=argv,
                            exit=proc.returncode,
                            tail=proc.stdout[-3000:].decode(errors="replace"),
                        )
                    )
                except (subprocess.TimeoutExpired, OSError) as exc:
                    result["runs"].append(dict(argv=argv, exit=None, error=str(exc)))
        return result
