import sys
from pathlib import Path

from tender_app.resource_guard import run_guarded_command, run_guarded_python_fn


def test_guarded_command_success():
    res = run_guarded_command(
        [sys.executable, "-c", "print('hello-guard')"],
        max_ram_mb=512,
        timeout_sec=10,
    )
    assert res.ok
    assert "hello-guard" in res.stdout
    assert res.peak_ram_mb > 0
    assert res.killed_reason is None


def test_guarded_command_kills_timeout():
    res = run_guarded_command(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        max_ram_mb=512,
        timeout_sec=0.4,
        poll_interval_sec=0.05,
    )
    assert not res.ok
    assert res.killed_reason is not None
    assert "timeout_exceeded" in res.killed_reason


def test_guarded_command_kills_runaway_memory():
    # Allocate ~180 MB quickly inside subprocess while limit is 64 MB
    code = "a = bytearray(180 * 1024 * 1024); import time; time.sleep(5)"
    res = run_guarded_command(
        [sys.executable, "-c", code],
        max_ram_mb=64,
        timeout_sec=10,
        poll_interval_sec=0.02,
    )
    assert not res.ok
    assert res.killed_reason is not None
    assert "memory_limit_exceeded" in res.killed_reason


def test_guarded_python_fn_roundtrip(tmp_path):
    mod_file = tmp_path / "sample_worker.py"
    mod_file.write_text(
        "def echo_sum(payload):\n    return {'sum': payload['a'] + payload['b']}\n",
        encoding="utf-8",
    )
    res = run_guarded_python_fn(
        "sample_worker",
        "echo_sum",
        {"a": 17, "b": 25},
        max_ram_mb=512,
        timeout_sec=10,
        pythonpath=Path(tmp_path),
    )
    assert res.ok
    assert res.output_json == {"sum": 42}
