"""Local OneBot 11 packet recorder; no accounts, sessions or real config are read.

Run --self-test for four QQSender scenarios over real loopback WebSockets.
Run --listen [127.0.0.1:6199] for Forward-WS or --connect ws://127.0.0.1:6199/ws
for Reverse-WS against a local AstrBot. Only the self-test installs host stubs.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import importlib
import ipaddress
import json
import logging
import math
import struct
import sys
import tempfile
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from urllib.parse import urlsplit

from aiohttp import ClientSession, WSMsgType, web


def loopback_host(host: str) -> str:
    if host == "localhost":
        return "127.0.0.1"
    try:
        if ipaddress.ip_address(host).is_loopback:
            return host
    except ValueError:
        pass
    raise ValueError("Only a loopback IP or localhost is allowed")


def listen_address(address: str) -> tuple[str, int]:
    parsed = urlsplit(f"//{address}")
    if not parsed.hostname or parsed.port is None or parsed.path:
        raise ValueError("Expected loopback host:port")
    return loopback_host(parsed.hostname), parsed.port


def connect_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"ws", "wss"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Expected a local ws:// or wss:// URL without credentials")
    loopback_host(parsed.hostname)
    return url


def preview(value: object) -> object:
    """Keep console captures readable without dumping media base64."""
    if isinstance(value, dict):
        return {key: preview(item) for key, item in value.items()}
    if isinstance(value, list):
        return [preview(item) for item in value]
    if isinstance(value, str) and value.startswith("base64://"):
        encoded = value[9:]
        size = len(encoded) * 3 // 4 - (len(encoded) - len(encoded.rstrip("=")))
        return f"base64://<{size} bytes, {len(encoded)} chars>"
    return value


def segment_types(request: dict) -> list[str]:
    params = request.get("params", {})
    segments = params.get("message", params.get("messages", []))
    if isinstance(segments, str):
        return ["string"]
    return [
        str(segment.get("type", "?"))
        for segment in segments
        if isinstance(segment, dict)
    ]


class MockOneBot:
    def __init__(
        self,
        *,
        self_id=10001,
        group_id=123456,
        group_name="MockTestGroup",
        log_file=None,
    ):
        self.self_id = self_id
        self.group_id = group_id
        self.group_name = group_name
        self.log_file = Path(log_file) if log_file else None
        self.records: list[dict] = []
        self.scenario: str | None = None
        self.message_id = 1000

    def respond(self, request: dict) -> dict:
        action = request.get("action", "")
        params = request.get("params", {})
        data: object = None
        retcode = 0
        if not isinstance(action, str) or not isinstance(params, dict):
            retcode = 1400
        elif action == "get_login_info":
            data = {"user_id": self.self_id, "nickname": "MockBot"}
        elif action in {"get_group_list", "get_group_info"}:
            data = {
                "group_id": self.group_id,
                "group_name": self.group_name,
                "member_count": 1,
                "max_member_count": 200,
            }
            if action == "get_group_list":
                data = [data]
        elif action == "get_stranger_info":
            data = {
                "user_id": params.get("user_id", self.self_id),
                "nickname": "MockUser",
                "sex": "unknown",
                "age": 0,
            }
        elif action in {
            "send_group_msg",
            "send_group_forward_msg",
            "send_private_msg",
            "send_private_forward_msg",
            "send_msg",
        }:
            self.message_id += 1
            data = {"message_id": self.message_id}
            if "forward" in action:
                data["forward_id"] = f"mock-forward-{self.message_id}"
        elif action == "get_status":
            data = {"online": True, "good": True}
        elif action == "get_version_info":
            data = {
                "app_name": "MockOneBot",
                "app_version": "1.0",
                "protocol_version": "v11",
            }
        elif action in {"can_send_image", "can_send_record"}:
            data = {"yes": True}
        elif action in {"get_group_member_list", "get_friend_list"}:
            data = []
        elif action != "delete_msg":
            retcode = 1404
        response = {
            "status": "ok" if retcode == 0 else "failed",
            "retcode": retcode,
            "data": data,
            "echo": request.get("echo"),
        }
        record = {
            "time": time.time(),
            "scenario": self.scenario,
            "request": request,
            "response": response,
        }
        self.records.append(record)
        if self.log_file:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            with self.log_file.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(json.dumps(preview(record), ensure_ascii=False))
        return response

    async def serve_socket(self, ws) -> None:
        async for packet in ws:
            if packet.type == WSMsgType.TEXT:
                try:
                    request = json.loads(packet.data)
                    if not isinstance(request, dict):
                        raise TypeError("Action must be an object")
                except (ValueError, TypeError):
                    await ws.send_json(
                        {
                            "status": "failed",
                            "retcode": 1400,
                            "data": None,
                            "echo": None,
                        }
                    )
                    continue
                await ws.send_json(self.respond(request))
            elif packet.type == WSMsgType.ERROR:
                raise RuntimeError(f"WebSocket error: {ws.exception()}")

    def app(self, token: str | None = None) -> web.Application:
        async def websocket(request):
            if (
                token
                and request.headers.get("Authorization") != f"Bearer {token}"
                and request.query.get("access_token") != token
            ):
                raise web.HTTPUnauthorized()
            ws = web.WebSocketResponse(max_msg_size=32 * 1024 * 1024)
            await ws.prepare(request)
            await self.serve_socket(ws)
            return ws

        app = web.Application()
        app.router.add_get("/{path:.*}", websocket)
        return app

    def event(self, meta_event_type: str, **fields) -> dict:
        return {
            "time": int(time.time()),
            "self_id": self.self_id,
            "post_type": "meta_event",
            "meta_event_type": meta_event_type,
            **fields,
        }


async def run_listener(mock: MockOneBot, address: str, token: str | None) -> None:
    host, port = listen_address(address)
    runner = web.AppRunner(mock.app(token))
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
        print(f"Forward-WS listening on {address}; Ctrl+C to stop")
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


async def run_connector(
    mock: MockOneBot, url: str, token: str | None, interval: float
) -> None:
    headers = {"X-Self-ID": str(mock.self_id), "X-Client-Role": "Universal"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with (
        ClientSession(trust_env=False) as session,
        session.ws_connect(
            connect_url(url), headers=headers, max_msg_size=32 * 1024 * 1024
        ) as ws,
    ):
        await ws.send_json(mock.event("lifecycle", sub_type="connect"))
        print("Reverse-WS connected; Ctrl+C to stop")

        async def heartbeat():
            while True:
                await asyncio.sleep(interval)
                await ws.send_json(
                    mock.event(
                        "heartbeat",
                        status={"online": True, "good": True},
                        interval=int(interval * 1000),
                    )
                )

        task = asyncio.create_task(heartbeat())
        try:
            await mock.serve_socket(ws)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@contextmanager
def synthetic_host():
    """Supply only AstrBot/Telethon host types; import the actual sender modules."""
    root = Path(__file__).resolve().parents[1]
    package = "astrbot_plugin_telegram_forwarder"
    prefixes = ("astrbot", "telethon", package)
    saved = {
        name: module
        for name, module in sys.modules.items()
        if any(name == p or name.startswith(p + ".") for p in prefixes)
    }

    def module(name, path=None, **attrs):
        result = ModuleType(name)
        result.__dict__.update(attrs)
        result.__path__ = [str(path)] if path else []
        sys.modules[name] = result
        return result

    class BaseMessageComponent:
        def __init__(self, **fields):
            self.__dict__.update(fields)

        @classmethod
        def fromFileSystem(cls, path):
            return cls(file=str(path), path=str(path))

        def toDict(self):
            return {"type": type(self).__name__.lower(), "data": {"file": self.file}}

    class Plain(BaseMessageComponent):
        def __init__(self, text):
            self.text = text

        def toDict(self):
            return {"type": "text", "data": {"text": self.text}}

    class Image(BaseMessageComponent):
        async def convert_to_base64(self):
            return base64.b64encode(Path(self.file).read_bytes()).decode("ascii")

    class Record(Image):
        pass

    class Video(BaseMessageComponent):
        pass

    class File(BaseMessageComponent):
        pass

    class Node(BaseMessageComponent):
        async def toDict(self):
            from astrbot_plugin_telegram_forwarder.core.senders.qq_onebot import (
                component_to_onebot_dict,
            )

            return {
                "type": "node",
                "data": {
                    "uin": str(self.uin),
                    "name": self.name,
                    "content": [
                        await component_to_onebot_dict(c) for c in self.content
                    ],
                },
            }

    class Nodes(BaseMessageComponent):
        def __init__(self, nodes):
            self.nodes = nodes

        async def toDict(self):
            return {"messages": [await node.toDict() for node in self.nodes]}

    class MessageChain:
        def __init__(self, chain=None):
            self.chain = list(chain or [])

    try:
        for name in saved:
            sys.modules.pop(name, None)
        module("astrbot")
        star = module("astrbot.api.star", Context=object)
        module(
            "astrbot.api",
            AstrBotConfig=dict,
            logger=logging.getLogger("mock-qq"),
            star=star,
        )
        module("astrbot.api.event", MessageChain=MessageChain)
        module(
            "astrbot.api.message_components",
            **{
                c.__name__: c
                for c in (
                    BaseMessageComponent,
                    Plain,
                    Image,
                    Record,
                    Video,
                    File,
                    Node,
                    Nodes,
                )
            },
        )
        module("telethon")
        module("telethon.tl")
        module("telethon.tl.types", Message=SimpleNamespace)
        for suffix, path in (
            ("", root),
            (".core", root / "core"),
            (".core.senders", root / "core/senders"),
            (".common", root / "common"),
        ):
            module(package + suffix, path)
        yield importlib.import_module(package + ".core.senders.qq").QQSender
    finally:
        for name in list(sys.modules):
            if any(name == p or name.startswith(p + ".") for p in prefixes):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


def minimal_png() -> bytes:
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b"")
    )


async def self_test(out: str | None = None) -> list[dict]:
    mock = MockOneBot(log_file=out)
    runner = web.AppRunner(mock.app())
    await runner.setup()
    results = []
    try:
        sock_site = web.TCPSite(runner, "127.0.0.1", 0)
        await sock_site.start()
        port = runner.addresses[0][1]
        async with (
            ClientSession(trust_env=False) as session,
            session.ws_connect(f"ws://127.0.0.1:{port}/ws") as ws,
        ):

            class Bot:
                echo = 0

                async def call_action(self, action, **params):
                    self.echo += 1
                    await ws.send_json(
                        {"action": action, "params": params, "echo": self.echo}
                    )
                    response = await asyncio.wait_for(ws.receive_json(), timeout=5)
                    if (
                        response.get("echo") != self.echo
                        or response.get("retcode") != 0
                    ):
                        raise RuntimeError(f"Unexpected OneBot response: {response}")
                    return response

                async def get_login_info(self):
                    return (await self.call_action("get_login_info"))["data"]

            with (
                synthetic_host() as sender_class,
                tempfile.TemporaryDirectory(prefix="mock-onebot-") as directory,
            ):
                media_dir = Path(directory)
                for name in ("one.png", "two.png"):
                    (media_dir / name).write_bytes(minimal_png())
                (media_dir / "two.mp4").write_bytes(
                    struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0, b"isom")
                )

                class Downloader:
                    client = None
                    plugin_data_dir = media_dir

                    async def download_media(self, msg, **_kwargs):
                        return [str(media_dir / msg.local_name)]

                async def fallback(*_args):
                    raise AssertionError(
                        "Self-test must use real WebSocket OneBot transport"
                    )

                scenarios = [
                    ("native-merge-on", True, 777, "two.png"),
                    ("native-merge-off", False, 777, "two.png"),
                    ("rule-batch", False, None, "two.png"),
                    ("native-mixed-media", False, 777, "two.mp4"),
                ]
                for name, enabled, grouped_id, second_file in scenarios:
                    for filename in ("one.png", "two.png"):
                        (media_dir / filename).write_bytes(minimal_png())
                    (media_dir / "two.mp4").write_bytes(
                        struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0, b"isom")
                    )
                    mock.scenario = name
                    start = len(mock.records)
                    sender = sender_class(
                        SimpleNamespace(send_message=fallback),
                        {
                            "target_qq_session": ["mock:GroupMessage:123456"],
                            "forward_config": {"qq_album_merge": enabled},
                        },
                        Downloader(),
                    )
                    sender.platform_id, sender.bot, sender.node_name = (
                        "mock",
                        Bot(),
                        "MockBot",
                    )
                    messages = [
                        SimpleNamespace(
                            id=1,
                            text="Synthetic album caption",
                            grouped_id=grouped_id,
                            local_name="one.png",
                        ),
                        SimpleNamespace(
                            id=2, text="", grouped_id=grouped_id, local_name=second_file
                        ),
                    ]
                    try:
                        summary = await sender.send([messages], "synthetic")
                        packets = [
                            row["request"]
                            for row in mock.records[start:]
                            if row["request"].get("action", "").startswith("send_")
                        ]
                        actions = [packet["action"] for packet in packets]
                        if name in {"native-merge-on", "rule-batch"}:
                            assert actions == ["send_group_forward_msg"], actions
                            nodes = packets[0]["params"]["messages"]
                            assert len(nodes) == 2 and all(
                                node["type"] == "node" for node in nodes
                            ), nodes
                        elif name == "native-merge-off":
                            assert actions == ["send_group_msg"], actions
                            assert segment_types(packets[0]) == [
                                "text",
                                "image",
                                "image",
                            ], packets
                            images = packets[0]["params"]["message"][1:]
                            assert all(
                                base64.b64decode(image["data"]["file"][9:])
                                == minimal_png()
                                for image in images
                            )
                        else:
                            assert len(actions) >= 2 and set(actions) == {
                                "send_group_msg"
                            }, actions
                            assert [
                                kind
                                for packet in packets
                                for kind in segment_types(packet)
                            ] == ["text", "image", "video"], packets
                        assert summary.acked_batch_indexes == (0,), summary
                        results.append(
                            {
                                "scenario": name,
                                "actions": actions,
                                "segments": [segment_types(p) for p in packets],
                                "ok": True,
                            }
                        )
                    except AssertionError as exc:
                        results.append(
                            {
                                "scenario": name,
                                "actions": actions,
                                "segments": [segment_types(p) for p in packets],
                                "ok": False,
                                "error": str(exc),
                            }
                        )
                    finally:
                        await sender.recall_registry.close()
    finally:
        await runner.cleanup()
    print("Scenario | Action | Segment types | Result")
    for result in results:
        print(
            f"{result['scenario']} | {','.join(result['actions'])} | {result['segments']} | {'PASS' if result['ok'] else 'FAIL'}"
        )
    print(
        json.dumps(
            {
                "self_test": True,
                "ok": len(results) == 4 and all(r["ok"] for r in results),
                "scenarios": results,
            },
            ensure_ascii=False,
        )
    )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--self-test", action="store_true")
    mode.add_argument("--listen", nargs="?", const="127.0.0.1:6199")
    mode.add_argument("--connect")
    parser.add_argument("--out", help="Self-test JSONL capture (appends)")
    parser.add_argument(
        "--log-file",
        help="Full JSONL packets (appends; console media previews are truncated)",
    )
    parser.add_argument("--token")
    parser.add_argument("--self-id", type=int, default=10001)
    parser.add_argument("--group-id", type=int, default=123456)
    parser.add_argument("--group-name", default="MockTestGroup")
    parser.add_argument("--heartbeat-interval", type=float, default=30)
    args = parser.parse_args()
    if args.heartbeat_interval <= 0 or not math.isfinite(args.heartbeat_interval):
        parser.error("Heartbeat interval must be finite and positive")
    try:
        if args.self_test:
            results = asyncio.run(self_test(args.out or args.log_file))
            return 0 if len(results) == 4 and all(r["ok"] for r in results) else 1
        mock = MockOneBot(
            self_id=args.self_id,
            group_id=args.group_id,
            group_name=args.group_name,
            log_file=args.log_file,
        )
        if args.connect:
            asyncio.run(
                run_connector(mock, args.connect, args.token, args.heartbeat_interval)
            )
        else:
            asyncio.run(run_listener(mock, args.listen or "127.0.0.1:6199", args.token))
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
