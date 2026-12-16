"""Serve existing WebAdmin routes with synthetic state and no platform clients."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import HTTPError
from urllib.parse import urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[4]
MOCK_TOKEN = "sa04-mock-only-token"
MOCK_AI_KEY = "synthetic-ai-key-never-valid"
MOCK_PASSWORD = "synthetic-proxy-password-never-valid"
SCRIPTS = Path(__file__).resolve().parent
DASHBOARD_COMPLETION = {"check": "served-bridge-adapter", "complete": True}


def external_directory(value: str) -> Path:
    path = Path(value).resolve()
    if path == ROOT or ROOT in path.parents:
        raise ValueError("Use a directory outside the checkout")
    path.mkdir(parents=True, exist_ok=True)
    return path


def redact(value):
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if key.lower()
            in {"token", "password", "api_key", "api_hash", "phone", "string_session", "ai_filter_api_key"}
            else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        for secret in (MOCK_TOKEN, MOCK_AI_KEY, MOCK_PASSWORD):
            value = value.replace(secret, "[REDACTED]")
        value = value.replace(str(ROOT), "<REPO>").replace(ROOT.as_posix(), "<REPO>")
        return re.sub(r"(?:[A-Za-z]:[/\\]|/(?:Users|home)/)[^\s\"'<>]+", "<ABSOLUTE_PATH>", value)
    return value


class NetworkBlocked(PermissionError):
    pass


def is_loopback(host) -> bool:
    try:
        return ipaddress.ip_address(str(host)).is_loopback
    except ValueError:
        return False


class NetworkGuard:
    """Process-lifetime Python guard. Install before any plugin import."""

    def __init__(self, process_policy=None, data_root: Path | None = None):
        self.process_policy = process_policy
        self.data_root = data_root
        self.blocked: list[str] = []
        self.process_context = threading.local()
        self.owned_test_dirs: set[Path] = set()

    def deny(self, operation):
        self.blocked.append(operation)
        raise NetworkBlocked(f"offline guard blocked {operation}")

    def address(self, address):
        if not isinstance(address, tuple) or not is_loopback(address[0]):
            self.deny("non-loopback address")

    def install(self):
        if os.name == "nt":
            # Console support loads the OS DLL, never plugin or account state.
            import colorama

            colorama.just_fix_windows_console()
            # Click binds shell32 console helpers while importing on Windows.
            importlib.import_module("click")
        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex
        original_bind = socket.socket.bind
        original_getaddrinfo = socket.getaddrinfo
        original_popen = subprocess.Popen

        guard = self

        class GuardedPopen(original_popen):
            def __init__(self, args, *positional, **kwargs):
                executable = kwargs.get("executable") or (args[0] if isinstance(args, (list, tuple)) and args else "")
                cwd, env = kwargs.get("cwd"), kwargs.get("env")
                if (
                    positional
                    or kwargs.get("shell")
                    or guard.process_policy is None
                    or not guard.process_policy(executable, args, cwd, env)
                ):
                    guard.deny("subprocess")
                encoded = subprocess.list2cmdline(args) if os.name == "nt" else args
                guard.process_context.approved = (
                    encoded,
                    os.fspath(cwd) if cwd is not None else None,
                    env,
                )
                try:
                    super().__init__(args, **kwargs)
                finally:
                    guard.process_context.approved = None

        subprocess.Popen = GuardedPopen

        def connect(sock, address):
            self.address(address)
            return original_connect(sock, address)

        def connect_ex(sock, address):
            self.address(address)
            return original_connect_ex(sock, address)

        def bind(sock, address):
            self.address(address)
            return original_bind(sock, address)

        def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            if host == "localhost":
                host = "127.0.0.1"
            if not is_loopback(host):
                self.deny("DNS")
            return original_getaddrinfo(host, port, family, type, proto, flags | socket.AI_NUMERICHOST)

        def gethostbyname(host):
            if host == "localhost":
                return "127.0.0.1"
            if is_loopback(host):
                return str(host)
            self.deny("DNS")

        def blocked_udp(*args, **kwargs):
            self.deny("UDP")

        socket.socket.connect = connect
        socket.socket.connect_ex = connect_ex
        socket.socket.bind = bind
        socket.socket.sendto = blocked_udp
        if hasattr(socket.socket, "sendmsg"):
            socket.socket.sendmsg = blocked_udp
        socket.getaddrinfo = getaddrinfo
        socket.gethostbyname = gethostbyname
        socket.gethostbyname_ex = lambda host: (
            gethostbyname(host),
            [],
            [gethostbyname(host)],
        )
        socket.gethostbyaddr = lambda *args: self.deny("reverse DNS")
        socket.getnameinfo = lambda *args: self.deny("reverse DNS")
        sys.addaudithook(self.audit)

    def audit(self, event, args):
        if event in {"socket.connect", "socket.bind"}:
            self.address(args[1])
        elif event in {"socket.getaddrinfo", "socket.gethostbyname"}:
            if not is_loopback(args[0]):
                self.deny("DNS audit")
        elif event in {"socket.sendto", "socket.gethostbyaddr", "socket.getnameinfo"}:
            self.deny("UDP or reverse DNS audit")
        elif event == "subprocess.Popen":
            if getattr(self.process_context, "approved", None) != (
                args[1],
                os.fspath(args[2]) if args[2] is not None else None,
                args[3],
            ):
                self.deny("subprocess")
        elif event.startswith(("os.exec", "os.spawn")) or event in {
            "os.system",
            "os.posix_spawn",
            "ctypes.dlopen",
        }:
            self.deny("native or shell execution")
        elif event == "os.mkdir" and self.data_root is not None:
            path = Path(os.fsdecode(args[0])).resolve()
            if ROOT / ".pytest_tmp" in path.parents and not path.exists():
                self.owned_test_dirs.add(path)
        elif (
            event in {"open", "sqlite3.connect"}
            and self.data_root is not None
            and isinstance(args[0], (str, bytes, os.PathLike))
        ):
            path = Path(os.fsdecode(args[0])).resolve()
            sensitive = ".session" in path.name or path.name in {
                "bot.json",
                "config.json",
                ".env",
            }
            owned_test_path = any(parent == path or parent in path.parents for parent in self.owned_test_dirs)
            if sensitive and self.data_root not in path.parents and not owned_test_path:
                self.deny("credential file outside synthetic data")

    def cleanup_test_dirs(self):
        import shutil

        for path in sorted(self.owned_test_dirs, key=lambda item: len(item.parts), reverse=True):
            if path.exists():
                resolved = path.resolve()
                if resolved != path or ROOT / ".pytest_tmp" not in resolved.parents:
                    raise RuntimeError("Owned test directory changed its target")
                shutil.rmtree(path)

    def negative_controls(self):
        checks = {}

        def expect_blocked(label, action):
            try:
                action()
            except NetworkBlocked:
                checks[label] = True
            else:
                raise AssertionError(f"guard did not block {label}")

        for method in ("connect", "connect_ex"):
            with socket.socket() as sock:
                expect_blocked(
                    method,
                    lambda method=method: getattr(sock, method)(("192.0.2.1", 443)),
                )
        expect_blocked("dns_getaddrinfo", lambda: socket.getaddrinfo("external.invalid", 443))
        expect_blocked("dns_gethostbyname", lambda: socket.gethostbyname("external.invalid"))
        expect_blocked("dns_reverse", lambda: socket.gethostbyaddr("192.0.2.1"))
        expect_blocked("tcp_create_connection", lambda: socket.create_connection(("192.0.2.1", 443), timeout=1))
        expect_blocked("dns_nameinfo", lambda: socket.getnameinfo(("192.0.2.1", 443), 0))
        expect_blocked("ipv6_address", lambda: self.address(("2001:db8::1", 443)))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            expect_blocked("udp_sendto", lambda: sock.sendto(b"synthetic", ("192.0.2.1", 9)))
        expect_blocked(
            "subprocess",
            lambda: subprocess.run([sys.executable, "-c", "raise SystemExit(99)"], check=False),
        )
        expect_blocked("shell", lambda: os.system("offline-negative-control"))
        return checks


def isolated_environment(data_root: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "VIRTUAL_ENV"}
    }
    env.update(
        HOME=str(data_root),
        USERPROFILE=str(data_root),
        TMP=str(data_root),
        TEMP=str(data_root),
        PYTHONNOUSERSITE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHONIOENCODING="utf-8",
    )
    return env


class FakeConfig(dict):
    def save_config(self):
        pass


class FakeClientWrapper:
    def __init__(self, data_root):
        self.plugin_data_dir = str(data_root)
        self.client = None
        self._authorized = False

    def is_connected(self):
        return False

    def is_authorized(self):
        return False

    def _init_client(self):
        raise NetworkBlocked("mock launcher never creates a platform client")

    @staticmethod
    def clear_cache(*args):
        pass

    @staticmethod
    async def disconnect_and_clear_cache(*args):
        pass


def make_mock_server(data_root: Path):
    package = "astrbot_plugin_telegram_forwarder"
    for name, path in ((package, ROOT), (f"{package}.core", ROOT / "core")):
        module = ModuleType(name)
        module.__path__ = [str(path)]
        sys.modules[name] = module
    sys.modules["astrbot"] = ModuleType("astrbot")
    sys.modules["astrbot.api"] = SimpleNamespace(logger=MagicMock())
    sys.modules["telethon"] = ModuleType("telethon")
    sys.modules["telethon.errors"] = SimpleNamespace(
        **{
            name: type(name, (Exception,), {})
            for name in (
                "FloodWaitError",
                "PhoneCodeExpiredError",
                "PhoneCodeInvalidError",
                "SessionPasswordNeededError",
            )
        }
    )
    sys.modules["telethon.sessions"] = SimpleNamespace(StringSession=MagicMock())
    sys.modules[f"{package}.core.client"] = SimpleNamespace(TelegramClientWrapper=FakeClientWrapper)
    for module_name, class_name in (
        ("qq_group_cache", "QQGroupCache"),
        ("tg_channel_cache", "TGChannelCache"),
    ):
        sys.modules[f"{package}.core.{module_name}"] = SimpleNamespace(**{class_name: MagicMock()})

    spec = importlib.util.spec_from_file_location(f"{package}.core.web_admin", ROOT / "core" / "web_admin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    loop = asyncio.new_event_loop()
    sender_spy = []
    plugin = SimpleNamespace(
        config=FakeConfig(
            web_config={
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8180,
                "token": MOCK_TOKEN,
            },
            forward_config={"ai_filter_api_key": MOCK_AI_KEY},
            proxy_config={
                "protocol": "http",
                "host": "127.0.0.1",
                "port": 9,
                "username": "synthetic-proxy-user",
                "password": MOCK_PASSWORD,
            },
            source_channels=[],
        ),
        client_wrapper=FakeClientWrapper(data_root),
        command_handler=SimpleNamespace(_paused=False),
        forwarder=SimpleNamespace(storage=SimpleNamespace(get_all_pending=list), stats={}),
        scheduler=SimpleNamespace(running=False, get_jobs=list),
    )
    try:
        server = module.WebAdminServer(plugin, loop)
    except BaseException:
        loop.close()
        raise
    server._run_on_loop = lambda coro, timeout=45.0: loop.run_until_complete(coro)
    from flask import jsonify, request, send_from_directory, Response

    stop = threading.Event()

    @server.app.before_request
    def restrict_mock_routes():
        allowed = {
            "/",
            "/api/auth/check",
            "/api/config",
            "/api/status",
            "/api/login/status",
            "/__mock__/send",
            "/__mock__/shutdown",
        }
        if request.path.startswith("/assets/") and request.method == "GET":
            return None
        if request.method == "GET" and (
            request.path.startswith("/__mock__/dashboard/")
            or request.path == "/api/plugin/page/bridge-sdk.js"
        ):
            return None
        if request.path not in allowed or (request.path == "/api/config" and request.method != "GET"):
            return jsonify(ok=False, message="Route disabled in mock-only driver"), 403
        return None

    @server.app.get("/__mock__/dashboard/")
    def dashboard_html():
        return send_from_directory(str(ROOT / "pages" / "dashboard"), "index.html")

    @server.app.get("/__mock__/dashboard/assets/<path:filename>")
    def dashboard_asset(filename):
        return send_from_directory(str(ROOT / "pages" / "dashboard" / "assets"), filename)

    @server.app.get("/api/plugin/page/bridge-sdk.js")
    def synthetic_dashboard_bridge():
        # This adapter exercises generated HTML/assets, not AstrBot's host SDK.
        script = r"""
        const mockGet = async path => {
          const response = await fetch(path, {headers: {'X-Admin-Token': __MOCK_TOKEN__}});
          return response.json();
        };
        window.AstrBotPluginPage = {
          ready: async () => {},
          apiGet: async endpoint => {
            if (endpoint === 'page/dashboard') {
              const [status, config] = await Promise.all([mockGet('/api/status'), mockGet('/api/config')]);
              return {ok: true, data: {status: status.data, config: config.data.config, qqGroups: {}, tgChannels: {}}};
            }
            return mockGet('/api/' + endpoint.replace(/^page\//, ''));
          },
          apiPost: async () => ({ok: false, message: 'Writes disabled in mock Dashboard bridge'})
        };
        """.replace("__MOCK_TOKEN__", json.dumps(MOCK_TOKEN))
        return Response(script, mimetype="application/javascript")

    @server.app.post("/__mock__/send")
    def synthetic_send():
        if request.headers.get("X-Admin-Token") != MOCK_TOKEN:
            return jsonify(ok=False), 401
        sender_spy.append({"target": "synthetic-target", "text": "synthetic-message"})
        return jsonify(ok=True, count=len(sender_spy))

    @server.app.post("/__mock__/shutdown")
    def shutdown():
        if request.headers.get("X-Admin-Token") != MOCK_TOKEN:
            return jsonify(ok=False), 401
        stop.set()
        return jsonify(ok=True)

    return server, loop, sender_spy, stop


def prepare_dashboard_checks(data_root: Path, env: dict[str, str]):
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Doctor requires Node on PATH for dynamic Dashboard checks")
    assets = data_root / "dashboard-assets"
    assets.mkdir()
    for name in ("api.js", "store.js", "utils.js"):
        shutil.copyfile(ROOT / "pages" / "dashboard" / "assets" / "js" / name, assets / name)
    (assets / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    if "NODE_OPTIONS" not in env:
        node_guard = data_root / "node-offline.cjs"
        shutil.copyfile(SCRIPTS / "node_offline.cjs", node_guard)
        env["NODE_OPTIONS"] = f'--require="{node_guard.as_posix()}"'
    env.update(
        MOCK_BRIDGE_SCRIPT=str(data_root / "served-bridge.js"),
        MOCK_BRIDGE_RESPONSES=str(data_root / "bridge-responses.json"),
        MOCK_DASHBOARD_API=str(assets / "api.js"),
    )
    return [
        ("served-bridge-syntax", [node, "--check", env["MOCK_BRIDGE_SCRIPT"]]),
        ("served-bridge-adapter", [node, "-e", "await import(process.argv[1])", "--input-type=module", "--experimental-vm-modules", (SCRIPTS / "dashboard_bridge.mjs").as_uri()]),
    ]


def validate_dashboard_result(label, result):
    if result.returncode:
        raise AssertionError(f"{label} failed (exit {result.returncode}): {redact(result.stdout + result.stderr)}")
    if label == "served-bridge-adapter":
        try:
            completion = json.loads(result.stdout.splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            completion = None
        if completion != DASHBOARD_COMPLETION:
            raise AssertionError("served-bridge-adapter did not complete its assertions")


def dashboard_process_negative_controls(commands, env):
    checks = {}
    command = commands[0][1]
    for label, changes in (
        ("executable_override", {"executable": sys.executable}),
        ("wrong_args", {"args": [sys.executable, "-c", "raise SystemExit(99)"]}),
        ("wrong_cwd", {"cwd": ROOT.parent}),
        ("wrong_env", {"env": {**env, "SYNTHETIC_NEGATIVE_CONTROL": "1"}}),
    ):
        options = {"args": command, "cwd": ROOT, "env": env, **changes}
        try:
            subprocess.run(**options, capture_output=True, text=True, timeout=5, check=False)
        except NetworkBlocked:
            checks[label] = True
        else:
            raise AssertionError(f"dashboard process guard did not block {label}")
    return checks


def web_negative_controls(url: str, data_root: Path, commands, env):
    opener = build_opener(ProxyHandler({}))

    def fetch(path, token=None, method="GET"):
        headers = {} if token is None else {"X-Admin-Token": token}
        try:
            with opener.open(Request(url + path, headers=headers, method=method), timeout=5) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read()

    missing, _ = fetch("/api/config")
    wrong, _ = fetch("/api/config", "wrong-synthetic-token")
    code, body = fetch("/api/config", MOCK_TOKEN)
    config = json.loads(body)["data"]["config"]
    assert missing == wrong == 401
    assert code == 200
    assert config["forward_config"]["ai_filter_api_key"] == "[REDACTED]"
    assert config["proxy_config"]["password"] == "[REDACTED]"
    assert MOCK_AI_KEY.encode() not in body and MOCK_PASSWORD.encode() not in body
    static, html = fetch("/")
    dashboard, dashboard_html = fetch("/__mock__/dashboard/")
    dashboard_assets, dashboard_js = fetch("/__mock__/dashboard/assets/app.js")
    bridge, bridge_js = fetch("/api/plugin/page/bridge-sdk.js")
    assert dashboard == dashboard_assets == bridge == 200
    assert b'id="configDirtyIndicator"' in dashboard_html and b'aria-live="polite"' in dashboard_html
    assert b"captureDraftRevisions" in dashboard_js and b"Writes disabled" in bridge_js
    status, status_body = fetch("/api/status", MOCK_TOKEN)
    disabled, _ = fetch("/api/export/session", MOCK_TOKEN)
    sent, _ = fetch("/__mock__/send", MOCK_TOKEN, "POST")
    assert static == status == sent == 200 and html
    assert json.loads(status_body)["data"]["queue"]["total"] == 0
    assert disabled == 403
    login, login_body = fetch("/api/login/status", MOCK_TOKEN)
    assert login == 200
    (data_root / "served-bridge.js").write_bytes(bridge_js)
    (data_root / "bridge-responses.json").write_text(
        json.dumps({
            "/api/status": json.loads(status_body),
            "/api/config": json.loads(body),
            "/api/login/status": json.loads(login_body),
        }),
        encoding="utf-8",
    )
    dashboard_checks = []
    for label, command in commands:
        result = subprocess.run(
            command, cwd=ROOT, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        print(f"{label}: exit {result.returncode}\n{redact(result.stdout + result.stderr)}", flush=True)
        validate_dashboard_result(label, result)
        dashboard_checks.append({
            "check": label, "exit_code": result.returncode,
            "completion_verified": label == "served-bridge-adapter",
        })
    return {
        "missing_token_http": missing,
        "wrong_token_http": wrong,
        "config_http": code,
        "ai_key_redacted": True,
        "proxy_password_redacted": True,
        "static_http": static,
        "dashboard_static_http": dashboard,
        "dashboard_assets_http": dashboard_assets,
        "synthetic_dashboard_bridge_http": bridge,
        "dashboard_checks": dashboard_checks,
        "dashboard_evidence": "Node browser stubs, served mock SDK and unmodified generated API adapter",
        "empty_queue_http": status,
        "session_route_disabled_http": disabled,
        "sender_spy_http": sent,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        required=True,
        help="External parent for a newly owned temporary directory",
    )
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--duration", type=float, default=300, help="Maximum lifetime in seconds")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--out", help="External report parent")
    args = parser.parse_args()
    if sys.prefix == sys.base_prefix:
        parser.error("Use an isolated virtual environment")
    if not 0 <= args.port <= 65535 or not 0 < args.duration <= 3600:
        parser.error("port must be 0..65535 and duration must be 0..3600")
    parent = external_directory(args.data_dir)
    out = external_directory(args.out) if args.out else parent
    report = {"evidence": "synthetic HTTP and Node adapter checks only", "ok": False}
    exit_code = 1
    with tempfile.TemporaryDirectory(prefix="sa04-mock-", dir=parent) as temporary:
        data_root = Path(temporary).resolve()
        env = isolated_environment(data_root)
        commands = prepare_dashboard_checks(data_root, env) if args.self_test else []
        allowed = {tuple(command) for _, command in commands}

        def dashboard_policy(executable, command, cwd, child_env):
            return (
                not isinstance(command, str) and tuple(command) in allowed
                and executable == command[0] and cwd == ROOT and child_env == env
            )

        os.environ.clear()
        os.environ.update(env)
        tempfile.tempdir = str(data_root)
        guard = NetworkGuard(process_policy=dashboard_policy, data_root=data_root)
        guard.install()
        http_server = loop = thread = None
        try:
            report["network_controls"] = guard.negative_controls()
            if args.self_test:
                report["dashboard_process_controls"] = dashboard_process_negative_controls(commands, env)
            server, loop, spy, stop = make_mock_server(data_root)
            http_server = server._make_server(
                "127.0.0.1",
                args.port,
                server.app,
                threaded=False,
                request_handler=server._request_handler_cls,
            )
            port = http_server.server_port
            url = urlunsplit(("http", f"127.0.0.1:{port}", "", "", ""))
            thread = threading.Thread(target=http_server.serve_forever, daemon=True)
            thread.start()
            print(
                json.dumps({"url": url, "mode": "mock-only", "data": "<OWNED_TEMP>"}),
                flush=True,
            )
            report["port"] = port
            if args.self_test:
                report["web_controls"] = web_negative_controls(url, data_root, commands, env)
                assert len(spy) == 1
                report["sender_spy_count"] = len(spy)
            else:
                signal.signal(signal.SIGINT, lambda *unused: stop.set())
                signal.signal(signal.SIGTERM, lambda *unused: stop.set())
                stop.wait(args.duration)
            report["ok"] = True
            exit_code = 0
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - CLI records failures before owned-resource cleanup.
            report["error"] = str(exc)
        finally:
            if http_server is not None:
                if thread is not None:
                    http_server.shutdown()
                    thread.join(timeout=5)
                    report["thread_stopped"] = not thread.is_alive()
                http_server.server_close()
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", report["port"]))
                report["port_released"] = True
            if loop is not None:
                loop.close()
            tempfile.tempdir = None
    report["owned_data_removed"] = not data_root.exists()
    report["blocked_operations"] = guard.blocked
    report["ok"] = report["ok"] and report.get("thread_stopped", False) and report.get("port_released", False)
    report_path = out / f"mock-report-{time.time_ns()}.json"
    report_path.write_text(json.dumps(redact(report), indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(redact(report), ensure_ascii=False), flush=True)
    return exit_code if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
