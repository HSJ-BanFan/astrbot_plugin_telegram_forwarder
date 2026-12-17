"""Forwarder 待发送队列移除行为测试。"""

import asyncio
import importlib.util
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.send_report import SendTerminalReason


class FakeStorage:
    def __init__(self, pending: list[dict]):
        self.pending = list(pending)
        self.channel_data: dict[str, dict] = {}
        self.removed: list[tuple[str, list[int]]] = []
        self.retry_updates: list[tuple[str, list[int], dict]] = []
        self.cleared: list[tuple[str, list[int]]] = []
        self.get_all_pending_calls = 0
        self.cleanup_calls = 0

    def get_all_pending(self) -> list[dict]:
        self.get_all_pending_calls += 1
        return list(self.pending)

    def get_channel_data(self, channel_name: str) -> dict:
        data = self.channel_data.setdefault(channel_name, {"last_post_id": 0})
        data["pending_queue"] = [
            item for item in self.pending if item.get("channel") == channel_name
        ]
        return data

    def add_batch_to_pending_queue(
        self, channel_name: str, messages: list[dict]
    ) -> int:
        for message in messages:
            self.pending.append({"channel": channel_name, **message})
        return len(messages)

    def update_last_id(self, channel_name: str, last_id: int) -> None:
        self.get_channel_data(channel_name)["last_post_id"] = last_id

    def cleanup_expired_pending(self, retention: int) -> frozenset[tuple[str, int]]:
        self.cleanup_calls += 1
        now = time.time()
        removed = frozenset(
            (item["channel"], item["id"])
            for item in self.pending
            if not item.get("is_cold_start", False) and now - item["time"] > retention
        )
        self.pending = [
            item
            for item in self.pending
            if (item["channel"], item["id"]) not in removed
        ]
        return removed

    def remove_ids_from_pending(self, channel_name: str, msg_ids: list[int]) -> None:
        self.removed.append((channel_name, list(msg_ids)))
        self.pending = [
            item
            for item in self.pending
            if not (item["channel"] == channel_name and item["id"] in msg_ids)
        ]

    def mark_pending_retry(
        self, channel_name: str, msg_ids: list[int], **kwargs
    ) -> None:
        self.retry_updates.append((channel_name, list(msg_ids), kwargs))
        for item in self.pending:
            if item["channel"] != channel_name or item["id"] not in msg_ids:
                continue
            retry_count = item.get("retry_count", 0) + 1
            base_delay = kwargs.get("base_delay", 60)
            max_delay = kwargs.get("max_delay", 1800)
            attempted_at = kwargs.get("attempted_at", 0)
            delay = min(base_delay * (2 ** (retry_count - 1)), max_delay)
            item.update(
                {
                    "retry_count": retry_count,
                    "next_retry_at": attempted_at + delay,
                    "last_error_type": kwargs.get("error_type", ""),
                    "last_error_code": "",
                    "last_attempt_at": attempted_at,
                    "last_target_session": kwargs.get("target_session", ""),
                }
            )

    def clear_pending_retry(self, channel_name: str, msg_ids: list[int]) -> None:
        self.cleared.append((channel_name, list(msg_ids)))
        for item in self.pending:
            if item["channel"] != channel_name or item["id"] not in msg_ids:
                continue
            item.update(
                {
                    "retry_count": 0,
                    "next_retry_at": 0,
                    "last_error_type": "",
                    "last_error_code": "",
                    "last_attempt_at": 0,
                    "last_target_session": "",
                    "last_tg_target": "",
                    "completed_qq_targets": [],
                }
            )

    def mark_pending_tg_forwarded(
        self, channel_name: str, msg_ids: list[int], target_channel: str
    ) -> None:
        for item in self.pending:
            if item["channel"] != channel_name or item["id"] not in msg_ids:
                continue
            item["last_tg_target"] = target_channel

    def mark_pending_qq_targets_completed(
        self, channel_name: str, msg_ids: list[int], target_sessions: list[str]
    ) -> None:
        for item in self.pending:
            if item["channel"] != channel_name or item["id"] not in msg_ids:
                continue
            current = item.get("completed_qq_targets", [])
            item["completed_qq_targets"] = list(
                dict.fromkeys([*current, *target_sessions])
            )

    def clear_pending_qq_targets_completed(
        self, channel_name: str, msg_ids: list[int]
    ) -> None:
        for item in self.pending:
            if item["channel"] != channel_name or item["id"] not in msg_ids:
                continue
            item["completed_qq_targets"] = []


class BatchingFakeStorage(FakeStorage):
    def __init__(self, pending: list[dict]):
        super().__init__(pending)
        self.batch_entries = 0
        self.batch_depth = 0
        self.outside_batch_mutations: list[str] = []

    @contextmanager
    def batch_save(self):
        self.batch_entries += 1
        self.batch_depth += 1
        try:
            yield
        finally:
            self.batch_depth -= 1

    def _record_mutation(self, name: str) -> None:
        if self.batch_depth == 0:
            self.outside_batch_mutations.append(name)

    def add_batch_to_pending_queue(self, channel_name: str, messages: list[dict]) -> int:
        self._record_mutation("add_batch")
        return super().add_batch_to_pending_queue(channel_name, messages)

    def update_last_id(self, channel_name: str, last_id: int) -> None:
        self._record_mutation("update_last_id")
        return super().update_last_id(channel_name, last_id)

    def remove_ids_from_pending(self, channel_name: str, msg_ids: list[int]) -> None:
        self._record_mutation("remove_ids")
        return super().remove_ids_from_pending(channel_name, msg_ids)

    def clear_pending_retry(self, channel_name: str, msg_ids: list[int]) -> None:
        self._record_mutation("clear_pending_retry")
        return super().clear_pending_retry(channel_name, msg_ids)


class QQSendSummary(SimpleNamespace):
    pass


def _snapshot_modules(*names: str) -> dict[str, ModuleType | None]:
    return {name: sys.modules.get(name) for name in names}


def _restore_modules(snapshot: dict[str, ModuleType | None]) -> None:
    for name, value in snapshot.items():
        if value is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = value


def _register_module(name: str, **attrs) -> ModuleType:
    module = ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def load_forwarder_module():
    root = Path(__file__).resolve().parents[1]
    module_path = root / "core" / "forwarder.py"
    snapshot = _snapshot_modules(
        "telethon",
        "telethon.tl",
        "telethon.tl.types",
        "astrbot",
        "astrbot.api",
        "astrbot_plugin_telegram_forwarder",
        "astrbot_plugin_telegram_forwarder.common",
        "astrbot_plugin_telegram_forwarder.core",
        "astrbot_plugin_telegram_forwarder.core.senders",
        "astrbot_plugin_telegram_forwarder.core.filters",
        "astrbot_plugin_telegram_forwarder.common.storage",
        "astrbot_plugin_telegram_forwarder.common.text_tools",
        "astrbot_plugin_telegram_forwarder.core.client",
        "astrbot_plugin_telegram_forwarder.core.downloader",
        "astrbot_plugin_telegram_forwarder.core.recall",
        "astrbot_plugin_telegram_forwarder.core.senders.telegram",
        "astrbot_plugin_telegram_forwarder.core.senders.qq",
        "astrbot_plugin_telegram_forwarder.core.send_report",
        "astrbot_plugin_telegram_forwarder.core.filters.content_safety",
        "astrbot_plugin_telegram_forwarder.core.filters.message_filter",
        "astrbot_plugin_telegram_forwarder.core.mergers",
        "astrbot_plugin_telegram_forwarder.core.forwarder",
    )

    try:
        _register_module("telethon")
        _register_module("telethon.tl")
        _register_module("telethon.tl.types", Message=object, PeerUser=object)

        logger = MagicMock()
        star = SimpleNamespace(Context=object)
        _register_module("astrbot")
        _register_module("astrbot.api", logger=logger, AstrBotConfig=dict, star=star)

        _register_module("astrbot_plugin_telegram_forwarder", __path__=[])
        _register_module("astrbot_plugin_telegram_forwarder.common", __path__=[])
        _register_module("astrbot_plugin_telegram_forwarder.core", __path__=[])
        _register_module("astrbot_plugin_telegram_forwarder.core.senders", __path__=[])
        _register_module("astrbot_plugin_telegram_forwarder.core.filters", __path__=[])

        _register_module(
            "astrbot_plugin_telegram_forwarder.common.storage", Storage=object
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.common.text_tools",
            normalize_telegram_channel_name=lambda value: str(value).lstrip("@"),
            to_telethon_entity=lambda value: value,
            is_numeric_channel_id=lambda value: str(value).lstrip("-").isdigit(),
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.client",
            TelegramClientWrapper=object,
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.downloader", MediaDownloader=object
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.recall",
            RecallRegistry=MagicMock(),
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.senders.telegram",
            TelegramSender=object,
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.senders.qq",
            QQSender=object,
            QQSendSummary=QQSendSummary,
        )
        from core.send_report import (
            CaptureReason,
            CheckUpdatesReport,
            PendingMessageKey,
            SendReport,
            SendReportBuilder,
            SendTerminalReason,
        )

        _register_module(
            "astrbot_plugin_telegram_forwarder.core.send_report",
            CaptureReason=CaptureReason,
            CheckUpdatesReport=CheckUpdatesReport,
            PendingMessageKey=PendingMessageKey,
            SendReport=SendReport,
            SendReportBuilder=SendReportBuilder,
            SendTerminalReason=SendTerminalReason,
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.filters.content_safety",
            ContentSafetyFilter=object,
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.filters.message_filter",
            MessageFilter=object,
        )
        _register_module(
            "astrbot_plugin_telegram_forwarder.core.mergers", MessageMerger=object
        )

        spec = importlib.util.spec_from_file_location(
            "astrbot_plugin_telegram_forwarder.core.forwarder",
            module_path,
        )
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        module.__package__ = "astrbot_plugin_telegram_forwarder.core"
        sys.modules[spec.name] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        _restore_modules(snapshot)


def load_real_downloader_module():
    path = Path(__file__).resolve().parents[1] / "core" / "downloader.py"
    spec = importlib.util.spec_from_file_location(
        "test_forwarder_real_downloader", path
    )
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_load_forwarder_module_restores_stubbed_modules(monkeypatch):
    sentinel = object()
    monkeypatch.setitem(sys.modules, "astrbot", sentinel)
    monkeypatch.setitem(sys.modules, "astrbot.api", sentinel)

    load_forwarder_module()

    assert sys.modules["astrbot"] is sentinel
    assert sys.modules["astrbot.api"] is sentinel


def make_forwarder(forwarder_module, storage: FakeStorage, *, strict_ack: bool):
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder._stopping = False
    forwarder._send_dispatch_lock = asyncio.Lock()
    forwarder._global_send_lock = asyncio.Lock()
    forwarder._queue_clear_generation = 0
    forwarder._queue_clear_active = False
    forwarder._active_send_tasks = set()
    forwarder._active_tasks = set()
    forwarder._channel_locks = {}
    forwarder._channel_last_check = {}
    forwarder._channel_flood_wait_until = {}
    forwarder._channel_health = {}
    forwarder._shutdown_complete = asyncio.Event()
    forwarder._track_current_task = lambda: None
    forwarder._is_curfew = lambda: False
    forwarder._ensure_client_ready = AsyncMock(return_value=True)
    forwarder._is_content_safety_matched = AsyncMock(return_value=False)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.storage = storage
    forwarder.downloader = MagicMock()
    forwarder.downloader.contains_qr_code = AsyncMock(return_value=False)
    forwarder.client = MagicMock()
    forwarder.client.get_messages = AsyncMock(
        side_effect=lambda channel, ids: [
            type(
                "Msg",
                (),
                {
                    "id": msg_id,
                    "text": f"m-{msg_id}",
                    "date": msg_id,
                    "photo": None,
                    "video": None,
                    "voice": None,
                    "audio": None,
                    "document": None,
                    "reply_markup": None,
                },
            )()
            for msg_id in ids
        ]
    )
    forwarder.stats = {
        "forward_attempts": 0,
        "forward_success": 0,
        "forward_failed": 0,
    }
    forwarder.config = {
        "forward_config": {
            "batch_size_limit": 2,
            "retention_period": 10**12,
            "send_result_strict_ack": strict_ack,
        },
        "source_channels": [{"channel_username": "demo", "priority": 0}],
    }
    return forwarder


def test_reload_runtime_config_resets_inactive_channels():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder.config = {
        "source_channels": [
            {"channel_username": "@demo"},
            {"channel_username": ""},
            {"channel_username": "other"},
            {},
        ]
    }
    forwarder.storage = MagicMock()
    forwarder.recall_registry = MagicMock()

    with (
        patch.object(forwarder_module, "MessageFilter", MagicMock()) as filter_cls,
        patch.object(forwarder_module, "MessageMerger", MagicMock()) as merger_cls,
    ):
        forwarder.reload_runtime_config()

    filter_cls.assert_called_once_with(forwarder.config)
    merger_cls.assert_called_once_with(forwarder.config)
    forwarder.storage.reset_inactive_channels.assert_called_once_with(["demo", "other"])


def test_reload_runtime_config_reconfigures_existing_recall_registry():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder.config = {
        "forward_config": {
            "auto_recall": {
                "max_pending": 12,
                "on_error": "retry_once",
            }
        },
        "source_channels": [],
    }
    forwarder.storage = MagicMock()
    registry = MagicMock()
    forwarder.recall_registry = registry

    with (
        patch.object(forwarder_module, "MessageFilter", MagicMock()),
        patch.object(forwarder_module, "MessageMerger", MagicMock()),
    ):
        forwarder.reload_runtime_config()

    assert forwarder.recall_registry is registry
    registry.reconfigure_from_config.assert_called_once_with(forwarder.config)


@pytest.mark.asyncio
async def test_content_safety_disabled_skips_media_download():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder.config = {"forward_config": {}}
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock()
    forwarder.content_safety_filter = MagicMock()
    msg = SimpleNamespace(id=1, text="text", photo=object(), reply_markup=None)

    result = await forwarder._is_content_safety_matched(msg)

    assert result is False
    forwarder.client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_content_safety_downloads_photo_once_and_filters_match():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {
        "ai_filter_enabled": True,
        "qr_filter_enabled": True,
        "content_filter_max_image_mb": 5,
    }
    forwarder.config = {"forward_config": config}
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock(return_value=b"image-bytes")
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "二维码未命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": True, "msg": "检测到风险二维码"}
    )
    msg = SimpleNamespace(id=2, text="caption", photo=object(), reply_markup=None)

    result = await forwarder._is_content_safety_matched(msg)

    assert result is True
    forwarder.client.download_media.assert_awaited_once_with(msg, file=bytes)
    forwarder.content_safety_filter.check_ai.assert_awaited_once_with(
        "caption", b"image-bytes", config
    )


@pytest.mark.asyncio
async def test_content_safety_large_photo_falls_back_to_text_only_ai():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {
        "ai_filter_enabled": True,
        "qr_filter_enabled": True,
        "content_filter_max_image_mb": 1,
    }
    forwarder.config = {"forward_config": config}
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock(return_value=b"x" * (1024 * 1024 + 1))
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "二维码未命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": False, "msg": "放行"}
    )
    msg = SimpleNamespace(id=3, text="caption", photo=object(), reply_markup=None)

    result = await forwarder._is_content_safety_matched(msg)

    assert result is False
    forwarder.content_safety_filter.check_ai.assert_awaited_once_with(
        "caption", None, config
    )


@pytest.mark.asyncio
async def test_content_safety_analyzes_image_document():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {"qr_filter_enabled": True, "content_filter_max_image_mb": 5}
    forwarder.config = {"forward_config": config}
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock(return_value=b"png")
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "二维码未命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": False, "msg": "放行"}
    )
    msg = SimpleNamespace(
        id=4,
        text="",
        photo=None,
        document=object(),
        file=SimpleNamespace(mime_type="image/png"),
        reply_markup=None,
    )

    result = await forwarder._is_content_safety_matched(msg)

    assert result is False
    forwarder.client.download_media.assert_awaited_once_with(msg, file=bytes)
    forwarder.content_safety_filter.check_ai.assert_awaited_once_with(
        "", b"png", config
    )


@pytest.mark.asyncio
async def test_content_safety_invalid_image_limit_falls_back_to_default():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {"ai_filter_enabled": True, "content_filter_max_image_mb": "bad"}
    forwarder.config = {"forward_config": config}
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock(return_value=b"jpeg")
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "二维码未命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": False, "msg": "放行"}
    )
    msg = SimpleNamespace(id=5, text="", photo=object(), reply_markup=None)

    result = await forwarder._is_content_safety_matched(msg)

    assert result is False
    forwarder.content_safety_filter.check_ai.assert_awaited_once_with(
        "", b"jpeg", config
    )


@pytest.mark.asyncio
async def test_content_safety_skips_download_when_declared_image_is_too_large():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {
        "ai_filter_enabled": True,
        "qr_filter_enabled": True,
        "content_filter_max_image_mb": 1,
    }
    forwarder.config = {"forward_config": config}
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock()
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "二维码未命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": False, "msg": "文字放行"}
    )
    msg = SimpleNamespace(
        id=6,
        text="caption",
        photo=None,
        document=object(),
        file=SimpleNamespace(mime_type="image/png", size=2 * 1024 * 1024),
        reply_markup=None,
    )

    result = await forwarder._is_content_safety_matched(msg)

    assert result is False
    forwarder.client.download_media.assert_not_awaited()
    forwarder.content_safety_filter.check_ai.assert_awaited_once_with(
        "caption", None, config
    )


@pytest.mark.asyncio
async def test_content_safety_budget_keeps_local_qr_filter_active():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {
        "ai_filter_enabled": True,
        "qr_filter_enabled": True,
        "content_filter_max_image_mb": 5,
    }
    forwarder.config = {"forward_config": config}
    forwarder._content_safety_calls_remaining = 0
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock(return_value=b"image")
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "二维码未命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": True, "msg": "二维码命中"}
    )
    msg = SimpleNamespace(id=7, text="", photo=object(), reply_markup=None)

    result = await forwarder._is_content_safety_matched(msg)

    assert result is True
    _, _, passed_config = forwarder.content_safety_filter.check_ai.await_args.args
    assert passed_config["ai_filter_enabled"] is False
    assert passed_config["qr_filter_enabled"] is True


@pytest.mark.asyncio
async def test_content_safety_qr_match_does_not_consume_ai_budget():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {
        "ai_filter_enabled": True,
        "qr_filter_enabled": True,
        "content_filter_max_image_mb": 5,
    }
    forwarder.config = {"forward_config": config}
    forwarder._content_safety_calls_remaining = 1
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock(return_value=b"image")
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": True,
        "msg": "二维码命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": False, "msg": "AI 放行"}
    )
    msg = SimpleNamespace(id=8, text="", photo=object(), reply_markup=None)

    result = await forwarder._is_content_safety_matched(msg)

    assert result is True
    assert forwarder._content_safety_calls_remaining == 1
    forwarder.content_safety_filter.check_ai.assert_not_awaited()


@pytest.mark.asyncio
async def test_content_safety_qr_pass_consumes_ai_budget_before_ai_check():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    config = {
        "ai_filter_enabled": True,
        "qr_filter_enabled": True,
        "content_filter_max_image_mb": 5,
    }
    forwarder.config = {"forward_config": config}
    forwarder._content_safety_calls_remaining = 1
    forwarder.client = MagicMock()
    forwarder.client.download_media = AsyncMock(return_value=b"image")
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "二维码未命中风险规则",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": False, "msg": "AI 放行"}
    )
    msg = SimpleNamespace(id=9, text="", photo=object(), reply_markup=None)

    result = await forwarder._is_content_safety_matched(msg)

    assert result is False
    assert forwarder._content_safety_calls_remaining == 0
    forwarder.content_safety_filter.check_ai.assert_awaited_once()


def test_ai_budget_initialized_once_per_send_cycle_not_inside_retry_loop():
    """AI 调用预算应在 send 外层循环前初始化一次，避免每轮 try 重置。"""
    source = (Path(__file__).resolve().parents[1] / "core" / "forwarder.py").read_text(
        encoding="utf-8"
    )
    # Isolate the send_pending_messages body roughly around budget usage.
    marker = "self._content_safety_calls_remaining = self._positive_int("
    assert source.count(marker) == 1
    # Budget assignment must appear before the outer while that drives retries.
    assign_pos = source.index(marker)
    while_pos = source.index(
        "while logical_sent_count < batch_limit and pending_idx < len(valid_pending):"
    )
    assert assign_pos < while_pos


def test_normalize_target_list_strips_skips_none_and_dedupes():
    forwarder_module = load_forwarder_module()

    assert forwarder_module.Forwarder._normalize_target_list(
        ["  g1  ", None, "", "   ", "g1", 123, ("tuple",)]
    ) == ["g1", "123", "('tuple',)"]
    assert forwarder_module.Forwarder._normalize_target_list(("g2", " g3 ")) == [
        "g2",
        "g3",
    ]
    assert forwarder_module.Forwarder._normalize_target_list("g1,g2") == []


@pytest.mark.parametrize(
    ("channel_setting", "expected"),
    [
        ("继承全局", True),
        ("开启", True),
        ("关闭", False),
    ],
)
def test_effective_config_resolves_qr_filter_channel_override(
    channel_setting, expected
):
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder.config = {
        "target_qq_session": [],
        "forward_config": {"filter_qr_code_images": True},
        "source_channels": [
            {
                "channel_username": "demo",
                "filter_qr_code_images": channel_setting,
            }
        ],
    }

    effective = forwarder._get_effective_config("demo")

    assert effective["filter_qr_code_images"] is expected


@pytest.mark.asyncio
async def test_send_distribution_stops_after_pause_request():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {"channel": "demo-a", "id": 1, "time": 1},
            {"channel": "demo-b", "id": 2, "time": 2},
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_display_name = AsyncMock(side_effect=lambda channel: channel)
    forwarder.config["source_channels"] = [
        {"channel_username": "demo-a", "priority": 0},
        {"channel_username": "demo-b", "priority": 0},
    ]
    send_calls = []

    async def send_once(**kwargs):
        send_calls.append(kwargs["src_channel"])
        forwarder._stopping = True
        return QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
            target_sessions=("test:GroupMessage:1",),
            target_sessions_by_batch={},
            completed_target_sessions={},
        )

    forwarder.qq_sender = SimpleNamespace(send=AsyncMock(side_effect=send_once))

    summary = await forwarder._send_sorted_messages_in_batches(
        [
            ([SimpleNamespace(id=1)], "demo-a"),
            ([SimpleNamespace(id=2)], "demo-b"),
        ]
    )

    assert send_calls == ["demo-a"]
    assert summary.acked_batch_indexes == (0,)


@pytest.mark.asyncio
async def test_check_updates_force_bypasses_channel_interval():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._channel_locks = {}
    forwarder._channel_last_check = {
        "demo": forwarder_module.datetime.now().timestamp()
    }
    forwarder._get_effective_config = lambda channel: {
        "check_interval": 3600,
        "msg_limit": 1,
    }
    forwarder.message_merger = SimpleNamespace(
        find_defer_from_index=MagicMock(return_value=None),
        merge_messages=MagicMock(side_effect=lambda pairs: pairs),
    )
    forwarder._fetch_channel_messages = AsyncMock(
        return_value=[
            SimpleNamespace(
                id=901,
                text="forced",
                date=forwarder_module.datetime.now(),
                grouped_id=None,
                reply_markup=None,
            )
        ]
    )
    forwarder._prepare_album_boundaries = AsyncMock(
        side_effect=lambda channel, msgs, limit: msgs
    )
    forwarder._is_monitor_matched = MagicMock(return_value=False)

    await forwarder.check_updates()
    forwarder._fetch_channel_messages.assert_not_awaited()

    await forwarder.check_updates(force=True)

    forwarder._fetch_channel_messages.assert_awaited_once()
    assert storage.pending[0]["id"] == 901
    assert storage.get_channel_data("demo")["last_post_id"] == 901


def test_extract_flood_wait_seconds_handles_missing_and_zero_values():
    forwarder_module = load_forwarder_module()

    class FloodWaitError(Exception):
        def __init__(self, seconds=None):
            if seconds is not None:
                self.seconds = seconds

    assert forwarder_module._extract_flood_wait_seconds(FloodWaitError()) == 1
    assert forwarder_module._extract_flood_wait_seconds(FloodWaitError(0)) == 1
    assert forwarder_module._extract_flood_wait_seconds(FloodWaitError(7)) == 7
    assert forwarder_module._extract_flood_wait_seconds(RuntimeError("x")) is None


@pytest.mark.asyncio
async def test_check_updates_respects_channel_fetch_concurrency():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["source_channels"] = [
        {"channel_username": f"chan-{index}", "priority": 0}
        for index in range(1, 5)
    ]
    forwarder.config["forward_config"]["channel_fetch_concurrency"] = 2
    forwarder._get_effective_config = lambda channel: {
        "check_interval": 0,
        "msg_limit": 1,
    }
    release = asyncio.Event()
    two_started = asyncio.Event()
    started: list[str] = []
    active = 0
    max_active = 0

    async def fetch_channel_messages(channel_name, start_date, msg_limit):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        started.append(channel_name)
        if active >= 2:
            two_started.set()
        await release.wait()
        active -= 1
        return []

    forwarder._fetch_channel_messages = fetch_channel_messages
    forwarder._prepare_album_boundaries = AsyncMock(
        side_effect=lambda channel, msgs, limit: msgs
    )
    forwarder._is_monitor_matched = MagicMock(return_value=False)
    task = asyncio.create_task(forwarder.check_updates(force=True))
    try:
        await asyncio.wait_for(two_started.wait(), timeout=1)
        await asyncio.sleep(0.01)
        assert max_active == 2
        assert sorted(started) == ["chan-1", "chan-2"]
        release.set()
        report = await asyncio.wait_for(task, timeout=1)
    finally:
        release.set()

    assert max_active == 2
    assert report.added_count == 0


@pytest.mark.asyncio
async def test_flood_wait_cooldown_skips_force_and_snapshot_reports_health():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    storage.channel_data["demo"] = {"last_post_id": 100}
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["source_channels"] = [
        {"channel_username": "demo", "priority": 0}
    ]
    forwarder._get_effective_config = lambda channel: {
        "enable_deduplication": False,
        "check_interval": 0,
        "msg_limit": 1,
    }
    state = {"mode": "flood"}

    class FloodWaitError(Exception):
        def __init__(self, seconds):
            self.seconds = seconds

    class MessageIterator:
        def __aiter__(self):
            return self

        async def __anext__(self):
            if state["mode"] == "flood":
                raise FloodWaitError(30)
            if state["mode"] == "error":
                raise RuntimeError("channel unavailable")
            raise StopAsyncIteration

    forwarder.client = SimpleNamespace(
        get_input_entity=AsyncMock(return_value=SimpleNamespace()),
        iter_messages=lambda **_kwargs: MessageIterator(),
    )

    started_at = time.time()
    assert await forwarder._fetch_channel_messages("demo", None, 10) == []
    wait_until = forwarder._channel_flood_wait_until["demo"]
    assert started_at + 29 <= wait_until <= time.time() + 31

    snapshot = forwarder.get_channel_health_snapshot()
    assert snapshot["demo"]["status"] == "flood_wait"
    assert snapshot["demo"]["last_error"] == "FloodWait (30s)"
    assert snapshot["demo"]["flood_wait_until"] == wait_until
    assert 28 <= snapshot["demo"]["flood_wait_remaining_sec"] <= 31

    real_fetch = forwarder._fetch_channel_messages
    forwarder._fetch_channel_messages = AsyncMock(side_effect=real_fetch)
    forwarder_module.logger.warning.reset_mock()
    await forwarder.check_updates(force=True)
    forwarder._fetch_channel_messages.assert_not_awaited()
    assert any(
        "FloodWait" in str(call.args[0]) and "跳过本轮拉取" in str(call.args[0])
        for call in forwarder_module.logger.warning.call_args_list
    )

    forwarder._channel_flood_wait_until["demo"] = time.time() - 1
    state["mode"] = "ok"
    await forwarder.check_updates(force=True)
    forwarder._fetch_channel_messages.assert_awaited_once()
    assert "demo" not in forwarder._channel_flood_wait_until
    ok_snapshot = forwarder.get_channel_health_snapshot()
    assert ok_snapshot["demo"]["status"] == "ok"
    assert ok_snapshot["demo"]["last_error"] == ""
    assert ok_snapshot["demo"]["last_success_at"] is not None
    assert ok_snapshot["demo"]["flood_wait_remaining_sec"] == 0
    last_success_at = ok_snapshot["demo"]["last_success_at"]

    state["mode"] = "error"
    assert await real_fetch("demo", None, 10) == []
    error_snapshot = forwarder.get_channel_health_snapshot()
    assert error_snapshot["demo"]["status"] == "error"
    assert error_snapshot["demo"]["last_error"] == "channel unavailable"
    assert error_snapshot["demo"]["last_success_at"] == last_success_at
    assert error_snapshot["demo"]["flood_wait_remaining_sec"] == 0

    forwarder._channel_health["idle_chan"] = {
        "status": "flood_wait",
        "last_checked_at": 1.0,
        "last_success_at": None,
        "last_error": "FloodWait (5s)",
        "flood_wait_until": 10.0,
    }
    forwarder._channel_flood_wait_until["idle_chan"] = 10.0
    forwarder._channel_health["was_ok"] = {
        "status": "flood_wait",
        "last_checked_at": 1.0,
        "last_success_at": 5.0,
        "last_error": "FloodWait (5s)",
        "flood_wait_until": 10.0,
    }
    expired_snapshot = forwarder.get_channel_health_snapshot(now=20.0)
    assert expired_snapshot["idle_chan"]["status"] == "idle"
    assert expired_snapshot["idle_chan"]["flood_wait_until"] == 0.0
    assert expired_snapshot["idle_chan"]["flood_wait_remaining_sec"] == 0.0
    assert expired_snapshot["was_ok"]["status"] == "ok"
    assert forwarder._channel_health["idle_chan"]["status"] == "flood_wait"


@pytest.mark.asyncio
async def test_send_pending_qq_budget_does_not_throttle_batch_extraction():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 1001,
                "time": 4,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 1002,
                "time": 3,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 1003,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 1004,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"].update(
        {
            "batch_size_limit": 4,
            "qq_send_logical_unit_budget": 2,
        }
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0, 1, 2, 3),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    forwarder._send_sorted_messages_in_batches.assert_awaited_once()
    sent_batches = forwarder._send_sorted_messages_in_batches.await_args.args[0]
    assert len(sent_batches) == 4
    assert [msgs[0].id for msgs, _ in sent_batches] == [1001, 1002, 1003, 1004]


@pytest.mark.asyncio
async def test_send_pending_keeps_album_grouping_without_budget_throttling_extraction():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 1102,
                "time": 5,
                "grouped_id": 77,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 1101,
                "time": 4,
                "grouped_id": 77,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 1103,
                "time": 3,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"].update(
        {
            "batch_size_limit": 3,
            "qq_send_logical_unit_budget": 1,
        }
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0, 1),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    sent_batches = forwarder._send_sorted_messages_in_batches.await_args.args[0]
    assert len(sent_batches) == 2
    first_msgs, first_channel = sent_batches[0]
    second_msgs, second_channel = sent_batches[1]
    assert first_channel == "demo"
    assert second_channel == "demo"
    assert [msg.id for msg in first_msgs] == [1101, 1102]
    assert [msg.id for msg in second_msgs] == [1103]


@pytest.mark.asyncio
async def test_send_pending_removes_only_acked_batches_in_strict_mode():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 101,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 102,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(1,),
            deferred_batch_indexes=(),
            error_types={1: "timeout"},
        )
    )

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [101])]
    assert [item["id"] for item in storage.pending] == [102]


@pytest.mark.asyncio
async def test_send_pending_marks_deferred_batches_for_retry_when_strict_ack_enabled():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 111,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 112,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"].update(
        {
            "pending_retry_base_delay_sec": 30,
            "pending_retry_max_delay_sec": 300,
        }
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(1,),
            error_types={1: "circuit_open"},
        )
    )

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [111])]
    assert [item["id"] for item in storage.pending] == [112]
    assert len(storage.retry_updates) == 1
    channel, ids, retry_kwargs = storage.retry_updates[0]
    assert channel == "demo"
    assert ids == [112]
    assert retry_kwargs["error_type"] == "circuit_open"
    assert retry_kwargs["target_session"] == "test:GroupMessage:1"
    assert storage.pending[0]["next_retry_at"] == retry_kwargs["attempted_at"] + 30


@pytest.mark.asyncio
async def test_send_pending_keeps_legacy_remove_behavior_when_strict_ack_disabled():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 201,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 202,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=False)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(1,),
            deferred_batch_indexes=(),
            error_types={1: "timeout"},
        )
    )

    report = await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [201, 202])]
    assert storage.pending == []
    assert report.acknowledged == frozenset({("demo", 201)})
    assert report.removed_without_ack == frozenset({("demo", 202)})


@pytest.mark.asyncio
async def test_send_pending_preserves_deferred_qq_batches_when_strict_ack_disabled():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 211,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 212,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=False)
    forwarder.config["forward_config"].update(
        {
            "batch_size_limit": 2,
            "qq_send_logical_unit_budget": 1,
        }
    )
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [211])]
    assert [item["id"] for item in storage.pending] == [212]


@pytest.mark.asyncio
async def test_send_pending_does_not_remove_anything_when_sender_raises():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 301,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        side_effect=RuntimeError("sender exploded")
    )

    await forwarder.send_pending_messages()

    assert storage.removed == []
    assert [item["id"] for item in storage.pending] == [301]


@pytest.mark.asyncio
async def test_send_pending_keeps_legacy_remove_behavior_when_sender_raises_and_strict_ack_disabled():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 302,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 303,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=False)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        side_effect=RuntimeError("sender exploded")
    )

    report = await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [302, 303])]
    assert storage.pending == []
    assert report.acknowledged == frozenset()
    assert report.removed_without_ack == frozenset(
        {("demo", 302), ("demo", 303)}
    )


@pytest.mark.asyncio
async def test_send_pending_does_not_report_legacy_no_target_removal_as_ack():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 304,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=False)
    effective_config = forwarder._get_effective_config("demo")
    effective_config["effective_target_qq_sessions"] = []
    forwarder._get_effective_config = lambda channel: effective_config
    forwarder.config["target_channel"] = ""
    forwarder.client.get_messages = AsyncMock(
        return_value=[
            SimpleNamespace(
                id=304,
                text="keep",
                date=304,
                photo=None,
                video=None,
                voice=None,
                audio=None,
                document=None,
                reply_markup=None,
            )
        ]
    )

    report = await forwarder.send_pending_messages()

    assert storage.pending == []
    assert report.attempted == frozenset()
    assert report.acknowledged == frozenset()
    assert report.removed_without_ack == frozenset({("demo", 304)})


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_propagates_sender_summary_indexes():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(1,),
            deferred_batch_indexes=(),
            error_types={1: "timeout"},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")

    summary = await forwarder._send_sorted_messages_in_batches(
        [
            ([type("Msg", (), {"id": 401})()], "demo"),
            ([type("Msg", (), {"id": 402})()], "demo"),
        ]
    )

    assert summary.acked_batch_indexes == (0,)
    assert summary.failed_batch_indexes == (1,)
    assert summary.deferred_batch_indexes == ()
    assert summary.error_types == {1: "timeout"}


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_keeps_empty_ack_when_no_qq_send_occurs():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.qq_sender = MagicMock()
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": [],
        "has_exclusive_qq_sessions": False,
    }

    summary = await forwarder._send_sorted_messages_in_batches(
        [
            ([type("Msg", (), {"id": 501})()], "demo"),
            ([type("Msg", (), {"id": 502})()], "demo"),
        ]
    )

    assert summary.acked_batch_indexes == ()
    assert set(summary.failed_batch_indexes) == {0, 1}
    assert summary.deferred_batch_indexes == ()
    assert summary.error_types == {}


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_applies_qq_budget_without_blocking_tg():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["qq_send_logical_unit_budget"] = 1
    forwarder.config["target_channel"] = "tg-target"
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder.tg_sender.send = AsyncMock(return_value=None)
    forwarder._get_display_name = AsyncMock(side_effect=lambda channel: channel)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"]
        if channel in {"qq-a", "qq-b"}
        else [],
        "has_exclusive_qq_sessions": False,
    }

    summary = await forwarder._send_sorted_messages_in_batches(
        [
            ([type("Msg", (), {"id": 551})()], "qq-a"),
            ([type("Msg", (), {"id": 552})()], "tg-only"),
            ([type("Msg", (), {"id": 553})()], "qq-b"),
        ]
    )

    forwarder.qq_sender.send.assert_awaited_once()
    sent_to_qq = forwarder.qq_sender.send.await_args.kwargs["batches"]
    assert len(sent_to_qq) == 1
    assert [msg.id for msg in sent_to_qq[0]] == [551]

    # TG 转发不受 QQ budget 影响，仍会处理同轮中的非 QQ 批次（以及其余批次的 TG 侧）。
    assert forwarder.tg_sender.send.await_count == 3
    assert summary.acked_batch_indexes == (0,)
    assert summary.failed_batch_indexes == ()
    assert summary.deferred_batch_indexes == (2,)
    assert summary.error_types == {}


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_skips_completed_qq_batch_without_budget():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 571,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "completed_qq_targets": ["target-a", "target-b"],
            },
            {
                "channel": "demo",
                "id": 572,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "completed_qq_targets": [],
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["qq_send_logical_unit_budget"] = 1
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["target-a", "target-b"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
            target_sessions=("target-a", "target-b"),
            target_sessions_by_batch={0: ("target-a", "target-b")},
            completed_target_sessions={0: ("target-a", "target-b")},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")

    summary = await forwarder._send_sorted_messages_in_batches(
        [
            ([type("Msg", (), {"id": 571})()], "demo"),
            ([type("Msg", (), {"id": 572})()], "demo"),
        ]
    )

    forwarder.qq_sender.send.assert_awaited_once()
    sent_batches = forwarder.qq_sender.send.await_args.kwargs["batches"]
    assert [[msg.id for msg in batch] for batch in sent_batches] == [[572]]
    assert (
        forwarder.qq_sender.send.await_args.kwargs["completed_target_sessions_by_batch"]
        is None
    )
    assert set(summary.acked_batch_indexes) == {0, 1}
    assert summary.failed_batch_indexes == ()
    assert summary.deferred_batch_indexes == ()
    assert summary.completed_target_sessions[0] == ("target-a", "target-b")


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_indexes_pending_once_for_completed_targets():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 581,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "completed_qq_targets": ["target-a", "target-b"],
            },
            {
                "channel": "demo",
                "id": 582,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "completed_qq_targets": ["target-a"],
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["qq_send_logical_unit_budget"] = 1
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["target-a", "target-b"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
            target_sessions=("target-a", "target-b"),
            target_sessions_by_batch={0: ("target-a", "target-b")},
            completed_target_sessions={0: ("target-a", "target-b")},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")

    await forwarder._send_sorted_messages_in_batches(
        [
            ([type("Msg", (), {"id": 581})()], "demo"),
            ([type("Msg", (), {"id": 582})()], "demo"),
        ]
    )

    assert storage.get_all_pending_calls == 1


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_retries_partially_completed_targets():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 573,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "completed_qq_targets": ["target-a"],
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["qq_send_logical_unit_budget"] = 1
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["target-a", "target-b"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(),
            failed_batch_indexes=(0,),
            deferred_batch_indexes=(),
            error_types={0: "send_failed"},
            target_sessions=("target-a", "target-b"),
            target_sessions_by_batch={0: ("target-a", "target-b")},
            completed_target_sessions={0: ("target-a",)},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")

    summary = await forwarder._send_sorted_messages_in_batches(
        [([type("Msg", (), {"id": 573})()], "demo")]
    )

    forwarder.qq_sender.send.assert_awaited_once()
    assert forwarder.qq_sender.send.await_args.kwargs["batches"]
    assert forwarder.qq_sender.send.await_args.kwargs[
        "completed_target_sessions_by_batch"
    ] == {0: ("target-a",)}
    assert summary.acked_batch_indexes == ()
    assert summary.failed_batch_indexes == (0,)
    assert summary.completed_target_sessions == {0: ("target-a",)}


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_counts_album_as_one_qq_budget_unit():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"].update(
        {"qq_send_logical_unit_budget": 1, "qq_merge_threshold": 0}
    )
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")

    album_batch = [
        type("Msg", (), {"id": 561, "grouped_id": 90})(),
        type("Msg", (), {"id": 562, "grouped_id": 90})(),
    ]
    summary = await forwarder._send_sorted_messages_in_batches(
        [
            (album_batch, "demo"),
            ([type("Msg", (), {"id": 563, "grouped_id": None})()], "demo"),
        ]
    )

    forwarder.qq_sender.send.assert_awaited_once()
    sent_to_qq = forwarder.qq_sender.send.await_args.kwargs["batches"]
    assert len(sent_to_qq) == 1
    assert [msg.id for msg in sent_to_qq[0]] == [561, 562]
    assert summary.acked_batch_indexes == (0,)
    assert summary.failed_batch_indexes == ()
    assert summary.deferred_batch_indexes == (1,)
    assert summary.error_types == {}


@pytest.mark.asyncio
async def test_send_sorted_messages_in_batches_sends_mixable_channels_in_sorted_order():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"].update(
        {"qq_big_merge_mode": "混合所有频道", "qq_merge_threshold": 99}
    )
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    seen_channels = []

    async def fake_send_to_qq_and_count(
        *,
        src_channel,
        batches,
        batch_indexes,
        display_name,
        effective_cfg,
        is_mixed,
        involved_channels=None,
        completed_qq_targets_by_batch=None,
    ):
        seen_channels.append(src_channel)
        return QQSendSummary(
            acked_batch_indexes=tuple(batch_indexes),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )

    forwarder._send_to_qq_and_count = AsyncMock(side_effect=fake_send_to_qq_and_count)
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(side_effect=lambda channel: channel)

    with patch.object(
        forwarder_module,
        "sorted",
        return_value=["a-demo", "z-demo"],
        create=True,
    ) as sorted_mock:
        await forwarder._send_sorted_messages_in_batches(
            [
                ([type("Msg", (), {"id": 611})()], "z-demo"),
                ([type("Msg", (), {"id": 612})()], "a-demo"),
            ]
        )

    sorted_mock.assert_called_once()
    assert seen_channels == ["a-demo", "z-demo"]


@pytest.mark.asyncio
async def test_send_to_qq_and_count_counts_only_acked_batches_as_success():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(1,),
            failed_batch_indexes=(0,),
            deferred_batch_indexes=(),
            error_types={0: "send_failed"},
        )
    )

    batch_a = [type("Msg", (), {"id": 701})()]
    batch_b = [type("Msg", (), {"id": 702})(), type("Msg", (), {"id": 703})()]

    summary = await forwarder._send_to_qq_and_count(
        src_channel="demo",
        batches=[batch_a, batch_b],
        batch_indexes=[0, 1],
        display_name="demo",
        effective_cfg={},
    )

    assert forwarder.stats["forward_success"] == 2
    assert forwarder.stats["forward_failed"] == 0
    assert summary.acked_batch_indexes == (1,)
    assert summary.failed_batch_indexes == (0,)


@pytest.mark.asyncio
async def test_send_to_qq_and_count_counts_grouped_big_merge_acked_batches_as_success():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(1, 2),
            failed_batch_indexes=(0,),
            deferred_batch_indexes=(),
            error_types={0: "send_failed"},
        )
    )

    batch_a = [type("Msg", (), {"id": 711})()]
    batch_b = [type("Msg", (), {"id": 712})(), type("Msg", (), {"id": 713})()]
    batch_c = [
        type("Msg", (), {"id": 714})(),
        type("Msg", (), {"id": 715})(),
        type("Msg", (), {"id": 716})(),
    ]

    summary = await forwarder._send_to_qq_and_count(
        src_channel="demo",
        batches=[[batch_a, batch_b, batch_c]],
        batch_indexes=[10, 11, 12],
        display_name="demo",
        effective_cfg={},
    )

    assert forwarder.stats["forward_success"] == 5
    assert forwarder.stats["forward_failed"] == 0
    assert summary.acked_batch_indexes == (11, 12)
    assert summary.failed_batch_indexes == (10,)


@pytest.mark.asyncio
async def test_send_pending_removes_filtered_fetched_items_alongside_acked_batches():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 601,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 602,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": ["skip-me"],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )
    forwarder.client.get_messages = AsyncMock(
        return_value=[
            type(
                "Msg",
                (),
                {
                    "id": 601,
                    "text": "keep",
                    "date": 601,
                    "photo": None,
                    "video": None,
                    "voice": None,
                    "audio": None,
                    "document": None,
                    "reply_markup": None,
                },
            )(),
            type(
                "Msg",
                (),
                {
                    "id": 602,
                    "text": "skip-me",
                    "date": 602,
                    "photo": None,
                    "video": None,
                    "voice": None,
                    "audio": None,
                    "document": None,
                    "reply_markup": None,
                },
            )(),
        ]
    )

    await forwarder.send_pending_messages()

    removed_ids = sorted(msg_id for _, ids in storage.removed for msg_id in ids)
    assert removed_ids == [601, 602]
    assert storage.pending == []


@pytest.mark.asyncio
async def test_content_safety_match_drops_entire_group():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 611,
                "time": 2,
                "grouped_id": 77,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 612,
                "time": 1,
                "grouped_id": 77,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["图片"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder._is_content_safety_matched = AsyncMock(
        side_effect=lambda msg: msg.id == 612
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock()
    forwarder.client.get_messages = AsyncMock(
        return_value=[
            type(
                "Msg",
                (),
                {
                    "id": msg_id,
                    "text": "",
                    "date": msg_id,
                    "photo": object(),
                    "video": None,
                    "voice": None,
                    "audio": None,
                    "document": None,
                    "reply_markup": None,
                },
            )()
            for msg_id in (611, 612)
        ]
    )

    await forwarder.send_pending_messages()

    forwarder._send_sorted_messages_in_batches.assert_not_awaited()
    removed_ids = sorted(msg_id for _, ids in storage.removed for msg_id in ids)
    assert removed_ids == [611, 612]
    assert storage.pending == []


@pytest.mark.asyncio
async def test_send_pending_drops_entire_album_when_one_image_contains_qr_code():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 611,
                "time": 2,
                "grouped_id": 91,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 612,
                "time": 1,
                "grouped_id": 91,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["图片"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "filter_qr_code_images": True,
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.downloader.contains_qr_code = AsyncMock(
        side_effect=lambda msg, image_bytes=None: msg.id == 612
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock()
    forwarder.client.get_messages = AsyncMock(
        return_value=[
            type(
                "Msg",
                (),
                {
                    "id": 611,
                    "text": "first",
                    "date": 611,
                    "photo": object(),
                    "video": None,
                    "voice": None,
                    "audio": None,
                    "document": None,
                    "reply_markup": None,
                },
            )(),
            type(
                "Msg",
                (),
                {
                    "id": 612,
                    "text": "second",
                    "date": 612,
                    "photo": object(),
                    "video": None,
                    "voice": None,
                    "audio": None,
                    "document": None,
                    "reply_markup": None,
                },
            )(),
        ]
    )

    await forwarder.send_pending_messages()

    removed_ids = sorted(msg_id for _, ids in storage.removed for msg_id in ids)
    assert removed_ids == [611, 612]
    assert storage.pending == []
    forwarder._send_sorted_messages_in_batches.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pending_increments_acked_messages_stat():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 801,
                "time": 3,
                "grouped_id": 91,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 802,
                "time": 2,
                "grouped_id": 91,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 803,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0, 1),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    assert forwarder.stats["acked_messages"] == 3


@pytest.mark.asyncio
async def test_send_pending_increments_failed_messages_stat():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 811,
                "time": 2,
                "grouped_id": 92,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 812,
                "time": 1,
                "grouped_id": 92,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(),
            failed_batch_indexes=(0,),
            deferred_batch_indexes=(),
            error_types={0: "timeout"},
        )
    )

    await forwarder.send_pending_messages()

    assert forwarder.stats["failed_messages"] == 2


@pytest.mark.asyncio
async def test_send_pending_increments_deferred_messages_stat():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 821,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(),
            failed_batch_indexes=(),
            deferred_batch_indexes=(0,),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    assert forwarder.stats["deferred_messages"] == 1


@pytest.mark.asyncio
async def test_send_pending_stats_not_mutated_on_sender_exception():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 831,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        side_effect=RuntimeError("sender exploded")
    )

    await forwarder.send_pending_messages()

    assert forwarder.stats["acked_messages"] == 0
    assert forwarder.stats["failed_messages"] == 1
    assert forwarder.stats["deferred_messages"] == 0


@pytest.mark.asyncio
async def test_send_pending_logs_round_summary():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 841,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 842,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(1,),
            deferred_batch_indexes=(),
            error_types={1: "timeout"},
        )
    )

    await forwarder.send_pending_messages()

    info_calls = [call.args[0] for call in forwarder_module.logger.info.call_args_list]
    assert any(
        "ACK" in message
        and "失败保留" in message
        and "延后重试" in message
        and "剩余队列" in message
        for message in info_calls
    )


@pytest.mark.asyncio
async def test_send_pending_strict_ack_logs_attempted_instead_of_success_for_failures():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 851,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 852,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(1,),
            deferred_batch_indexes=(),
            error_types={1: "timeout"},
        )
    )

    await forwarder.send_pending_messages()

    info_calls = [call.args[0] for call in forwarder_module.logger.info.call_args_list]
    assert any("处理完成: 尝试 2" in message for message in info_calls)
    assert not any("处理完成: 成功 2" in message for message in info_calls)


@pytest.mark.asyncio
async def test_send_pending_removes_filtered_items_from_earlier_fetch_rounds():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 701,
                "time": 3,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 702,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 703,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["batch_size_limit"] = 2
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": ["skip-me"],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    messages_by_id = {
        701: type(
            "Msg",
            (),
            {
                "id": 701,
                "text": "skip-me",
                "date": 701,
                "photo": None,
                "video": None,
                "voice": None,
                "audio": None,
                "document": None,
                "reply_markup": None,
            },
        )(),
        702: type(
            "Msg",
            (),
            {
                "id": 702,
                "text": "keep-702",
                "date": 702,
                "photo": None,
                "video": None,
                "voice": None,
                "audio": None,
                "document": None,
                "reply_markup": None,
            },
        )(),
        703: type(
            "Msg",
            (),
            {
                "id": 703,
                "text": "keep-703",
                "date": 703,
                "photo": None,
                "video": None,
                "voice": None,
                "audio": None,
                "document": None,
                "reply_markup": None,
            },
        )(),
    }
    forwarder.client.get_messages = AsyncMock(
        side_effect=lambda channel, ids: [messages_by_id[msg_id] for msg_id in ids]
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0, 1),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    removed_ids = sorted(msg_id for _, ids in storage.removed for msg_id in ids)
    assert removed_ids == [701, 702, 703]
    assert storage.pending == []


@pytest.mark.asyncio
async def test_send_pending_treats_same_message_id_as_channel_scoped_identity():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo-b",
                "id": 901,
                "time": 3,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo-a",
                "id": 901,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": ["skip-me"] if channel == "demo-a" else [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    messages = {
        "demo-a": type(
            "Msg",
            (),
            {
                "id": 901,
                "text": "skip-me",
                "date": 901,
                "photo": None,
                "video": None,
                "voice": None,
                "audio": None,
                "document": None,
                "reply_markup": None,
            },
        )(),
        "demo-b": type(
            "Msg",
            (),
            {
                "id": 901,
                "text": "keep",
                "date": 901,
                "photo": None,
                "video": None,
                "voice": None,
                "audio": None,
                "document": None,
                "reply_markup": None,
            },
        )(),
    }
    forwarder.client.get_messages = AsyncMock(
        side_effect=lambda channel, ids: [messages[channel] for _ in ids]
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    forwarder._send_sorted_messages_in_batches.assert_awaited_once()
    sent_batches = forwarder._send_sorted_messages_in_batches.await_args.args[0]
    assert len(sent_batches) == 1
    sent_messages, sent_channel = sent_batches[0]
    assert sent_channel == "demo-b"
    assert [msg.id for msg in sent_messages] == [901]
    assert storage.removed == [("demo-b", [901]), ("demo-a", [901])]
    assert storage.pending == []


@pytest.mark.asyncio
async def test_send_pending_removes_batches_when_strict_ack_and_qq_not_attempted():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 801,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": [],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.tg_sender = MagicMock()
    forwarder.tg_sender.send = AsyncMock(return_value=None)

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [801])]
    assert storage.retry_updates == []
    assert storage.pending == []
    assert forwarder.stats["acked_messages"] == 0
    assert forwarder.stats["failed_messages"] == 0
    assert forwarder.stats["deferred_messages"] == 0


@pytest.mark.asyncio
async def test_send_pending_keeps_non_qq_batches_moving_on_sender_exception():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo-a",
                "id": 811,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo-b",
                "id": 812,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 1 if channel == "demo-a" else 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"]
        if channel == "demo-a"
        else [],
        "has_exclusive_qq_sessions": False,
    }
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        side_effect=RuntimeError("qq sender exploded")
    )

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo-b", [812])]
    assert storage.retry_updates == [
        (
            "demo-a",
            [811],
            {
                "error_type": "send_failed",
                "target_session": "test:GroupMessage:1",
                "base_delay": 60,
                "max_delay": 1800,
                "attempted_at": storage.retry_updates[0][2]["attempted_at"],
            },
        )
    ]
    assert [item["channel"] for item in storage.pending] == ["demo-a"]


@pytest.mark.asyncio
async def test_send_pending_keeps_acked_qq_batches_removed_when_later_batch_raises():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo-a",
                "id": 820,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo-b",
                "id": 821,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["qq_merge_threshold"] = 0
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        side_effect=[
            QQSendSummary(
                acked_batch_indexes=(0,),
                failed_batch_indexes=(),
                deferred_batch_indexes=(),
                error_types={},
            ),
            RuntimeError("qq sender exploded"),
        ]
    )
    forwarder._get_display_name = AsyncMock(side_effect=lambda channel: channel)

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo-a", [820])]
    assert storage.cleared == [("demo-a", [820])]
    assert len(storage.retry_updates) == 1
    retry_channel, retry_ids, retry_meta = storage.retry_updates[0]
    assert retry_channel == "demo-b"
    assert retry_ids == [821]
    assert retry_meta["target_session"] == "test:GroupMessage:1"
    assert retry_meta["base_delay"] == 60
    assert retry_meta["max_delay"] == 1800
    assert retry_meta["attempted_at"] == storage.retry_updates[0][2]["attempted_at"]
    assert [item["id"] for item in storage.pending] == [821]


@pytest.mark.asyncio
async def test_send_pending_does_not_repeat_tg_forward_after_qq_failure_retry():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 821,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["target_channel"] = "tg-target"
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(),
            failed_batch_indexes=(0,),
            deferred_batch_indexes=(),
            error_types={0: "timeout"},
        )
    )
    forwarder.tg_sender = MagicMock()
    forwarder.tg_sender.send = AsyncMock(return_value=None)
    forwarder._get_display_name = AsyncMock(return_value="demo")

    await forwarder.send_pending_messages()
    storage.pending[0]["next_retry_at"] = 0
    await forwarder.send_pending_messages()

    assert forwarder.qq_sender.send.await_count == 2
    forwarder.tg_sender.send.assert_awaited_once()
    assert len(storage.retry_updates) == 2
    assert [item["id"] for item in storage.pending] == [821]


@pytest.mark.asyncio
async def test_send_pending_retries_only_unfinished_qq_targets():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 822,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=False)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": [
            "test:GroupMessage:ok",
            "test:GroupMessage:missing",
        ],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = MagicMock()
    forwarder.qq_sender.send = AsyncMock(
        side_effect=[
            QQSendSummary(
                acked_batch_indexes=(),
                failed_batch_indexes=(0,),
                deferred_batch_indexes=(),
                error_types={0: "send_failed"},
                target_sessions=(
                    "test:GroupMessage:ok",
                    "test:GroupMessage:missing",
                ),
                target_sessions_by_batch={
                    0: (
                        "test:GroupMessage:ok",
                        "test:GroupMessage:missing",
                    )
                },
                completed_target_sessions={0: ("test:GroupMessage:ok",)},
            ),
            QQSendSummary(
                acked_batch_indexes=(0,),
                failed_batch_indexes=(),
                deferred_batch_indexes=(),
                error_types={},
                target_sessions=(
                    "test:GroupMessage:ok",
                    "test:GroupMessage:missing",
                ),
                target_sessions_by_batch={
                    0: (
                        "test:GroupMessage:ok",
                        "test:GroupMessage:missing",
                    )
                },
                completed_target_sessions={
                    0: (
                        "test:GroupMessage:ok",
                        "test:GroupMessage:missing",
                    )
                },
            ),
        ]
    )
    forwarder.tg_sender = MagicMock()
    forwarder._get_display_name = AsyncMock(return_value="demo")

    await forwarder.send_pending_messages()

    assert storage.pending[0]["completed_qq_targets"] == ["test:GroupMessage:ok"]
    assert [item["id"] for item in storage.pending] == [822]

    storage.pending[0]["next_retry_at"] = 0
    await forwarder.send_pending_messages()

    assert forwarder.qq_sender.send.await_count == 2
    second_call = forwarder.qq_sender.send.await_args_list[1]
    assert second_call.kwargs["completed_target_sessions_by_batch"] == {
        0: ("test:GroupMessage:ok",)
    }
    assert storage.pending == []


@pytest.mark.asyncio
async def test_send_pending_marks_failed_batches_with_backoff():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 401,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"].update(
        {"pending_retry_base_delay_sec": 60, "pending_retry_max_delay_sec": 600}
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(),
            failed_batch_indexes=(0,),
            deferred_batch_indexes=(),
            error_types={0: "timeout"},
        )
    )

    report = await forwarder.send_pending_messages()

    assert storage.retry_updates == [
        (
            "demo",
            [401],
            {
                "error_type": "timeout",
                "target_session": "test:GroupMessage:1",
                "base_delay": 60,
                "max_delay": 600,
                "attempted_at": storage.retry_updates[0][2]["attempted_at"],
            },
        )
    ]
    assert storage.cleared == []
    assert report.reason is SendTerminalReason.RETAINED_FAILURES
    assert report.attempted == frozenset({("demo", 401)})
    assert report.failed_retained == frozenset({("demo", 401)})
    assert report.acknowledged == frozenset()


@pytest.mark.asyncio
async def test_send_pending_skips_batches_not_yet_due_for_retry():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 501,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "next_retry_at": 9999999999,
            },
            {
                "channel": "demo",
                "id": 502,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "next_retry_at": 0,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [502])]
    assert storage.cleared == [("demo", [502])]
    assert [item["id"] for item in storage.pending] == [501]


@pytest.mark.asyncio
async def test_send_pending_removes_refetch_miss_after_max_retries():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 701,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "retry_count": 2,
                "next_retry_at": 0,
                "last_error_type": "refetch_miss",
                "last_error_code": "",
                "last_attempt_at": 0,
                "last_target_session": "",
                "last_tg_target": "",
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["pending_refetch_miss_max_retries"] = 3
    forwarder.client.get_messages = AsyncMock(return_value=[])
    forwarder._send_sorted_messages_in_batches = AsyncMock()

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [701])]
    assert storage.pending == []
    forwarder._send_sorted_messages_in_batches.assert_not_called()


@pytest.mark.asyncio
async def test_send_pending_keeps_first_refetch_miss_after_other_retry_reason():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 702,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "retry_count": 2,
                "next_retry_at": 0,
                "last_error_type": "send_failed",
                "last_error_code": "",
                "last_attempt_at": 0,
                "last_target_session": "test:GroupMessage:1",
                "last_tg_target": "",
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["pending_refetch_miss_max_retries"] = 3
    forwarder.client.get_messages = AsyncMock(return_value=[])
    forwarder._send_sorted_messages_in_batches = AsyncMock()

    await forwarder.send_pending_messages()

    assert storage.removed == []
    assert storage.retry_updates and storage.retry_updates[0][0:2] == ("demo", [702])
    assert storage.pending[0]["last_error_type"] == "refetch_miss"
    forwarder._send_sorted_messages_in_batches.assert_not_called()


@pytest.mark.asyncio
async def test_send_pending_marks_refetch_miss_even_when_other_batches_send():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 703,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 704,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.client.get_messages = AsyncMock(
        return_value=[
            type(
                "Msg",
                (),
                {
                    "id": 703,
                    "text": "keep",
                    "date": 703,
                    "photo": None,
                    "video": None,
                    "voice": None,
                    "audio": None,
                    "document": None,
                    "reply_markup": None,
                },
            )()
        ]
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [703])]
    assert storage.retry_updates and storage.retry_updates[0][0:2] == ("demo", [704])
    assert [item["id"] for item in storage.pending] == [704]


@pytest.mark.asyncio
async def test_send_pending_counts_refetch_miss_independently_across_cycles():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 705,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "retry_count": 2,
                "next_retry_at": 0,
                "last_error_type": "send_failed",
                "last_error_code": "",
                "last_attempt_at": 0,
                "last_target_session": "test:GroupMessage:1",
                "last_tg_target": "",
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["pending_refetch_miss_max_retries"] = 3
    forwarder.client.get_messages = AsyncMock(return_value=[])
    forwarder._send_sorted_messages_in_batches = AsyncMock()

    await forwarder.send_pending_messages()

    assert storage.removed == []
    assert storage.pending[0]["last_error_type"] == "refetch_miss"

    storage.pending[0]["next_retry_at"] = 0
    await forwarder.send_pending_messages()

    assert storage.removed == []
    assert storage.pending[0]["id"] == 705

    storage.pending[0]["next_retry_at"] = 0
    await forwarder.send_pending_messages()

    assert storage.removed == [("demo", [705])]
    assert storage.pending == []


def test_fake_storage_clear_pending_retry_resets_last_tg_target():
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 601,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "retry_count": 1,
                "next_retry_at": 100,
                "last_error_type": "timeout",
                "last_error_code": "",
                "last_attempt_at": 50,
                "last_target_session": "test:GroupMessage:1",
                "last_tg_target": "tg-target",
            }
        ]
    )

    storage.clear_pending_retry("demo", [601])

    assert storage.pending[0]["last_target_session"] == ""
    assert storage.pending[0]["last_tg_target"] == ""


@pytest.mark.asyncio
async def test_shutdown_closes_recall_registry_after_active_tasks():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder._stopping = False
    forwarder._active_send_tasks = set()
    forwarder._active_tasks = set()
    forwarder._shutdown_complete = asyncio.Event()
    forwarder.recall_registry = SimpleNamespace(close=AsyncMock())

    await forwarder.shutdown()

    forwarder.recall_registry.close.assert_awaited_once()


def test_forwarder_shares_one_recall_registry_with_both_senders(tmp_path):
    forwarder_module = load_forwarder_module()
    recall_registry = object()
    context = object()
    client = object()
    downloader = object()
    wrapper = SimpleNamespace(client=client)
    storage = MagicMock()
    config = {"forward_config": {}}

    with (
        patch.object(
            forwarder_module.RecallRegistry,
            "from_config",
            return_value=recall_registry,
        ) as from_config,
        patch.object(
            forwarder_module,
            "MediaDownloader",
            return_value=downloader,
        ),
        patch.object(
            forwarder_module,
            "QQSender",
            return_value=SimpleNamespace(recall_registry=recall_registry),
        ) as qq_cls,
        patch.object(
            forwarder_module,
            "TelegramSender",
            return_value=object(),
        ) as tg_cls,
        patch.object(forwarder_module.Forwarder, "_cleanup_orphaned_files"),
        patch.object(
            forwarder_module.Forwarder,
            "_active_source_channel_names",
            return_value=[],
        ),
        patch.object(forwarder_module, "MessageFilter"),
        patch.object(forwarder_module, "ContentSafetyFilter"),
        patch.object(forwarder_module, "MessageMerger"),
    ):
        forwarder_module.Forwarder(
            context=context,
            config=config,
            storage=storage,
            client_wrapper=wrapper,
            plugin_data_dir=tmp_path,
        )

    from_config.assert_called_once_with(config)
    qq_cls.assert_called_once_with(
        context,
        config,
        downloader,
        recall_registry=recall_registry,
    )
    tg_cls.assert_called_once_with(
        client,
        config,
        recall_registry=recall_registry,
    )


@pytest.mark.asyncio
async def test_send_pending_reports_real_expired_source_identities():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "channel-a",
                "id": 7,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "channel-b",
                "id": 7,
                "time": 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["retention_period"] = 60
    forwarder._send_sorted_messages_in_batches = AsyncMock()

    report = await forwarder.send_pending_messages()

    assert report.reason is SendTerminalReason.NO_ELIGIBLE_RECORDS
    assert report.expired == frozenset({("channel-a", 7), ("channel-b", 7)})
    assert report.attempted == frozenset()
    assert report.remaining_count == 0
    forwarder._send_sorted_messages_in_batches.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pending_reports_filtered_and_refetch_miss_separately():
    forwarder_module = load_forwarder_module()
    now = time.time()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 701,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 702,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": ["skip-me"],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.client.get_messages = AsyncMock(
        return_value=[
            SimpleNamespace(
                id=701,
                text="skip-me",
                date=701,
                photo=None,
                video=None,
                voice=None,
                audio=None,
                document=None,
                reply_markup=None,
            )
        ]
    )
    forwarder._send_sorted_messages_in_batches = AsyncMock()

    report = await forwarder.send_pending_messages()

    assert report.reason is SendTerminalReason.NO_SENDABLE_BATCHES
    assert report.filtered == frozenset({("demo", 701)})
    assert report.refetch_miss_retained == frozenset({("demo", 702)})
    assert report.refetch_miss_removed == frozenset()
    assert report.remaining_count == 1
    forwarder._send_sorted_messages_in_batches.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pending_multi_target_success_counts_one_source_message():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 711,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["target_channel"] = "tg-target"
    forwarder.qq_sender = SimpleNamespace(
        send=AsyncMock(
            return_value=QQSendSummary(
                acked_batch_indexes=(0,),
                failed_batch_indexes=(),
                deferred_batch_indexes=(),
                error_types={},
                target_sessions=("test:GroupMessage:1",),
            )
        )
    )
    forwarder.tg_sender = SimpleNamespace(send=AsyncMock(return_value=None))
    forwarder._get_display_name = AsyncMock(return_value="demo")

    report = await forwarder.send_pending_messages()

    assert report.attempted == frozenset({("demo", 711)})
    assert report.acknowledged == frozenset({("demo", 711)})
    assert len(report.acknowledged) <= len(report.attempted)
    forwarder.qq_sender.send.assert_awaited_once()
    forwarder.tg_sender.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_pending_reports_no_destination_as_unconfirmed_not_attempted():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 712,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": [],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = SimpleNamespace(send=AsyncMock())
    forwarder.tg_sender = SimpleNamespace(send=AsyncMock())
    forwarder._get_display_name = AsyncMock(return_value="demo")

    report = await forwarder.send_pending_messages()

    assert report.reason is SendTerminalReason.NO_DESTINATION
    assert report.no_destination == frozenset({("demo", 712)})
    assert report.attempted == frozenset()
    assert report.acknowledged == frozenset()
    assert report.removed_without_ack == frozenset({("demo", 712)})
    forwarder.qq_sender.send.assert_not_awaited()
    forwarder.tg_sender.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pending_reports_telegram_success_as_confirmed():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 713,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["target_channel"] = "tg-target"
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": [],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = SimpleNamespace(send=AsyncMock())
    forwarder.tg_sender = SimpleNamespace(send=AsyncMock(return_value=None))
    forwarder._get_display_name = AsyncMock(return_value="demo")

    report = await forwarder.send_pending_messages()

    assert report.reason is SendTerminalReason.COMPLETED
    assert report.attempted == frozenset({("demo", 713)})
    assert report.acknowledged == frozenset({("demo", 713)})
    assert report.removed_without_ack == frozenset()
    forwarder.qq_sender.send.assert_not_awaited()
    forwarder.tg_sender.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_pending_reports_telegram_failure_as_unconfirmed():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 717,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["target_channel"] = "tg-target"
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": [],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = SimpleNamespace(send=AsyncMock())
    forwarder.tg_sender = SimpleNamespace(
        send=AsyncMock(side_effect=RuntimeError("telegram unavailable"))
    )
    forwarder._get_display_name = AsyncMock(return_value="demo")

    report = await forwarder.send_pending_messages()

    assert report.attempted == frozenset({("demo", 717)})
    assert report.acknowledged == frozenset()
    assert report.removed_without_ack == frozenset({("demo", 717)})
    forwarder.qq_sender.send.assert_not_awaited()
    forwarder.tg_sender.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_pending_reports_mid_operation_client_outage_as_deferred():
    forwarder_module = load_forwarder_module()
    now = time.time()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 714,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 715,
                "time": now - 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 716,
                "time": now - 2,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["batch_size_limit"] = 2
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": ["skip"],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.client.get_messages = AsyncMock(
        return_value=[
            SimpleNamespace(
                id=714,
                text="forward me",
                date=714,
                photo=None,
                video=None,
                voice=None,
                audio=None,
                document=None,
                reply_markup=None,
            ),
            SimpleNamespace(
                id=715,
                text="skip me",
                date=715,
                photo=None,
                video=None,
                voice=None,
                audio=None,
                document=None,
                reply_markup=None,
            ),
        ]
    )
    forwarder._ensure_client_ready = AsyncMock(side_effect=[True, False])
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    report = await forwarder.send_pending_messages()

    assert report.reason is SendTerminalReason.CLIENT_UNAVAILABLE
    assert report.attempted == frozenset({("demo", 714)})
    assert report.acknowledged == frozenset({("demo", 714)})
    assert report.filtered == frozenset({("demo", 715)})
    assert report.deferred_retained == frozenset({("demo", 716)})
    assert report.remaining_count == 1


@pytest.mark.asyncio
async def test_send_pending_keeps_cross_channel_same_id_and_album_identities():
    forwarder_module = load_forwarder_module()
    now = time.time()
    storage = FakeStorage(
        [
            {
                "channel": "channel-a",
                "id": 7,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "channel-b",
                "id": 7,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "album",
                "id": 20,
                "time": now,
                "grouped_id": 900,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "album",
                "id": 21,
                "time": now,
                "grouped_id": 900,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["batch_size_limit"] = 3
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0, 1, 2),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    report = await forwarder.send_pending_messages()

    expected = frozenset(
        {("channel-a", 7), ("channel-b", 7), ("album", 20), ("album", 21)}
    )
    assert report.attempted == expected
    assert report.acknowledged == expected
    sent_batches = forwarder._send_sorted_messages_in_batches.await_args.args[0]
    assert len(sent_batches) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    [
        ("empty", SendTerminalReason.QUEUE_EMPTY),
        ("stopped", SendTerminalReason.STOP_REQUESTED),
        ("queue_cleared", SendTerminalReason.QUEUE_CLEARED),
        ("curfew", SendTerminalReason.CURFEW),
        ("waiting_retry", SendTerminalReason.WAITING_FOR_RETRY),
        ("client_unavailable", SendTerminalReason.CLIENT_UNAVAILABLE),
    ],
)
async def test_send_pending_reports_early_exit_reason(mode, expected_reason):
    forwarder_module = load_forwarder_module()
    pending = []
    if mode != "empty":
        pending.append(
            {
                "channel": "demo",
                "id": 801,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
                "next_retry_at": (time.time() + 3600 if mode == "waiting_retry" else 0),
            }
        )
    storage = FakeStorage(pending)
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    if mode == "stopped":
        forwarder._stopping = True
    elif mode == "queue_cleared":
        forwarder._queue_clear_active = True
    elif mode == "curfew":
        forwarder._is_curfew = lambda: True
    elif mode == "client_unavailable":
        forwarder._ensure_client_ready = AsyncMock(return_value=False)

    report = await forwarder.send_pending_messages()

    assert report.reason is expected_reason
    assert report.attempted == frozenset()
    if mode in {"queue_cleared", "curfew", "client_unavailable", "waiting_retry"}:
        assert report.remaining_count == 1
        assert storage.retry_updates == []
    if mode == "client_unavailable":
        assert report.deferred_retained == frozenset({("demo", 801)})


@pytest.mark.asyncio
async def test_send_pending_reports_monitor_scope_and_not_selected():
    forwarder_module = load_forwarder_module()
    now = time.time()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 901,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 902,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": True,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)

    scoped_report = await forwarder.send_pending_messages(
        monitored_only=True,
        monitor_targets={("demo", 999)},
    )

    assert scoped_report.reason is SendTerminalReason.NO_MONITORED_MATCH
    assert scoped_report.outside_monitor_scope == frozenset(
        {("demo", 901), ("demo", 902)}
    )

    forwarder.config["forward_config"]["batch_size_limit"] = 1
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )
    report = await forwarder.send_pending_messages()

    assert report.not_selected == frozenset({("demo", 901)})


@pytest.mark.asyncio
async def test_send_report_excludes_messages_captured_after_initial_snapshot():
    forwarder_module = load_forwarder_module()
    now = time.time()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 1001,
                "time": now,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def fetch_messages(channel, ids):
        fetch_started.set()
        await release_fetch.wait()
        return [
            SimpleNamespace(
                id=1001,
                text="original",
                date=1001,
                photo=None,
                video=None,
                voice=None,
                audio=None,
                document=None,
                reply_markup=None,
            )
        ]

    forwarder.client.get_messages = AsyncMock(side_effect=fetch_messages)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    send_task = asyncio.create_task(forwarder.send_pending_messages())
    await fetch_started.wait()
    storage.add_batch_to_pending_queue(
        "demo",
        [
            {
                "id": 1002,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ],
    )
    release_fetch.set()

    report = await send_task

    assert report.queue_size_at_start == 1
    assert report.attempted == frozenset({("demo", 1001)})
    assert report.acknowledged == frozenset({("demo", 1001)})
    assert report.remaining_count == 1
    assert [item["id"] for item in storage.pending] == [1002]


@pytest.mark.asyncio
async def test_check_updates_batches_queue_add_and_last_id():
    forwarder_module = load_forwarder_module()
    storage = BatchingFakeStorage([])
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._channel_locks = {}
    forwarder._channel_last_check = {}
    forwarder._get_effective_config = lambda channel: {
        "check_interval": 0,
        "msg_limit": 1,
    }
    forwarder.message_merger = SimpleNamespace(
        find_defer_from_index=MagicMock(return_value=None),
        merge_messages=MagicMock(side_effect=lambda pairs: pairs),
    )
    forwarder._fetch_channel_messages = AsyncMock(
        return_value=[
            SimpleNamespace(
                id=1201,
                text="new",
                date=forwarder_module.datetime.now(),
                grouped_id=None,
                reply_markup=None,
            )
        ]
    )
    forwarder._prepare_album_boundaries = AsyncMock(
        side_effect=lambda channel, msgs, limit: msgs
    )
    forwarder._is_monitor_matched = MagicMock(return_value=False)

    await forwarder.check_updates(force=True)

    assert storage.batch_entries == 1
    assert storage.outside_batch_mutations == []
    assert storage.pending[0]["id"] == 1201
    assert storage.get_channel_data("demo")["last_post_id"] == 1201


@pytest.mark.asyncio
async def test_send_pending_writeback_runs_inside_storage_batch():
    forwarder_module = load_forwarder_module()
    storage = BatchingFakeStorage(
        [
            {
                "channel": "demo",
                "id": 1301,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    assert storage.batch_entries >= 1
    assert storage.outside_batch_mutations == []
    assert storage.pending == []


@pytest.mark.asyncio
async def test_send_pending_downloads_image_once_and_reuses_for_qq(tmp_path):
    forwarder_module = load_forwarder_module()
    image_bytes = b"\x89PNG\r\n\x1a\nprefetched"
    msg = SimpleNamespace(
        id=801,
        text="caption",
        date=1,
        photo=object(),
        media=object(),
        sticker=False,
        video=None,
        voice=None,
        audio=None,
        document=None,
        file=SimpleNamespace(size=0, mime_type="image/png", ext=".png"),
        reply_markup=None,
        reply_to=None,
        grouped_id=None,
    )
    fake_client = MagicMock()
    fake_client.download_media = AsyncMock(return_value=image_bytes)
    fake_client.get_messages = AsyncMock(return_value=[msg])

    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 801,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    del forwarder._is_content_safety_matched
    forwarder.client = fake_client
    downloader = load_real_downloader_module().MediaDownloader(
        fake_client, tmp_path, retry_delay_sec=0
    )
    downloader.contains_qr_code = AsyncMock(return_value=False)
    forwarder.downloader = downloader
    forwarder.content_safety_filter = MagicMock()
    forwarder.content_safety_filter.check_qr.return_value = {
        "filter": False,
        "msg": "ok",
    }
    forwarder.content_safety_filter.check_ai = AsyncMock(
        return_value={"filter": False, "msg": "ok"}
    )
    forwarder.config["forward_config"].update(
        {
            "ai_filter_enabled": True,
            "qr_filter_enabled": True,
            "content_filter_max_image_mb": 5,
        }
    )
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["图片"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "filter_qr_code_images": True,
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    reused_files = []

    async def verify_reuse(batches, **kwargs):
        msgs, _channel = batches[0]
        reused_files.extend(
            await forwarder.downloader.download_media(msgs[0], max_size_mb=0)
        )
        return QQSendSummary(
            acked_batch_indexes=(0,),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )

    forwarder._send_sorted_messages_in_batches = AsyncMock(
        side_effect=verify_reuse
    )
    sentinel = SimpleNamespace(id=999, photo=object())
    downloader.register_prefetched_image(sentinel, b"sentinel")

    await forwarder.send_pending_messages()

    assert fake_client.download_media.await_count == 1
    assert fake_client.download_media.await_args.args == (msg,)
    assert fake_client.download_media.await_args.kwargs == {"file": bytes}
    assert forwarder.content_safety_filter.check_ai.await_args.args[1] == image_bytes
    assert downloader.contains_qr_code.await_args.kwargs["image_bytes"] == image_bytes
    assert len(reused_files) == 1
    assert Path(reused_files[0]).read_bytes() == image_bytes
    assert downloader._prefetched_images == {}


@pytest.mark.asyncio
async def test_send_pending_clears_prefetch_cache_on_empty_queue():
    forwarder_module = load_forwarder_module()
    forwarder = make_forwarder(
        forwarder_module, FakeStorage([]), strict_ack=True
    )
    forwarder.downloader = MagicMock()

    await forwarder.send_pending_messages()

    forwarder.downloader.clear_prefetched_images.assert_called_once_with()


@pytest.mark.asyncio
async def test_send_pending_clears_prefetch_cache_when_sender_raises():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 1401,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.downloader = MagicMock()
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        side_effect=RuntimeError("boom")
    )

    await forwarder.send_pending_messages()

    forwarder.downloader.clear_prefetched_images.assert_called_once_with()


@pytest.mark.asyncio
async def test_send_pending_groups_same_grouped_id_per_channel():
    forwarder_module = load_forwarder_module()
    pending = [
        {
            "channel": "demo-a",
            "id": 201,
            "time": 4,
            "grouped_id": 77,
            "is_cold_start": False,
            "is_monitored": False,
        },
        {
            "channel": "demo-a",
            "id": 202,
            "time": 3,
            "grouped_id": 77,
            "is_cold_start": False,
            "is_monitored": False,
        },
        {
            "channel": "demo-b",
            "id": 301,
            "time": 2,
            "grouped_id": 77,
            "is_cold_start": False,
            "is_monitored": False,
        },
        {
            "channel": "demo-b",
            "id": 302,
            "time": 1,
            "grouped_id": 77,
            "is_cold_start": False,
            "is_monitored": False,
        },
    ]
    storage = FakeStorage(pending)
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["batch_size_limit"] = 3
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": ["test:GroupMessage:1"],
        "has_exclusive_qq_sessions": False,
    }
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0, 1),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    sent_batches = forwarder._send_sorted_messages_in_batches.await_args.args[0]
    assert [channel for _, channel in sent_batches] == ["demo-a", "demo-b"]
    assert [
        [msg.id for msg in msgs] for msgs, _ in sent_batches
    ] == [[201, 202], [301, 302]]


@pytest.mark.asyncio
async def test_send_pending_treats_zero_grouped_id_as_single():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 211,
                "time": 2,
                "grouped_id": 0,
                "is_cold_start": False,
                "is_monitored": False,
            },
            {
                "channel": "demo",
                "id": 212,
                "time": 1,
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            },
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    forwarder.config["forward_config"]["batch_size_limit"] = 2
    forwarder._send_sorted_messages_in_batches = AsyncMock(
        return_value=QQSendSummary(
            acked_batch_indexes=(0, 1),
            failed_batch_indexes=(),
            deferred_batch_indexes=(),
            error_types={},
        )
    )

    await forwarder.send_pending_messages()

    sent_batches = forwarder._send_sorted_messages_in_batches.await_args.args[0]
    assert len(sent_batches) == 2
    assert [[msg.id for msg in msgs] for msgs, _ in sent_batches] == [
        [211],
        [212],
    ]


@pytest.mark.asyncio
async def test_send_sorted_caches_effective_config_within_cycle_only():
    forwarder_module = load_forwarder_module()
    storage = FakeStorage(
        [
            {
                "channel": "demo",
                "id": 1501,
                "time": time.time(),
                "grouped_id": None,
                "is_cold_start": False,
                "is_monitored": False,
            }
        ]
    )
    forwarder = make_forwarder(forwarder_module, storage, strict_ack=True)
    calls = []

    def effective_config(channel):
        calls.append(channel)
        return {
            "priority": 0,
            "forward_types": ["文字"],
            "max_file_size": 0,
            "filter_keywords": [],
            "filter_regex_patterns": [],
            "effective_target_qq_sessions": ["test:GroupMessage:1"],
            "has_exclusive_qq_sessions": False,
        }

    forwarder._get_effective_config = effective_config
    forwarder.qq_sender = SimpleNamespace(
        send=AsyncMock(
            return_value=QQSendSummary(
                acked_batch_indexes=(0,),
                failed_batch_indexes=(),
                deferred_batch_indexes=(),
                error_types={},
                target_sessions=("test:GroupMessage:1",),
                target_sessions_by_batch={0: ("test:GroupMessage:1",)},
                completed_target_sessions={},
            )
        )
    )
    forwarder._get_display_name = AsyncMock(return_value="demo")

    await forwarder.send_pending_messages()
    assert calls == ["demo"]

    calls.clear()
    msg = SimpleNamespace(
        id=1502,
        text="x",
        date=1,
        photo=None,
        video=None,
        voice=None,
        audio=None,
        document=None,
        reply_markup=None,
        grouped_id=None,
    )
    await forwarder._send_sorted_messages_in_batches([([msg], "demo")])
    assert calls == ["demo"]


@pytest.mark.asyncio
async def test_send_sorted_marks_telegram_failure_as_failed():
    forwarder_module = load_forwarder_module()
    forwarder = make_forwarder(
        forwarder_module, FakeStorage([]), strict_ack=True
    )
    forwarder.config["target_channel"] = "tg-target"
    forwarder._get_effective_config = lambda channel: {
        "priority": 0,
        "forward_types": ["文字"],
        "max_file_size": 0,
        "filter_keywords": [],
        "filter_regex_patterns": [],
        "effective_target_qq_sessions": [],
        "has_exclusive_qq_sessions": False,
    }
    forwarder.qq_sender = SimpleNamespace(send=AsyncMock())
    forwarder.tg_sender = SimpleNamespace(
        send=AsyncMock(side_effect=RuntimeError("tg down"))
    )
    msg = SimpleNamespace(
        id=1601,
        text="x",
        date=1,
        photo=None,
        video=None,
        voice=None,
        audio=None,
        document=None,
        reply_markup=None,
        grouped_id=None,
    )

    summary = await forwarder._send_sorted_messages_in_batches(
        [([msg], "demo")]
    )

    assert summary.telegram_acked_batch_indexes == ()
    assert summary.telegram_failed_batch_indexes == (0,)
    assert summary.attempted_batch_indexes == (0,)
    assert forwarder.stats["forward_failed"] == 1
    forwarder.tg_sender.send.assert_awaited_once()


def _make_dry_run_message(msg_id, text="", **overrides):
    base = {
        "id": msg_id,
        "text": text,
        "date": 1700000000 + msg_id,
        "photo": None,
        "video": None,
        "voice": None,
        "audio": None,
        "document": None,
        "media": None,
        "reply_markup": None,
        "grouped_id": None,
        "entities": [],
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_dry_run_channel_is_read_only_and_propagates_album_filters():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder.config = {
        "forward_config": {
            "forward_types": ["文字", "图片", "视频", "音频", "文件"],
            "max_file_size": 10,
            "filter_keywords": ["广告"],
            "filter_regex": "",
            "monitor_keywords": ["紧急"],
            "monitor_regex": "",
            "filter_spoiler_messages": True,
            "ai_filter_enabled": True,
            "qr_filter_enabled": False,
            "qq_album_merge": True,
        },
        "target_qq_session": ["demo:GroupMessage:1"],
        "target_channel": "@tgdest",
        "source_channels": [{"channel_username": "demo"}],
    }
    forwarder._ensure_client_ready = AsyncMock(return_value=True)
    forwarder.client = SimpleNamespace(
        get_messages=AsyncMock(),
        download_media=AsyncMock(),
    )
    forwarder.storage = SimpleNamespace(
        get_all_pending=MagicMock(return_value=[]),
        save=MagicMock(),
        reset_pending_retry_backoff=MagicMock(),
    )
    spoiler_entity = type("MessageEntitySpoiler", (), {})()
    oversized_document = SimpleNamespace(size=20 * 1024 * 1024)
    messages = [
        _make_dry_run_message(1, "hello 广告"),
        _make_dry_run_message(2, "normal sibling", grouped_id=99),
        _make_dry_run_message(
            3, "spoiler sibling", grouped_id=99, entities=[spoiler_entity]
        ),
        _make_dry_run_message(
            4,
            "big file",
            document=object(),
            media=SimpleNamespace(document=oversized_document),
        ),
        _make_dry_run_message(5, "紧急通知", grouped_id=42),
    ]
    # Return newest-first like Telegram; dry-run must sort chronologically by id.
    forwarder.client.get_messages.return_value = list(reversed(messages))

    def merge_messages(pairs):
        merged = []
        for channel, msg in pairs:
            if msg.id in (2, 3):
                msg._merge_group_id = "rule-group"
            merged.append((channel, msg))
        return merged

    forwarder.message_merger = SimpleNamespace(merge_messages=merge_messages)

    result = await forwarder.dry_run_channel("@demo", limit=50)

    forwarder.client.get_messages.assert_awaited_once_with("demo", limit=20)
    forwarder.client.download_media.assert_not_awaited()
    forwarder.storage.save.assert_not_called()
    forwarder.storage.reset_pending_retry_backoff.assert_not_called()
    assert result["channel"] == "demo"
    assert result["effective_targets"] == {
        "qq": ["demo:GroupMessage:1"],
        "telegram": "@tgdest",
    }
    assert result["album_merge"] is True
    assert "AI 内容过滤" in result["visual_filters_note"]
    assert result["summary"] == {
        "total": 5,
        "would_forward": 1,
        "would_filter": 4,
        "monitored_hits": 1,
    }
    assert [item["id"] for item in result["items"]] == [1, 2, 3, 4, 5]
    by_id = {item["id"]: item for item in result["items"]}
    assert by_id[1]["decision"] == "filtered"
    assert "命中文本过滤规则" in by_id[1]["reason"]
    assert by_id[2]["merge_group_id"] == "rule-group"
    # Sibling of a spoiler-filtered album item is filtered with the album reason.
    assert by_id[2]["decision"] == "filtered"
    assert by_id[2]["reason"] == "同相册消息命中过滤"
    assert by_id[3]["decision"] == "filtered"
    assert by_id[3]["reason"] == "遮罩/剧透消息"
    assert by_id[4]["decision"] == "filtered"
    assert "文件大小" in by_id[4]["reason"]
    assert by_id[5]["decision"] == "forward"
    assert by_id[5]["monitored"] is True
    assert by_id[5]["text_preview"] == "紧急通知"
    assert by_id[5]["merge_group_id"] is None
    assert by_id[5]["type"] == "文字"


@pytest.mark.asyncio
async def test_dry_run_channel_requires_ready_client():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    forwarder.config = {"forward_config": {}, "source_channels": []}
    forwarder._ensure_client_ready = AsyncMock(return_value=False)

    with pytest.raises(RuntimeError, match="Telegram 客户端未连接或未授权"):
        await forwarder.dry_run_channel("demo")


def test_retry_pending_items_fallback_preserves_delivery_progress():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    storage = SimpleNamespace(
        persistence={
            "channels": {
                "demo": {
                    "pending_queue": [
                        {
                            "id": 1,
                            "retry_count": 3,
                            "next_retry_at": 2000.0,
                            "last_error_type": "timeout",
                            "last_error_code": "E1",
                            "last_tg_target": "@tgdest",
                            "completed_qq_targets": ["aiocqhttp:GroupMessage:1"],
                        },
                        {
                            "id": 2,
                            "retry_count": 1,
                            "next_retry_at": 2000.0,
                            "last_error_type": "refetch_miss",
                            "last_error_code": "",
                            "completed_qq_targets": [],
                        },
                    ]
                },
                "other": {
                    "pending_queue": [
                        {
                            "id": 3,
                            "retry_count": 2,
                            "next_retry_at": 2000.0,
                            "last_error_type": "timeout",
                        }
                    ]
                },
            }
        },
        save=MagicMock(),
    )
    forwarder.storage = storage

    updated = forwarder.retry_pending_items("demo", 1)

    assert updated == 1
    item1 = storage.persistence["channels"]["demo"]["pending_queue"][0]
    item2 = storage.persistence["channels"]["demo"]["pending_queue"][1]
    item3 = storage.persistence["channels"]["other"]["pending_queue"][0]
    assert item1["retry_count"] == 0
    assert item1["next_retry_at"] == 0
    assert item1["last_error_type"] == ""
    assert item1["last_error_code"] == ""
    assert item1["last_tg_target"] == "@tgdest"
    assert item1["completed_qq_targets"] == ["aiocqhttp:GroupMessage:1"]
    assert item2["retry_count"] == 1
    assert item3["retry_count"] == 2
    storage.save.assert_called_once()

    storage.save.reset_mock()
    assert forwarder.retry_pending_items("all", None) == 2
    storage.save.assert_called_once()
    assert item2["retry_count"] == 0
    assert item3["retry_count"] == 0

    storage.save.reset_mock()
    assert forwarder.retry_pending_items("demo", "bad") == 0
    storage.save.assert_not_called()


def test_retry_pending_items_uses_storage_batch_when_available():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    events = []

    @contextmanager
    def batch_save():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    def reset_pending_retry_backoff(channel, msg_ids):
        events.append((channel, msg_ids))
        return 1

    storage = SimpleNamespace(
        persistence={"channels": {"demo": {}, "other": {}}},
        batch_save=batch_save,
        reset_pending_retry_backoff=reset_pending_retry_backoff,
    )
    forwarder.storage = storage

    assert forwarder.retry_pending_items("all", 9) == 2
    assert events == [
        "enter",
        ("demo", [9]),
        ("other", [9]),
        "exit",
    ]


def test_remove_pending_item_fallback_and_missing_item():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    removed_calls = []

    def remove_ids(channel_name, msg_ids):
        removed_calls.append((channel_name, list(msg_ids)))

    storage = SimpleNamespace(
        persistence={
            "channels": {
                "demo": {"pending_queue": [{"id": 1}, {"id": 2}]},
            }
        },
        remove_ids_from_pending=remove_ids,
        save=MagicMock(),
    )
    forwarder.storage = storage

    assert forwarder.remove_pending_item("@demo", 2) is True
    assert removed_calls == [("demo", [2])]
    assert forwarder.remove_pending_item("demo", 999) is False
    assert forwarder.remove_pending_item("", 1) is False
    assert forwarder.remove_pending_item("demo", "bad") is False
    assert removed_calls == [("demo", [2])]


def test_get_queue_items_snapshot_sorts_retrying_first_and_limits():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    pending = [
        {
            "channel": "demo",
            "id": 1,
            "time": 100.0,
            "grouped_id": None,
            "is_monitored": False,
            "retry_count": 0,
            "next_retry_at": 0,
            "last_error_type": "",
            "last_target_session": "",
            "completed_qq_targets": [],
        },
        {
            "channel": "demo",
            "id": 2,
            "time": 200.0,
            "grouped_id": 7,
            "is_monitored": True,
            "retry_count": 2,
            "next_retry_at": 1150.0,
            "last_error_type": "timeout",
            "last_target_session": "aiocqhttp:GroupMessage:1",
            "completed_qq_targets": ["aiocqhttp:GroupMessage:2"],
        },
        {
            "channel": "other",
            "id": 3,
            "time": 300.0,
            "grouped_id": None,
            "is_monitored": False,
            "retry_count": 0,
            "next_retry_at": 0,
            "last_error_type": "",
            "last_target_session": "",
            "completed_qq_targets": [],
        },
        {
            "channel": "other",
            "id": 4,
            "time": 400.0,
            "grouped_id": None,
            "is_monitored": False,
            "retry_count": 0,
            "next_retry_at": 0,
            "last_error_type": "",
            "last_target_session": "",
            "completed_qq_targets": [],
        },
    ]
    forwarder.storage = SimpleNamespace(get_all_pending=MagicMock(return_value=pending))

    snapshot = forwarder.get_queue_items_snapshot(limit=3, now=1000.0)

    assert snapshot["total"] == 4
    assert snapshot["retrying_count"] == 1
    assert [item["id"] for item in snapshot["items"]] == [2, 4, 3]
    retrying = snapshot["items"][0]
    assert retrying["retry_count"] == 2
    assert retrying["retry_in_sec"] == 150.0
    assert retrying["last_error_type"] == "timeout"
    assert retrying["completed_qq_targets"] == ["aiocqhttp:GroupMessage:2"]


@pytest.mark.asyncio
async def test_send_test_message_delegates_to_qq_sender():
    forwarder_module = load_forwarder_module()
    forwarder = forwarder_module.Forwarder.__new__(forwarder_module.Forwarder)
    expected = {
        "target": "aiocqhttp:GroupMessage:1",
        "message_ids": ["1"],
        "text": "hi",
    }
    forwarder.qq_sender = SimpleNamespace(
        send_test_message=AsyncMock(return_value=expected)
    )

    result = await forwarder.send_test_message("123", text="hi")

    forwarder.qq_sender.send_test_message.assert_awaited_once_with("123", text="hi")
    assert result == expected

    forwarder.qq_sender = None
    with pytest.raises(RuntimeError, match="QQ 发送器未初始化"):
        await forwarder.send_test_message("123")
