"""Run bounded offline checks from a complete checkout, with external evidence."""

from __future__ import annotations

import argparse
import compileall
import importlib.metadata
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from types import ModuleType

from launch_mock_web import (
    ROOT,
    NetworkGuard,
    external_directory,
    isolated_environment,
    redact,
)

SCRIPT = Path(__file__).resolve()
LAUNCH = SCRIPT.with_name("launch_mock_web.py")

# Applied to every Node child, including the existing pytest JS subprocesses.
NODE_GUARD = r"""
const deny = () => { throw new Error('offline guard blocked Node network or subprocess'); };
const net = require('node:net');
net.connect = net.createConnection = net.Socket.prototype.connect = deny;
require('node:dgram').Socket.prototype.send = deny;
for (const name of ['node:http', 'node:https', 'node:http2', 'node:tls']) {
  const mod = require(name);
  for (const key of ['request', 'get', 'connect', 'createConnection']) if (key in mod) mod[key] = deny;
}
const dns = require('node:dns');
for (const mod of [dns, dns.promises, dns.Resolver.prototype, dns.promises.Resolver.prototype]) {
  for (const key of Object.getOwnPropertyNames(mod)) {
    if (key.startsWith('resolve') || ['lookup', 'lookupService', 'reverse'].includes(key)) mod[key] = deny;
  }
}
globalThis.fetch = globalThis.WebSocket = deny;
const cp = require('node:child_process');
const spawn = cp.spawn;
cp.spawn = (command, args, options) => {
  const match = args && args.some(arg => /tests[/\\]frontend[/\\]merge_rules\.mjs$/.test(arg));
  const inherited = !options?.env || options.env.NODE_OPTIONS === process.env.NODE_OPTIONS;
  if (command !== process.execPath || !match || !inherited || options?.shell) return deny();
  return spawn(command, args, options);
};
for (const key of ['exec', 'execSync', 'execFile', 'execFileSync', 'spawnSync', 'fork']) cp[key] = deny;
require('node:module').syncBuiltinESMExports();
"""

NODE_NEGATIVE = r"""
const checks = {
  tcp: () => require('node:net').connect(443, '192.0.2.1'),
  dns: () => require('node:dns').lookup('external.invalid', () => {}),
  udp: () => require('node:dgram').createSocket('udp4').send('synthetic', 9, '192.0.2.1'),
  http: () => require('node:http').get(['http', '//192.0.2.1/'].join(':')),
  subprocess: () => require('node:child_process').exec('offline-negative-control')
};
for (const [label, run] of Object.entries(checks)) {
  try { run(); throw new Error('negative control escaped: ' + label); }
  catch (error) { if (!error.message.startsWith('offline guard blocked')) throw error; }
}
console.log(JSON.stringify(Object.fromEntries(Object.keys(checks).map(key => [key, true]))));
"""


def child_policy(executable, args, cwd, env):
    if isinstance(args, str) or len(args) < 2:
        return False
    name = Path(str(executable)).name.lower()
    if name in {"git", "git.exe"}:
        return args[1] in {"write-tree", "archive", "init", "add"} and not any(
            str(arg).startswith("--remote") for arg in args
        )
    if name in {"node", "node.exe"}:
        options = os.environ.get("NODE_OPTIONS")
        return (
            bool(options)
            and (env is None or env.get("NODE_OPTIONS") == options)
            and args[1]
            in {
                "-e",
                "--test",
                "--check",
            }
        )
    return False


def register_package_alias():
    # No package __init__ execution and no filesystem junction required here.
    package = ModuleType("astrbot_plugin_telegram_forwarder")
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package
    sys.path.insert(0, str(ROOT))


def worker(mode: str, data_root: Path):
    tempfile.tempdir = str(data_root)
    guard = NetworkGuard(process_policy=child_policy, data_root=data_root)
    guard.install()
    print(json.dumps({"network_controls": guard.negative_controls()}), flush=True)
    if mode == "compile":
        compiled = [
            compileall.compile_dir(str(ROOT / path), quiet=1)
            for path in (
                "core",
                "common",
                "tests",
                str(SCRIPT.parent.relative_to(ROOT)),
            )
        ]
        success = all(compiled)
        success = compileall.compile_file(str(ROOT / "main.py"), quiet=1) and success
        success = compileall.compile_file(str(ROOT / "relogin.py"), quiet=1) and success
        return 0 if success else 1
    if mode == "frontend":
        sys.argv = ["scripts/build_frontend.py", "--check"]
        runpy.run_path(str(ROOT / "scripts" / "build_frontend.py"), run_name="__main__")
        return 0
    if mode in {"pytest", "targeted"}:
        register_package_alias()
        import pytest

        class NoSkippedTests:
            skipped = 0

            def pytest_runtest_logreport(self, report):
                if report.skipped:
                    self.skipped += 1

        coverage = NoSkippedTests()
        args = (
            ["-q"]
            if mode == "pytest"
            else [
                "tests/test_install_package.py",
                "tests/test_web_frontend_assets.py",
                "tests/test_web_admin.py",
                "-v",
            ]
        )
        try:
            result = pytest.main(
                [*args, "--basetemp", str(data_root / "pytest-temp"), "-o", f"cache_dir={data_root / 'pytest-cache'}"],
                plugins=[coverage],
            )
        finally:
            guard.cleanup_test_dirs()
        print(
            json.dumps({"pytest_exit": int(result), "skipped": coverage.skipped}),
            flush=True,
        )
        return int(result) if result else (1 if coverage.skipped else 0)
    raise ValueError("Unknown worker mode")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--worker",
        choices=("compile", "frontend", "pytest", "targeted"),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()
    out = external_directory(args.out)
    if sys.prefix == sys.base_prefix:
        parser.error("Use an isolated virtual environment")
    if args.worker:
        return worker(args.worker, out)
    with tempfile.TemporaryDirectory(prefix="sa04-verify-", dir=out) as temporary:
        data_root = Path(temporary).resolve()
        run_dir = out / f"run-{time.time_ns()}"
        run_dir.mkdir()
        env = isolated_environment(data_root)
        node_guard = data_root / "node-offline.cjs"
        node_guard.write_text(NODE_GUARD, encoding="utf-8")
        env["NODE_OPTIONS"] = f'--require="{node_guard.as_posix()}"'
        env["MERGE_ASSETS"] = (ROOT / "web" / "assets").as_uri()
        os.environ.clear()
        os.environ.update(env)
        tempfile.tempdir = str(data_root)
        commands = []

        def run(label, command):
            result = subprocess.run(
                command,
                check=False,
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            log_name = f"{len(commands):02d}-{label}.log"
            (run_dir / log_name).write_text(redact(result.stdout + result.stderr), encoding="utf-8")
            commands.append(
                {
                    "check": label,
                    "command": redact(command),
                    "exit_code": result.returncode,
                    "log": log_name,
                }
            )
            print(f"{label}: exit {result.returncode}", flush=True)
            return result

        scheduled = [
            (
                mode,
                [
                    sys.executable,
                    str(SCRIPT),
                    "--offline",
                    "--out",
                    str(data_root / mode),
                    "--worker",
                    mode,
                ],
            )
            for mode in ("compile", "frontend", "pytest", "targeted")
        ]
        node = shutil.which("node")
        git = shutil.which("git")
        if not node or not git:
            parser.error("Doctor requires Node and Git on PATH")
        for path in sorted(
            {
                *ROOT.glob("web/**/*.js"),
                *ROOT.glob("pages/**/*.js"),
                *ROOT.glob("scripts/dashboard_overrides/**/*.js"),
            }
        ):
            if path.name != "gsap.min.js":
                scheduled.append(
                    (
                        "js-" + str(path.relative_to(ROOT)).replace("/", "-").replace("\\", "-"),
                        [node, "--check", str(path)],
                    )
                )
        scheduled.append(
            (
                "merge-rules",
                [node, "--test", str(ROOT / "tests" / "frontend" / "merge_rules.mjs")],
            )
        )
        scheduled.append(("node-network-negative", [node, "-e", NODE_NEGATIVE]))
        scheduled.append(
            (
                "mock-web",
                [
                    sys.executable,
                    str(LAUNCH),
                    "--data-dir",
                    str(data_root / "mock"),
                    "--self-test",
                    "--out",
                    str(run_dir),
                ],
            )
        )
        scheduled.extend(
            (name, [git, "rev-parse", ref]) for name, ref in (("head", "HEAD"), ("origin-main", "origin/main"))
        )
        scheduled.append(
            (
                "archive",
                [
                    git,
                    "archive",
                    "--format=tar",
                    "-o",
                    str(data_root / "install.tar"),
                    "HEAD",
                ],
            )
        )
        allowed = {tuple(command) for _, command in scheduled}

        def controller_policy(executable, command, cwd, child_env):
            return not isinstance(command, str) and tuple(command) in allowed and child_env == env

        guard = NetworkGuard(process_policy=controller_policy, data_root=data_root)
        guard.install()
        report = {
            "evidence": "offline synthetic checks only",
            "ok": False,
            "commands": commands,
        }
        try:
            report["network_controls"] = guard.negative_controls()
            distributions = (
                "pytest",
                "Flask",
                "PySocks",
                "aiohttp",
                "APScheduler",
                "Pillow",
                "zxing-cpp",
                "Telethon",
            )
            report["doctor"] = {name: importlib.metadata.version(name) for name in distributions}
            for label, command in scheduled:
                run(label, command)
            if commands[-1]["exit_code"] == 0:
                with tarfile.open(data_root / "install.tar") as archive:
                    all_paths = [member.name for member in archive.getmembers()]
                    files = [member.name for member in archive.getmembers() if member.isfile()]
                assert all(not path.startswith(".agents") for path in all_paths)
                assert all(len(path) <= 53 for path in files)
                report["archive"] = {
                    "developer_paths_excluded": True,
                    "max_file_path_length": max(map(len, files)),
                    "budget": 53,
                }
            report["ok"] = all(item["exit_code"] == 0 for item in commands)
        except Exception as exc:  # noqa: BLE001 - CLI records failures before owned-resource cleanup.
            report["error"] = str(exc)
        finally:
            tempfile.tempdir = None
    report["owned_data_removed"] = not data_root.exists()
    report["ok"] = report["ok"] and report["owned_data_removed"]
    report["limitations"] = [
        "Engineering documentation is checked separately by scripts/check_docs.py",
        "Independent review pending",
        "No real AstrBot, Telethon account, QQ, AI service, or production UI acceptance",
    ]
    (run_dir / "report.json").write_text(json.dumps(redact(report), indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        json.dumps({"ok": report["ok"], "report": "<EXTERNAL_DIR>/run-*/report.json"}),
        flush=True,
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
