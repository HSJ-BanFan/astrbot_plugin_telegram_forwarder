"""Exercise the real bridge generator and its Node gate with synthetic inputs."""

import ast
import importlib.util
import json
import os
import subprocess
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


@pytest.mark.parametrize("control", ["valid", "syntax", "missing-sdk", "wrong-route", "write-enabled"])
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
    if control == "valid":
        assert all(result.returncode == 0 for result in results), output
        assert "generated adapter paths passed" in output
        assert "negative controls rejected" in output
    else:
        assert any(result.returncode != 0 for result in results), output
        expected = {
            "syntax": "SyntaxError",
            "missing-sdk": "mock host SDK was not installed",
            "wrong-route": "unexpected mock request path: /wrong/status",
            "write-enabled": "Missing expected rejection",
        }
        assert expected[control] in output
