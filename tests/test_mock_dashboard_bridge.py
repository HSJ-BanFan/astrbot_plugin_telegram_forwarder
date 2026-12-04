"""Exercise the real bridge generator and its Node gate with synthetic inputs."""

import ast
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from flask import Response

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents" / "skills" / "verify-telegram-forwarder" / "scripts"


def load_launcher():
    spec = importlib.util.spec_from_file_location("mock_bridge_launcher", SCRIPTS / "launch_mock_web.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generated_bridge(launcher):
    # Execute only the nested route function, without constructing a WebAdmin
    # or replacing the test suite's package/client mocks.
    tree = ast.parse((SCRIPTS / "launch_mock_web.py").read_text(encoding="utf-8"))
    function = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "synthetic_dashboard_bridge"
    )
    function.decorator_list = []
    namespace = {"Response": Response, "json": json, "MOCK_TOKEN": launcher.MOCK_TOKEN}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "bridge-route", "exec"), namespace)
    return namespace["synthetic_dashboard_bridge"]().get_data(as_text=True)


@pytest.mark.parametrize("control", [
    "valid", "syntax", "missing-sdk", "wrong-route", "write-enabled",
    "pending-ready", "child-failure", "silent-child", "forged-child", "node-import",
])
def test_dynamic_bridge_gate(control, tmp_path):
    launcher = load_launcher()
    env = dict(os.environ)
    commands = launcher.prepare_dashboard_checks(tmp_path, env)
    script = generated_bridge(launcher)
    if control == "syntax":
        script += "\n)"
    elif control == "missing-sdk":
        script = "window.AstrBotPluginPage = null;"
    elif control == "wrong-route":
        changed = script.replace("'/api/' +", "'/wrong/' +")
        assert changed != script
        script = changed
    elif control == "write-enabled":
        changed = script.replace("ok: false, message: 'Writes disabled in mock Dashboard bridge'", "ok: true, data: {}")
        assert changed != script
        script = changed
    elif control == "pending-ready":
        changed = script.replace("ready: async () => {}", "ready: async () => new Promise(() => {})")
        assert changed != script
        script = changed
    if control in {"child-failure", "silent-child", "forged-child", "node-import"}:
        child_source = {
            "child-failure": '\nconsole.log(JSON.stringify({check: "served-bridge-adapter", complete: true})); throw new Error("synthetic child failure");\n',
            "silent-child": "\nprocess.exit(0);\n",
            "forged-child": '\nconsole.log(JSON.stringify({check: "served-bridge-adapter", complete: true})); process.exit(0);\n',
            "node-import": '\nimport "node:process";\n',
        }
        with Path(env["MOCK_DASHBOARD_API"]).open("a", encoding="utf-8") as output:
            output.write(child_source[control])
    Path(env["MOCK_BRIDGE_SCRIPT"]).write_text(script, encoding="utf-8")
    Path(env["MOCK_BRIDGE_RESPONSES"]).write_text(json.dumps({
        "/api/status": {"ok": True, "data": {"queue": {"total": 0}}},
        "/api/config": {"ok": True, "data": {"config": {"source_channels": []}}},
        "/api/login/status": {"ok": True, "data": {"state": "synthetic"}},
    }), encoding="utf-8")
    results = [subprocess.run(
        command, env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=30, check=False,
    ) for _, command in commands]
    output = "\n".join(result.stdout + result.stderr for result in results)
    errors = []
    for (label, _), result in zip(commands, results):
        try:
            launcher.validate_dashboard_result(label, result)
        except AssertionError as error:
            errors.append(str(error))
    if control == "valid":
        assert not errors, output
        assert "generated adapter paths passed" in output
        assert "negative controls rejected" in output
    else:
        assert errors, output
        expected = {
            "syntax": "SyntaxError",
            "missing-sdk": "mock host SDK was not installed",
            "wrong-route": "unexpected mock request path: /wrong/status",
            "write-enabled": "Missing expected rejection",
            "pending-ready": "served-bridge-adapter failed",
            "child-failure": "synthetic child failure",
            "silent-child": "process is not defined",
            "forged-child": "process is not defined",
            "node-import": "unsupported adapter import: node:process",
        }
        assert expected[control] in output + "\n".join(errors)
        if control == "forged-child":
            assert not results[1].stdout
        if control == "pending-ready":
            assert results[0].returncode == 0
            assert results[1].returncode != 0
            assert not results[1].stdout


@pytest.mark.parametrize("exit_code", [0, 7])
def test_checker_entry_exit_cannot_claim_completion(exit_code, tmp_path):
    launcher = load_launcher()
    env = dict(os.environ)
    commands = launcher.prepare_dashboard_checks(tmp_path, env)
    label, command = commands[1]
    command = list(command)
    command[2] = (
        "process.exit(0)" if exit_code == 0
        else 'console.log(JSON.stringify({check: "served-bridge-adapter", complete: true})); process.exit(7)'
    )
    result = subprocess.run(
        command, env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=30, check=False,
    )
    assert result.returncode == exit_code
    message = "did not complete its assertions" if exit_code == 0 else "failed \\(exit 7\\)"
    with pytest.raises(AssertionError, match=message):
        launcher.validate_dashboard_result(label, result)


def test_dashboard_process_policy_binds_executable(tmp_path):
    launcher = load_launcher()
    env = dict(os.environ)
    commands = launcher.prepare_dashboard_checks(tmp_path, env)
    allowed = {tuple(command) for _, command in commands}
    tree = ast.parse((SCRIPTS / "launch_mock_web.py").read_text(encoding="utf-8"))
    function = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "dashboard_policy"
    )
    namespace = {"allowed": allowed, "ROOT": ROOT, "env": env}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "dashboard-policy", "exec"), namespace)
    policy = namespace["dashboard_policy"]
    for _, command in commands:
        assert policy(command[0], command, ROOT, env)
        assert not policy(sys.executable, command, ROOT, env)
        assert not policy(command[0], command, tmp_path, env)
        assert not policy(command[0], command, ROOT, {**env, "SYNTHETIC_NEGATIVE_CONTROL": "1"})
    assert not policy(sys.executable, [sys.executable, "-c", "raise SystemExit(99)"], ROOT, env)
