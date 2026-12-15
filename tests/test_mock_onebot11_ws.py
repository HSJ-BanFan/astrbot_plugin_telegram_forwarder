"""Real loopback protocol tests for the standalone OneBot recorder."""

import asyncio
import importlib.util
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from aiohttp import ClientResponseError, ClientSession, web

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/mock_onebot11_ws.py"


def load_mock():
    spec = importlib.util.spec_from_file_location("mock_onebot11_ws", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", [1, 2])
async def test_self_test_records_early_send_failure(monkeypatch, capsys, fail_at):
    module = load_mock()
    original_host = module.synthetic_host
    attempts = 0

    @contextmanager
    def failing_host():
        with original_host() as sender_class:

            class FailingSender(sender_class):
                async def send(self, *args, **kwargs):
                    nonlocal attempts
                    attempts += 1
                    if attempts == fail_at:
                        return await self.context.send_message("mock", None)
                    return await super().send(*args, **kwargs)

            yield FailingSender

    monkeypatch.setattr(module, "synthetic_host", failing_host)
    results = await module.self_test()
    assert len(results) == 4
    failed = results[fail_at - 1]
    assert failed["ok"] is False
    assert failed["actions"] == []
    assert failed["segments"] == []
    assert failed["error"] == "Self-test must use real WebSocket OneBot transport"
    assert all(
        result["ok"] for index, result in enumerate(results) if index != fail_at - 1
    )
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["ok"] is False
    assert summary["scenarios"] == results


def test_self_test_cli_captures_all_four_scenarios(tmp_path):
    output = tmp_path / "packets.jsonl"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            str(SCRIPT),
            "--self-test",
            "--out",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True
    assert len(summary["scenarios"]) == 4
    assert all(scenario["ok"] for scenario in summary["scenarios"])
    rows = [
        json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()
    ]
    assert {row["scenario"] for row in rows} == {
        scenario["scenario"] for scenario in summary["scenarios"]
    }
    packets = [
        row["request"]
        for row in rows
        if row["scenario"] == "native-merge-off"
        and row["request"]["action"] == "send_group_msg"
    ]
    assert len(packets) == 1
    assert [c["type"] for c in packets[0]["params"]["message"]] == [
        "text",
        "image",
        "image",
    ]
    assert "base64://<69 bytes" in result.stdout
    assert "base64://iVBOR" not in result.stdout


@pytest.mark.asyncio
async def test_forward_ws_token_and_action_responses(tmp_path):
    module = load_mock()
    mock = module.MockOneBot(log_file=tmp_path / "forward.jsonl")
    runner = web.AppRunner(mock.app("synthetic-token"))
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/ws"
        async with ClientSession(trust_env=False) as session:
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                with pytest.raises(ClientResponseError) as error:
                    await session.ws_connect(url, headers=headers)
                assert error.value.status == 401
            async with session.ws_connect(
                url, headers={"Authorization": "Bearer synthetic-token"}
            ) as ws:
                for action in (
                    "get_login_info",
                    "get_group_list",
                    "get_stranger_info",
                    "send_group_msg",
                    "send_group_forward_msg",
                    "send_private_msg",
                    "send_private_forward_msg",
                    "delete_msg",
                ):
                    await ws.send_json({"action": action, "params": {}, "echo": action})
                    response = await ws.receive_json(timeout=3)
                    assert response["status"] == "ok" and response["retcode"] == 0
                    assert response["echo"] == action
                await ws.send_str("not json")
                assert (await ws.receive_json(timeout=3))["retcode"] == 1400
                await ws.send_json({"action": "unknown", "echo": 42})
                assert (await ws.receive_json(timeout=3)) == {
                    "status": "failed",
                    "retcode": 1404,
                    "data": None,
                    "echo": 42,
                }
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_reverse_ws_headers_events_and_echo(tmp_path):
    module = load_mock()
    mock = module.MockOneBot(log_file=tmp_path / "reverse.jsonl")
    received = asyncio.get_running_loop().create_future()

    async def websocket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        lifecycle = await ws.receive_json(timeout=3)
        await ws.send_json(
            {
                "action": "send_group_msg",
                "params": {"group_id": 123456, "message": []},
                "echo": "reverse",
            }
        )
        response = await ws.receive_json(timeout=3)
        heartbeat = await ws.receive_json(timeout=3)
        received.set_result((dict(request.headers), lifecycle, response, heartbeat))
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/ws", websocket)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        await asyncio.wait_for(
            module.run_connector(
                mock,
                f"ws://127.0.0.1:{runner.addresses[0][1]}/ws",
                "synthetic-token",
                0.02,
            ),
            5,
        )
        headers, lifecycle, response, heartbeat = received.result()
        assert headers["X-Self-ID"] == "10001"
        assert headers["X-Client-Role"] == "Universal"
        assert headers["Authorization"] == "Bearer synthetic-token"
        assert (
            lifecycle["meta_event_type"] == "lifecycle"
            and lifecycle["sub_type"] == "connect"
        )
        assert response["echo"] == "reverse" and response["data"]["message_id"] > 0
        assert (
            heartbeat["meta_event_type"] == "heartbeat" and heartbeat["interval"] == 20
        )
        assert heartbeat["status"] == {"online": True, "good": True}
        assert len(mock.records) == 1
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "url",
    [
        "ws://example.com/ws",
        "ws://192.168.1.1/ws",
        "https://127.0.0.1/ws",
        "ws://user:pass@127.0.0.1/ws",
    ],
)
def test_non_loopback_urls_are_rejected(url):
    with pytest.raises(ValueError):
        load_mock().connect_url(url)


def test_listener_rejects_public_bind():
    with pytest.raises(ValueError):
        load_mock().listen_address("0.0.0.0:6199")
