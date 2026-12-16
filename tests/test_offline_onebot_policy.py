"""Exercise the verifier's real process and audit boundary with synthetic data."""

import importlib.util
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/verify-telegram-forwarder/scripts"
ONEBOT = ROOT / "scripts/mock_onebot11_ws.py"


def load_verifier(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("onebot_verifier", SCRIPTS / "verify.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def guarded_processes(verifier, policy, data_root, monkeypatch):
    active = True
    add_hook = sys.addaudithook
    with monkeypatch.context() as patches:
        patches.setattr(
            sys, "addaudithook",
            lambda hook: add_hook(lambda event, args: hook(event, args) if active else None),
        )
        guard = verifier.NetworkGuard(process_policy=policy, data_root=data_root)
        guard.install()
        try:
            yield guard
        finally:
            active = False


def test_worker_guard_allows_real_onebot_self_test(tmp_path, monkeypatch):
    verifier = load_verifier(monkeypatch)
    output = tmp_path / "packets.jsonl"
    command = [sys.executable, "-B", "-X", "utf8", str(ONEBOT),
               "--self-test", "--out", str(output)]
    with guarded_processes(verifier, verifier.child_policy, tmp_path, monkeypatch):
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                                encoding="utf-8", timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout.splitlines()[-1])
    assert summary["ok"] is True
    assert len(summary["scenarios"]) == 4
    assert all(scenario["ok"] for scenario in summary["scenarios"])
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert {row["scenario"] for row in rows} == {
        scenario["scenario"] for scenario in summary["scenarios"]
    }
