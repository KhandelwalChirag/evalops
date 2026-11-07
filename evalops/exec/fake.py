"""In-memory fake provider — the pipeline test double.

This is deliberately faithful where it matters:

- Same create/exec/diff/apply_patch contract as Docker.
- Setup steps actually run (via a small command interpreter).
- Test commands actually execute: test files in the workspace are executed as
  Python with `open()` redirected into the virtual filesystem, so "tests pass"
  means the assertions genuinely ran against the virtual workspace.
- The patch format is a JSON file-tree diff (`fsdiff/1`), opaque to everything
  above the execution layer.

It is NOT a simulator of real containers; unsupported commands fail loudly
(exit 127) rather than silently succeeding.
"""

from __future__ import annotations

import io
import json
import re
import time
from pathlib import Path
from typing import Any, Optional

from evalops.core.hashing import canonical_json, hash_fs_map
from evalops.core.recipe import Recipe
from evalops.exec.base import ExecResult, ExecutionProvider, Sandbox, SandboxError

_ECHO_RE = re.compile(r"^echo\s+(.*?)\s*>\s*(\S+)\s*$")


def _norm(path: str, workdir: str) -> str:
    p = path.strip().strip("'\"")
    wd = workdir.rstrip("/")
    if wd and (p == wd or p.startswith(wd + "/")):
        p = p[len(wd):]
    p = p.lstrip("/")
    if p.startswith("./"):
        p = p[2:]
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in parts):
        raise SandboxError(f"path escapes sandbox: {path!r}")
    return "/".join(parts)


class FakeSandbox(Sandbox):
    def __init__(self, recipe: Recipe, sandbox_id: str, baseline: dict[str, str]):
        self.recipe = recipe
        self.sandbox_id = sandbox_id
        self.fs: dict[str, str] = {_norm(p, recipe.workdir): c for p, c in baseline.items()}
        self.baseline: dict[str, str] = {}
        self.commands: list[str] = []
        self.destroyed = False

    # -- provisioning --------------------------------------------------------

    def run_setup(self) -> None:
        for step in self.recipe.setup:
            result = self.exec(step, timeout=self.recipe.timeout_seconds)
            if not result.ok:
                raise SandboxError(
                    f"setup step failed ({result.exit_code}): {step}\n{result.combined_output()}"
                )
        self.baseline = dict(self.fs)

    # -- command interpreter --------------------------------------------------

    def exec(self, cmd: str, timeout: int = 300, cwd: Optional[str] = None) -> ExecResult:
        self._assert_alive()
        started = time.time()
        self.commands.append(cmd)
        cmd = cmd.strip()

        # `cd X && cmd` — single root, so cd is a no-op; run the rest.
        if cmd.startswith("cd "):
            _, _, rest = cmd.partition("&&")
            cmd = rest.strip()

        # `a && b && c` — run sequentially; first failure wins.
        if "&&" in cmd:
            outputs = []
            for part in [p.strip() for p in cmd.split("&&") if p.strip()]:
                result = self.exec(part, timeout=timeout, cwd=cwd)
                outputs.append(result.stdout)
                if not result.ok:
                    result.stdout = "\n".join(o for o in outputs if o)
                    return result
            return ExecResult(0, stdout="\n".join(o for o in outputs if o), duration_s=time.time() - started)

        result = self._dispatch(cmd)
        result.duration_s = time.time() - started
        return result

    def _dispatch(self, cmd: str) -> ExecResult:
        if not cmd:
            return ExecResult(0)

        # Package installs are virtualized no-ops. Must come BEFORE the test
        # check, because "pip install pytest" contains "pytest".
        if cmd.startswith(("pip ", "pip3 ", "uv pip", "python -m pip", "python3 -m pip", "python3 -m venv")):
            return ExecResult(0)

        if cmd == self.recipe.test_command or cmd == "run-tests" or re.match(
            r"^(python[0-9.]*\s+-m\s+)?pytest\b", cmd
        ):
            return self._run_tests()

        if cmd.startswith("git diff"):
            return ExecResult(0, stdout=self._diff_json())

        if cmd in {"true", ":"}:
            return ExecResult(0)

        if cmd.startswith(("mkdir", "chmod", "touch", "export", "cd ", "apt-get", "apt ")):
            return ExecResult(0)

        match = _ECHO_RE.match(cmd)
        if match:
            text = match.group(1)
            if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
                text = text[1:-1]
            text = text.replace("\\n", "\n")
            self.fs[_norm(match.group(2), self.recipe.workdir)] = text + "\n"
            return ExecResult(0)

        parts = cmd.split()
        head = parts[0]

        if head == "cat" and len(parts) >= 2:
            path = _norm(parts[1], self.recipe.workdir)
            if path not in self.fs:
                return ExecResult(1, stderr=f"cat: {parts[1]}: No such file or directory")
            return ExecResult(0, stdout=self.fs[path])

        if head in {"rm", "rmdir"}:
            targets = [p for p in parts[1:] if not p.startswith("-")]
            for target in targets:
                self.fs.pop(_norm(target, self.recipe.workdir), None)
            return ExecResult(0)

        if head == "cp" and len(parts) >= 3:
            src = _norm(parts[-2], self.recipe.workdir)
            dst = _norm(parts[-1], self.recipe.workdir)
            if src not in self.fs:
                return ExecResult(1, stderr=f"cp: {parts[-2]}: No such file or directory")
            self.fs[dst] = self.fs[src]
            return ExecResult(0)

        if head == "mv" and len(parts) >= 3:
            src = _norm(parts[-2], self.recipe.workdir)
            dst = _norm(parts[-1], self.recipe.workdir)
            if src not in self.fs:
                return ExecResult(1, stderr=f"mv: {parts[-2]}: No such file or directory")
            self.fs[dst] = self.fs.pop(src)
            return ExecResult(0)

        if head == "ls":
            prefix = _norm(parts[1], self.recipe.workdir) if len(parts) >= 2 and not parts[1].startswith("-") else ""
            entries = sorted(p for p in self.fs if p.startswith(prefix))
            return ExecResult(0, stdout="\n".join(entries))

        return ExecResult(127, stderr=f"fake: unsupported command: {cmd}")

    # -- tests ----------------------------------------------------------------

    def _run_tests(self) -> ExecResult:
        test_files = [
            p for p in sorted(self.fs)
            if (p.rsplit("/", 1)[-1].startswith("test_") and p.endswith(".py"))
            or p.endswith("_test.py")
        ]
        if not test_files:
            return ExecResult(1, stdout="no tests ran in 0.00s")

        passed: list[str] = []
        failures: list[str] = []
        for path in test_files:
            try:
                cases = self._load_cases(path)
            except Exception as exc:  # collection error
                failures.append(f"ERROR collecting {path}: {type(exc).__name__}: {exc}")
                continue
            if not cases:
                failures.append(f"ERROR collecting {path}: no test functions found")
                continue
            for name, fn in cases:
                try:
                    fn()
                    passed.append(f"{path}::{name}")
                except Exception as exc:
                    failures.append(f"FAILED {path}::{name}: {type(exc).__name__}: {exc}")

        lines = [f"{len(passed)} passed, {len(failures)} failed"]
        lines.extend(failures)
        result = ExecResult(0 if not failures else 1, stdout="\n".join(lines))
        return result

    def _load_cases(self, path: str) -> list[tuple[str, Any]]:
        source = self.fs[path]
        sandbox = self

        def fake_open(file: str, mode: str = "r", *args: Any, **kwargs: Any) -> io.StringIO:
            if any(m in mode for m in ("w", "a", "x", "+")):
                raise PermissionError("fake sandbox tests are read-only")
            key = _norm(file, sandbox.recipe.workdir)
            if key not in sandbox.fs:
                raise FileNotFoundError(file)
            return io.StringIO(sandbox.fs[key])

        namespace: dict[str, Any] = {"__name__": f"fake_test_{path}", "open": fake_open}
        exec(compile(source, path, "exec"), namespace)  # noqa: S102 — deliberate: running test code is the point
        return [
            (name, obj) for name, obj in sorted(namespace.items())
            if name.startswith("test_") and callable(obj)
        ]

    # -- workspace / patching -------------------------------------------------

    def put_text(self, path: str, content: str) -> None:
        self._assert_alive()
        self.fs[_norm(path, self.recipe.workdir)] = content

    def get_text(self, path: str) -> str:
        self._assert_alive()
        key = _norm(path, self.recipe.workdir)
        if key not in self.fs:
            raise SandboxError(f"file not found: {path}")
        return self.fs[key]

    def exists(self, path: str) -> bool:
        self._assert_alive()
        return _norm(path, self.recipe.workdir) in self.fs

    def tree_hash(self, path: Optional[str] = None) -> str:
        self._assert_alive()
        return hash_fs_map(self.fs)

    def _diff_json(self) -> str:
        changes: dict[str, Optional[str]] = {}
        for path, content in self.fs.items():
            if self.baseline.get(path) != content:
                changes[path] = content
        for path in self.baseline:
            if path not in self.fs:
                changes[path] = None
        return canonical_json({"format": "fsdiff/1", "changes": {k: changes[k] for k in sorted(changes)}})

    def diff(self) -> str:
        self._assert_alive()
        return self._diff_json()

    def has_changes(self) -> bool:
        self._assert_alive()
        return any(self.baseline.get(p) != c for p, c in self.fs.items()) or any(
            p not in self.fs for p in self.baseline
        )

    def apply_patch(self, patch: str) -> None:
        self._assert_alive()
        try:
            payload = json.loads(patch)
            if payload.get("format") != "fsdiff/1":
                raise ValueError("unknown patch format")
            changes = payload["changes"]
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            raise SandboxError(f"invalid fsdiff patch: {exc}") from exc
        for path, content in changes.items():
            key = _norm(path, self.recipe.workdir)
            if content is None:
                self.fs.pop(key, None)
            else:
                self.fs[key] = content

    def copy_out(self, path: str, host_dir: str) -> list[str]:
        self._assert_alive()
        root = Path(host_dir)
        root.mkdir(parents=True, exist_ok=True)
        prefix = _norm(path, self.recipe.workdir)
        raw = path.strip("/")
        copied: list[str] = []
        for key, content in sorted(self.fs.items()):
            if key == prefix:
                dest = root / raw
            elif key.startswith(prefix.rstrip("/") + "/"):
                rel = key[len(prefix.rstrip("/")) + 1:]
                dest = root / raw / rel
            else:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            copied.append(dest.relative_to(root).as_posix())
        return copied

    def copy_in(self, path: str, host_path: str) -> None:
        self._assert_alive()
        src = Path(host_path)
        target = _norm(path, self.recipe.workdir)
        if src.is_file():
            self.fs[target] = src.read_text(encoding="utf-8")
            return
        for file in sorted(src.rglob("*")):
            if file.is_file():
                rel = file.relative_to(src).as_posix()
                key = f"{target}/{rel}".strip("/")
                self.fs[_norm(key, self.recipe.workdir)] = file.read_text(encoding="utf-8")

    # -- lifecycle -------------------------------------------------------------

    def _assert_alive(self) -> None:
        if self.destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")

    def destroy(self) -> None:
        self.destroyed = True
        self.fs.clear()


class FakeProvider(ExecutionProvider):
    name = "fake"

    def __init__(self) -> None:
        self.created: list[str] = []

    def create(
        self,
        recipe: Recipe,
        purpose: str,
        *,
        run_id: str = "",
        trial_id: str = "",
    ) -> FakeSandbox:
        baseline = dict(recipe.metadata.get("baseline_files") or recipe.seed_files)
        sandbox = FakeSandbox(recipe, sandbox_id=f"fake-{purpose}-{len(self.created)}", baseline=baseline)
        self.created.append(sandbox.sandbox_id)
        try:
            sandbox.run_setup()
        except SandboxError:
            sandbox.destroy()
            raise
        return sandbox
