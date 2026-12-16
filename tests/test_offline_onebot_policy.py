"""Exercise the verifier's real process and audit boundary with synthetic data."""

import functools
import importlib.util
import json
import os
import shutil
import socket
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
        patches.setattr(subprocess, "Popen", subprocess.Popen)
        for name in ("connect", "connect_ex", "bind", "sendto", "sendmsg"):
            if hasattr(socket.socket, name):
                patches.setattr(socket.socket, name, getattr(socket.socket, name))
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo"):
            patches.setattr(socket, name, getattr(socket, name))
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


@pytest.fixture
def onebot_process(tmp_path, monkeypatch):
    verifier = load_verifier(monkeypatch)
    inherited = Path(os.environ.get("PYTHONPATH", ""))
    if inherited.name == "onebot-bootstrap" and inherited.is_dir():
        data_root = inherited.parent
        env = dict(os.environ)
    else:
        data_root = tmp_path / "worker"
        data_root.mkdir()
        env = verifier.prepare_onebot_environment(data_root)
        monkeypatch.setenv("PYTHONPATH", env["PYTHONPATH"])
        tmp_path = data_root / "pytest-temp/case"
        tmp_path.mkdir(parents=True)
    policy = functools.partial(verifier.onebot_child_policy, data_root=data_root, python_env=env)
    output = tmp_path / "packets.jsonl"
    command = [sys.executable, "-B", "-X", "utf8", str(ONEBOT),
               "--self-test", "--out", str(output)]
    with guarded_processes(verifier, policy, data_root, monkeypatch) as guard:
        yield verifier, guard, command, output, env, data_root


@pytest.mark.parametrize("path_form", ["absolute", "relative", "path-objects", "dots", "same-executable"])
def test_worker_guard_allows_real_onebot_self_test(onebot_process, path_form):
    _, _, command, output, env, _ = onebot_process
    cwd = ROOT
    if path_form == "relative":
        command[4] = "scripts/mock_onebot11_ws.py"
        command[7] = os.path.relpath(output, ROOT)
    elif path_form == "path-objects":
        command[0], command[4], command[7] = map(Path, (command[0], command[4], command[7]))
    elif path_form == "dots":
        command[4] = str(ROOT / "scripts/../scripts/mock_onebot11_ws.py")
        command[7] = str(output.parent / "../" / output.parent.name / output.name)
        cwd = None
    result = subprocess.run(
        command, cwd=cwd, env=None if path_form == "absolute" else env,
        capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        **({"executable": sys.executable} if path_form == "same-executable" else {}),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout.splitlines()[-1])
    assert summary["ok"] is True
    assert len(summary["scenarios"]) == 4
    assert all(scenario["ok"] for scenario in summary["scenarios"])
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert {row["scenario"] for row in rows} == {
        scenario["scenario"] for scenario in summary["scenarios"]
    }
    controls = json.loads(result.stderr.splitlines()[0])["onebot_network_controls"]
    assert len(controls) == 11
    assert all(controls.values())
    assert controls["subprocess"] and controls["shell"] and controls["udp_sendto"]


@pytest.mark.parametrize("control", [
    "other-script", "inline-python", "other-interpreter", "argv-interpreter",
    "executable-override", "extra-argument", "missing-argument", "server-mode",
    "python-option", "wrong-cwd", "outside-output", "traversal-output",
    "changed-env", "missing-bootstrap", "shell", "string-command",
    "bootstrap-output", "worker-root-output",
])
def test_worker_guard_rejects_other_processes(onebot_process, control, tmp_path):
    _, guard, command, output, env, data_root = onebot_process
    options = {"args": command, "cwd": ROOT, "env": env}
    if control == "other-script":
        command[4] = str(ROOT / "scripts/check_docs.py")
    elif control == "inline-python":
        command[:] = [sys.executable, "-c", "raise SystemExit(99)"]
    elif control == "other-interpreter":
        command[0] = str(Path(sys.executable).parent / "other-python.exe")
    elif control == "argv-interpreter":
        command[0] = str(Path(sys.executable).parent / "other-python.exe")
        options["executable"] = sys.executable
    elif control == "executable-override":
        replacement = shutil.which("git")
        assert replacement and Path(replacement).is_file()
        assert Path(os.path.abspath(replacement)) != Path(os.path.abspath(sys.executable))
        options["executable"] = replacement
    elif control == "extra-argument":
        command.append("--token=synthetic-only")
    elif control == "missing-argument":
        command.pop()
    elif control == "server-mode":
        command[5] = "--listen"
    elif control == "python-option":
        command[1] = "-I"
    elif control == "wrong-cwd":
        options["cwd"] = tmp_path
    elif control == "outside-output":
        command[7] = str(data_root.parent / "blocked-packets.jsonl")
    elif control == "traversal-output":
        command[7] = str(data_root / "../blocked-packets.jsonl")
    elif control == "changed-env":
        options["env"] = {**env, "SYNTHETIC_NEGATIVE_CONTROL": "1"}
    elif control == "missing-bootstrap":
        options["env"] = {key: value for key, value in env.items() if key != "PYTHONPATH"}
    elif control == "shell":
        options["shell"] = True
    elif control == "string-command":
        options["args"] = subprocess.list2cmdline(command)
    elif control == "bootstrap-output":
        command[7] = str(data_root / "onebot-bootstrap/sitecustomize.py")
    elif control == "worker-root-output":
        command[7] = str(data_root / "packets.jsonl")
    with pytest.raises(PermissionError, match="offline guard blocked subprocess"):
        subprocess.run(**options, capture_output=True, text=True, timeout=5, check=False)
    assert guard.blocked == ["subprocess"]
    assert not output.exists()


def test_worker_audit_hook_blocks_unapproved_launch(onebot_process):
    _, _, command, output, env, _ = onebot_process
    encoded = subprocess.list2cmdline(command) if os.name == "nt" else command
    with pytest.raises(PermissionError, match="offline guard blocked subprocess"):
        sys.audit("subprocess.Popen", sys.executable, encoded, ROOT, env)
    assert not output.exists()


@pytest.mark.parametrize("cwd", [str(ROOT), ROOT])
def test_audit_accepts_equivalent_cwd_and_rejects_replacement(onebot_process, cwd):
    _, guard, command, output, env, _ = onebot_process
    encoded = subprocess.list2cmdline(command) if os.name == "nt" else command
    guard.process_context.approved = (encoded, str(ROOT), env)
    try:
        guard.audit("subprocess.Popen", (sys.executable, encoded, cwd, env))
        with pytest.raises(PermissionError, match="offline guard blocked subprocess"):
            guard.audit("subprocess.Popen", (sys.executable, encoded, output.parent, env))
    finally:
        guard.process_context.approved = None
    assert guard.blocked == ["subprocess"]
    assert not output.exists()


def test_onebot_guard_startup_failure_exits_nonzero(onebot_process):
    _, _, command, output, env, data_root = onebot_process
    bootstrap = data_root / "onebot-bootstrap/sitecustomize.py"
    source = bootstrap.read_text(encoding="utf-8")
    try:
        bootstrap.write_text(source.replace("try:\n", "try:\n    raise RuntimeError('synthetic startup failure')\n", 1),
                             encoding="utf-8")
        result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True,
                                encoding="utf-8", timeout=30, check=False)
    finally:
        bootstrap.write_text(source, encoding="utf-8")
    assert result.returncode == 120
    assert not result.stdout
    assert not output.exists()
