import asyncio
import math
import re
import time
from contextlib import nullcontext, suppress
from copy import copy as shallow_copy
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from astrbot.api import AstrBotConfig, logger, star
from telethon.tl.types import Message  # type: ignore

from ..common.storage import Storage
from ..common.text_tools import (
    is_numeric_channel_id,
    normalize_telegram_channel_name,
    to_telethon_entity,
)
from .client import TelegramClientWrapper
from .downloader import MediaDownloader
from .filters.content_safety import ContentSafetyFilter
from .filters.message_filter import MessageFilter
from .mergers import MessageMerger
from .recall import RecallRegistry
from .send_report import (
    CaptureReason,
    CheckUpdatesReport,
    PendingMessageKey,
    SendReport,
    SendReportBuilder,
    SendTerminalReason,
)
from .senders.qq import QQSender, QQSendSummary
from .senders.telegram import TelegramSender


@lru_cache(maxsize=512)
def _compile_ascii_keyword_regex(pattern_str: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?<![a-zA-Z0-9]){re.escape(pattern_str)}(?![a-zA-Z0-9])",
        re.IGNORECASE,
    )


@lru_cache(maxsize=512)
def _compile_user_regex(
    pattern: str, flags: int = 0
) -> tuple[re.Pattern[str] | None, re.error | None]:
    try:
        return re.compile(pattern, flags), None
    except re.error as exc:
        return None, exc


def _extract_flood_wait_seconds(exc: Exception) -> int | None:
    """Return a positive FloodWait cooldown when *exc* is a FloodWaitError."""
    is_flood_wait = type(exc).__name__ == "FloodWaitError"
    if not is_flood_wait:
        try:
            from telethon.errors import FloodWaitError
        except Exception:
            FloodWaitError = None
        if FloodWaitError is not None:
            try:
                is_flood_wait = isinstance(exc, FloodWaitError)
            except Exception:
                is_flood_wait = False
    if not is_flood_wait:
        return None
    try:
        seconds = int(getattr(exc, "seconds", 1) or 1)
    except (TypeError, ValueError, OverflowError):
        return 1
    return max(1, seconds)


def _pending_item_key(item: dict) -> PendingMessageKey:
    return item["channel"], item["id"]


def _resolve_album_merge_enabled(forward_cfg: dict) -> bool:
    raw = forward_cfg.get("qq_album_merge")
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in {"false", "0", "no", "n", "off", "关闭", "关", "否"}:
            return False
        if value in {"true", "1", "yes", "y", "on", "开启", "开", "是"}:
            return True
        return True
    return bool(raw)


def _pending_item_keys(items: list[dict]) -> set[PendingMessageKey]:
    return {_pending_item_key(item) for item in items}


def _batch_index_keys(
    batch_meta: list[dict],
    indexes,
) -> set[PendingMessageKey]:
    keys: set[PendingMessageKey] = set()
    for index in indexes:
        if 0 <= index < len(batch_meta):
            meta = batch_meta[index]
            keys.update((meta["channel"], msg_id) for msg_id in meta["ids"])
    return keys


def _merge_delivery_indexes(*values) -> tuple[int, ...]:
    return tuple(dict.fromkeys(index for value in values for index in value))


def _extend_send_summary(
    summary: QQSendSummary,
    *,
    attempted: tuple[int, ...] = (),
    telegram_acked: tuple[int, ...] = (),
    telegram_failed: tuple[int, ...] = (),
) -> QQSendSummary:
    return QQSendSummary(
        acked_batch_indexes=tuple(getattr(summary, "acked_batch_indexes", ())),
        failed_batch_indexes=tuple(getattr(summary, "failed_batch_indexes", ())),
        deferred_batch_indexes=tuple(
            getattr(summary, "deferred_batch_indexes", ())
        ),
        error_types=dict(getattr(summary, "error_types", {})),
        target_sessions=tuple(getattr(summary, "target_sessions", ())),
        target_sessions_by_batch=dict(
            getattr(summary, "target_sessions_by_batch", {})
        ),
        completed_target_sessions=dict(
            getattr(summary, "completed_target_sessions", {})
        ),
        synthetic_ack_batch_indexes=tuple(
            getattr(summary, "synthetic_ack_batch_indexes", ())
        ),
        attempted_batch_indexes=_merge_delivery_indexes(
            getattr(summary, "attempted_batch_indexes", ()),
            attempted,
        ),
        telegram_acked_batch_indexes=_merge_delivery_indexes(
            getattr(summary, "telegram_acked_batch_indexes", ()),
            telegram_acked,
        ),
        telegram_failed_batch_indexes=_merge_delivery_indexes(
            getattr(summary, "telegram_failed_batch_indexes", ()),
            telegram_failed,
        ),
    )


class Forwarder:
    """
    消息转发器核心类 (Monitor + Dispatcher)
    """

    def __init__(
        self,
        context: star.Context,
        config: AstrBotConfig,
        storage: Storage,
        client_wrapper: TelegramClientWrapper,
        plugin_data_dir: Path,
    ):
        self.context = context
        self.config = config
        self.storage = storage
        self.client_wrapper = client_wrapper
        self.client = client_wrapper.client
        self.plugin_data_dir = plugin_data_dir
        self._stopping = False  # 新增停止标志
        self.stats = {
            "forward_success": 0,  # 成功转发的**消息条数**（不是批次）
            "forward_failed": 0,  # 失败的消息条数
            "forward_attempts": 0,  # 尝试转发的总消息条数（成功+失败）
            "acked_messages": 0,
            "failed_messages": 0,
            "deferred_messages": 0,
            "last_reset": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        # 初始化组件
        self.downloader = MediaDownloader(self.client, plugin_data_dir)

        # 初始化发送器与共享的自动撤回注册表
        self.recall_registry = RecallRegistry.from_config(config)
        self.qq_sender = QQSender(
            self.context, config, self.downloader, recall_registry=self.recall_registry
        )
        self.tg_sender = TelegramSender(
            self.client, config, recall_registry=self.recall_registry
        )

        # 初始化过滤器和合并引擎
        self.message_filter = MessageFilter(config)
        self.content_safety_filter = ContentSafetyFilter()
        self.message_merger = MessageMerger(config)

        # 启动时清理孤儿文件
        self._cleanup_orphaned_files()

        # 启动时重置不在配置中的频道的 last_post_id
        active_channels = self._active_source_channel_names()
        logger.debug(f"[Capture] 当前活跃监控频道列表: {active_channels}")
        self.storage.reset_inactive_channels(active_channels)

        # 任务锁，防止重入 (Key: ChannelName)
        self._channel_locks = {}
        # 上次检查时间 (Key: ChannelName)
        self._channel_last_check = {}
        self._channel_flood_wait_until: dict[str, float] = {}
        self._channel_health: dict[str, dict] = {}
        # 全局发送锁，确保所有频道的消息按顺序发送，避免交错
        self._global_send_lock = asyncio.Lock()
        # 发送任务锁，避免定时发送与立即发送并发执行导致重复发送
        self._send_dispatch_lock = asyncio.Lock()
        self._queue_clear_generation = 0
        self._queue_clear_active = False
        self._active_send_tasks: set[asyncio.Task] = set()
        self._active_tasks: set[asyncio.Task] = set()
        self._shutdown_complete = asyncio.Event()
        self._shutdown_complete.set()
        self._content_safety_calls_remaining = 0

        # 缓存频道标题 (Key: ChannelUsername, Value: Title)
        self._channel_titles_cache = {}

    def reload_runtime_config(self) -> None:
        """刷新依赖配置快照的运行时组件。"""
        self.message_filter = MessageFilter(self.config)
        self.message_merger = MessageMerger(self.config)
        recall_registry = getattr(self, "recall_registry", None)
        reconfigure = getattr(recall_registry, "reconfigure_from_config", None)
        if callable(reconfigure):
            reconfigure(self.config)
        active_channels = self._active_source_channel_names()
        self.storage.reset_inactive_channels(active_channels)
        logger.info("[Forwarder] 运行时配置组件已刷新。")

    def _active_source_channel_names(self) -> list[str]:
        """Return normalized active source channel names from current config."""
        active_channels = []
        for channel_cfg in self.config.get("source_channels", []):
            if not isinstance(channel_cfg, dict):
                continue
            channel_name = normalize_telegram_channel_name(
                channel_cfg.get("channel_username", "")
            )
            if channel_name:
                active_channels.append(channel_name)
        return active_channels

    def _get_channel_lock(self, channel_name: str) -> asyncio.Lock:
        if channel_name not in self._channel_locks:
            self._channel_locks[channel_name] = asyncio.Lock()
        return self._channel_locks[channel_name]

    def _storage_batch(self):
        batch_save = getattr(self.storage, "batch_save", None)
        if callable(batch_save):
            return batch_save()
        return nullcontext()

    @staticmethod
    def _normalize_optional_queue_channel(channel: str | None) -> str | None:
        raw = str(channel or "").strip()
        if not raw or raw.lower() == "all":
            return None
        return normalize_telegram_channel_name(raw)

    def get_queue_items_snapshot(
        self, limit: int = 50, now: float | None = None
    ) -> dict[str, object]:
        """Return a read-only snapshot of pending queue items."""
        current_ts = time.time() if now is None else float(now)
        try:
            parsed_limit = int(limit)
        except (TypeError, ValueError):
            parsed_limit = 50
        parsed_limit = max(1, min(500, parsed_limit))
        try:
            all_pending = list(self.storage.get_all_pending() or [])
        except Exception:
            all_pending = []

        retrying_count = 0
        items: list[dict[str, object]] = []
        for raw in all_pending:
            if not isinstance(raw, dict):
                continue
            try:
                retry_count = int(raw.get("retry_count", 0) or 0)
            except (TypeError, ValueError):
                retry_count = 0
            try:
                next_retry_at = float(raw.get("next_retry_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                next_retry_at = 0.0
            try:
                item_time = float(raw.get("time", 0.0) or 0.0)
            except (TypeError, ValueError):
                item_time = 0.0
            is_retrying = retry_count > 0 or next_retry_at > current_ts
            if is_retrying:
                retrying_count += 1
            items.append(
                {
                    "channel": raw.get("channel", ""),
                    "id": raw.get("id"),
                    "time": item_time,
                    "grouped_id": raw.get("grouped_id"),
                    "is_monitored": bool(raw.get("is_monitored", False)),
                    "retry_count": retry_count,
                    "next_retry_at": next_retry_at,
                    "retry_in_sec": max(0.0, next_retry_at - current_ts),
                    "last_error_type": str(raw.get("last_error_type", "") or ""),
                    "last_target_session": str(
                        raw.get("last_target_session", "") or ""
                    ),
                    "completed_qq_targets": list(
                        raw.get("completed_qq_targets", []) or []
                    ),
                    "_is_retrying": is_retrying,
                }
            )
        items.sort(
            key=lambda item: (
                0 if item.get("_is_retrying") else 1,
                -float(item.get("time", 0.0) or 0.0),
            )
        )
        trimmed = []
        for item in items[:parsed_limit]:
            item.pop("_is_retrying", None)
            trimmed.append(item)
        return {
            "total": len(all_pending),
            "retrying_count": retrying_count,
            "items": trimmed,
        }

    def retry_pending_items(
        self, channel: str | None = None, msg_id: int | None = None
    ) -> int:
        """Clear retry backoff for pending items while preserving partial sends."""
        normalized_channel = self._normalize_optional_queue_channel(channel)
        normalized_msg_id: int | None = None
        if msg_id is not None and str(msg_id).strip() != "":
            try:
                normalized_msg_id = int(msg_id)
            except (TypeError, ValueError):
                return 0
        storage = self.storage
        reset_backoff = getattr(storage, "reset_pending_retry_backoff", None)
        if callable(reset_backoff):
            if normalized_channel is None:
                channels: list[str] = []
                persistence = getattr(storage, "persistence", None)
                if isinstance(persistence, dict):
                    stored_channels = persistence.get("channels", {})
                    if isinstance(stored_channels, dict):
                        channels = [str(name) for name in stored_channels.keys()]
                if not channels:
                    try:
                        channels = list(
                            dict.fromkeys(
                                str(item.get("channel"))
                                for item in storage.get_all_pending()
                                if item.get("channel")
                            )
                        )
                    except Exception:
                        channels = []
            else:
                channels = [normalized_channel]
            updated = 0
            with self._storage_batch():
                for channel_name in channels:
                    updated += int(
                        reset_backoff(
                            channel_name,
                            [normalized_msg_id]
                            if normalized_msg_id is not None
                            else None,
                        )
                        or 0
                    )
            return updated

        def _reset_item(item: dict) -> bool:
            if normalized_msg_id is not None and item.get("id") != normalized_msg_id:
                return False
            if not (
                item.get("retry_count", 0)
                or item.get("next_retry_at", 0)
                or item.get("last_error_type", "")
                or item.get("last_error_code", "")
            ):
                return False
            item.update(
                {
                    "retry_count": 0,
                    "next_retry_at": 0,
                    "last_error_type": "",
                    "last_error_code": "",
                }
            )
            return True

        updated = 0
        persistence = getattr(storage, "persistence", None)
        if isinstance(persistence, dict) and isinstance(
            persistence.get("channels"), dict
        ):
            for ch_name, channel_data in persistence["channels"].items():
                if normalized_channel is not None and ch_name != normalized_channel:
                    continue
                if not isinstance(channel_data, dict):
                    continue
                for item in channel_data.get("pending_queue", []):
                    if isinstance(item, dict) and _reset_item(item):
                        updated += 1
        elif callable(getattr(storage, "get_channel_data", None)):
            data = (
                storage.get_channel_data(normalized_channel)
                if normalized_channel is not None
                else {}
            )
            if isinstance(data, dict):
                for item in data.get("pending_queue", []):
                    if isinstance(item, dict) and _reset_item(item):
                        updated += 1
        elif isinstance(getattr(storage, "pending", None), list):
            for item in storage.pending:
                if not isinstance(item, dict):
                    continue
                if (
                    normalized_channel is not None
                    and item.get("channel") != normalized_channel
                ):
                    continue
                if _reset_item(item):
                    updated += 1
        if updated and callable(getattr(storage, "save", None)):
            storage.save()
        return updated

    def remove_pending_item(self, channel: str, msg_id: int) -> bool:
        """Remove a single pending item from a channel queue."""
        normalized_channel = normalize_telegram_channel_name(
            str(channel or "").strip()
        )
        if not normalized_channel:
            return False
        try:
            normalized_msg_id = int(msg_id)
        except (TypeError, ValueError):
            return False

        storage = self.storage
        remover = getattr(storage, "remove_pending_item", None)
        if callable(remover):
            with self._storage_batch():
                return bool(remover(normalized_channel, normalized_msg_id))

        remove_ids = getattr(storage, "remove_ids_from_pending", None)
        if not callable(remove_ids):
            return False
        exists = False
        get_data = getattr(storage, "get_channel_data", None)
        if callable(get_data):
            data = get_data(normalized_channel)
            if isinstance(data, dict):
                exists = any(
                    isinstance(item, dict) and item.get("id") == normalized_msg_id
                    for item in data.get("pending_queue", [])
                )
        if not exists:
            persistence = getattr(storage, "persistence", None)
            if isinstance(persistence, dict):
                channel_data = (
                    persistence.get("channels", {}) or {}
                ).get(normalized_channel)
                if isinstance(channel_data, dict):
                    exists = any(
                        isinstance(item, dict)
                        and item.get("id") == normalized_msg_id
                        for item in channel_data.get("pending_queue", [])
                    )
        if not exists:
            return False
        with self._storage_batch():
            remove_ids(normalized_channel, [normalized_msg_id])
        return True

    @staticmethod
    def _message_type_label(msg: Message) -> str:
        if getattr(msg, "photo", None):
            return "图片"
        if getattr(msg, "video", None):
            return "视频"
        if getattr(msg, "voice", None) or getattr(msg, "audio", None):
            return "音频"
        if getattr(msg, "document", None):
            return "文件"
        return "文字"

    @staticmethod
    def _message_declared_file_size(msg: Message) -> int:
        media = getattr(msg, "media", None)
        document = getattr(media, "document", None) if media else None
        if document is not None and hasattr(document, "size"):
            try:
                return int(getattr(document, "size", 0) or 0)
            except (TypeError, ValueError):
                pass
        file_obj = getattr(msg, "file", None)
        if file_obj is not None and hasattr(file_obj, "size"):
            try:
                return int(getattr(file_obj, "size", 0) or 0)
            except (TypeError, ValueError):
                return 0
        return 0

    async def dry_run_channel(
        self, channel_name: str, limit: int = 10
    ) -> dict[str, object]:
        """Read-only preview of how latest channel messages would be handled."""
        channel = normalize_telegram_channel_name(str(channel_name or "").strip())
        if not channel:
            raise ValueError("频道名不能为空")
        try:
            parsed_limit = int(limit)
        except (TypeError, ValueError):
            parsed_limit = 10
        limit = max(1, min(20, parsed_limit))

        if not await self._ensure_client_ready():
            raise RuntimeError("Telegram 客户端未连接或未授权")

        effective_cfg = self._get_effective_config(channel)
        global_cfg = self.config.get("forward_config", {})

        raw_messages = await self.client.get_messages(
            to_telethon_entity(channel), limit=limit
        )
        if raw_messages is None:
            raw_messages = []
        elif not isinstance(raw_messages, list):
            raw_messages = [raw_messages]
        messages = [
            msg
            for msg in raw_messages
            if msg is not None and getattr(msg, "id", None) is not None
        ]
        messages.sort(key=lambda msg: msg.id)

        copies = [shallow_copy(msg) for msg in messages]
        merged_pairs = self.message_merger.merge_messages(
            [(channel, msg) for msg in copies]
        )
        merge_group_by_id: dict[object, object] = {}
        for _, merged_msg in merged_pairs:
            msg_id = getattr(merged_msg, "id", None)
            if msg_id is not None:
                merge_group_by_id[msg_id] = getattr(
                    merged_msg, "_merge_group_id", None
                )

        forward_types = set(effective_cfg.get("forward_types", []))
        max_file_size = effective_cfg.get("max_file_size", 0) or 0
        filter_spoiler = bool(effective_cfg.get("filter_spoiler_messages", False))

        prelim: list[dict[str, object]] = []
        album_filter_reasons: dict[object, str] = {}
        for msg in messages:
            msg_type = self._message_type_label(msg)
            decision = "forward"
            reason = ""
            if msg_type not in forward_types:
                decision, reason = "filtered", f"类型 {msg_type} 不在转发类型中"
            elif max_file_size and msg_type != "图片":
                if self._message_declared_file_size(msg) > max_file_size * 1024 * 1024:
                    decision, reason = (
                        "filtered",
                        f"文件大小超过限制 ({max_file_size} MB)",
                    )
            if (
                decision == "forward"
                and filter_spoiler
                and self._is_spoiler_message(msg)
            ):
                decision, reason = "filtered", "遮罩/剧透消息"
            if decision == "forward" and self._is_text_filter_matched(
                msg, effective_cfg
            ):
                decision, reason = "filtered", "命中文本过滤规则"

            grouped_id = getattr(msg, "grouped_id", None)
            if (
                grouped_id
                and decision == "filtered"
                and reason in ("遮罩/剧透消息", "命中文本过滤规则")
            ):
                album_filter_reasons.setdefault(grouped_id, reason)

            preview = self._build_message_search_text(msg).strip()
            preview = re.sub(r"\s+", " ", preview)
            if len(preview) > 80:
                preview = preview[:77] + "..."
            msg_date = getattr(msg, "date", None)
            if isinstance(msg_date, datetime):
                date_value: float = msg_date.timestamp()
            elif isinstance(msg_date, (int, float)):
                date_value = float(msg_date)
            else:
                date_value = 0.0
            prelim.append(
                {
                    "id": msg.id,
                    "date": date_value,
                    "type": msg_type,
                    "text_preview": preview,
                    "grouped_id": grouped_id,
                    "merge_group_id": merge_group_by_id.get(msg.id),
                    "monitored": bool(
                        self._is_monitor_matched(msg, effective_cfg)
                    ),
                    "decision": decision,
                    "reason": reason,
                }
            )

        for item in prelim:
            if item["decision"] == "filtered":
                continue
            grouped_id = item.get("grouped_id")
            if grouped_id and grouped_id in album_filter_reasons:
                item["decision"] = "filtered"
                item["reason"] = "同相册消息命中过滤"

        summary = {
            "total": len(prelim),
            "would_forward": sum(
                1 for item in prelim if item["decision"] == "forward"
            ),
            "would_filter": sum(
                1 for item in prelim if item["decision"] == "filtered"
            ),
            "monitored_hits": sum(1 for item in prelim if item["monitored"]),
        }

        visual_enabled = []
        if global_cfg.get("ai_filter_enabled", False):
            visual_enabled.append("AI 内容过滤")
        if global_cfg.get("qr_filter_enabled", False):
            visual_enabled.append("本地二维码过滤")
        if effective_cfg.get("filter_qr_code_images", False):
            visual_enabled.append("二维码图片过滤")
        visual_filters_note = (
            "已启用视觉相关过滤（"
            + "、".join(visual_enabled)
            + "）；Dry-Run 不下载媒体、不调用 AI 或二维码检测，实际发送时才会执行。"
            if visual_enabled
            else ""
        )

        return {
            "channel": channel,
            "effective_targets": {
                "qq": list(
                    effective_cfg.get("effective_target_qq_sessions", []) or []
                ),
                "telegram": str(self.config.get("target_channel", "") or "").strip(),
            },
            "album_merge": bool(_resolve_album_merge_enabled(global_cfg)),
            "visual_filters_note": visual_filters_note,
            "summary": summary,
            "items": prelim,
        }

    async def send_test_message(
        self, target: str, text: str | None = None
    ) -> dict[str, object]:
        """Delegate a diagnostic send to the QQ sender."""
        qq_sender = getattr(self, "qq_sender", None)
        send_test = getattr(qq_sender, "send_test_message", None)
        if not callable(send_test):
            raise RuntimeError("QQ 发送器未初始化")
        return await send_test(target, text=text)

    def _sync_client_refs(self):
        """保持 Forwarder 内部 client 引用与 wrapper 最新 client 一致。"""
        latest = self.client_wrapper.client
        if not latest:
            return
        if self.client is latest:
            return
        self.client = latest
        self.downloader.client = latest
        self.tg_sender.client = latest

    def _track_current_task(self) -> None:
        task = asyncio.current_task()
        if task is None or task in self._active_tasks:
            return

        self._active_tasks.add(task)
        self._shutdown_complete.clear()

        def _cleanup(done_task: asyncio.Task) -> None:
            self._active_tasks.discard(done_task)
            if not self._active_tasks:
                self._shutdown_complete.set()

        task.add_done_callback(_cleanup)

    def _queue_clear_stale(self, generation: int) -> bool:
        return self._queue_clear_active or generation != self._queue_clear_generation

    def _track_active_send_task(self) -> None:
        task = asyncio.current_task()
        if task is None or task in self._active_send_tasks:
            return

        self._active_send_tasks.add(task)

        def _cleanup(done_task: asyncio.Task) -> None:
            self._active_send_tasks.discard(done_task)

        task.add_done_callback(_cleanup)

    def request_stop(self) -> int:
        """Request runtime stop and cancel in-flight send tasks."""
        self._stopping = True
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None

        cancelled_count = 0
        for task in list(self._active_send_tasks):
            if task is current_task or task.done():
                continue
            task.cancel()
            cancelled_count += 1
        if cancelled_count:
            logger.info(f"[Forwarder] 已请求取消 {cancelled_count} 个在途发送任务。")
        return cancelled_count

    def _request_queue_clear(self) -> int:
        self._queue_clear_generation += 1
        current_task = asyncio.current_task()
        cancelled_count = 0
        for task in list(self._active_send_tasks):
            if task is current_task or task.done():
                continue
            task.cancel()
            cancelled_count += 1
        if cancelled_count:
            logger.info(f"[Queue] 已请求取消 {cancelled_count} 个在途发送任务。")
        return cancelled_count

    def _configured_channel_names(self) -> list[str]:
        channels: list[str] = []
        seen: set[str] = set()
        for cfg in self.config.get("source_channels", []):
            if not isinstance(cfg, dict):
                continue
            channel_name = normalize_telegram_channel_name(
                str(cfg.get("channel_username", ""))
            )
            if not channel_name or channel_name in seen:
                continue
            channels.append(channel_name)
            seen.add(channel_name)
        return channels

    async def _latest_message_id(self, channel_name: str) -> int | None:
        if not await self._ensure_client_ready():
            return None
        try:
            messages = await self.client.get_messages(
                to_telethon_entity(channel_name), limit=1
            )
        except Exception as e:
            logger.warning(f"[Queue] 获取 {channel_name} 最新消息 ID 失败: {e}")
            return None
        if not messages:
            return 0
        latest = messages[0] if isinstance(messages, list) else messages
        return getattr(latest, "id", None)

    async def _fast_forward_channels(self, channels: list[str]) -> dict:
        result = {"updated": 0, "failed": []}
        changed = False
        for channel_name in channels:
            latest_id = await self._latest_message_id(channel_name)
            if latest_id is None:
                result["failed"].append(channel_name)
                continue
            channel_data = self.storage.get_channel_data(channel_name)
            if channel_data.get("last_post_id", 0) != latest_id:
                channel_data["last_post_id"] = latest_id
                changed = True
            result["updated"] += 1
        if changed:
            self.storage.save()
        return result

    async def clear_pending_queue(self, target: str | None = "all") -> dict:
        """清空待发送队列，并让在途抓取/发送批次失效。"""
        raw_target = (target or "all").strip()
        clear_all = raw_target.lower() in ("", "all")

        self._queue_clear_active = True
        try:
            cancelled = self._request_queue_clear()
            if clear_all:
                old_len = len(self.storage.get_all_pending())
                for channel_data in self.storage.persistence.get(
                    "channels", {}
                ).values():
                    channel_data["pending_queue"] = []
                fast_forward_channels = self._configured_channel_names()
            else:
                channel_name = normalize_telegram_channel_name(raw_target)
                channel_data = self.storage.get_channel_data(channel_name)
                old_len = len(channel_data.get("pending_queue", []))
                channel_data["pending_queue"] = []
                fast_forward_channels = [channel_name]

            self.storage.save()
            fast_forward = await self._fast_forward_channels(fast_forward_channels)
            failed_count = len(fast_forward["failed"])
            logger.info(
                f"[Queue] 已清空{'所有频道' if clear_all else raw_target}待发送队列 "
                f"({old_len} 条)，取消在途发送 {cancelled} 个，"
                f"更新最新 ID {fast_forward['updated']} 个"
                f"{f'，失败 {failed_count} 个' if failed_count else ''}。"
            )
            return {
                "target": "all" if clear_all else fast_forward_channels[0],
                "cleared": old_len,
                "cancelled_sends": cancelled,
                "fast_forwarded": fast_forward["updated"],
                "fast_forward_failed": fast_forward["failed"],
            }
        finally:
            self._queue_clear_active = False

    async def _ensure_client_ready(self) -> bool:
        """确保 client 可用且已连接。"""
        self._sync_client_refs()
        if not self.client_wrapper or not self.client_wrapper.client:
            return False
        try:
            ok = await self.client_wrapper.ensure_connected()
            if ok:
                self._sync_client_refs()
            return ok
        except Exception as e:
            logger.error(f"[Forwarder] reconnect failed: {e}")
            return False

    async def _get_display_name(self, channel_name: str) -> str:
        """获取频道显示名称"""
        forward_cfg = self.config.get("forward_config", {})
        use_title = forward_cfg.get("use_channel_title", True)

        if not use_title:
            return (
                channel_name
                if is_numeric_channel_id(channel_name)
                else f"@{channel_name}"
            )

        # 尝试从缓存获取
        if channel_name in self._channel_titles_cache:
            return self._channel_titles_cache[channel_name]

        # 尝试从 Telegram 获取
        try:
            entity = await self.client.get_entity(to_telethon_entity(channel_name))
            title = getattr(entity, "title", channel_name)
            self._channel_titles_cache[channel_name] = title
            return title
        except Exception as e:
            logger.warning(f"[Capture] 无法获取频道 {channel_name} 的标题: {e}")
            return (
                channel_name
                if is_numeric_channel_id(channel_name)
                else f"@{channel_name}"
            )

    def _get_channel_raw_cfg(self, channel_name: str) -> dict:
        channels_config = self.config.get("source_channels", [])
        channel_name_norm = normalize_telegram_channel_name(channel_name)
        for cfg in channels_config:
            if (
                normalize_telegram_channel_name(cfg.get("channel_username", ""))
                == channel_name_norm
            ):
                return cfg
        return {}

    @staticmethod
    def _is_keyword_matched(pattern_str: str, text: str) -> bool:
        if not pattern_str or not text:
            return False
        pattern_str = pattern_str.lower().strip()
        if not pattern_str:
            return False
        if pattern_str.isascii():
            return bool(_compile_ascii_keyword_regex(pattern_str).search(text))
        return pattern_str in text

    @staticmethod
    def _build_message_search_text(msg: Message) -> str:
        text_content = msg.text or ""
        button_text = ""
        if msg.reply_markup and hasattr(msg.reply_markup, "rows"):
            button_parts = []
            for row in msg.reply_markup.rows:
                for btn in row.buttons:
                    if hasattr(btn, "text") and btn.text:
                        button_parts.append(btn.text)
            button_text = " ".join(button_parts)
        return f"{text_content} {button_text}".strip()

    @staticmethod
    def _is_spoiler_message(msg: Message) -> bool:
        entities = getattr(msg, "entities", None) or []
        has_text_spoiler = any(
            getattr(entity, "__class__", type(entity)).__name__
            == "MessageEntitySpoiler"
            for entity in entities
        )

        media = getattr(msg, "media", None)
        has_media_spoiler = bool(getattr(media, "spoiler", False))
        if not has_media_spoiler:
            has_media_spoiler = bool(
                getattr(getattr(msg, "photo", None), "spoiler", False)
            )
        if not has_media_spoiler:
            has_media_spoiler = bool(
                getattr(getattr(msg, "document", None), "spoiler", False)
            )

        return has_text_spoiler or has_media_spoiler

    @staticmethod
    def _positive_int(value, fallback: int, minimum: int = 1) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            parsed = fallback
        return max(minimum, parsed)

    @staticmethod
    def _message_age_seconds(msg: Message) -> float:
        msg_date = getattr(msg, "date", None)
        if not isinstance(msg_date, datetime):
            return float("inf")
        if msg_date.tzinfo is None:
            msg_date = msg_date.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc).timestamp() - msg_date.timestamp()

    async def _prepare_album_boundaries(
        self, channel_name: str, messages: list[Message], msg_limit: int
    ) -> list[Message]:
        """避免把刚到达或被上限截断的 Telegram 相册半组入队。"""
        if not messages:
            return messages

        grouped_tail = getattr(messages[-1], "grouped_id", None)
        if not grouped_tail:
            return messages

        forward_cfg = self.config.get("forward_config", {})
        settle_seconds = self._positive_int(
            forward_cfg.get("album_settle_seconds", 8), 8, minimum=0
        )
        lookahead_limit = self._positive_int(
            forward_cfg.get("album_lookahead_limit", 20), 20
        )
        fetch_limit = self._positive_int(msg_limit, 20)

        if self._message_age_seconds(messages[-1]) < settle_seconds:
            tail_start_index = len(messages) - 1
            while (
                tail_start_index > 0
                and getattr(messages[tail_start_index - 1], "grouped_id", None)
                == grouped_tail
            ):
                tail_start_index -= 1
            stable_messages = messages[:tail_start_index]
            logger.info(
                f"[Merge] 频道 {channel_name} 最新相册 {grouped_tail} 仍在到达窗口内，暂缓 {len(messages) - len(stable_messages)} 条。"
            )
            return stable_messages

        if len(messages) < fetch_limit:
            return messages

        known_ids = {msg.id for msg in messages}
        max_id = max(known_ids)
        extra_messages = []
        try:
            async for message in self.client.iter_messages(
                entity=to_telethon_entity(channel_name),
                reverse=True,
                min_id=max_id,
                limit=lookahead_limit,
            ):
                if not isinstance(message, Message) or not message.id:
                    continue
                if getattr(message, "grouped_id", None) != grouped_tail:
                    break
                if message.id in known_ids:
                    continue
                extra_messages.append(message)
                known_ids.add(message.id)
        except Exception as e:
            logger.debug(f"[Merge] 频道 {channel_name} 相册边界补拉失败: {e}")

        if extra_messages:
            logger.info(
                f"[Merge] 频道 {channel_name} 相册 {grouped_tail} 因批次上限被截断，已补拉 {len(extra_messages)} 条。"
            )
            messages = [*messages, *extra_messages]
            if len(extra_messages) >= lookahead_limit:
                tail_start_index = len(messages) - 1
                while (
                    tail_start_index > 0
                    and getattr(messages[tail_start_index - 1], "grouped_id", None)
                    == grouped_tail
                ):
                    tail_start_index -= 1
                stable_messages = messages[:tail_start_index]
                logger.info(
                    f"[Merge] 频道 {channel_name} 相册 {grouped_tail} 补拉达到上限 {lookahead_limit}，暂缓 {len(messages) - len(stable_messages)} 条。"
                )
                return stable_messages

        return messages

    def _is_monitor_matched(self, msg: Message, effective_cfg: dict) -> bool:
        monitor_keywords = effective_cfg.get("monitor_keywords", [])
        monitor_patterns = effective_cfg.get("monitor_regex_patterns", [])
        if not monitor_keywords and not monitor_patterns:
            return False

        full_check_text = self._build_message_search_text(msg)
        check_text_lower = full_check_text.lower()

        for kw in monitor_keywords:
            if self._is_keyword_matched(kw, check_text_lower):
                return True

        for pattern in monitor_patterns:
            if not pattern:
                continue
            compiled, regex_error = _compile_user_regex(
                pattern, re.IGNORECASE | re.DOTALL
            )
            if regex_error is not None:
                logger.error(f"[Monitor] 非法正则表达式 '{pattern}': {regex_error}")
                continue
            if compiled.search(full_check_text):
                return True
        return False

    def _is_text_filter_matched(self, msg: Message, effective_cfg: dict) -> bool:
        full_check_text = self._build_message_search_text(msg)
        should_skip = False
        check_text_lower = full_check_text.lower()

        filter_keywords = effective_cfg["filter_keywords"]
        if filter_keywords:
            for kw in filter_keywords:
                if self._is_keyword_matched(kw, check_text_lower):
                    logger.info(f"[Filter] 消息 {msg.id} 命中关键词 '{kw}'")
                    return True

        patterns = effective_cfg.get("filter_regex_patterns", [])

        for pattern in patterns:
            if pattern:
                compiled, regex_error = _compile_user_regex(
                    pattern, re.IGNORECASE | re.DOTALL
                )
                if regex_error is not None:
                    logger.error(
                        f"[Filter] 非法正则表达式 '{pattern}': {regex_error}"
                    )
                    continue
                if compiled.search(full_check_text):
                    logger.info(
                        f"[Filter] 消息 {msg.id} 命中正则匹配: {pattern[:30]}..."
                    )
                    should_skip = True
                    break

        return should_skip

    @staticmethod
    def _content_safety_max_image_bytes(config: dict) -> int:
        try:
            max_image_mb = int(config.get("content_filter_max_image_mb") or 5)
        except (TypeError, ValueError):
            max_image_mb = 5
        return max(1, max_image_mb) * 1024 * 1024

    @classmethod
    def _needs_content_safety_image_bytes(cls, msg: Message, config: dict) -> bool:
        if not (
            config.get("ai_filter_enabled", False)
            or config.get("qr_filter_enabled", False)
        ):
            return False
        mime_type = str(getattr(getattr(msg, "file", None), "mime_type", "") or "")
        if not (getattr(msg, "photo", None) or mime_type.startswith("image/")):
            return False
        max_bytes = cls._content_safety_max_image_bytes(config)
        declared_size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
        return declared_size <= max_bytes

    async def _prefetch_filter_image_bytes(
        self, msg: Message, effective_cfg: dict, forward_cfg: dict
    ) -> bytes | None:
        needs_content_safety_bytes = self._needs_content_safety_image_bytes(
            msg, forward_cfg
        )
        needs_qr_code_bytes = bool(
            effective_cfg.get("filter_qr_code_images", False)
            and getattr(msg, "photo", None)
        )
        if not needs_content_safety_bytes and not needs_qr_code_bytes:
            return None
        try:
            image_bytes = await self.client.download_media(msg, file=bytes)
            return image_bytes or b""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info(
                f"[ContentSafety] 消息 {getattr(msg, 'id', '?')} 图片读取失败: {type(exc).__name__}"
            )
            return b""

    async def _is_content_safety_matched(
        self, msg: Message, prefetched_image_bytes: bytes | None = None
    ) -> bool:
        config = self.config.get("forward_config", {})
        if not config.get("ai_filter_enabled", False) and not config.get(
            "qr_filter_enabled", False
        ):
            return False

        image_bytes = None
        max_bytes = None
        mime_type = str(getattr(getattr(msg, "file", None), "mime_type", "") or "")
        is_image = bool(getattr(msg, "photo", None)) or mime_type.startswith("image/")
        if is_image:
            max_bytes = self._content_safety_max_image_bytes(config)
            declared_size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
            if declared_size > max_bytes:
                logger.info(
                    f"[ContentSafety] 消息 {msg.id} 图片超过分析大小限制，跳过视觉过滤。"
                )
                is_image = False

        if is_image:
            if prefetched_image_bytes is None:
                try:
                    image_bytes = await self.client.download_media(msg, file=bytes)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.info(
                        f"[ContentSafety] 消息 {msg.id} 图片读取失败: {type(exc).__name__}"
                    )
                    image_bytes = None
            else:
                image_bytes = prefetched_image_bytes or None
            if image_bytes and max_bytes is not None and len(image_bytes) > max_bytes:
                logger.info(
                    f"[ContentSafety] 消息 {msg.id} 图片超过分析大小限制，跳过视觉过滤。"
                )
                image_bytes = None

        qr_result = {"filter": False, "msg": "二维码过滤未启用"}
        if config.get("qr_filter_enabled", False):
            qr_result = await asyncio.to_thread(
                self.content_safety_filter.check_qr, image_bytes or b"", config
            )
        if qr_result["filter"]:
            logger.info(f"[ContentSafety] 消息 {msg.id} 已过滤: {qr_result['msg']}")
            return True

        content_safety_config = config
        if config.get("ai_filter_enabled", False):
            remaining = getattr(
                self,
                "_content_safety_calls_remaining",
                self._positive_int(config.get("ai_filter_max_calls_per_cycle", 5), 5),
            )
            if remaining <= 0:
                logger.info(
                    "[ContentSafety] 本轮 AI 分析预算已用尽，仅继续本地二维码检测。"
                )
                content_safety_config = {**config, "ai_filter_enabled": False}
            else:
                self._content_safety_calls_remaining = remaining - 1

        result = await self.content_safety_filter.check_ai(
            self._build_message_search_text(msg), image_bytes, content_safety_config
        )
        if result["filter"]:
            logger.info(f"[ContentSafety] 消息 {msg.id} 已过滤: {result['msg']}")
            return True
        return False

    def _get_effective_config(self, channel_name: str):
        """
        获取有效配置 (分过滤原则: 全局与频道配置均需符合)
        """
        # 1. 获取全局配置
        global_cfg = self.config.get("forward_config", {})

        # 2. 获取该频道的特定配置
        channel_cfg = self._get_channel_raw_cfg(channel_name)

        # 3. 核心过滤项交集逻辑 ( Strictest Policy )

        # 3.1 转发类型 (交集)
        g_types = set(
            global_cfg.get("forward_types", ["文字", "图片", "视频", "音频", "文件"])
        )
        c_types = set(
            channel_cfg.get("forward_types", ["文字", "图片", "视频", "音频", "文件"])
        )
        forward_types = list(g_types.intersection(c_types))

        # 3.2 文件大小限制 (取非零最小值)
        g_max = global_cfg.get("max_file_size", 0)
        c_max = channel_cfg.get("max_file_size", 0)
        if g_max > 0 and c_max > 0:
            max_file_size = min(g_max, c_max)
        else:
            max_file_size = g_max or c_max

        # 3.3 关键词与正则
        ignore_global_text_filters = channel_cfg.get("ignore_global_filters", False)

        g_filter_keywords = global_cfg.get("filter_keywords", [])
        c_filter_keywords = channel_cfg.get("filter_keywords", [])

        if ignore_global_text_filters:
            filter_keywords = c_filter_keywords
        else:
            filter_keywords = list(set(g_filter_keywords + c_filter_keywords))

        filter_patterns = []
        g_regex = global_cfg.get("filter_regex", "").strip()
        c_regex = channel_cfg.get("filter_regex", "").strip()

        if not ignore_global_text_filters and g_regex:
            filter_patterns.append(g_regex)
        if c_regex:
            filter_patterns.append(c_regex)

        # 3.4 监听关键词与监听正则 (并集监听：命中任何一个都触发立即转发)
        monitor_keywords = list(
            set(
                global_cfg.get("monitor_keywords", [])
                + channel_cfg.get("monitor_keywords", [])
            )
        )
        monitor_patterns = []
        if global_cfg.get("monitor_regex"):
            monitor_patterns.append(global_cfg["monitor_regex"])
        if channel_cfg.get("monitor_regex"):
            monitor_patterns.append(channel_cfg["monitor_regex"])

        # 3.5 发送间隔与检测间隔
        check_interval = channel_cfg.get("check_interval") or global_cfg.get(
            "check_interval", 60
        )
        send_interval = global_cfg.get("send_interval", 60)

        # 3.6 查重开关（目前只支持全局控制）
        enable_deduplication = global_cfg.get("enable_deduplication", True)

        # 3.7 优先级校验 (小于 1 视作 0)
        priority = channel_cfg.get("priority", 0)
        if priority < 1:
            priority = 0

        # 3.8 媒体文本排除 & 剧透过滤
        exclude_text_on_media = channel_cfg.get(
            "exclude_text_on_media", "继承全局"
        ) == "开启" or (
            channel_cfg.get("exclude_text_on_media", "继承全局") == "继承全局"
            and global_cfg.get("exclude_text_on_media", False)
        )

        filter_spoiler_messages = channel_cfg.get(
            "filter_spoiler_messages", "继承全局"
        ) == "开启" or (
            channel_cfg.get("filter_spoiler_messages", "继承全局") == "继承全局"
            and global_cfg.get("filter_spoiler_messages", False)
        )

        filter_qr_code_images = channel_cfg.get(
            "filter_qr_code_images", "继承全局"
        ) == "开启" or (
            channel_cfg.get("filter_qr_code_images", "继承全局") == "继承全局"
            and global_cfg.get("filter_qr_code_images", False)
        )

        # 3.9 Markdown 链接剥离规则
        strip_global = global_cfg.get("strip_markdown_links", False)
        strip_channel_raw = channel_cfg.get("strip_markdown_links", "继承全局")

        if strip_channel_raw == "开启":
            strip_markdown_links = True
        elif strip_channel_raw == "关闭":
            strip_markdown_links = False
        else:
            strip_markdown_links = strip_global

        channel_specific_targets = channel_cfg.get("target_qq_sessions", [])
        if channel_specific_targets:  # 非空列表 → 使用频道专属配置
            effective_qq_targets = channel_specific_targets
            has_exclusive_qq_targets = True
            # 是否为专属目标配置（用于决定是否参与混合频道大合并）
        else:
            effective_qq_targets = self.config.get("target_qq_session", [])
            has_exclusive_qq_targets = False

        return {
            "forward_types": forward_types,
            "max_file_size": max_file_size,
            "filter_keywords": filter_keywords,
            "filter_regex_patterns": filter_patterns,
            "monitor_keywords": monitor_keywords,
            "monitor_regex_patterns": monitor_patterns,
            "check_interval": check_interval,
            "send_interval": send_interval,
            "enable_deduplication": enable_deduplication,
            "priority": priority,
            "exclude_text_on_media": exclude_text_on_media,
            "filter_spoiler_messages": filter_spoiler_messages,
            "filter_qr_code_images": filter_qr_code_images,
            "strip_markdown_links": strip_markdown_links,
            "start_time": channel_cfg.get("start_time", ""),
            "msg_limit": channel_cfg.get("msg_limit", 20),
            "effective_target_qq_sessions": effective_qq_targets,
            "has_exclusive_qq_sessions": has_exclusive_qq_targets,
        }

    def _is_curfew(self) -> bool:
        """检查当前是否处于宵禁时间"""
        forward_cfg = self.config.get("forward_config", {})
        curfew_time = forward_cfg.get("curfew_time", "").strip()
        if not curfew_time:
            return False

        try:
            # 格式校验 11:11-14:12
            if "-" not in curfew_time:
                return False

            start_str, end_str = curfew_time.split("-")
            start_time = datetime.strptime(start_str.strip(), "%H:%M").time()
            end_time = datetime.strptime(end_str.strip(), "%H:%M").time()
            now_time = datetime.now().time()

            if start_time <= end_time:
                # 非跨天情况 (例: 11:11-14:12)
                return start_time <= now_time <= end_time
            else:
                # 跨天情况 (例: 23:00-07:00)
                return now_time >= start_time or now_time <= end_time
        except Exception as e:
            logger.error(f"[Forwarder] 宵禁时间格式解析错误: {curfew_time}. 错误: {e}")
            return False

    async def check_updates(self, force: bool = False) -> CheckUpdatesReport:
        """
        检查所有配置的频道更新并加入待发送队列
        """
        self._track_current_task()
        if self._stopping:
            return CheckUpdatesReport(reason=CaptureReason.STOP_REQUESTED)
        if self._queue_clear_active:
            return CheckUpdatesReport(reason=CaptureReason.QUEUE_CLEARED)

        if not await self._ensure_client_ready():
            return CheckUpdatesReport(reason=CaptureReason.CLIENT_UNAVAILABLE)

        if self._is_curfew():
            logger.debug("[Capture] 当前处于宵禁时间，跳过拉取任务。")
            return CheckUpdatesReport(reason=CaptureReason.CURFEW)

        channels_config = self.config.get("source_channels", [])
        logger.debug(
            f"[Capture] 开始检查 Telegram 频道更新 (共 {len(channels_config)} 个频道)..."
        )
        forward_cfg = self.config.get("forward_config", {})
        fetch_concurrency = min(
            16,
            self._positive_int(
                forward_cfg.get("channel_fetch_concurrency", 4), 4
            ),
        )
        fetch_semaphore = asyncio.Semaphore(fetch_concurrency)

        async def fetch_one(cfg):
            try:
                channel_name = normalize_telegram_channel_name(
                    cfg.get("channel_username", "")
                )
                if not channel_name:
                    return 0, []
                clear_generation = self._queue_clear_generation
                now = datetime.now().timestamp()
                flood_wait_until = getattr(
                    self, "_channel_flood_wait_until", {}
                ).get(channel_name, 0.0)
                if now < flood_wait_until:
                    remaining_seconds = int(math.ceil(flood_wait_until - now))
                    logger.warning(
                        f"[Capture] 频道 {channel_name} 处于 FloodWait 冷却中，"
                        f"剩余 {remaining_seconds}s，跳过本轮拉取。"
                    )
                    return 0, []

                effective_cfg = self._get_effective_config(channel_name)

                interval = effective_cfg["check_interval"]
                msg_limit = effective_cfg["msg_limit"]

                # 1. 优先检查抓取间隔，没到时间直接退出，避免无效开销
                last_check = self._channel_last_check.get(channel_name, 0)
                if not force and now - last_check < interval:
                    return 0, []

                # 2. 到时间了，再获取该频道上次拉取的最后一条消息 ID
                channel_data = self.storage.get_channel_data(channel_name)
                last_id = channel_data.get("last_post_id", 0)

                start_date = None
                s_time = effective_cfg.get("start_time", "")
                # 只有在 last_id 为 0 (说明从未成功拉取过，需要冷启动) 时，才执行日期转换逻辑
                if last_id == 0 and s_time:
                    try:
                        dt_naive = datetime.strptime(s_time, "%Y-%m-%d")
                        # 设为北京时间 00:00:00 (UTC+8)
                        tz_beijing = timezone(timedelta(hours=8))
                        dt_beijing = dt_naive.replace(tzinfo=tz_beijing)
                        # 转换为 UTC
                        start_date = dt_beijing.astimezone(timezone.utc)
                        logger.debug(
                            f"[Capture] 频道 {channel_name} 冷启动日期转换: 输入 {s_time} (北京时间) -> 转换为 UTC: {start_date}"
                        )
                    except Exception as e:
                        logger.warning(
                            f"[Capture] 频道 {channel_name} 冷启动日期格式错误 '{s_time}': {e}"
                        )
                        pass

                lock = self._get_channel_lock(channel_name)
                if lock.locked():
                    logger.debug(
                        f"[Capture] 频道 {channel_name} 正在抓取中，跳过本次。"
                    )
                    return 0, []

                async with lock:
                    if self._stopping or self._queue_clear_stale(clear_generation):
                        return 0, []
                    self._channel_last_check[channel_name] = now
                    logger.debug(f"[Capture] 正在拉取: {channel_name}")
                    async with fetch_semaphore:
                        messages = await self._fetch_channel_messages(
                            channel_name, start_date, msg_limit
                        )
                        if self._queue_clear_stale(clear_generation):
                            logger.info(
                                f"[Capture] 频道 {channel_name} 在队列清空期间跳过本轮入队。"
                            )
                            return 0, []
                        messages = await self._prepare_album_boundaries(
                            channel_name, messages, msg_limit
                        )
                        if self._queue_clear_stale(clear_generation):
                            logger.info(
                                f"[Capture] 频道 {channel_name} 在队列清空期间跳过本轮入队。"
                            )
                            return 0, []
                    monitor_hit_count = 0
                    monitor_hit_targets = []
                    added_count = 0

                    if messages:
                        message_pairs = [(channel_name, m) for m in messages]
                        defer_from_index = self.message_merger.find_defer_from_index(
                            channel_name, message_pairs
                        )
                        if defer_from_index is not None:
                            deferred_count = len(messages) - defer_from_index
                            if defer_from_index == 0:
                                logger.info(
                                    f"[Merge] 频道 {channel_name} 触发合并规则但后续消息未凑齐，暂缓 {deferred_count} 条消息。"
                                )
                                return 0, []
                            logger.info(
                                f"[Merge] 频道 {channel_name} 触发合并规则但后续消息未凑齐，本轮先入队 {defer_from_index} 条，暂缓 {deferred_count} 条。"
                            )
                            messages = messages[:defer_from_index]
                            message_pairs = message_pairs[:defer_from_index]

                        merged_pairs = self.message_merger.merge_messages(message_pairs)
                        messages = [m for _, m in merged_pairs]

                        # 先加入队列，再更新 last_id
                        pending_items = []
                        for m in messages:
                            if self._stopping or self._queue_clear_stale(
                                clear_generation
                            ):
                                return 0, []
                            is_monitored = self._is_monitor_matched(m, effective_cfg)
                            if is_monitored:
                                monitor_hit_count += 1
                                monitor_hit_targets.append((channel_name, m.id))
                            pending_items.append(
                                {
                                    "id": m.id,
                                    "time": m.date.timestamp(),
                                    "grouped_id": getattr(m, "_merge_group_id", None)
                                    or m.grouped_id,
                                    "is_cold_start": (
                                        last_id == 0 and start_date is not None
                                    ),
                                    "is_monitored": is_monitored,
                                    "merge_rule_class": getattr(
                                        m, "_merge_rule_class", ""
                                    ),
                                }
                            )

                        with self._storage_batch():
                            added_count = self.storage.add_batch_to_pending_queue(
                                channel_name, pending_items
                            )

                            max_id = max(m.id for m in messages)
                            self.storage.update_last_id(channel_name, max_id)

                        logger.info(
                            f"[Capture] 频道 {channel_name} 成功拉取 {len(messages)} 条消息 (ID: {max_id})"
                            + (
                                f" | 监听命中 {monitor_hit_count} 条"
                                if monitor_hit_count
                                else ""
                            )
                        )
                    else:
                        logger.debug(f"[Capture] 频道 {channel_name} 无新消息。")
                    return added_count, monitor_hit_targets
            except Exception as e:
                error_msg = str(e)
                if "database disk image is malformed" in error_msg:
                    logger.error(
                        "[Capture] Telethon 数据库文件损坏 (malformed)。可尝试重载插件以恢复..."
                    )
                    session_path = str(self.plugin_data_dir / "user_session")
                    from .client import TelegramClientWrapper

                    TelegramClientWrapper.clear_cache(session_path)
                logger.error(f"[Capture] 检查频道 {cfg} 时出现未捕获异常: {e}")
                import traceback

                logger.error(traceback.format_exc())
                return 0, []
            finally:
                if "channel_name" in locals() and channel_name:
                    logger.debug(f"[Capture] 频道 {channel_name} 检查任务结束。")

        tasks = [fetch_one(cfg) for cfg in channels_config]
        added_count = 0
        immediate_send = None
        if tasks:
            clear_generation = self._queue_clear_generation
            fetch_results = await asyncio.gather(*tasks)
            if self._stopping:
                return CheckUpdatesReport(reason=CaptureReason.STOP_REQUESTED)
            if self._queue_clear_stale(clear_generation):
                return CheckUpdatesReport(reason=CaptureReason.QUEUE_CLEARED)
            monitor_targets = set()
            for channel_added_count, hits in fetch_results:
                added_count += channel_added_count
                for item in hits:
                    monitor_targets.add(item)
            if monitor_targets:
                logger.info(
                    f"[Monitor] 本轮抓取命中监听规则 {len(monitor_targets)} 条，立即仅转发命中消息。"
                )
                immediate_send = await self.send_pending_messages(
                    force_immediate=True,
                    monitored_only=True,
                    monitor_targets=monitor_targets,
                )
        return CheckUpdatesReport(
            added_count=added_count,
            reason=CaptureReason.COMPLETED,
            immediate_send=immediate_send,
        )

    @staticmethod
    def _merge_send_summaries(
        current: QQSendSummary | None, incoming: QQSendSummary | None
    ) -> QQSendSummary | None:
        if incoming is None:
            return current
        if current is None:
            return incoming

        def merge_target_map(
            first: dict[int, tuple[str, ...]], second: dict[int, tuple[str, ...]]
        ) -> dict[int, tuple[str, ...]]:
            merged: dict[int, tuple[str, ...]] = dict(first)
            for index, targets in second.items():
                merged[index] = tuple(dict.fromkeys((*merged.get(index, ()), *targets)))
            return merged

        return QQSendSummary(
            acked_batch_indexes=tuple(
                dict.fromkeys(
                    (*current.acked_batch_indexes, *incoming.acked_batch_indexes)
                )
            ),
            failed_batch_indexes=tuple(
                dict.fromkeys(
                    (*current.failed_batch_indexes, *incoming.failed_batch_indexes)
                )
            ),
            deferred_batch_indexes=tuple(
                dict.fromkeys(
                    (*current.deferred_batch_indexes, *incoming.deferred_batch_indexes)
                )
            ),
            error_types={**current.error_types, **incoming.error_types},
            target_sessions=tuple(
                dict.fromkeys(
                    (
                        *getattr(current, "target_sessions", ()),
                        *getattr(incoming, "target_sessions", ()),
                    )
                )
            ),
            target_sessions_by_batch=merge_target_map(
                getattr(current, "target_sessions_by_batch", {}),
                getattr(incoming, "target_sessions_by_batch", {}),
            ),
            completed_target_sessions=merge_target_map(
                getattr(current, "completed_target_sessions", {}),
                getattr(incoming, "completed_target_sessions", {}),
            ),
            synthetic_ack_batch_indexes=tuple(
                dict.fromkeys(
                    (
                        *getattr(current, "synthetic_ack_batch_indexes", ()),
                        *getattr(incoming, "synthetic_ack_batch_indexes", ()),
                    )
                )
            ),
            attempted_batch_indexes=_merge_delivery_indexes(
                getattr(current, "attempted_batch_indexes", ()),
                getattr(incoming, "attempted_batch_indexes", ()),
            ),
            telegram_acked_batch_indexes=_merge_delivery_indexes(
                getattr(current, "telegram_acked_batch_indexes", ()),
                getattr(incoming, "telegram_acked_batch_indexes", ()),
            ),
            telegram_failed_batch_indexes=_merge_delivery_indexes(
                getattr(current, "telegram_failed_batch_indexes", ()),
                getattr(incoming, "telegram_failed_batch_indexes", ()),
            ),
        )

    @staticmethod
    def _qq_batch_message_counts(batches: list) -> list[int]:
        counts: list[int] = []
        for batch in batches:
            if batch and all(isinstance(item, list) for item in batch):
                counts.extend(len(sub_batch) for sub_batch in batch)
            else:
                counts.append(len(batch))
        return counts

    def _remove_dispatched_batches(
        self, batch_meta: list[dict], send_summary: QQSendSummary
    ) -> None:
        strict_ack = self.config.get("forward_config", {}).get(
            "send_result_strict_ack", False
        ) or self._has_multi_qq_targets(batch_meta, send_summary)
        removable_by_channel: dict[str, list[int]] = {}

        if strict_ack:
            indexes = set(send_summary.acked_batch_indexes)
        else:
            deferred_indexes = {
                index
                for index in send_summary.deferred_batch_indexes
                if 0 <= index < len(batch_meta)
            }
            indexes = set(range(len(batch_meta))) - deferred_indexes

        for index in indexes:
            if index < 0 or index >= len(batch_meta):
                continue
            meta = batch_meta[index]
            removable_by_channel.setdefault(meta["channel"], []).extend(meta["ids"])

        for channel, ids in removable_by_channel.items():
            self.storage.remove_ids_from_pending(channel, ids)

    @staticmethod
    def _normalize_target_list(targets: object) -> list[str]:
        if isinstance(targets, str) or not isinstance(targets, (list, tuple, set)):
            return []
        result = []
        seen = set()
        for target in targets:
            if target is None:
                continue
            value = str(target).strip()
            if not value or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    @classmethod
    def _completed_qq_targets_for_items(cls, items: list[dict]) -> list[str]:
        if not items:
            return []
        completed_sets = []
        for item in items:
            completed_sets.append(
                set(cls._normalize_target_list(item.get("completed_qq_targets", [])))
            )
        if not completed_sets:
            return []
        return sorted(set.intersection(*completed_sets))

    def _mark_completed_qq_targets(
        self, batch_meta: list[dict], send_summary: QQSendSummary
    ) -> None:
        if not hasattr(self.storage, "mark_pending_qq_targets_completed"):
            return
        completed_by_batch = getattr(send_summary, "completed_target_sessions", {})
        for index, completed_targets in completed_by_batch.items():
            if index < 0 or index >= len(batch_meta) or not completed_targets:
                continue
            meta = batch_meta[index]
            self.storage.mark_pending_qq_targets_completed(
                meta["channel"], meta["ids"], list(completed_targets)
            )

    @staticmethod
    def _has_multi_qq_targets(
        batch_meta: list[dict], send_summary: QQSendSummary
    ) -> bool:
        target_sessions = getattr(send_summary, "target_sessions", ())
        if len(target_sessions) > 1:
            return True
        target_sessions_by_batch = getattr(send_summary, "target_sessions_by_batch", {})
        if any(len(targets) > 1 for targets in target_sessions_by_batch.values()):
            return True
        return any(len(meta.get("target_sessions", [])) > 1 for meta in batch_meta)

    def _completed_qq_targets_for_batch(
        self,
        src_channel: str,
        msgs: list,
        pending_items_by_key: dict[tuple[str, int], list[dict]] | None = None,
    ) -> list[str]:
        msg_ids = {msg.id for msg in msgs}
        if pending_items_by_key is not None:
            pending_items = []
            for msg_id in msg_ids:
                pending_items.extend(
                    pending_items_by_key.get((src_channel, msg_id), [])
                )
        else:
            pending_items = [
                item
                for item in self.storage.get_all_pending()
                if item["channel"] == src_channel and item["id"] in msg_ids
            ]
        return self._completed_qq_targets_for_items(pending_items)

    def _snapshot_send_report(
        self,
        reason: SendTerminalReason,
    ) -> SendReport:
        pending = self.storage.get_all_pending()
        count = len(pending)
        return SendReport(
            reason=reason,
            queue_size_at_start=count,
            remaining_count=count,
        )

    async def send_pending_messages(
        self,
        force_immediate: bool = False,
        monitored_only: bool = False,
        monitor_targets: set | None = None,
    ) -> SendReport:
        try:
            return await self._send_pending_messages_cycle(
                force_immediate=force_immediate,
                monitored_only=monitored_only,
                monitor_targets=monitor_targets,
            )
        finally:
            clear_prefetched = getattr(
                getattr(self, "downloader", None),
                "clear_prefetched_images",
                None,
            )
            if callable(clear_prefetched):
                clear_prefetched()

    async def _send_pending_messages_cycle(
        self,
        force_immediate: bool = False,
        monitored_only: bool = False,
        monitor_targets: set | None = None,
    ) -> SendReport:
        """
        从待发送队列中提取消息并执行转发
        """
        if self._stopping:
            return SendReport(reason=SendTerminalReason.STOP_REQUESTED)
        if self._queue_clear_active:
            return self._snapshot_send_report(SendTerminalReason.QUEUE_CLEARED)

        if self._is_curfew():
            logger.debug("[Send] 当前处于宵禁时间，跳过转发任务。")
            return self._snapshot_send_report(SendTerminalReason.CURFEW)

        self._track_current_task()
        self._track_active_send_task()
        clear_generation = self._queue_clear_generation
        async with self._send_dispatch_lock:
            if self._stopping:
                return self._snapshot_send_report(SendTerminalReason.STOP_REQUESTED)
            if self._queue_clear_stale(clear_generation):
                return self._snapshot_send_report(SendTerminalReason.QUEUE_CLEARED)
            if force_immediate:
                logger.debug("[Send] 监听命中触发立即转发，跳过发送周期等待。")

            self.stats.setdefault("acked_messages", 0)
            self.stats.setdefault("failed_messages", 0)
            self.stats.setdefault("deferred_messages", 0)
            effective_config_cache: dict[str, dict] = {}

            def get_effective_config(channel_name: str) -> dict:
                if channel_name not in effective_config_cache:
                    effective_config_cache[channel_name] = self._get_effective_config(
                        channel_name
                    )
                return effective_config_cache[channel_name]

            all_pending = self.storage.get_all_pending()
            queue_size = len(all_pending) if all_pending else 0
            report = SendReportBuilder(queue_size_at_start=queue_size)

            if not all_pending:
                logger.debug("[Send] 正在检测待发送队列... 队列为空，无需处理。")
                return report.build(SendTerminalReason.QUEUE_EMPTY, 0)

            # 获取全局配置用于提取公共参数
            global_cfg = self.config.get("forward_config", {})

            batch_limit = global_cfg.get("batch_size_limit", 3)
            retention = global_cfg.get("retention_period", 86400)
            now_ts = datetime.now().timestamp()

            # 统计各频道积压情况
            stats = {}
            monitor_pending_count = 0
            for item in all_pending:
                c = item["channel"]
                stats[c] = stats.get(c, 0) + 1
                if item.get("is_monitored", False):
                    monitor_pending_count += 1

            stats_str = ", ".join([f"{c}({n}条)" for c, n in stats.items()])
            logger.debug(
                f"[Send] 队列状态: 总计 {queue_size} 条"
                f"{f' | 监听命中待发 {monitor_pending_count} 条' if monitor_pending_count else ''}"
                f" | 详情: {stats_str}"
            )

            cleanup_result = self.storage.cleanup_expired_pending(retention)
            all_pending = self.storage.get_all_pending()
            report.expired.update(cleanup_result)
            valid_pending = all_pending

            if not valid_pending:
                reason = (
                    SendTerminalReason.NO_ELIGIBLE_RECORDS
                    if report.expired
                    else SendTerminalReason.QUEUE_EMPTY
                )
                return report.build(reason, 0)

            if monitored_only:
                scope_candidates = valid_pending
                if monitor_targets:
                    monitored_group_keys = {
                        (item["channel"], item["grouped_id"])
                        for item in valid_pending
                        if (item["channel"], item["id"]) in monitor_targets
                        and item.get("grouped_id") is not None
                    }
                    valid_pending = [
                        item
                        for item in valid_pending
                        if (item["channel"], item["id"]) in monitor_targets
                        or (
                            item.get("grouped_id") is not None
                            and (item["channel"], item["grouped_id"])
                            in monitored_group_keys
                        )
                    ]
                else:
                    valid_pending = [
                        item
                        for item in valid_pending
                        if item.get("is_monitored", False)
                    ]
                report.outside_monitor_scope.update(
                    _pending_item_keys(scope_candidates)
                    - _pending_item_keys(valid_pending)
                )
                if not valid_pending:
                    logger.debug("[Send] 监听即时转发未匹配到可发送消息。")
                    return report.build(
                        SendTerminalReason.NO_MONITORED_MATCH,
                        len(self.storage.get_all_pending()),
                    )
                # 监听即时转发只处理本次命中范围，不按常规批次掺杂其他消息
                batch_limit = len(valid_pending)
                logger.debug(
                    f"[Send] 监听即时转发本次仅处理 {batch_limit} 条命中消息。"
                )

            retryable_pending = []
            for item in valid_pending:
                next_retry_at = item.get("next_retry_at", 0)
                if next_retry_at and next_retry_at > now_ts:
                    report.waiting_for_retry.add(_pending_item_key(item))
                    continue
                retryable_pending.append(item)
            valid_pending = retryable_pending

            if not valid_pending:
                return report.build(
                    SendTerminalReason.WAITING_FOR_RETRY,
                    len(self.storage.get_all_pending()),
                )
            if self._queue_clear_stale(clear_generation):
                logger.info("[Send] 队列清空期间跳过本轮发送。")
                return report.build(
                    SendTerminalReason.QUEUE_CLEARED,
                    len(self.storage.get_all_pending()),
                )

            # 优先级排序逻辑
            source_channels = self.config.get("source_channels", [])
            channel_priorities = {
                cfg.get("channel_username"): get_effective_config(
                    cfg.get("channel_username")
                )["priority"]
                for cfg in source_channels
                if cfg.get("channel_username")
            }

            # 排序规则：
            # 1. 监听命中消息优先
            # 2. 优先级 (priority) 从大到小
            # 3. 实时消息优先于补旧消息
            # 4. 实时消息按时间倒序，补旧消息按时间正序
            def sorting_key(x):
                prio = channel_priorities.get(x["channel"], 0)
                is_cold = x.get("is_cold_start", False)
                is_monitored = x.get("is_monitored", False)
                return (
                    0 if is_monitored else 1,
                    -prio,
                    is_cold,
                    -x["time"] if not is_cold else x["time"],
                )

            valid_pending.sort(key=sorting_key)
            eligible_keys = _pending_item_keys(valid_pending)

            logger.debug(f"[Send] 开始处理待发送队列 (批次上限: {batch_limit})")

            final_batches = []
            all_processed_meta = []
            all_fetched_keys = set()
            logical_sent_count = 0
            processed_keys: set[tuple[str, int]] = set()
            client_unavailable_keys: set[PendingMessageKey] = set()
            pending_idx = 0
            # AI 过滤预算按“整个 send 周期”初始化一次，避免每轮 try/retry 重置。
            self._content_safety_calls_remaining = self._positive_int(
                self.config.get("forward_config", {}).get(
                    "ai_filter_max_calls_per_cycle", 5
                ),
                5,
            )
            album_index: dict[tuple[str, object], list[dict]] = {}
            for item in valid_pending:
                grouped_id = item.get("grouped_id")
                if grouped_id:
                    album_index.setdefault(
                        (item["channel"], grouped_id), []
                    ).append(item)

            while logical_sent_count < batch_limit and pending_idx < len(valid_pending):
                # 1. 提取下一组元数据进行尝试
                current_try_meta = []
                current_try_logical_units = 0
                needed_units = batch_limit - logical_sent_count

                # 记录本轮尝试提取的逻辑单元对应的 ID，用于后续分组
                current_try_logical_map = {}  # {逻辑 ID: [meta_items]}

                while current_try_logical_units < needed_units and pending_idx < len(
                    valid_pending
                ):
                    item = valid_pending[pending_idx]
                    pending_idx += 1
                    item_key = (item["channel"], item["id"])

                    if item_key in processed_keys:
                        continue

                    grouped_id = item.get("grouped_id")
                    if grouped_id:
                        logical_id = (
                            "album",
                            item["channel"],
                            grouped_id,
                        )
                        channel = item["channel"]
                        album_items = album_index.get((channel, grouped_id), [])

                        unit_items = []
                        for a_item in album_items:
                            a_item_key = (a_item["channel"], a_item["id"])
                            if a_item_key not in processed_keys:
                                unit_items.append(a_item)
                                processed_keys.add(a_item_key)

                        if unit_items:
                            current_try_meta.extend(unit_items)
                            current_try_logical_map[logical_id] = unit_items
                            current_try_logical_units += 1
                    else:
                        logical_id = (
                            "single",
                            item["channel"],
                            item["id"],
                        )
                        current_try_meta.append(item)
                        current_try_logical_map[logical_id] = [item]
                        processed_keys.add(item_key)
                        current_try_logical_units += 1

                if not current_try_meta:
                    break

                all_processed_meta.extend(current_try_meta)
                if self._queue_clear_stale(clear_generation):
                    logger.info("[Send] 队列清空期间丢弃本轮内存批次。")
                    return report.build(
                        SendTerminalReason.QUEUE_CLEARED,
                        len(self.storage.get_all_pending()),
                    )

                # 2. 抓取与初步过滤
                channel_to_ids = {}
                id_to_meta = {
                    (item["channel"], item["id"]): item for item in current_try_meta
                }
                for item in current_try_meta:
                    c = item["channel"]
                    mid = item["id"]
                    if c not in channel_to_ids:
                        channel_to_ids[c] = []
                    channel_to_ids[c].append(mid)

                raw_fetched_messages = []
                skipped_grouped_ids = set()  # (频道, grouped_id)
                individually_skipped_keys = set()

                # 发送周期 re-fetch 前确保 Telegram 客户端可用
                if not await self._ensure_client_ready():
                    logger.warning(
                        "[Send] Telegram 客户端不可用，跳过本轮 re-fetch，保留队列。"
                    )
                    client_unavailable_keys.update(_pending_item_keys(current_try_meta))
                    break
                if self._queue_clear_stale(clear_generation):
                    logger.info("[Send] 队列清空期间停止本轮 re-fetch。")
                    return report.build(
                        SendTerminalReason.QUEUE_CLEARED,
                        len(self.storage.get_all_pending()),
                    )

                for channel, ids in channel_to_ids.items():
                    if self._queue_clear_stale(clear_generation):
                        logger.info("[Send] 队列清空期间停止本轮 re-fetch。")
                        return report.build(
                            SendTerminalReason.QUEUE_CLEARED,
                            len(self.storage.get_all_pending()),
                        )
                    try:
                        effective_cfg = get_effective_config(channel)
                        msgs = await self.client.get_messages(
                            to_telethon_entity(channel), ids=ids
                        )
                        if self._queue_clear_stale(clear_generation):
                            logger.info("[Send] 队列清空期间丢弃本轮 re-fetch 结果。")
                            return report.build(
                                SendTerminalReason.QUEUE_CLEARED,
                                len(self.storage.get_all_pending()),
                            )
                        msg_iterable = []
                        if msgs is not None:
                            msg_iterable = msgs if isinstance(msgs, list) else [msgs]
                        for m in msg_iterable:
                            if not m or not isinstance(m, Message):
                                continue
                            raw_fetched_messages.append((channel, m))
                            all_fetched_keys.add((channel, m.id))
                            meta = id_to_meta.get((channel, m.id))

                            if (
                                meta
                                and meta.get("grouped_id") is not None
                                and self._is_text_filter_matched(m, effective_cfg)
                            ):
                                individually_skipped_keys.add((channel, m.id))
                                skipped_grouped_ids.add((channel, meta["grouped_id"]))
                                continue

                            # 类型过滤
                            forward_types = effective_cfg["forward_types"]
                            max_file_size = effective_cfg["max_file_size"]
                            msg_type = "文字"
                            if m.photo:
                                msg_type = "图片"
                            elif m.video:
                                msg_type = "视频"
                            elif m.voice or m.audio:
                                msg_type = "音频"
                            elif m.document:
                                msg_type = "文件"

                            if msg_type not in forward_types:
                                logger.info(
                                    f"[Filter] 消息 {m.id} 类型 '{msg_type}' 不在允许列表中，跳过。"
                                )
                                individually_skipped_keys.add((channel, m.id))
                                continue

                            # 检查文件大小
                            m._max_file_size = max_file_size
                            if not m.photo and max_file_size > 0:
                                file_size = 0
                                if hasattr(m, "media") and m.media:
                                    if hasattr(m.media, "document") and hasattr(
                                        m.media.document, "size"
                                    ):
                                        file_size = m.media.document.size
                                    elif hasattr(m.file, "size"):
                                        file_size = m.file.size
                                if file_size > max_file_size * 1024 * 1024:
                                    logger.info(
                                        f"[Filter] 消息 {m.id} 文件大小 ({file_size / 1024 / 1024:.2f} MB) 超过限制 ({max_file_size} MB)，跳过。"
                                    )
                                    individually_skipped_keys.add((channel, m.id))
                                    continue

                            if effective_cfg.get(
                                "filter_spoiler_messages", False
                            ) and self._is_spoiler_message(m):
                                logger.info(
                                    f"[Filter] 消息 {m.id} 为遮罩/剧透消息，已跳过。"
                                )
                                individually_skipped_keys.add((channel, m.id))
                                if meta and meta.get("grouped_id"):
                                    skipped_grouped_ids.add(
                                        (channel, meta["grouped_id"])
                                    )
                                continue

                            # 关键词/正则过滤
                            should_skip = self._is_text_filter_matched(m, effective_cfg)
                            image_bytes: bytes | None = None

                            if not should_skip:
                                image_bytes = await self._prefetch_filter_image_bytes(
                                    m, effective_cfg, global_cfg
                                )
                                if image_bytes is None:
                                    should_skip = await self._is_content_safety_matched(
                                        m
                                    )
                                else:
                                    should_skip = (
                                        await self._is_content_safety_matched(
                                            m,
                                            prefetched_image_bytes=image_bytes,
                                        )
                                    )

                            if should_skip:
                                individually_skipped_keys.add((channel, m.id))
                                if meta and meta.get("grouped_id"):
                                    skipped_grouped_ids.add(
                                        (channel, meta["grouped_id"])
                                    )
                                continue

                            if effective_cfg.get(
                                "filter_qr_code_images", False
                            ) and await self.downloader.contains_qr_code(
                                m, image_bytes=image_bytes
                            ):
                                logger.info(
                                    f"[Filter] 消息 {m.id} 的图片包含二维码，已跳过。"
                                )
                                individually_skipped_keys.add((channel, m.id))
                                if meta and meta.get("grouped_id"):
                                    skipped_grouped_ids.add(
                                        (channel, meta["grouped_id"])
                                    )
                                continue

                            if image_bytes:
                                register_prefetched = getattr(
                                    self.downloader,
                                    "register_prefetched_image",
                                    None,
                                )
                                if callable(register_prefetched):
                                    register_prefetched(m, image_bytes)
                    except Exception as e:
                        error_msg = str(e)
                        if "database disk image is malformed" in error_msg:
                            logger.error(
                                "[Send] Telethon 数据库文件损坏 (malformed)。可尝试重载插件以恢复..."
                            )
                            session_path = str(self.plugin_data_dir / "user_session")
                            from .client import TelegramClientWrapper

                            TelegramClientWrapper.clear_cache(session_path)
                        logger.error(f"[Send] 拉取消息失败 {channel}: {e}")

                # 3. 应用过滤并构建本轮有效的 batches
                msg_map = {(c, m.id): m for c, m in raw_fetched_messages}

                for logical_id, unit_items in current_try_logical_map.items():
                    channel = unit_items[0]["channel"]
                    is_album = unit_items[0].get("grouped_id") is not None

                    if is_album:
                        gid = unit_items[0]["grouped_id"]
                        if (channel, gid) in skipped_grouped_ids:
                            continue  # 整个相册被跳过

                        album_msgs = []
                        for ui in unit_items:
                            mid = ui["id"]
                            msg_key = (channel, mid)
                            if (
                                msg_key in msg_map
                                and msg_key not in individually_skipped_keys
                            ):
                                album_msgs.append(msg_map[msg_key])

                        if album_msgs:
                            album_msgs.sort(key=lambda m: m.date)
                            final_batches.append((album_msgs, channel))
                            logical_sent_count += 1
                    else:
                        mid = unit_items[0]["id"]
                        msg_key = (channel, mid)
                        if (
                            msg_key in msg_map
                            and msg_key not in individually_skipped_keys
                        ):
                            final_batches.append(([msg_map[msg_key]], channel))
                            logical_sent_count += 1

            report.not_selected.update(eligible_keys - processed_keys)
            refetch_miss_retained_by_channel = {}
            refetch_miss_cleaned_by_channel = {}
            refetch_miss_attempted_at = datetime.now().timestamp()

            def reset_refetch_miss_retry_state(channel: str, ids: list[int]) -> None:
                if not ids:
                    return
                id_set = set(ids)
                if hasattr(self.storage, "get_channel_data"):
                    channel_data = self.storage.get_channel_data(channel)
                    for pending_item in channel_data.get("pending_queue", []):
                        if (
                            pending_item.get("id") in id_set
                            and pending_item.get("last_error_type") != "refetch_miss"
                        ):
                            pending_item["retry_count"] = 0
                    return
                if hasattr(self.storage, "pending"):
                    for pending_item in self.storage.pending:
                        if (
                            pending_item.get("channel") == channel
                            and pending_item.get("id") in id_set
                            and pending_item.get("last_error_type") != "refetch_miss"
                        ):
                            pending_item["retry_count"] = 0

            try:
                refetch_miss_max_retries = int(
                    global_cfg.get("pending_refetch_miss_max_retries", 3)
                )
            except (TypeError, ValueError):
                refetch_miss_max_retries = 3
            if refetch_miss_max_retries < 1:
                refetch_miss_max_retries = 1
            for item in all_processed_meta:
                item_key = (item["channel"], item["id"])
                if item_key in all_fetched_keys or item_key in client_unavailable_keys:
                    continue
                channel = item["channel"]
                item_id = item["id"]
                previous_refetch_miss_count = (
                    int(item.get("retry_count", 0))
                    if item.get("last_error_type") == "refetch_miss"
                    else 0
                )
                next_refetch_miss_count = previous_refetch_miss_count + 1
                if next_refetch_miss_count >= refetch_miss_max_retries:
                    refetch_miss_cleaned_by_channel.setdefault(channel, []).append(
                        item_id
                    )
                else:
                    refetch_miss_retained_by_channel.setdefault(channel, []).append(
                        item_id
                    )
            report.refetch_miss_retained.update(
                (channel, item_id)
                for channel, ids in refetch_miss_retained_by_channel.items()
                for item_id in ids
            )
            report.refetch_miss_removed.update(
                (channel, item_id)
                for channel, ids in refetch_miss_cleaned_by_channel.items()
                for item_id in ids
            )

            if self._queue_clear_stale(clear_generation):
                logger.info("[Send] 队列清空期间跳过本轮结果写回。")
                return report.build(
                    SendTerminalReason.QUEUE_CLEARED,
                    len(self.storage.get_all_pending()),
                )

            if not final_batches:
                if all_processed_meta:
                    # 只移除成功拉取到的消息（可能被过滤）；未拉取到的消息按 re-fetch miss 计次，超限后清理。
                    removable_ids = [
                        item["id"]
                        for item in all_processed_meta
                        if (item["channel"], item["id"]) in all_fetched_keys
                    ]
                    report.filtered.update(
                        _pending_item_key(item)
                        for item in all_processed_meta
                        if _pending_item_key(item) in all_fetched_keys
                    )
                    with self._storage_batch():
                        if removable_ids:
                            chan_to_ids_processed = {}
                            for item in all_processed_meta:
                                if (item["channel"], item["id"]) in all_fetched_keys:
                                    c = item["channel"]
                                    if c not in chan_to_ids_processed:
                                        chan_to_ids_processed[c] = []
                                    chan_to_ids_processed[c].append(item["id"])
                            for channel, ids in chan_to_ids_processed.items():
                                self.storage.remove_ids_from_pending(channel, ids)
                        for channel, ids in refetch_miss_retained_by_channel.items():
                            reset_refetch_miss_retry_state(channel, ids)
                            self.storage.mark_pending_retry(
                                channel,
                                ids,
                                error_type="refetch_miss",
                                target_session="",
                                base_delay=global_cfg.get(
                                    "pending_retry_base_delay_sec", 60
                                ),
                                max_delay=global_cfg.get(
                                    "pending_retry_max_delay_sec", 1800
                                ),
                                attempted_at=refetch_miss_attempted_at,
                            )
                        for channel, ids in refetch_miss_cleaned_by_channel.items():
                            self.storage.remove_ids_from_pending(channel, ids)
                    retained_ids = [
                        item_id
                        for ids in refetch_miss_retained_by_channel.values()
                        for item_id in ids
                    ]
                    cleaned_ids = [
                        item_id
                        for ids in refetch_miss_cleaned_by_channel.values()
                        for item_id in ids
                    ]
                    logger.info(
                        f"[Send] 本批次 {len(all_processed_meta)} 条消息均未进入发送队列: "
                        f"过滤移除 {len(removable_ids)} 条"
                        f"{f'，保留重试 {len(retained_ids)} 条' if retained_ids else ''}"
                        f"{f'，超限清理 {len(cleaned_ids)} 条' if cleaned_ids else ''}"
                    )
                reason = (
                    SendTerminalReason.CLIENT_UNAVAILABLE
                    if client_unavailable_keys
                    else SendTerminalReason.NO_SENDABLE_BATCHES
                )
                remaining_pending = self.storage.get_all_pending()
                remaining_keys = _pending_item_keys(remaining_pending)
                report.deferred_retained.update(
                    client_unavailable_keys & remaining_keys
                )
                return report.build(reason, len(remaining_pending))

            attempted_send_count = sum(len(msgs) for msgs, _ in final_batches)
            send_summary = None
            batch_meta = []
            tg_target = str(self.config.get("target_channel", "") or "").strip()
            for msgs, channel in final_batches:
                effective_cfg = get_effective_config(channel)
                target_sessions = effective_cfg.get("effective_target_qq_sessions", [])
                batch_meta.append(
                    {
                        "channel": channel,
                        "ids": [msg.id for msg in msgs],
                        "qq_attempted": bool(target_sessions),
                        "target_session": target_sessions[0] if target_sessions else "",
                        "target_sessions": list(target_sessions),
                    }
                )
                if not target_sessions and not tg_target:
                    report.no_destination.update(
                        (channel, msg.id) for msg in msgs
                    )
            selected_send_keys = {
                (meta["channel"], msg_id)
                for meta in batch_meta
                for msg_id in meta["ids"]
            }
            queued_keys = {
                (meta["channel"], msg_id)
                for meta in batch_meta
                for msg_id in meta["ids"]
            }
            filtered_fetched_by_channel = {}
            for item in all_processed_meta:
                item_id = item["id"]
                channel = item["channel"]
                if (channel, item_id) not in all_fetched_keys or (
                    channel,
                    item_id,
                ) in queued_keys:
                    continue
                report.filtered.add((channel, item_id))
                filtered_fetched_by_channel.setdefault(channel, []).append(item_id)
            writeback_terminal_reason = None
            try:
                if self._stopping:
                    logger.info("[Send] 暂停请求已生效，跳过本轮发送分发。")
                    return report.build(
                        SendTerminalReason.STOP_REQUESTED,
                        len(self.storage.get_all_pending()),
                    )
                send_summary = await self._send_sorted_messages_in_batches(
                    final_batches,
                    effective_config_cache=effective_config_cache,
                )
            except asyncio.CancelledError:
                if self._queue_clear_stale(clear_generation):
                    logger.info("[Send] 在途发送已被清队列请求取消。")
                    return report.build(
                        SendTerminalReason.QUEUE_CLEARED,
                        len(self.storage.get_all_pending()),
                    )
                if self._stopping:
                    logger.info("[Send] 在途发送已被暂停请求取消。")
                    return report.build(
                        SendTerminalReason.STOP_REQUESTED,
                        len(self.storage.get_all_pending()),
                    )
                raise
            except Exception as e:
                logger.error(f"[Send] 转发过程出现错误: {e}")
                should_preserve_failed = global_cfg.get(
                    "send_result_strict_ack", False
                ) or any(
                    len(meta.get("target_sessions", [])) > 1 for meta in batch_meta
                )
                if should_preserve_failed:
                    send_summary = QQSendSummary(
                        acked_batch_indexes=(),
                        failed_batch_indexes=tuple(
                            index
                            for index, meta in enumerate(batch_meta)
                            if meta.get("qq_attempted", False)
                        ),
                        deferred_batch_indexes=(),
                        error_types={
                            index: "send_failed"
                            for index, meta in enumerate(batch_meta)
                            if meta.get("qq_attempted", False)
                        },
                        attempted_batch_indexes=tuple(range(len(batch_meta))),
                    )
                else:
                    synthetic_ack_indexes = tuple(range(len(batch_meta)))
                    send_summary = QQSendSummary(
                        acked_batch_indexes=synthetic_ack_indexes,
                        failed_batch_indexes=(),
                        deferred_batch_indexes=(),
                        error_types={},
                        synthetic_ack_batch_indexes=synthetic_ack_indexes,
                        attempted_batch_indexes=synthetic_ack_indexes,
                    )
            finally:
                with self._storage_batch():
                    effective_strict_ack = False
                    delivery_feedback_available = send_summary is not None and hasattr(
                        send_summary, "attempted_batch_indexes"
                    )
                    attempted_indexes = (
                        getattr(send_summary, "attempted_batch_indexes", ())
                        if delivery_feedback_available
                        else range(len(batch_meta))
                    )
                    report.attempted.update(
                        _batch_index_keys(batch_meta, attempted_indexes)
                    )
                    should_writeback = not self._queue_clear_stale(clear_generation)
                    if not should_writeback:
                        writeback_terminal_reason = SendTerminalReason.QUEUE_CLEARED
                        logger.info("[Send] 队列清空期间丢弃本轮发送结果。")
                    if should_writeback and send_summary is not None:
                        attempted_at = datetime.now().timestamp()
                        strict_ack = global_cfg.get(
                            "send_result_strict_ack", False
                        ) or self._has_multi_qq_targets(batch_meta, send_summary)
                        effective_strict_ack = strict_ack
                        if strict_ack:
                            acked_indexes = {
                                index
                                for index in send_summary.acked_batch_indexes
                                if 0 <= index < len(batch_meta)
                            }
                            attempted_indexes = {
                                index
                                for index, meta in enumerate(batch_meta)
                                if meta.get("qq_attempted", False)
                            }
                            removable_indexes = acked_indexes | (
                                set(range(len(batch_meta))) - attempted_indexes
                            )
                            removable_summary = QQSendSummary(
                                acked_batch_indexes=tuple(sorted(removable_indexes)),
                                failed_batch_indexes=tuple(
                                    index
                                    for index in send_summary.failed_batch_indexes
                                    if 0 <= index < len(batch_meta)
                                    and batch_meta[index].get("qq_attempted", False)
                                ),
                                deferred_batch_indexes=tuple(
                                    index
                                    for index in send_summary.deferred_batch_indexes
                                    if 0 <= index < len(batch_meta)
                                    and batch_meta[index].get("qq_attempted", False)
                                ),
                                error_types={
                                    index: error_type
                                    for index, error_type in send_summary.error_types.items()
                                    if 0 <= index < len(batch_meta)
                                    and batch_meta[index].get("qq_attempted", False)
                                },
                            )
                            stats_summary = QQSendSummary(
                                acked_batch_indexes=tuple(sorted(acked_indexes)),
                                failed_batch_indexes=removable_summary.failed_batch_indexes,
                                deferred_batch_indexes=removable_summary.deferred_batch_indexes,
                                error_types=removable_summary.error_types,
                            )
                        else:
                            removable_summary = send_summary
                            stats_summary = send_summary

                        qq_acked_indexes = set(
                            send_summary.acked_batch_indexes
                        ) - set(
                            getattr(send_summary, "synthetic_ack_batch_indexes", ())
                        )
                        if delivery_feedback_available:
                            telegram_acked_indexes = set(
                                getattr(
                                    send_summary,
                                    "telegram_acked_batch_indexes",
                                    (),
                                )
                            )
                            acknowledged_indexes = {
                                index
                                for index, meta in enumerate(batch_meta)
                                if (meta.get("target_sessions") or tg_target)
                                and (
                                    not meta.get("target_sessions")
                                    or index in qq_acked_indexes
                                )
                                and (
                                    not tg_target
                                    or index in telegram_acked_indexes
                                )
                            }
                            acknowledged_candidates = _batch_index_keys(
                                batch_meta,
                                acknowledged_indexes,
                            )
                        else:
                            acknowledged_candidates = _batch_index_keys(
                                batch_meta,
                                qq_acked_indexes,
                            )
                        failed_candidates = _batch_index_keys(
                            batch_meta,
                            removable_summary.failed_batch_indexes,
                        )
                        deferred_candidates = _batch_index_keys(
                            batch_meta,
                            removable_summary.deferred_batch_indexes,
                        )

                        for index in removable_summary.failed_batch_indexes:
                            meta = batch_meta[index]
                            self.storage.mark_pending_retry(
                                meta["channel"],
                                meta["ids"],
                                error_type=removable_summary.error_types.get(
                                    index, "send_failed"
                                ),
                                target_session=meta.get("target_session", ""),
                                base_delay=global_cfg.get(
                                    "pending_retry_base_delay_sec", 60
                                ),
                                max_delay=global_cfg.get(
                                    "pending_retry_max_delay_sec", 1800
                                ),
                                attempted_at=attempted_at,
                            )

                        for index in removable_summary.deferred_batch_indexes:
                            meta = batch_meta[index]
                            self.storage.mark_pending_retry(
                                meta["channel"],
                                meta["ids"],
                                error_type=removable_summary.error_types.get(
                                    index, "deferred"
                                ),
                                target_session=meta.get("target_session", ""),
                                base_delay=global_cfg.get(
                                    "pending_retry_base_delay_sec", 60
                                ),
                                max_delay=global_cfg.get(
                                    "pending_retry_max_delay_sec", 1800
                                ),
                                attempted_at=attempted_at,
                            )

                        for channel, ids in refetch_miss_retained_by_channel.items():
                            reset_refetch_miss_retry_state(channel, ids)
                            self.storage.mark_pending_retry(
                                channel,
                                ids,
                                error_type="refetch_miss",
                                target_session="",
                                base_delay=global_cfg.get(
                                    "pending_retry_base_delay_sec", 60
                                ),
                                max_delay=global_cfg.get(
                                    "pending_retry_max_delay_sec", 1800
                                ),
                                attempted_at=refetch_miss_attempted_at,
                            )

                        for channel, ids in refetch_miss_cleaned_by_channel.items():
                            self.storage.remove_ids_from_pending(channel, ids)

                        for index in removable_summary.acked_batch_indexes:
                            meta = batch_meta[index]
                            self.storage.clear_pending_retry(meta["channel"], meta["ids"])

                        self._mark_completed_qq_targets(batch_meta, send_summary)

                        acked_count = sum(
                            len(batch_meta[index]["ids"])
                            for index in stats_summary.acked_batch_indexes
                            if 0 <= index < len(batch_meta)
                        )
                        failed_count = sum(
                            len(batch_meta[index]["ids"])
                            for index in stats_summary.failed_batch_indexes
                            if 0 <= index < len(batch_meta)
                        )
                        deferred_count = sum(
                            len(batch_meta[index]["ids"])
                            for index in stats_summary.deferred_batch_indexes
                            if 0 <= index < len(batch_meta)
                        )
                        self.stats["acked_messages"] += acked_count
                        self.stats["failed_messages"] += failed_count
                        self.stats["deferred_messages"] += deferred_count

                        self._remove_dispatched_batches(batch_meta, removable_summary)
                        remaining_keys = _pending_item_keys(self.storage.get_all_pending())
                        report.acknowledged.update(acknowledged_candidates - remaining_keys)
                        report.failed_retained.update(failed_candidates & remaining_keys)
                        report.deferred_retained.update(
                            deferred_candidates & remaining_keys
                        )
                        report.removed_without_ack.update(
                            selected_send_keys
                            - remaining_keys
                            - report.acknowledged
                            - report.failed_retained
                            - report.deferred_retained
                        )
                    else:
                        acked_count = 0
                        failed_count = 0
                        deferred_count = 0
                    for channel, ids in filtered_fetched_by_channel.items():
                        self.storage.remove_ids_from_pending(channel, ids)

                    if all_processed_meta:
                        processed_count = len(all_processed_meta)
                        skipped_count = processed_count - attempted_send_count
                        if effective_strict_ack:
                            msg = f"[Send] 处理完成: 尝试 {attempted_send_count}"
                        else:
                            msg = f"[Send] 处理完成: 成功 {attempted_send_count}"
                        if skipped_count > 0:
                            msg += f" | 跳过 {skipped_count}"
                        new_all_pending = self.storage.get_all_pending()
                        msg += f" | 剩余队列: {len(new_all_pending)}"
                        logger.info(msg)
                        logger.info(
                            f"[Send] 本轮完成: ACK {acked_count} | 失败保留 {failed_count} | 延后重试 {deferred_count} | 剩余队列 {len(new_all_pending)}"
                        )

            remaining_pending = self.storage.get_all_pending()
            remaining_keys = _pending_item_keys(remaining_pending)
            report.deferred_retained.update(
                client_unavailable_keys & remaining_keys
            )
            if writeback_terminal_reason is not None:
                return report.build(
                    writeback_terminal_reason,
                    len(remaining_pending),
                )
            if client_unavailable_keys:
                return report.build(
                    SendTerminalReason.CLIENT_UNAVAILABLE,
                    len(remaining_pending),
                )
            if report.failed_retained:
                return report.build(
                    SendTerminalReason.RETAINED_FAILURES,
                    len(remaining_pending),
                )
            if report.no_destination and not report.attempted:
                return report.build(
                    SendTerminalReason.NO_DESTINATION,
                    len(remaining_pending),
                )
            return report.build(
                SendTerminalReason.COMPLETED,
                len(remaining_pending),
            )

    async def _send_sorted_messages_in_batches(
        self,
        batches_with_channel: list[tuple],
        *,
        effective_config_cache: dict[str, dict] | None = None,
    ):
        """
        按频道分组后，依次执行 QQ 和 Telegram 转发，并进行成功/失败统计

        Args:
            batches_with_channel: List[(List[Message], str)]  每个元素是 (一批消息, 源频道名)
        """
        async with self._global_send_lock:
            clear_generation = self._queue_clear_generation
            config_cache = (
                effective_config_cache
                if effective_config_cache is not None
                else {}
            )

            def get_effective_config(channel_name: str) -> dict:
                if channel_name not in config_cache:
                    config_cache[channel_name] = self._get_effective_config(
                        channel_name
                    )
                return config_cache[channel_name]

            def should_abort_send() -> bool:
                if self._stopping:
                    logger.info("[Send] 暂停请求已生效，停止后续分发。")
                    return True
                if self._queue_clear_stale(clear_generation):
                    logger.info("[Send] 队列清空期间停止后续分发。")
                    return True
                return False

            if should_abort_send():
                return QQSendSummary(attempted_batch_indexes=())

            forward_cfg = self.config.get("forward_config", {})
            strict_ack = forward_cfg.get("send_result_strict_ack", False)
            synthetic_ack_indexes = (
                () if strict_ack else tuple(range(len(batches_with_channel)))
            )
            default_qq_summary = QQSendSummary(
                acked_batch_indexes=synthetic_ack_indexes,
                failed_batch_indexes=tuple(range(len(batches_with_channel)))
                if strict_ack
                else (),
                deferred_batch_indexes=(),
                error_types={},
                synthetic_ack_batch_indexes=synthetic_ack_indexes,
            )
            attempted_indexes: list[int] = []
            telegram_acked_indexes: list[int] = []
            telegram_failed_indexes: list[int] = []

            def finish(summary: QQSendSummary | None) -> QQSendSummary:
                return _extend_send_summary(
                    summary or default_qq_summary,
                    attempted=tuple(attempted_indexes),
                    telegram_acked=tuple(telegram_acked_indexes),
                    telegram_failed=tuple(telegram_failed_indexes),
                )

            async def send_qq(**kwargs):
                attempted_indexes.extend(kwargs["batch_indexes"])
                return await self._send_to_qq_and_count(**kwargs)

            qq_summary = None
            merge_threshold = forward_cfg.get("qq_merge_threshold", 0)
            merge_mode = forward_cfg.get("qq_big_merge_mode", "独立频道")

            if merge_threshold <= 1:
                merge_mode = "关闭"

            # ─── 本次调用尝试转发的总消息条数 ───
            attempted_count = sum(len(msgs) for msgs, _ in batches_with_channel)
            self.stats["forward_attempts"] += attempted_count
            logger.debug(f"[Stats] 本次发送调度尝试转发 {attempted_count} 条消息")

            from collections import defaultdict

            qq_send_budget_raw = forward_cfg.get("qq_send_logical_unit_budget", 0)
            try:
                qq_send_budget = int(qq_send_budget_raw)
            except (TypeError, ValueError):
                qq_send_budget = 0
            if qq_send_budget < 0:
                qq_send_budget = 0

            qq_send_groups = defaultdict(list)
            deferred_qq_indexes: list[int] = []
            completed_qq_indexes: list[int] = []
            qq_allowed_count = 0
            completed_qq_targets_by_batch: dict[int, list[str]] = {}
            completed_target_sessions_by_batch: dict[int, tuple[str, ...]] = {}
            pending_items_by_key: dict[tuple[str, int], list[dict]] = defaultdict(list)
            for item in self.storage.get_all_pending():
                pending_items_by_key[(item["channel"], item["id"])].append(item)

            for batch_index, (msgs, src_channel) in enumerate(batches_with_channel):
                effective_cfg = get_effective_config(src_channel)
                target_sessions = self._normalize_target_list(
                    effective_cfg["effective_target_qq_sessions"]
                )
                if not target_sessions:
                    continue
                completed_targets = self._completed_qq_targets_for_batch(
                    src_channel, msgs, pending_items_by_key
                )
                if completed_targets:
                    completed_qq_targets_by_batch[batch_index] = completed_targets
                    if set(target_sessions).issubset(set(completed_targets)):
                        completed_qq_indexes.append(batch_index)
                        completed_target_sessions_by_batch[batch_index] = tuple(
                            completed_targets
                        )
                        continue
                if qq_send_budget > 0 and qq_allowed_count >= qq_send_budget:
                    deferred_qq_indexes.append(batch_index)
                    continue
                qq_send_groups[src_channel].append((batch_index, msgs))
                qq_allowed_count += 1

            budget_summary = QQSendSummary(
                acked_batch_indexes=tuple(completed_qq_indexes),
                failed_batch_indexes=(),
                deferred_batch_indexes=tuple(deferred_qq_indexes),
                error_types={},
                completed_target_sessions=completed_target_sessions_by_batch,
            )

            # ─── QQ 转发部分 ───
            if merge_mode == "混合所有频道":
                # 分离：有专属群的频道强制独立，无专属群的才参与混合
                mixable_batches = []
                mixable_channels = set()
                exclusive_tasks = []

                def close_exclusive_tasks() -> None:
                    for _, task_coro in exclusive_tasks:
                        with suppress(Exception):
                            task_coro.close()

                for src_channel, msg_groups in qq_send_groups.items():
                    if should_abort_send():
                        close_exclusive_tasks()
                        return finish(qq_summary)
                    effective_cfg = get_effective_config(src_channel)
                    target_sessions = effective_cfg["effective_target_qq_sessions"]
                    if not target_sessions:
                        continue

                    if effective_cfg["has_exclusive_qq_sessions"]:
                        # 专属群 → 独立发送，不参与混合
                        display_name = await self._get_display_name(src_channel)
                        exclusive_tasks.append(
                            (
                                [index for index, _ in msg_groups],
                                send_qq(
                                    src_channel=src_channel,
                                    batches=[msgs for _, msgs in msg_groups],
                                    batch_indexes=[index for index, _ in msg_groups],
                                    display_name=display_name,
                                    effective_cfg=effective_cfg,
                                    is_mixed=False,
                                    completed_qq_targets_by_batch=completed_qq_targets_by_batch,
                                ),
                            )
                        )
                        logger.debug(f"[QQ] {src_channel} 使用专属群，走独立发送")
                    else:
                        # 无专属群 → 可参与混合
                        mixable_batches.extend(msg_groups)
                        mixable_channels.add(src_channel)

                # 先并发执行所有专属群发送
                if exclusive_tasks:
                    if should_abort_send():
                        close_exclusive_tasks()
                        return finish(qq_summary)
                    exclusive_results = await asyncio.gather(
                        *(task for _, task in exclusive_tasks), return_exceptions=True
                    )
                    if should_abort_send():
                        return finish(qq_summary)
                    for (batch_indexes, _), result in zip(
                        exclusive_tasks, exclusive_results
                    ):
                        if isinstance(result, BaseException):
                            if not isinstance(result, Exception):
                                raise result
                            qq_summary = self._merge_send_summaries(
                                qq_summary,
                                QQSendSummary(
                                    failed_batch_indexes=tuple(batch_indexes),
                                    error_types={
                                        batch_index: type(result).__name__.lower()
                                        for batch_index in batch_indexes
                                    },
                                ),
                            )
                            continue
                        qq_summary = self._merge_send_summaries(qq_summary, result)

                # 处理混合大合并
                if (
                    mixable_batches
                    and len(mixable_channels) > 1
                    and len(mixable_batches) >= merge_threshold
                ):
                    involved_list = sorted(mixable_channels)
                    logger.info(
                        f"[QQ 大合并] 混合模式触发 | "
                        f"频道数 {len(involved_list)} | 逻辑批次 {len(mixable_batches)} ≥ {merge_threshold}"
                    )
                    if should_abort_send():
                        return finish(qq_summary)

                    first_channel = involved_list[0]
                    display_name = await self._get_display_name(first_channel)
                    effective_cfg = get_effective_config(first_channel)
                    if should_abort_send():
                        return finish(qq_summary)

                    mixed_summary = await send_qq(
                        src_channel=first_channel,
                        batches=[
                            [msgs for _, msgs in mixable_batches]
                        ],  # 注意包一层，表示整组合并
                        batch_indexes=[index for index, _ in mixable_batches],
                        display_name=display_name,
                        effective_cfg=effective_cfg,
                        is_mixed=True,
                        involved_channels=involved_list,
                        completed_qq_targets_by_batch=completed_qq_targets_by_batch,
                    )
                    qq_summary = self._merge_send_summaries(qq_summary, mixed_summary)
                else:
                    # 未达混合阈值 → 按频道普通发送
                    for src_channel in sorted(mixable_channels):
                        if should_abort_send():
                            return finish(qq_summary)
                        groups = qq_send_groups.get(src_channel, [])
                        if not groups:
                            continue

                        display_name = await self._get_display_name(src_channel)
                        effective_cfg = get_effective_config(src_channel)
                        if should_abort_send():
                            return finish(qq_summary)
                        channel_summary = await send_qq(
                            src_channel=src_channel,
                            batches=[msgs for _, msgs in groups],
                            batch_indexes=[index for index, _ in groups],
                            display_name=display_name,
                            effective_cfg=effective_cfg,
                            is_mixed=False,
                            completed_qq_targets_by_batch=completed_qq_targets_by_batch,
                        )
                        qq_summary = self._merge_send_summaries(
                            qq_summary, channel_summary
                        )

            else:
                # 非混合模式 → 逐频道发送
                for src_channel, msg_groups in qq_send_groups.items():
                    if should_abort_send():
                        return finish(qq_summary)
                    effective_cfg = get_effective_config(src_channel)
                    target_sessions = effective_cfg["effective_target_qq_sessions"]
                    if not target_sessions:
                        continue

                    display_name = await self._get_display_name(src_channel)
                    if should_abort_send():
                        return finish(qq_summary)

                    if merge_mode == "关闭":
                        channel_summary = await send_qq(
                            src_channel=src_channel,
                            batches=[msgs for _, msgs in msg_groups],
                            batch_indexes=[index for index, _ in msg_groups],
                            display_name=display_name,
                            effective_cfg=effective_cfg,
                            is_mixed=False,
                            completed_qq_targets_by_batch=completed_qq_targets_by_batch,
                        )
                        qq_summary = self._merge_send_summaries(
                            qq_summary, channel_summary
                        )
                    elif merge_mode == "独立频道":
                        if len(msg_groups) >= merge_threshold:
                            channel_summary = await send_qq(
                                src_channel=src_channel,
                                batches=[
                                    [msgs for _, msgs in msg_groups]
                                ],  # 包一层表示合并
                                batch_indexes=[index for index, _ in msg_groups],
                                display_name=display_name,
                                effective_cfg=effective_cfg,
                                is_mixed=False,
                                completed_qq_targets_by_batch=completed_qq_targets_by_batch,
                            )
                            qq_summary = self._merge_send_summaries(
                                qq_summary, channel_summary
                            )
                        else:
                            channel_summary = await send_qq(
                                src_channel=src_channel,
                                batches=[msgs for _, msgs in msg_groups],
                                batch_indexes=[index for index, _ in msg_groups],
                                display_name=display_name,
                                effective_cfg=effective_cfg,
                                is_mixed=False,
                                completed_qq_targets_by_batch=completed_qq_targets_by_batch,
                            )
                            qq_summary = self._merge_send_summaries(
                                qq_summary, channel_summary
                            )

            if completed_qq_indexes or deferred_qq_indexes:
                qq_summary = self._merge_send_summaries(qq_summary, budget_summary)

            # ─── Telegram 转发部分 ───
            tg_target = str(self.config.get("target_channel", "") or "").strip()
            if tg_target:
                if should_abort_send():
                    return finish(qq_summary)
                pending_by_key = {
                    (item["channel"], item["id"]): item
                    for item in self.storage.get_all_pending()
                }
                for batch_index, (msgs, src_channel) in enumerate(
                    batches_with_channel
                ):
                    if should_abort_send():
                        return finish(qq_summary)
                    batch_ids = [msg.id for msg in msgs]
                    if batch_ids and all(
                        pending_by_key.get((src_channel, msg_id), {}).get(
                            "last_tg_target", ""
                        )
                        == tg_target
                        for msg_id in batch_ids
                    ):
                        telegram_acked_indexes.append(batch_index)
                        continue
                    try:
                        effective_cfg = get_effective_config(src_channel)
                        attempted_indexes.append(batch_index)
                        await self.tg_sender.send(
                            batches=[msgs],
                            src_channel=src_channel,
                            effective_cfg=effective_cfg,
                        )
                        telegram_acked_indexes.append(batch_index)
                        if should_abort_send():
                            return finish(qq_summary)
                        self.stats["forward_success"] += len(msgs)
                        self.storage.mark_pending_tg_forwarded(
                            src_channel, batch_ids, tg_target
                        )
                        logger.debug(
                            f"[Stats] TG 转发成功 {len(msgs)} 条  {src_channel} → {tg_target}"
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        telegram_failed_indexes.append(batch_index)
                        self.stats["forward_failed"] += len(msgs)
                        logger.error(
                            f"[Stats] TG 转发失败 {len(msgs)} 条  {src_channel} → {tg_target} : {e}"
                        )

            return finish(qq_summary)

    async def _send_to_qq_and_count(
        self,
        src_channel: str,
        batches: list,
        batch_indexes: list[int],
        display_name: str,
        effective_cfg: dict,
        is_mixed: bool = False,
        involved_channels: list[str] | None = None,
        completed_qq_targets_by_batch: dict[int, list[str]] | None = None,
    ):
        batch_message_counts = self._qq_batch_message_counts(batches)
        try:
            local_completed_targets_by_batch: dict[int, tuple[str, ...]] = {}
            if completed_qq_targets_by_batch:
                for local_index, global_index in enumerate(batch_indexes):
                    completed_targets = self._normalize_target_list(
                        completed_qq_targets_by_batch.get(global_index, [])
                    )
                    if not completed_targets:
                        continue
                    local_completed_targets_by_batch[local_index] = tuple(
                        completed_targets
                    )
            qq_summary = await self.qq_sender.send(
                batches=batches,
                src_channel=src_channel,
                display_name=display_name,
                effective_cfg=effective_cfg,
                involved_channels=involved_channels if is_mixed else None,
                completed_target_sessions_by_batch=local_completed_targets_by_batch
                or None,
            )
            if qq_summary is None:
                return QQSendSummary()
            success_count = sum(
                batch_message_counts[index]
                for index in qq_summary.acked_batch_indexes
                if 0 <= index < len(batch_message_counts)
            )
            self.stats["forward_success"] += success_count
            logger.debug(f"[Stats] QQ 转发成功 {success_count} 条  @{src_channel}")
            return QQSendSummary(
                acked_batch_indexes=tuple(
                    batch_indexes[index]
                    for index in qq_summary.acked_batch_indexes
                    if 0 <= index < len(batch_indexes)
                ),
                failed_batch_indexes=tuple(
                    batch_indexes[index]
                    for index in qq_summary.failed_batch_indexes
                    if 0 <= index < len(batch_indexes)
                ),
                deferred_batch_indexes=tuple(
                    batch_indexes[index]
                    for index in qq_summary.deferred_batch_indexes
                    if 0 <= index < len(batch_indexes)
                ),
                error_types={
                    batch_indexes[index]: error_type
                    for index, error_type in qq_summary.error_types.items()
                    if 0 <= index < len(batch_indexes)
                },
                target_sessions=getattr(qq_summary, "target_sessions", ()),
                target_sessions_by_batch={
                    batch_indexes[index]: targets
                    for index, targets in getattr(
                        qq_summary, "target_sessions_by_batch", {}
                    ).items()
                    if 0 <= index < len(batch_indexes)
                },
                completed_target_sessions={
                    batch_indexes[index]: targets
                    for index, targets in getattr(
                        qq_summary, "completed_target_sessions", {}
                    ).items()
                    if 0 <= index < len(batch_indexes)
                },
                synthetic_ack_batch_indexes=tuple(
                    batch_indexes[index]
                    for index in getattr(
                        qq_summary, "synthetic_ack_batch_indexes", ()
                    )
                    if 0 <= index < len(batch_indexes)
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            failed_count = sum(batch_message_counts)
            self.stats["forward_failed"] += failed_count
            logger.error(f"[Stats] QQ 转发失败 {failed_count} 条  @{src_channel} : {e}")
            return QQSendSummary(
                acked_batch_indexes=(),
                failed_batch_indexes=tuple(batch_indexes),
                deferred_batch_indexes=(),
                error_types={
                    batch_index: type(e).__name__.lower()
                    for batch_index in batch_indexes
                },
            )

    def stop(self):
        """停止转发器工作"""
        self.request_stop()

    async def shutdown(self, timeout: float = 10.0) -> None:
        """等待运行中的任务结束；超时后取消剩余任务。"""
        self.request_stop()
        pending_tasks = [task for task in self._active_tasks if not task.done()]
        if pending_tasks:
            try:
                await asyncio.wait_for(self._shutdown_complete.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning(
                    f"[Forwarder] 等待在途任务结束超时，准备取消剩余 {len(pending_tasks)} 个任务。"
                )
                for task in pending_tasks:
                    task.cancel()
                with suppress(Exception):
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
        recall_registry = getattr(self, "recall_registry", None)
        if recall_registry is not None:
            await recall_registry.close()

    def _record_channel_fetch_success(self, channel_name: str) -> None:
        now = time.time()
        flood_waits = getattr(self, "_channel_flood_wait_until", None)
        if not isinstance(flood_waits, dict):
            flood_waits = {}
            self._channel_flood_wait_until = flood_waits
        flood_waits.pop(channel_name, None)
        health = getattr(self, "_channel_health", None)
        if not isinstance(health, dict):
            health = {}
            self._channel_health = health
        health[channel_name] = {
            "status": "ok",
            "last_checked_at": now,
            "last_success_at": now,
            "last_error": "",
            "flood_wait_until": 0.0,
        }

    def _record_channel_fetch_flood_wait(
        self, channel_name: str, wait_seconds: int
    ) -> float:
        now = time.time()
        wait_until = now + wait_seconds
        flood_waits = getattr(self, "_channel_flood_wait_until", None)
        if not isinstance(flood_waits, dict):
            flood_waits = {}
            self._channel_flood_wait_until = flood_waits
        flood_waits[channel_name] = wait_until
        health = getattr(self, "_channel_health", None)
        if not isinstance(health, dict):
            health = {}
            self._channel_health = health
        previous = health.get(channel_name, {})
        health[channel_name] = {
            "status": "flood_wait",
            "last_checked_at": now,
            "last_success_at": previous.get("last_success_at"),
            "last_error": f"FloodWait ({wait_seconds}s)",
            "flood_wait_until": wait_until,
        }
        return wait_until

    def _record_channel_fetch_error(
        self, channel_name: str, error: Exception
    ) -> None:
        now = time.time()
        health = getattr(self, "_channel_health", None)
        if not isinstance(health, dict):
            health = {}
            self._channel_health = health
        previous = health.get(channel_name, {})
        health[channel_name] = {
            "status": "error",
            "last_checked_at": now,
            "last_success_at": previous.get("last_success_at"),
            "last_error": str(error)[:200],
            "flood_wait_until": 0.0,
        }

    def get_channel_health_snapshot(
        self, now: float | None = None
    ) -> dict[str, dict]:
        """Return a read-only snapshot of per-channel fetch health."""
        current = time.time() if now is None else float(now)
        health = getattr(self, "_channel_health", {})
        flood_waits = getattr(self, "_channel_flood_wait_until", {})
        if not isinstance(health, dict):
            health = {}
        if not isinstance(flood_waits, dict):
            flood_waits = {}
        snapshot: dict[str, dict] = {}
        for channel_name, raw_entry in health.items():
            entry = dict(raw_entry)
            status = entry.get("status", "idle")
            flood_until = float(
                entry.get("flood_wait_until", 0.0)
                or flood_waits.get(channel_name, 0.0)
                or 0.0
            )
            remaining = max(0.0, flood_until - current)
            if status == "flood_wait" and remaining <= 0:
                status = (
                    "ok" if entry.get("last_success_at") else "idle"
                )
                entry["flood_wait_until"] = 0.0
                remaining = 0.0
            elif status == "flood_wait":
                entry["flood_wait_until"] = flood_until
            else:
                remaining = 0.0
                entry["flood_wait_until"] = 0.0
            entry["status"] = status
            entry.setdefault("last_checked_at", 0.0)
            entry.setdefault("last_success_at", None)
            entry.setdefault("last_error", "")
            entry.setdefault("flood_wait_until", 0.0)
            entry["flood_wait_remaining_sec"] = remaining
            snapshot[channel_name] = entry
        for channel_name, raw_until in flood_waits.items():
            if channel_name in snapshot:
                continue
            flood_until = float(raw_until or 0.0)
            remaining = max(0.0, flood_until - current)
            if remaining <= 0:
                snapshot[channel_name] = {
                    "status": "idle",
                    "last_checked_at": 0.0,
                    "last_success_at": None,
                    "last_error": "",
                    "flood_wait_until": 0.0,
                    "flood_wait_remaining_sec": 0.0,
                }
            else:
                snapshot[channel_name] = {
                    "status": "flood_wait",
                    "last_checked_at": 0.0,
                    "last_success_at": None,
                    "last_error": "",
                    "flood_wait_until": flood_until,
                    "flood_wait_remaining_sec": remaining,
                }
        return snapshot

    async def _fetch_channel_messages(
        self,
        channel_name: str,
        start_date: datetime | None,
        msg_limit: int = 20,
        _retried: bool = False,
    ) -> list[Message]:
        """
        从单个频道获取新消息
        """
        if not self.storage.get_channel_data(channel_name).get("last_post_id"):
            self.storage.update_last_id(channel_name, 0)

        last_id = self.storage.get_channel_data(channel_name)["last_post_id"]
        logger.debug(
            f"[Fetch] 频道: {channel_name} | 记录的最新 ID (last_id): {last_id}"
        )

        try:
            if self._stopping:
                return []
            if not await self._ensure_client_ready():
                logger.error(f"[Fetch] {channel_name}: client is not connected")
                return []

            effective_cfg = self._get_effective_config(channel_name)
            enable_dedup = effective_cfg.get("enable_deduplication", True)

            # 0. 获取频道实体并记录 ID (用于查重)
            entity = await self.client.get_input_entity(
                to_telethon_entity(channel_name)
            )
            if hasattr(entity, "channel_id"):
                self.storage.update_channel_id(channel_name, entity.channel_id)

            new_messages = []

            # 1. 如果没有上次拉取的 ID
            if last_id == 0:
                if start_date:
                    # 执行冷启动：从指定日期开始向后抓取
                    params = {
                        "entity": to_telethon_entity(channel_name),
                        "reverse": True,
                        "offset_date": start_date,
                        "limit": 1000,  # 冷启动设置安全上限
                    }
                    from datetime import timezone as _tz

                    _beijing_tz = _tz(timedelta(hours=8))
                    _display_date = start_date.astimezone(_beijing_tz)
                    logger.info(
                        f"[Fetch] {channel_name}: 首次运行，执行冷启动，从 {_display_date.strftime('%Y-%m-%d')} 开始拉取历史消息"
                    )
                else:
                    # 无冷启动设置：初始化 last_id 为最新消息 ID，不搬运旧消息
                    msgs = await self.client.get_messages(
                        to_telethon_entity(channel_name), limit=1
                    )
                    if msgs:
                        self.storage.update_last_id(channel_name, msgs[0].id)
                        logger.info(
                            f"[Fetch] {channel_name}: 首次运行且无冷启动设置，初始化 ID -> {msgs[0].id}"
                        )
                    self._record_channel_fetch_success(channel_name)
                    return []
            else:
                # 2. 正常增量抓取
                params = {
                    "entity": to_telethon_entity(channel_name),
                    "reverse": True,
                    "min_id": last_id,
                    "limit": msg_limit,
                }
                logger.debug(f"[Fetch] {channel_name}: 增量拉取，ID > {last_id}")

            async for message in self.client.iter_messages(**params):
                if self._stopping:
                    break
                if not isinstance(message, Message):
                    continue
                if not message.id:
                    continue

                # --- 转发查重逻辑 ---
                if enable_dedup and message.fwd_from and message.fwd_from.from_id:
                    from telethon.tl.types import PeerChannel  # type: ignore

                    if isinstance(message.fwd_from.from_id, PeerChannel):
                        src_channel_id = message.fwd_from.from_id.channel_id
                        orig_msg_id = message.fwd_from.channel_post

                        # 查找该 ID 是否对应我们正在监控的某个频道
                        src_channel_name = self.storage.get_channel_name_by_id(
                            src_channel_id
                        )
                        if src_channel_name:
                            # 检查原消息是否已经处理过 (通过比较原频道的 last_post_id)
                            src_data = self.storage.get_channel_data(src_channel_name)
                            src_last_id = src_data.get("last_post_id", 0)

                            if orig_msg_id <= src_last_id:
                                logger.debug(
                                    f"[Fetch] 频道 {channel_name} 的消息 {message.id} 是转发自监控频道 {src_channel_name} 的旧消息 (原 ID: {orig_msg_id} <= 已处理 ID: {src_last_id})，自动跳过。"
                                )
                                continue
                # --- 转发查重逻辑结束 ---

                new_messages.append(message)

            self._record_channel_fetch_success(channel_name)
            return new_messages

        except Exception as e:
            wait_seconds = _extract_flood_wait_seconds(e)
            if wait_seconds is not None:
                wait_until = self._record_channel_fetch_flood_wait(
                    channel_name, wait_seconds
                )
                logger.warning(
                    f"[Fetch] {channel_name}: 触发 FloodWait，冷却 {wait_seconds}s "
                    f"(until={wait_until:.0f})"
                )
                return []

            error_msg = str(e)
            if (
                not _retried
            ) and "Cannot send requests while disconnected" in error_msg:
                logger.warning(
                    f"[Fetch] {channel_name}: disconnected, reconnect and retry once"
                )
                if await self._ensure_client_ready():
                    return await self._fetch_channel_messages(
                        channel_name, start_date, msg_limit, _retried=True
                    )
            if "database disk image is malformed" in error_msg:
                logger.error(
                    "[Fetch] Telethon 数据库文件损坏 (malformed)。建议重载插件。"
                )
            self._record_channel_fetch_error(channel_name, e)
            logger.error(f"[Fetch] {channel_name}: 访问失败 - {e}")
            return []

    def _cleanup_orphaned_files(self):
        """
        启动时清理插件数据目录中的孤儿文件和过期下载缓存。
        """
        plugin_data_dir = self.plugin_data_dir
        if not plugin_data_dir.exists():
            return

        logger.debug(f"[Cleanup] 正在清理临时文件: {self.plugin_data_dir}")
        self.downloader.cleanup_stale_files()
        allowlist = [
            "data.json",
            "user_session.session",
            "user_session.session-journal",
            "user_session.session-shm",
            "user_session.session-wal",
        ]
        deleted_count = 0

        try:
            for file_path in plugin_data_dir.iterdir():
                if file_path.name in allowlist:
                    continue

                if file_path.is_file():
                    try:
                        file_path.unlink()
                        deleted_count += 1
                    except Exception as e:
                        logger.debug(f"[Cleanup] 删除临时文件失败: {file_path}: {e}")

            if deleted_count > 0:
                logger.debug(f"[Cleanup] 清理完成，移除了 {deleted_count} 个孤儿文件。")

        except Exception as e:
            logger.error(f"[Cleanup] 清理文件失败: {e}")
