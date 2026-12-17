"""PluginCommands debug 命令测试。"""

import importlib.util
import sys
from functools import lru_cache
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class FloodWaitError(Exception):
    pass


class PhoneCodeExpiredError(Exception):
    pass


class PhoneCodeInvalidError(Exception):
    pass


class SessionPasswordNeededError(Exception):
    pass


class FakeConfig(dict):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.save_config = MagicMock()


class FakeQQSender:
    def __init__(self, config_default: bool = False) -> None:
        self._debug_override: dict[str, bool] = {}
        self.config = {"debug_enabled_default": config_default}

    def _debug_enabled(self) -> bool:
        if self._debug_override:
            return any(self._debug_override.values())
        return bool(self.config.get("debug_enabled_default", False))


@lru_cache(maxsize=1)
def load_commands_module() -> ModuleType:
    root = Path(__file__).resolve().parents[1]
    module_path = root / "core" / "commands.py"
    module_name = "astrbot_plugin_telegram_forwarder.core.commands"

    text_tools = SimpleNamespace(
        is_numeric_channel_id=lambda s: str(s).lstrip("-").isdigit(),
        normalize_telegram_channel_name=lambda s: s,
    )
    stubbed_modules = {
        "telethon": MagicMock(),
        "telethon.errors": SimpleNamespace(
            FloodWaitError=FloodWaitError,
            PhoneCodeExpiredError=PhoneCodeExpiredError,
            PhoneCodeInvalidError=PhoneCodeInvalidError,
            SessionPasswordNeededError=SessionPasswordNeededError,
        ),
        "astrbot": MagicMock(),
        "astrbot.api": SimpleNamespace(AstrBotConfig=dict, logger=MagicMock()),
        "astrbot.api.event": SimpleNamespace(AstrMessageEvent=object),
        "astrbot.api.star": SimpleNamespace(Context=object),
        "astrbot_plugin_telegram_forwarder": MagicMock(__path__=[]),
        "astrbot_plugin_telegram_forwarder.core": MagicMock(__path__=[]),
        "astrbot_plugin_telegram_forwarder.common": MagicMock(__path__=[]),
        "astrbot_plugin_telegram_forwarder.common.text_tools": text_tools,
    }

    with patch.dict(sys.modules, stubbed_modules):
        sys.modules.pop(module_name, None)
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = "astrbot_plugin_telegram_forwarder.core"
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        return mod


async def collect_results(
    commands: Any, event: MagicMock, action: str | None = None
) -> list[str]:
    results = []
    async for result in commands.debug(event, action):
        results.append(result)
    return results


async def collect_clear_queue(
    commands: Any, event: MagicMock, target: str | None = None
) -> list[str]:
    results = []
    async for result in commands.clear_queue(event, target):
        results.append(result)
    return results


def make_event() -> MagicMock:
    event = MagicMock()
    event.plain_result.side_effect = lambda message: message
    return event


def make_commands(
    *, config_default: bool = False, qq_sender: FakeQQSender | None = None
) -> Any:
    commands_module = load_commands_module()
    config = FakeConfig({"debug_enabled_default": config_default})
    forwarder = SimpleNamespace(qq_sender=qq_sender)
    if qq_sender is not None:
        qq_sender.config = config
    return commands_module.PluginCommands(MagicMock(), config, forwarder)


class TestPluginCommandsDebug:
    def test_ai_filter_api_key_is_masked(self):
        commands = make_commands(qq_sender=FakeQQSender())
        secret = "«redacted:sk-…»"

        masked = commands.mask_sensitive(secret, "ai_filter_api_key")

        assert masked == "[REDACTED]"
        assert secret not in masked

    def test_proxy_url_with_invalid_port_is_redacted(self):
        commands = make_commands(qq_sender=FakeQQSender())

        masked = commands.mask_sensitive("http://proxy.example:bad", "proxy")

        assert masked == "[REDACTED]"

    def test_proxy_url_with_unclosed_ipv6_is_redacted(self):
        commands = make_commands(qq_sender=FakeQQSender())

        masked = commands.mask_sensitive("http://[::1", "proxy")

        assert masked == "[REDACTED]"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", [None, "", "  "])
    async def test_debug_without_action_returns_usage(self, action: str | None) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        event = make_event()

        results = await collect_results(commands, event, action)

        assert len(results) == 1
        assert "/tg debug <on|off|status>" in results[0]

    @pytest.mark.asyncio
    async def test_debug_returns_uninitialized_message_when_sender_missing(
        self,
    ) -> None:
        commands = make_commands(qq_sender=None)
        event = make_event()

        results = await collect_results(commands, event, "status")

        assert results == ["QQ 发送器未初始化。"]

    @pytest.mark.asyncio
    async def test_debug_on_sets_runtime_override(self) -> None:
        qq_sender = FakeQQSender()
        commands = make_commands(qq_sender=qq_sender)
        event = make_event()

        results = await collect_results(commands, event, "on")

        assert qq_sender._debug_override == {"__global": True}
        assert "已开启 QQ 发送诊断日志" in results[0]

    @pytest.mark.asyncio
    async def test_debug_normalizes_action_case_and_whitespace(self) -> None:
        qq_sender = FakeQQSender()
        commands = make_commands(qq_sender=qq_sender)
        event = make_event()

        results = await collect_results(commands, event, " ON ")

        assert qq_sender._debug_override == {"__global": True}
        assert "已开启 QQ 发送诊断日志" in results[0]

    @pytest.mark.asyncio
    async def test_debug_off_clears_override_when_config_default_off(self) -> None:
        qq_sender = FakeQQSender()
        qq_sender._debug_override["__global"] = True
        commands = make_commands(config_default=False, qq_sender=qq_sender)
        event = make_event()

        results = await collect_results(commands, event, "off")

        assert qq_sender._debug_override == {}
        assert "回退到配置页默认：关闭" in results[0]

    @pytest.mark.asyncio
    async def test_debug_off_clears_override_when_config_default_on(self) -> None:
        qq_sender = FakeQQSender(config_default=True)
        qq_sender._debug_override["__global"] = True
        commands = make_commands(config_default=True, qq_sender=qq_sender)
        event = make_event()

        results = await collect_results(commands, event, "off")

        assert qq_sender._debug_override == {}
        assert results == ["已清除运行时覆盖，当前配置页默认为开启。"]

    @pytest.mark.asyncio
    async def test_debug_off_without_override_returns_noop_message(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        event = make_event()

        results = await collect_results(commands, event, "off")

        assert results == ["当前没有运行时覆盖，无需清除。"]

    @pytest.mark.asyncio
    async def test_debug_status_reports_runtime_override(self) -> None:
        qq_sender = FakeQQSender()
        qq_sender._debug_override["__global"] = True
        commands = make_commands(config_default=False, qq_sender=qq_sender)
        event = make_event()

        results = await collect_results(commands, event, "status")

        assert results == ["QQ 发送诊断日志：开启（来源：runtime override）"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config_default", "expected"),
        [
            (False, "QQ 发送诊断日志：关闭（来源：config default (关闭)）"),
            (True, "QQ 发送诊断日志：开启（来源：config default (开启)）"),
        ],
    )
    async def test_debug_status_reports_config_default(
        self, config_default: bool, expected: str
    ) -> None:
        commands = make_commands(
            config_default=config_default,
            qq_sender=FakeQQSender(config_default=config_default),
        )
        event = make_event()

        results = await collect_results(commands, event, "status")

        assert results == [expected]

    @pytest.mark.asyncio
    async def test_debug_unknown_action_returns_usage(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        event = make_event()

        results = await collect_results(commands, event, "wat")

        assert len(results) == 1
        assert "/tg debug <on|off|status>" in results[0]

    @pytest.mark.asyncio
    async def test_get_root_reports_debug_enabled_default(self) -> None:
        commands = make_commands(config_default=True, qq_sender=FakeQQSender())
        event = make_event()

        results = []
        async for result in commands.get_config(event, "root"):
            results.append(result)

        assert len(results) == 1
        assert "debug_enabled_default" in results[0]
        assert "True" in results[0]

    @pytest.mark.asyncio
    async def test_get_root_masks_structured_proxy_credentials(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["proxy_config"] = {
            "protocol": "socks5",
            "host": "127.0.0.1",
            "port": 12311,
            "username": "admin",
            "password": "secret-password",
        }
        event = make_event()

        results = []
        async for result in commands.get_config(event, "root"):
            results.append(result)

        assert len(results) == 1
        assert "proxy_config" in results[0]
        assert "secret-password" not in results[0]
        assert "admin" not in results[0]
        assert "socks5://***@127.0.0.1:12311" in results[0]

    @pytest.mark.asyncio
    async def test_set_root_proxy_never_echoes_credentials(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["proxy"] = "socks5://olduser:oldpass@10.0.0.1:1080"
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))
        event = make_event()

        results = []
        async for result in commands.set_config(
            event, "root proxy socks5://newuser:newpass@203.0.113.9:1080"
        ):
            results.append(result)

        joined = "\n".join(results)
        assert commands.config["proxy"] == "socks5://newuser:newpass@203.0.113.9:1080"
        for leaked in ("olduser", "oldpass", "newuser", "newpass"):
            assert leaked not in joined
        assert "socks5://***@10.0.0.1:1080" in joined
        assert "socks5://***@203.0.113.9:1080" in joined

    @pytest.mark.asyncio
    async def test_set_root_api_hash_is_masked(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["api_hash"] = "0123456789abcdef0123456789abcdef"
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))
        event = make_event()
        new_hash = "fedcba9876543210fedcba9876543210"

        results = []
        async for result in commands.set_config(event, f"root api_hash {new_hash}"):
            results.append(result)

        joined = "\n".join(results)
        assert commands.config["api_hash"] == new_hash
        assert new_hash not in joined
        assert "0123456789abcdef0123456789abcdef" not in joined
        assert "已修改根配置 api_hash" in results[0]

    @pytest.mark.asyncio
    async def test_set_root_unset_proxy_shows_placeholder_not_redacted(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config.pop("proxy", None)
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))
        event = make_event()

        results = []
        async for result in commands.set_config(
            event, "root proxy socks5://127.0.0.1:1080"
        ):
            results.append(result)

        assert "旧值：<未设置>" in results[0]

    @pytest.mark.asyncio
    async def test_set_root_non_sensitive_field_is_not_masked(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))
        event = make_event()

        results = []
        async for result in commands.set_config(
            event, "root target_channel alpha,beta"
        ):
            results.append(result)

        assert commands.config["target_channel"] == ["alpha", "beta"]
        assert "alpha, beta" in results[0]

    @pytest.mark.asyncio
    async def test_set_root_debug_enabled_default_updates_config(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))
        event = make_event()

        results = []
        async for result in commands.set_config(
            event, "root debug_enabled_default true"
        ):
            results.append(result)

        assert commands.config["debug_enabled_default"] is True
        commands.config.save_config.assert_called_once_with()
        assert "已修改根配置 debug_enabled_default" in results[0]
        assert "已自动重载插件" in results[1]

    @pytest.mark.asyncio
    async def test_set_root_debug_enabled_default_rejects_unknown_token(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config.pop("debug_enabled_default", None)
        event = make_event()

        results = []
        async for result in commands.set_config(
            event, "root debug_enabled_default maybe"
        ):
            results.append(result)

        assert "❌ 值格式错误" in results[0]
        assert "debug_enabled_default" in results[0]
        assert "maybe" in results[0]
        assert "debug_enabled_default" not in commands.config
        commands.config.save_config.assert_not_called()
        commands.context._star_manager.reload.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_global_ai_key_never_echoes_secret(self) -> None:
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["forward_config"] = {}
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))
        event = make_event()
        secret = "sk-private-content-filter-key"

        results = []
        async for result in commands.set_config(
            event, f"global ai_filter_api_key {secret}"
        ):
            results.append(result)

        assert commands.config["forward_config"]["ai_filter_api_key"] == secret
        assert secret not in "\n".join(results)
        assert "[REDACTED]" in results[0]


class TestPluginCommandsClearQueue:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "token,expected",
        [("false", False), ("true", True), ("关闭", False), ("开启", True)],
    )
    async def test_set_global_album_merge(self, token, expected):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["forward_config"] = {}
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))
        results = [
            result
            async for result in commands.set_config(
                make_event(), f"global qq_album_merge {token}"
            )
        ]
        assert commands.config["forward_config"]["qq_album_merge"] is expected
        commands.config.save_config.assert_called_once()
        assert "qq_album_merge" in results[0]

    @pytest.mark.asyncio
    async def test_global_album_merge_help(self):
        commands = make_commands(qq_sender=FakeQQSender())
        results = [
            result async for result in commands.set_config(make_event(), "global")
        ]
        assert "qq_album_merge" in "\n".join(results)

    @pytest.mark.asyncio
    async def test_clear_queue_reports_channel_config_without_username(self) -> None:
        commands_module = load_commands_module()
        storage = SimpleNamespace(
            persistence={"channels": {}},
            get_all_pending=MagicMock(return_value=[{"channel": "demo"}]),
            get_channel_data=MagicMock(),
            save=MagicMock(),
        )
        forwarder = SimpleNamespace(storage=storage)
        commands = commands_module.PluginCommands(
            MagicMock(), FakeConfig({}), forwarder
        )
        commands._find_channel_cfg = MagicMock(return_value={"display_name": "demo"})
        event = make_event()

        results = await collect_clear_queue(commands, event, "demo")

        assert results == ["❌ 频道 @demo 的配置缺少 channel_username，无法清空队列。"]
        storage.get_channel_data.assert_not_called()


class TestObservabilityCommands:
    @pytest.mark.asyncio
    async def test_show_status_reports_health_circuit_and_retrying_alerts(self):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.forwarder.client_wrapper = SimpleNamespace(
            client=object(),
            is_authorized=lambda: True,
            is_connected=lambda: True,
        )
        commands.forwarder.stats = {
            "forward_attempts": 3,
            "forward_success": 2,
            "forward_failed": 1,
            "last_reset": "2026-01-01 00:00:00",
        }
        commands.forwarder.storage = SimpleNamespace(
            get_all_pending=MagicMock(
                return_value=[
                    {
                        "channel": "demo",
                        "id": 1,
                        "retry_count": 2,
                        "last_error_type": "timeout",
                    },
                    {"channel": "demo", "id": 2, "retry_count": 0},
                ]
            )
        )
        commands.forwarder.get_channel_health_snapshot = lambda: {
            "demo": {"status": "error", "last_error": "fetch exploded"},
            "slowchan": {
                "status": "flood_wait",
                "flood_wait_remaining_sec": 12.0,
                "last_error": "FloodWait (12s)",
            },
            "healthy": {"status": "ok"},
        }
        commands.forwarder.qq_sender.get_target_circuit_snapshot = lambda: {
            "aiocqhttp:GroupMessage:1": {
                "is_open": True,
                "remaining_sec": 45.0,
                "consecutive_failures": 3,
            },
            "aiocqhttp:GroupMessage:2": {
                "is_open": False,
                "remaining_sec": 0.0,
                "consecutive_failures": 1,
            },
        }
        commands.config["source_channels"] = [{"channel_username": "demo"}]

        results = [result async for result in commands.show_status(make_event())]
        output = "\n".join(results)

        assert "重试中 1 条" in output
        assert "• 频道健康告警：" in output
        assert "fetch exploded" in output
        assert "FloodWait 冷却中，剩余 12s" in output
        assert "healthy" not in output
        assert "• QQ 目标熔断：" in output
        assert "aiocqhttp:GroupMessage:1: 剩余 45s" in output
        assert "aiocqhttp:GroupMessage:2" not in output

    @pytest.mark.asyncio
    async def test_show_queue_lists_retrying_items(self):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.forwarder.storage = SimpleNamespace(
            get_all_pending=MagicMock(
                return_value=[
                    {
                        "channel": "demo",
                        "id": 7,
                        "time": 100.0,
                        "retry_count": 2,
                        "last_error_type": "timeout",
                    },
                    {
                        "channel": "demo",
                        "id": 8,
                        "time": 200.0,
                        "retry_count": 0,
                        "last_error_type": "",
                    },
                ]
            )
        )

        results = [result async for result in commands.show_queue(make_event())]
        output = "\n".join(results)

        assert "#7" in output
        assert "重试 2 次" in output
        assert "原因: timeout" in output
        assert "#8" not in output

    @pytest.mark.asyncio
    async def test_reset_circuit_command_resets_all_and_single(self):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.forwarder.qq_sender.reset_target_circuit = MagicMock(
            side_effect=[2, 1, 0]
        )

        all_results = [
            result async for result in commands.reset_circuit(make_event(), "all")
        ]
        single_results = [
            result
            async for result in commands.reset_circuit(
                make_event(), "aiocqhttp:GroupMessage:1"
            )
        ]
        none_results = [
            result async for result in commands.reset_circuit(make_event(), None)
        ]

        reset_calls = commands.forwarder.qq_sender.reset_target_circuit.call_args_list
        assert [item.args for item in reset_calls] == [
            (None,),
            ("aiocqhttp:GroupMessage:1",),
            (None,),
        ]
        assert "清除 2 个" in all_results[0]
        assert "aiocqhttp:GroupMessage:1" in single_results[0]
        assert "清除 1 个" in single_results[0]
        assert "清除 0 个" in none_results[0]

    @pytest.mark.asyncio
    async def test_retry_command_parses_scope_and_rejects_bad_msg_id(self):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.forwarder.retry_pending_items = MagicMock(return_value=3)

        results = [
            result async for result in commands.retry_pending(make_event(), "demo 7")
        ]

        commands.forwarder.retry_pending_items.assert_called_once_with("demo", 7)
        assert "共更新 3 条消息" in results[0]

        all_results = [
            result async for result in commands.retry_pending(make_event(), "")
        ]
        commands.forwarder.retry_pending_items.assert_called_with(None, None)
        assert "全部频道" in all_results[0]

        commands.forwarder.retry_pending_items.reset_mock()
        bad_results = [
            result async for result in commands.retry_pending(make_event(), "demo abc")
        ]
        assert "消息 ID 必须是正整数" in bad_results[0]
        commands.forwarder.retry_pending_items.assert_not_called()

    @pytest.mark.asyncio
    async def test_dryrun_command_formats_summary_and_decisions(self):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.forwarder.dry_run_channel = AsyncMock(
            return_value={
                "channel": "demo",
                "effective_targets": {
                    "qq": ["aiocqhttp:GroupMessage:1"],
                    "telegram": "@tgdest",
                },
                "album_merge": True,
                "visual_filters_note": "已启用视觉相关过滤（AI 内容过滤）",
                "summary": {
                    "total": 2,
                    "would_forward": 1,
                    "would_filter": 1,
                    "monitored_hits": 1,
                },
                "items": [
                    {
                        "id": 1,
                        "type": "文字",
                        "text_preview": "紧急通知",
                        "decision": "forward",
                        "reason": "",
                        "monitored": True,
                    },
                    {
                        "id": 2,
                        "type": "图片",
                        "text_preview": "广告",
                        "decision": "filtered",
                        "reason": "命中文本过滤规则",
                        "monitored": False,
                    },
                ],
            }
        )

        results = [
            result async for result in commands.dry_run(make_event(), "demo 5")
        ]
        output = "\n".join(results)

        commands.forwarder.dry_run_channel.assert_awaited_once_with("demo", limit=5)
        assert "🧪 规则试跑预览：demo" in output
        assert "✅ 转发 #1" in output
        assert "⚡ 监听命中" in output
        assert "🚫 过滤 (命中文本过滤规则)" in output
        assert "已启用视觉相关过滤" in output

        usage = [result async for result in commands.dry_run(make_event(), "")]
        assert "用法：/tg dryrun" in usage[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key,value",
        [
            ("channel_fetch_concurrency", 16),
            ("media_download_concurrency", 8),
            ("qq_target_send_concurrency", 1),
        ],
    )
    async def test_set_global_concurrency_fields(self, key, value):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["forward_config"] = {}
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))

        results = [
            result
            async for result in commands.set_config(
                make_event(), f"global {key} {value}"
            )
        ]

        assert commands.config["forward_config"][key] == value
        assert key in results[0]
        commands.config.save_config.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key,value",
        [
            ("channel_fetch_concurrency", 17),
            ("channel_fetch_concurrency", 0),
            ("media_download_concurrency", 9),
            ("qq_target_send_concurrency", 9),
        ],
    )
    async def test_set_global_concurrency_rejects_out_of_range(self, key, value):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["forward_config"] = {}
        commands.context._star_manager.reload = AsyncMock(return_value=(True, None))

        results = [
            result
            async for result in commands.set_config(
                make_event(), f"global {key} {value}"
            )
        ]

        assert "❌ 值格式错误" in results[0]
        assert key not in commands.config["forward_config"]
        commands.config.save_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_global_and_help_show_concurrency_and_new_commands(self):
        commands = make_commands(qq_sender=FakeQQSender())
        commands.config["forward_config"] = {}

        config_results = [
            result async for result in commands.get_config(make_event(), "global")
        ]
        config_output = "\n".join(config_results)
        help_results = [
            result async for result in commands.show_help(make_event())
        ]
        help_output = "\n".join(help_results)

        for key, default in (
            ("channel_fetch_concurrency", 4),
            ("media_download_concurrency", 3),
            ("qq_target_send_concurrency", 3),
        ):
            assert key in config_output
            assert f": {default}" in config_output
        assert "/tg resetcircuit" in help_output
        assert "/tg retry" in help_output
        assert "/tg dryrun" in help_output
