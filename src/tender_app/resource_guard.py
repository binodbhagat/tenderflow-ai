"""Subprocess resource guard enforcing RAM ceilings and wall-clock timeouts."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import psutil


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    peak_ram_mb: float
    elapsed_sec: float
    killed_reason: str | None = None
    output_json: Any = None


def _tree_rss_mb(pid: int) -> float:
    """Measure total RSS memory in MB for pid and any live child processes."""
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return 0.0
    total_bytes = 0
    procs = [root]
    try:
        procs.extend(root.children(recursive=True))
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    for proc in procs:
        try:
            total_bytes += proc.memory_info().rss
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return total_bytes / (1024 * 1024)


def _kill_process_tree(pid: int) -> None:
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    children = []
    try:
        children = root.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    for child in children:
        try:
            child.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    try:
        root.kill()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass


def run_guarded_command(
    cmd: Sequence[str],
    *,
    max_ram_mb: int = 2048,
    timeout_sec: float = 120.0,
    poll_interval_sec: float = 0.05,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> GuardResult:
    """Run a command in a subprocess, killing it if RSS > max_ram_mb or elapsed > timeout_sec."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    start = time.monotonic()
    peak_ram = 0.0
    killed_reason: str | None = None

    proc = subprocess.Popen(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd) if cwd else None,
        env=merged_env,
    )

    while proc.poll() is None:
        rss = _tree_rss_mb(proc.pid)
        if rss > peak_ram:
            peak_ram = rss
        elapsed = time.monotonic() - start

        if rss > max_ram_mb:
            killed_reason = f"memory_limit_exceeded: {rss:.1f} MB > {max_ram_mb} MB"
            _kill_process_tree(proc.pid)
            break
        if elapsed > timeout_sec:
            killed_reason = f"timeout_exceeded: {elapsed:.2f}s > {timeout_sec}s"
            _kill_process_tree(proc.pid)
            break

        time.sleep(poll_interval_sec)

    stdout, stderr = proc.communicate()
    elapsed_total = time.monotonic() - start
    returncode = proc.returncode if proc.returncode is not None else -1
    ok = killed_reason is None and returncode == 0

    return GuardResult(
        ok=ok,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        peak_ram_mb=round(peak_ram, 2),
        elapsed_sec=round(elapsed_total, 3),
        killed_reason=killed_reason,
    )


def run_guarded_python_fn(
    module_name: str,
    func_name: str,
    payload: dict[str, Any],
    *,
    max_ram_mb: int = 2048,
    timeout_sec: float = 120.0,
    pythonpath: Path | None = None,
) -> GuardResult:
    """Invoke `module_name:func_name(payload_dict)` in an isolated subprocess with JSON I/O."""
    with tempfile.TemporaryDirectory(prefix="tender_guard_") as tmp_dir:
        tmp = Path(tmp_dir)
        in_path = tmp / "input.json"
        out_path = tmp / "output.json"
        in_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        runner = (
            "import importlib, json, sys; "
            f"mod = importlib.import_module({module_name!r}); "
            f"fn = getattr(mod, {func_name!r}); "
            f"data = json.loads(open({str(in_path)!r}, encoding='utf-8').read()); "
            "res = fn(data); "
            f"open({str(out_path)!r}, 'w', encoding='utf-8').write(json.dumps(res, ensure_ascii=False))"
        )

        env = {}
        if pythonpath is not None:
            existing = os.environ.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{pythonpath}{os.pathsep}{existing}" if existing else str(pythonpath)
            )

        res = run_guarded_command(
            [sys.executable, "-c", runner],
            max_ram_mb=max_ram_mb,
            timeout_sec=timeout_sec,
            env=env,
        )

        output_json = None
        if res.ok and out_path.exists():
            output_json = json.loads(out_path.read_text(encoding="utf-8"))

        return GuardResult(
            ok=res.ok,
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
            peak_ram_mb=res.peak_ram_mb,
            elapsed_sec=res.elapsed_sec,
            killed_reason=res.killed_reason,
            output_json=output_json,
        )
