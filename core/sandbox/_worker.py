# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Isolated out-of-process Python sandbox worker (``core/sandbox/_worker.py``).

Invoked via ``python -I -B core/sandbox/_worker.py <workspace_dir> <max_mem_mb> <cpu_seconds>``.
Enforces:
1. OS ``RLIMIT_CPU``, ``RLIMIT_AS``, and ``RLIMIT_FSIZE`` caps on POSIX platforms.
2. Cleared process environment and ``os.chdir`` into the ephemeral workspace.
3. Immutable ``sys.addaudithook`` blocking network sockets, subprocess creation,
   dynamic library loading (``ctypes``/``dlopen``), and file opens outside the
   allowed workspace and Python standard/site library directories.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

_MAX_OUTPUT_FILE_BYTES = 15 * 1024 * 1024
_MAX_OUTPUT_FILES = 12
_ALLOWED_OUT_EXTENSIONS = frozenset(
    {".csv", ".tsv", ".json", ".txt", ".md", ".xlsx", ".pdf", ".docx", ".png", ".svg", ".html"}
)

_BLOCKED_AUDIT_PREFIXES = (
    "socket.",
    "subprocess.",
    "os.system",
    "os.popen",
    "os.spawn",
    "os.exec",
    "os.fork",
    "os.posix_spawn",
    "os.kill",
    "ctypes.dlopen",
    "ctypes.dlsym",
    "urllib.Request",
    "http.client.",
    "ftplib.",
    "smtplib.",
    "telnetlib.",
    "webbrowser.",
)

_MUTATING_FS_EVENTS = frozenset(
    {
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.mkdir",
        "os.rename",
        "os.replace",
        "os.chmod",
        "os.chown",
        "os.symlink",
        "os.link",
        "os.truncate",
    }
)


def _apply_rlimits(max_mem_mb: int, cpu_seconds: int) -> list[str]:
    applied: list[str] = []
    try:
        import resource
    except ImportError:
        return applied

    mem_bytes = max(64, max_mem_mb) * 1024 * 1024
    fsize_bytes = 32 * 1024 * 1024
    cpu_lim = max(1, cpu_seconds)

    for name, rtype, soft, hard in (
        ("rlimit_cpu", getattr(resource, "RLIMIT_CPU", None), cpu_lim, cpu_lim + 1),
        ("rlimit_as", getattr(resource, "RLIMIT_AS", None), mem_bytes, mem_bytes),
        ("rlimit_fsize", getattr(resource, "RLIMIT_FSIZE", None), fsize_bytes, fsize_bytes),
    ):
        if rtype is None:
            continue
        try:
            resource.setrlimit(rtype, (soft, hard))
            applied.append(name)
        except (OSError, ValueError):
            continue
    return applied


def _install_audit_hook(workspace_real: str, readonly_roots: tuple[str, ...]) -> None:
    def _within(target: str, root: str) -> bool:
        return target == root or target.startswith(root + os.sep)

    def _hook(event: str, args: tuple[Any, ...]) -> None:
        if event.startswith(_BLOCKED_AUDIT_PREFIXES):
            raise PermissionError(f"Sandbox blocked restricted operation: {event}")

        if event == "open":
            raw_path = args[0] if args else None
            mode = str(args[1] if len(args) > 1 else "r")
            if isinstance(raw_path, int):
                return
            path_str = os.fspath(raw_path) if raw_path is not None else ""
            resolved = os.path.realpath(path_str)
            is_write = any(ch in mode for ch in ("w", "a", "x", "+"))
            if is_write:
                if not _within(resolved, workspace_real):
                    raise PermissionError("Sandbox blocked write outside /workspace")
            else:
                if not _within(resolved, workspace_real) and not any(_within(resolved, r) for r in readonly_roots):
                    raise PermissionError(f"Sandbox blocked read outside workspace: {path_str}")

        elif event in _MUTATING_FS_EVENTS:
            for arg in args[:2]:
                if isinstance(arg, str | bytes | os.PathLike):
                    resolved = os.path.realpath(os.fsdecode(os.fspath(arg)))
                    if not _within(resolved, workspace_real):
                        raise PermissionError(f"Sandbox blocked filesystem mutation outside /workspace: {event}")

    sys.addaudithook(_hook)


def main() -> int:
    if len(sys.argv) < 4:
        sys.stdout.write(json.dumps({"ok": False, "error": "invalid_worker_arguments"}))
        return 2

    workspace = Path(sys.argv[1]).resolve()
    max_mem_mb = int(sys.argv[2])
    cpu_seconds = int(sys.argv[3])

    in_dir = workspace / "in"
    out_dir = workspace / "out"
    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_stdin = sys.stdin.buffer.read()
    try:
        request = json.loads(raw_stdin.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        sys.stdout.write(json.dumps({"ok": False, "error": "invalid_stdin_payload"}))
        return 2

    code = str(request.get("code") or "")
    context_vars = request.get("variables") if isinstance(request.get("variables"), dict) else {}

    # Pre-resolve allowed read-only Python installation roots before installing audit hook.
    readonly_roots = tuple(
        sorted(
            {
                os.path.realpath(p)
                for p in (*sys.path, sys.prefix, sys.base_prefix, "/usr/lib", "/lib", "/etc/localtime")
                if p and os.path.exists(p)
            }
        )
    )
    os.environ.clear()
    os.environ["WORKSPACE_IN"] = str(in_dir)
    os.environ["WORKSPACE_OUT"] = str(out_dir)
    os.chdir(workspace)

    isolation = _apply_rlimits(max_mem_mb=max_mem_mb, cpu_seconds=cpu_seconds)
    isolation.append("audit_hook")

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    exec_globals: dict[str, Any] = {
        "__name__": "__sandbox__",
        "__builtins__": __builtins__,
        "WORKSPACE_IN": str(in_dir),
        "WORKSPACE_OUT": str(out_dir),
        "INPUT_VARS": context_vars,
    }

    _install_audit_hook(os.path.realpath(str(workspace)), readonly_roots)

    ok = True
    error_msg: str | None = None
    result_value: Any = None
    try:
        compiled = compile(code, "<sandbox>", "exec")
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            exec(compiled, exec_globals, exec_globals)  # noqa: S102  # nosec B102
        if "result" in exec_globals:
            try:
                json.dumps(exec_globals["result"])
                result_value = exec_globals["result"]
            except (TypeError, ValueError):
                result_value = str(exec_globals["result"])[:16_000]
    # enterprise-gate: broad-except-ok reason=sandbox-worker-logs-and-fails-closed-json
    except BaseException as exc:  # noqa: BLE001 — serialize sandbox failure cleanly to parent
        ok = False
        error_msg = f"{type(exc).__name__}: {exc}"
        stderr_buf.write(traceback.format_exc()[-4000:])

    generated_files: list[dict[str, Any]] = []
    for candidate in sorted(out_dir.iterdir())[:_MAX_OUTPUT_FILES]:
        if not candidate.is_file() or candidate.is_symlink():
            continue
        if candidate.suffix.lower() not in _ALLOWED_OUT_EXTENSIONS:
            continue
        data = candidate.read_bytes()
        if 0 < len(data) <= _MAX_OUTPUT_FILE_BYTES:
            generated_files.append(
                {
                    "filename": candidate.name[:120],
                    "size_bytes": len(data),
                    "data_b64": base64.b64encode(data).decode("ascii"),
                }
            )

    response = {
        "ok": ok,
        "error": error_msg,
        "stdout": stdout_buf.getvalue()[:64_000],
        "stderr": stderr_buf.getvalue()[:16_000],
        "result": result_value,
        "files": generated_files,
        "isolation": isolation,
    }
    sys.stdout.write(json.dumps(response, separators=(",", ":")))
    sys.stdout.flush()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
