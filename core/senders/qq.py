"""QQ 发送门面类。

`QQSender` 对外保留原有发送入口，内部则把运行时探测、批次预处理、目标分发、结果汇总等步骤委托给子模块。
这样做的目的不是改变行为，而是在保持原有语义不变的前提下，把重构后的职责边界稳定下来。
"""

import asyncio
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from telethon.tl.types import Message

try:
    from astrbot.core.utils.path_util import path_Mapping
except ImportError:
    path_Mapping = None

from ..downloader import MediaDownloader
from ..recall import RecallRegistry, extract_message_ids
from .qq_batch_builder import (
    ProcessedBatch,
    ProcessedBatchData,
    build_processed_batches,
)
from .qq_circuit import (
    record_target_failure,
    record_target_success,
    reset_target_circuit as _reset_target_circuit,
    snapshot_target_circuits as _snapshot_target_circuits,
    target_is_open,
)
from .qq_dispatcher import dispatch_processed_batches_to_targets, send_processed_batch
from .qq_file_fallback import handle_file_send_failure, resolve_apk_fallback_policy
from .qq_log_policy import QQLogPolicy
from .qq_media import (
    File,
    Image,
    Record,
    Video,
    batch_contains_audio,
    dispatch_media_file,
    map_path_with_config,
    should_merge_batch_nodes,
)
from .qq_onebot import OneBotMediaCache, QQOneBotAdapter
from .qq_reply_preview import (
    build_reply_preview,
    get_sender_display_name,
    prefetch_reply_previews,
    reply_media_label,
)
from .qq_runtime import get_platform_bot, get_platform_instances, select_qq_platform
from .qq_send_prep import (
    FlattenableBatches,
    flatten_batches,
    normalize_qq_targets,
    positive_int,
    resolve_album_merge_enabled,
    resolve_qq_targets,
    resolve_send_limits,
    resolve_text_processing_options,
)
from .qq_send_summary import (
    build_send_summary,
    collect_processed_batch_local_files,
)
from .qq_targets import (
    classify_send_error,
    dedupe_keep_order,
    session_platform_ids,
    split_qq_targets,
)
from .qq_types import SendKind

_ = Plain, ProcessedBatch, File, Image, Record, Video

DEFAULT_QQ_SEND_TIMEOUT_SEC = 30.0
QQ_LARGE_FILE_GRACE_THRESHOLD_BYTES = 10 * 1024 * 1024
QQ_LARGE_FILE_GRACE_STEP_BYTES = 10 * 1024 * 1024
QQ_LARGE_FILE_GRACE_STEP_SEC = 5.0
QQ_MAX_INITIAL_SEND_TIMEOUT_SEC = 300.0
DEFAULT_TEST_MESSAGE = "✅ Telegram Forwarder 测试消息：QQ 发送链路正常。"
MEDIA_SEND_KINDS = {
    "audio_record",
    "audio_file",
    "video_file",
    "special_media",
    "fallback_file_source",
    "fallback_zip",
}


@dataclass(frozen=True)
class QQSendSummary:
    """面向上层调用方法的批次发送结果。

    QQ 结果保留原有的逐目标语义；附加字段记录本次操作实际调用的发送通道，
    以及 Telegram 目标是否确认成功。`Forwarder` 用这些信息区分真实发送、
    没有目标、部分成功和仅清理队列。
    """

    acked_batch_indexes: tuple[int, ...] = ()
    failed_batch_indexes: tuple[int, ...] = ()
    deferred_batch_indexes: tuple[int, ...] = ()
    error_types: dict[int, str] = field(default_factory=dict)
    target_sessions: tuple[str, ...] = ()
    target_sessions_by_batch: dict[int, tuple[str, ...]] = field(default_factory=dict)
    completed_target_sessions: dict[int, tuple[str, ...]] = field(default_factory=dict)
    synthetic_ack_batch_indexes: tuple[int, ...] = ()
    attempted_batch_indexes: tuple[int, ...] = ()
    telegram_acked_batch_indexes: tuple[int, ...] = ()
    telegram_failed_batch_indexes: tuple[int, ...] = ()


class QQSender:
    """QQ 发送协调器。

    对外提供稳定的 `send()` 入口，内部负责串联以下阶段：
    - 解析目标与发送配置
    - 探测 QQ 平台与 bot 身份
    - 将 Telegram 批次预处理成 QQ 节点
    - 按目标执行分发与降级发送
    - 汇总结果并清理临时文件

    该类本身更偏“编排层”，具体细节会委托给拆分后的子模块实现。
    """

    def __init__(
        self,
        context: star.Context,
        config: AstrBotConfig,
        downloader: MediaDownloader,
        recall_registry: RecallRegistry | None = None,
    ):
        self.context = context
        self.config = config
        self.downloader = downloader
        self.recall_registry = (
            recall_registry
            if recall_registry is not None
            else RecallRegistry.from_config(config)
        )
        self._group_locks = {}  # 群锁，防止并发发送
        self.platform_id = None  # 动态捕获的平台 ID
        self.bot = None  # 动态捕获的 bot 实例
        self.node_name = None  # 合并转发消息时显示的 bot 昵称
        self._bot_identity_cache_platform_id: object | None = None
        self._bot_identity_cache_bot: object | None = None
        self._bot_identity_cache: tuple[int, str] | None = None
        self._bot_login_info_cache_platform_id: object | None = None
        self._bot_login_info_cache_bot: object | None = None
        self._bot_login_info_cache: object | None = None
        self._target_circuit: dict[str, dict[str, float | int]] = {}
        self._debug_override: dict[str, bool] = {}
        self._log_policy = QQLogPolicy(self._debug_enabled)

    def _invalidate_bot_identity_cache(self, *, clear_node_name: bool = False):
        self._bot_identity_cache_platform_id = None
        self._bot_identity_cache_bot = None
        self._bot_identity_cache = None
        self._bot_login_info_cache_platform_id = None
        self._bot_login_info_cache_bot = None
        self._bot_login_info_cache = None
        if clear_node_name:
            self.node_name = None

    async def _ensure_node_name(self, bot, cache_fallback: bool = False):
        """获取 bot 昵称"""
        if self.node_name and self.node_name != "AstrBot":
            return self.node_name

        try:
            # 优先从登录信息获取
            login_info_cached = (
                self._bot_login_info_cache_platform_id == self.platform_id
                and self._bot_login_info_cache_bot is bot
            )
            if login_info_cached:
                info = self._bot_login_info_cache
            else:
                info = await bot.get_login_info()
            if info is not None:
                self._bot_login_info_cache_platform_id = self.platform_id
                self._bot_login_info_cache_bot = bot
                self._bot_login_info_cache = info
            if info and (nickname := info.get("nickname")):
                self.node_name = str(nickname)
                logger.debug(f"[QQSender] 获取到 bot 昵称: {self.node_name}")
            else:
                logger.debug("[QQSender] 未能从登录信息获取到昵称")
        except Exception as e:
            logger.debug(f"[QQSender] 获取 bot 昵称异常: {e}")

        if cache_fallback and not self.node_name:
            self.node_name = "AstrBot"
        return self.node_name

    def _get_lock(self, group_id):
        if group_id not in self._group_locks:
            self._group_locks[group_id] = asyncio.Lock()
        return self._group_locks[group_id]

    def _debug_enabled(self) -> bool:
        """检查当前是否启用 debug 日志模式。

        优先使用 per-target 覆盖，否则回退到全局配置。
        """
        if self._debug_override:
            return any(self._debug_override.values())
        return bool(self.config.get("debug_enabled_default", False))

    def _map_path(self, fpath: str) -> str:
        """映射文件路径（用于跨 Docker 容器文件访问）"""
        return map_path_with_config(
            fpath=fpath,
            context=self.context,
            path_mapping=path_Mapping,
        )

    def _dispatch_media_file(self, fpath: str, audio_mode: str = "record"):
        return dispatch_media_file(
            fpath,
            map_path=self._map_path,
            audio_mode=audio_mode,
            log_policy=self._log_policy,
        )

    @staticmethod
    def _component_local_paths(component: object) -> list[str]:
        paths: list[str] = []
        for attr_name in ("_tgf_source_path", "path", "file", "file_"):
            value = getattr(component, attr_name, None)
            if not value:
                continue
            path = str(value)
            if "://" in path:
                continue
            paths.append(path)
        return paths

    @classmethod
    def _message_chain_local_file_size(cls, components: list[object]) -> int:
        total_size = 0
        seen_paths: set[str] = set()
        for component in components:
            for path in cls._component_local_paths(component):
                if path in seen_paths:
                    continue
                seen_paths.add(path)
                try:
                    total_size += Path(path).stat().st_size
                except OSError:
                    continue
        return total_size

    @staticmethod
    def _timeout_for_payload_size(file_size: int) -> float:
        if file_size <= QQ_LARGE_FILE_GRACE_THRESHOLD_BYTES:
            return DEFAULT_QQ_SEND_TIMEOUT_SEC
        extra_bytes = file_size - QQ_LARGE_FILE_GRACE_THRESHOLD_BYTES
        steps = (
            extra_bytes + QQ_LARGE_FILE_GRACE_STEP_BYTES - 1
        ) // QQ_LARGE_FILE_GRACE_STEP_BYTES
        timeout = DEFAULT_QQ_SEND_TIMEOUT_SEC + steps * QQ_LARGE_FILE_GRACE_STEP_SEC
        return min(float(timeout), QQ_MAX_INITIAL_SEND_TIMEOUT_SEC)

    def _resolve_send_timeout_sec(
        self,
        send_kind: SendKind,
        components: list[object] | None = None,
    ) -> float:
        if components is None:
            components = []
        if send_kind not in MEDIA_SEND_KINDS:
            return DEFAULT_QQ_SEND_TIMEOUT_SEC
        return self._timeout_for_payload_size(
            self._message_chain_local_file_size(components)
        )

    def _send_with_source(
        self,
        source_channel: str,
        *,
        media_cache: OneBotMediaCache | None = None,
    ):
        return partial(
            self._send_with_timeout,
            source_channel=source_channel,
            media_cache=media_cache,
        )

    async def _send_with_timeout(
        self,
        unified_msg_origin: str,
        message_chain: MessageChain,
        *,
        send_kind: SendKind,
        timeout_sec: float | None = None,
        source_channel: str = "",
        media_cache: OneBotMediaCache | None = None,
    ) -> list[str]:
        started_at = time.monotonic()
        components = list(getattr(message_chain, "chain", []))
        component_types = [type(component).__name__ for component in components]
        primary_component = components[0] if components else None
        source_path = getattr(
            primary_component,
            "_tgf_source_path",
            getattr(primary_component, "path", None),
        )
        payload_file = getattr(primary_component, "file", None)
        if timeout_sec is None:
            timeout_sec = self._resolve_send_timeout_sec(send_kind, components)
        onebot = QQOneBotAdapter(
            self.bot,
            self.config,
            self.recall_registry,
            media_cache=media_cache,
        )

        async def fallback_send(fallback_components: list[object]) -> object:
            fallback_chain = (
                message_chain
                if fallback_components == components
                else MessageChain(fallback_components)
            )
            return await self.context.send_message(unified_msg_origin, fallback_chain)

        try:
            onebot_message_ids = await asyncio.wait_for(
                onebot.send(
                    unified_msg_origin,
                    message_chain,
                    target_session=unified_msg_origin,
                    source_channel=source_channel,
                    kind=send_kind,
                    fallback_send=fallback_send,
                ),
                timeout=timeout_sec,
            )
            if onebot_message_ids is None:
                send_result = await asyncio.wait_for(
                    self.context.send_message(unified_msg_origin, message_chain),
                    timeout=timeout_sec,
                )
                message_ids = extract_message_ids(send_result)
            else:
                message_ids = onebot_message_ids
        except asyncio.TimeoutError:
            duration = time.monotonic() - started_at
            logger.warning(
                f"[QQSender] send kind={send_kind} target={unified_msg_origin} "
                f"component_types={component_types} payload_file={payload_file!r} "
                f"source_path={source_path!r} timeout after {duration:.3f}s "
                f"(timeout={timeout_sec:.3f}s)"
            )
            raise
        duration = time.monotonic() - started_at
        self._log_policy.log_send_success(
            send_kind=send_kind,
            target=unified_msg_origin,
            component_types=component_types,
            payload_file=payload_file,
            source_path=source_path,
            duration=duration,
        )
        if onebot_message_ids is None:
            onebot.schedule_recall(
                message_ids,
                target_session=unified_msg_origin,
                source_channel=source_channel,
                kind=send_kind,
            )
        return message_ids

    async def _handle_file_send_failure(
        self,
        component: File,
        error: Exception,
        batch_data: ProcessedBatchData,
        unified_msg_origin: str,
        target_session: str,
        source_channel: str = "",
        media_cache: OneBotMediaCache | None = None,
    ) -> bool:
        send_message_with_source = self._send_with_source(
            source_channel,
            media_cache=media_cache,
        )
        forward_cfg = self.config.get("forward_config", {})
        return await handle_file_send_failure(
            forward_cfg=forward_cfg,
            apk_policy=resolve_apk_fallback_policy(forward_cfg),
            component=component,
            error=error,
            batch_data=batch_data,
            unified_msg_origin=unified_msg_origin,
            target_session=target_session,
            send_message_fn=send_message_with_source,
            map_path=self._map_path,
            classify_send_error=self._classify_send_error,
            plugin_data_dir=getattr(self.downloader, "plugin_data_dir", None),
        )

    @staticmethod
    def _get_sender_display_name(msg: Message) -> str:
        return get_sender_display_name(msg)

    @staticmethod
    def _reply_media_label(msg: Message) -> str:
        return reply_media_label(msg)

    def _build_reply_preview(
        self, reply_msg: Message, strip_links: bool = False
    ) -> str:
        return build_reply_preview(reply_msg, strip_links=strip_links)

    async def _prefetch_reply_previews(
        self, msgs: list[Message], src_channel: str, strip_links: bool = False
    ) -> dict[int, str]:
        return await prefetch_reply_previews(
            msgs=msgs,
            src_channel=src_channel,
            client=getattr(self.downloader, "client", None),
            strip_links=strip_links,
        )

    @staticmethod
    def _batch_contains_audio(nodes_data: list[list[object]]) -> bool:
        return batch_contains_audio(nodes_data)

    @staticmethod
    def _should_merge_batch_nodes(batch_data: ProcessedBatchData) -> bool:
        return should_merge_batch_nodes(batch_data)

    async def _send_processed_batch(
        self,
        batch_data: ProcessedBatchData,
        unified_msg_origin: str,
        self_id: int,
        node_name: str,
        target_session: str,
        allow_forward_nodes: bool = True,
        source_channel: str = "",
        album_merge_enabled: bool = True,
        media_cache: OneBotMediaCache | None = None,
    ) -> None:
        send_message_with_source = self._send_with_source(
            source_channel,
            media_cache=media_cache,
        )
        handle_file_send_failure_with_source = partial(
            self._handle_file_send_failure,
            source_channel=source_channel,
            media_cache=media_cache,
        )

        await send_processed_batch(
            batch_data=batch_data,
            unified_msg_origin=unified_msg_origin,
            self_id=self_id,
            node_name=node_name,
            target_session=target_session,
            send_message_fn=send_message_with_source,
            map_path=self._map_path,
            should_merge=self._should_merge_batch_nodes,
            allow_forward_nodes=allow_forward_nodes,
            album_merge_enabled=album_merge_enabled,
            handle_file_send_failure=handle_file_send_failure_with_source,
            log_policy=self._log_policy,
        )

    async def initialize_runtime(self):
        """尽力在首次发送前预热 QQ 运行时信息。

        这里不会因为平台尚未加载完成而主动抛错，目的是在插件初始化阶段先尝试拿到
        `platform_id` 与 `bot`，从而减少真正开始发送时的探测成本。
        如果此时仍未拿到平台信息，发送阶段会再次尝试补齐。
        """
        await self._bootstrap_qq_runtime()
        if not self.platform_id:
            logger.warning(
                "[QQSender] 初始化阶段未捕获到 QQ 平台实例，后续若使用纯数字目标将无法自动拼接会话名。"
            )

    def _get_platform_instances(self) -> list:
        return get_platform_instances(self.context)

    @staticmethod
    def _dedupe_keep_order(items: Iterable[str]) -> list[str]:
        return dedupe_keep_order(items)

    @staticmethod
    def _split_qq_targets(targets: list) -> tuple[list[str], list[str]]:
        """把 QQ 目标拆分为完整会话名和纯数字群号两类。

        纯数字群号后续需要借助 `platform_id` 补全成完整 session；
        已经是 `platform:MessageType:target_id` 形式的目标则可以直接发送。
        """
        return split_qq_targets(targets)

    @staticmethod
    def _session_platform_ids(session_targets: list[str]) -> list[str]:
        return session_platform_ids(session_targets)

    @staticmethod
    def _classify_send_error(error: Exception) -> str:
        return classify_send_error(error)

    def _target_is_open(self, target_session: str, now_ts: float) -> bool:
        return target_is_open(self._target_circuit, target_session, now_ts)

    def _record_target_failure(
        self,
        target_session: str,
        *,
        threshold: int,
        cooldown_sec: int,
        now_ts: float,
    ) -> None:
        record_target_failure(
            self._target_circuit,
            target_session,
            threshold=threshold,
            cooldown_sec=cooldown_sec,
            now_ts=now_ts,
        )

    def _record_target_success(self, target_session: str) -> None:
        record_target_success(self._target_circuit, target_session)

    def get_target_circuit_snapshot(
        self, now_ts: float | None = None
    ) -> dict[str, dict[str, float | int | bool]]:
        """Return a read-only snapshot of QQ target circuit breakers."""
        current = time.time() if now_ts is None else float(now_ts)
        circuit = getattr(self, "_target_circuit", None)
        if not isinstance(circuit, dict):
            return {}
        return _snapshot_target_circuits(circuit, current)

    def reset_target_circuit(self, target_session: str | None = None) -> int:
        """Reset one QQ target circuit, or all when target is empty/'all'."""
        circuit = getattr(self, "_target_circuit", None)
        if not isinstance(circuit, dict):
            return 0
        return _reset_target_circuit(circuit, target_session)

    async def send_test_message(
        self, target: str, text: str | None = None
    ) -> dict[str, object]:
        """Send a single plain-text diagnostic message to one QQ target."""
        raw_target = str(target or "").strip()
        if not raw_target:
            raise ValueError("QQ 目标不能为空")

        session_targets_cfg, numeric_group_ids = self._split_qq_targets([raw_target])
        if not session_targets_cfg and not numeric_group_ids:
            raise ValueError(f"无效的 QQ 目标：{raw_target}")

        preferred_platform_ids = self._session_platform_ids(session_targets_cfg)
        await self._bootstrap_qq_runtime(preferred_platform_ids=preferred_platform_ids)
        resolved_sessions = self._resolve_context_target_sessions([raw_target])
        if not resolved_sessions:
            raise ValueError(f"无法解析 QQ 目标会话：{raw_target}")
        resolved_session = resolved_sessions[0]

        custom_text = str(text or "").strip()
        final_text = (custom_text or DEFAULT_TEST_MESSAGE)[:200]
        chain = MessageChain([Plain(final_text)])
        message_ids = await self._send_with_timeout(
            resolved_session,
            chain,
            send_kind="plain",
            source_channel="__test__",
        )
        return {
            "target": resolved_session,
            "message_ids": list(message_ids or []),
            "text": final_text,
        }

    async def _bootstrap_qq_runtime(
        self, preferred_platform_ids: list[str] | None = None
    ):
        """从 AstrBot 上下文中探测并缓存 QQ 平台与 bot。

        该方法是 QQ 发送流程与平台运行时之间的衔接点。
        它会优先尊重配置中已经出现过的平台 ID，再按启发式规则选择最像 QQ 的平台实例。
        一旦选中，就把 `platform_id` 与 `bot` 缓存下来，避免每次发送都重复探测。

        缓存只能省掉「重复探测同一个平台」，不能盖过本次目标里明确写定的平台。
        启动阶段没有目标可参考，只能按启发式选一个；把它当成定论，手写在另一个
        账号上的专属目标就会一直从先选中的那个 bot 发出去，且不会报错到用户面前。
        """
        preferred = [pid for pid in (preferred_platform_ids or []) if pid]
        if (
            self.platform_id
            and self.bot
            and (not preferred or self.platform_id in preferred)
        ):
            return

        platforms = self._get_platform_instances()
        if not platforms:
            return

        selected = select_qq_platform(
            platforms,
            preferred_platform_ids,
            self.platform_id,
        )
        if not selected:
            return

        platform, pid, pname_raw = selected
        previous_platform_id = self.platform_id
        previous_bot = self.bot
        self.platform_id = pid
        if pid != previous_platform_id:
            # 换了平台就是换了身份。node_name 属于上一个 bot，留着会把旧号
            # 的昵称盖在合并转发的节点上。
            self._invalidate_bot_identity_cache(clear_node_name=True)
        logger.debug(
            f"[QQSender] 捕获到 QQ 平台: platform_id={pid}, platform_name={pname_raw or 'unknown'}"
        )

        try:
            selected_bot = get_platform_bot(platform)
        except Exception as e:
            logger.debug(f"[QQSender] Bootstrap bot from platform failed: {e}")
        else:
            if selected_bot is not previous_bot:
                self._invalidate_bot_identity_cache(clear_node_name=True)
            self.bot = selected_bot

        if self.bot:
            await self._ensure_node_name(self.bot, cache_fallback=False)

    def _resolve_text_processing_options(
        self,
        effective_cfg: dict[str, object],
        involved_channels: list[str] | None,
    ) -> tuple[bool, bool]:
        return resolve_text_processing_options(
            self.config,
            effective_cfg,
            involved_channels,
        )

    def _resolve_qq_targets(self, effective_cfg: dict[str, object]) -> object:
        return resolve_qq_targets(self.config, effective_cfg)

    @staticmethod
    def _normalize_qq_targets(qq_targets: object) -> list | None:
        return normalize_qq_targets(qq_targets)

    def _resolve_context_target_sessions(self, qq_targets: list) -> list[str]:
        session_targets_cfg, numeric_group_ids = self._split_qq_targets(qq_targets)
        context_target_sessions = list(session_targets_cfg)
        if numeric_group_ids:
            if self.platform_id:
                context_target_sessions.extend(
                    [
                        f"{self.platform_id}:GroupMessage:{gid}"
                        for gid in numeric_group_ids
                    ]
                )
            else:
                logger.warning(
                    "[QQSender] Localhost mode cannot resolve platform_id for numeric QQ target. "
                    "Use full session name (platform:MessageType:target_id) or ensure platform is loaded."
                )
        return self._dedupe_keep_order(context_target_sessions)

    @staticmethod
    def _positive_int(value: object, default: int) -> int:
        return positive_int(value, default)

    def _resolve_send_limits(
        self, forward_cfg: dict[str, object]
    ) -> tuple[int, int, int]:
        return resolve_send_limits(forward_cfg)

    @staticmethod
    def _flatten_batches(
        batches: FlattenableBatches[Message],
    ) -> list[list[Message]]:
        return flatten_batches(batches)

    async def _resolve_bot_send_identity(self) -> tuple[int, str]:
        bot = self.bot
        if not bot and self.platform_id:
            try:
                platform = self.context.get_platform_inst(self.platform_id)
                if platform:
                    if hasattr(platform, "get_client"):
                        bot = platform.get_client()
                    elif hasattr(platform, "bot"):
                        bot = platform.bot
            except Exception as e:
                logger.error(f"[QQSender] Failed to get bot instance: {e}")
        if bot and not self.bot:
            self.bot = bot

        cached_identity = getattr(self, "_bot_identity_cache", None)
        identity_cache_valid = (
            cached_identity is not None
            and self._bot_identity_cache_platform_id == self.platform_id
            and self._bot_identity_cache_bot is bot
        )
        if cached_identity is not None and not identity_cache_valid:
            self._invalidate_bot_identity_cache(clear_node_name=True)
            cached_identity = None
        if identity_cache_valid and cached_identity[0] > 0:
            return cached_identity

        self_id = 0
        node_name = (
            await self._ensure_node_name(bot, cache_fallback=True) if bot else "AstrBot"
        ) or "AstrBot"
        if bot:
            try:
                login_info_cached = (
                    self._bot_login_info_cache_platform_id == self.platform_id
                    and self._bot_login_info_cache_bot is bot
                )
                if login_info_cached:
                    info = self._bot_login_info_cache
                else:
                    info = await bot.get_login_info()
                    self._bot_login_info_cache_platform_id = self.platform_id
                    self._bot_login_info_cache_bot = bot
                    self._bot_login_info_cache = info
                self_id = info.get("user_id", 0) if info else 0
            except Exception as e:
                logger.error(f"[QQSender] 获取 bot 详细信息失败: {e}")
        identity = (self_id, node_name)
        if self_id > 0:
            self._bot_identity_cache_platform_id = self.platform_id
            self._bot_identity_cache_bot = bot
            self._bot_identity_cache = identity
        else:
            self._invalidate_bot_identity_cache()
        return identity

    def _build_send_summary(
        self,
        *,
        context_target_sessions: list[str],
        target_successes: dict[int, set[str]],
        target_failures: dict[int, str],
        deferred_batch_indexes: set[int],
    ) -> QQSendSummary:
        return build_send_summary(
            QQSendSummary,
            context_target_sessions=context_target_sessions,
            target_successes=target_successes,
            target_failures=target_failures,
            deferred_batch_indexes=deferred_batch_indexes,
        )

    def _cleanup_processed_batches(
        self, processed_batches: list[ProcessedBatchData]
    ) -> None:
        local_files = collect_processed_batch_local_files(processed_batches)
        self._cleanup_files(local_files)

    async def send(
        self,
        batches: FlattenableBatches[Message],
        src_channel: str,
        display_name: str | None = None,
        effective_cfg: dict[str, object] | None = None,
        involved_channels: list[str] | None = None,
        completed_target_sessions_by_batch: Mapping[int, Iterable[str]] | None = None,
    ):
        """将一个或多个 Telegram 消息批次转发到 QQ 目标。

        该方法是 QQ 发送的总入口，负责串联完整生命周期：
        配置解析 → 平台探测 → 批次预处理 → 目标分发 → 结果汇总 → 临时文件清理。

        Args:
            batches: 待发送的消息批次列表，允许包含一层嵌套批次分组。
            src_channel: 源 Telegram 频道标识。
            display_name: 展示用频道名；为空时回退到 `src_channel`。
            effective_cfg: 当前发送实际生效的配置。
            involved_channels: 参与本轮合并发送的频道列表。
            completed_target_sessions_by_batch: 各批次已完成发送的 QQ 目标会话
                （批次索引 → 目标集合），命中的目标本轮跳过以避免重复发送；只读。

        Returns:
            `QQSendSummary`，其中批次索引始终对应展平后的逻辑批次顺序，便于上层做确认与重试决策。
        """
        if effective_cfg is None:
            effective_cfg = {}

        strip_links, exclude_text_on_media = self._resolve_text_processing_options(
            effective_cfg, involved_channels
        )
        qq_targets = self._resolve_qq_targets(effective_cfg)

        if not qq_targets or not batches:
            return QQSendSummary()

        qq_targets = self._normalize_qq_targets(qq_targets)
        if qq_targets is None:
            return QQSendSummary()

        session_targets_cfg, numeric_group_ids = self._split_qq_targets(qq_targets)
        preferred_platform_ids = self._session_platform_ids(session_targets_cfg)
        if numeric_group_ids or session_targets_cfg:
            await self._bootstrap_qq_runtime(
                preferred_platform_ids=preferred_platform_ids
            )

        context_target_sessions = self._resolve_context_target_sessions(qq_targets)
        real_batches = self._flatten_batches(batches)

        if not real_batches:
            logger.debug("[QQSender] 展平后无有效批次, 跳过发送")
            return QQSendSummary()

        if not context_target_sessions:
            failed_batch_indexes = tuple(range(len(real_batches)))
            return QQSendSummary(
                failed_batch_indexes=failed_batch_indexes,
                error_types=dict.fromkeys(
                    failed_batch_indexes, "unresolved_target_session"
                ),
            )

        forward_cfg = self.config.get("forward_config", {})
        album_merge_enabled = resolve_album_merge_enabled(forward_cfg)
        qq_merge_threshold = forward_cfg.get("qq_merge_threshold", 0)
        (
            fail_fast_limit,
            target_circuit_fail_threshold,
            target_circuit_cooldown_sec,
        ) = self._resolve_send_limits(forward_cfg)

        logger.debug(
            f"[QQSender] 接收到 {len(batches)} 批次，展平后 {len(real_batches)} 个逻辑批次"
        )

        self_id, node_name = await self._resolve_bot_send_identity()

        is_mixed_big_merge = bool(involved_channels and len(involved_channels) > 1)

        context_target_set = set(context_target_sessions)
        target_successes = {
            batch_index: {
                str(target_session)
                for target_session in (completed_target_sessions_by_batch or {}).get(
                    batch_index, ()
                )
                if str(target_session) in context_target_set
            }
            for batch_index in range(len(real_batches))
        }
        deferred_batch_indexes: set[int] = set()

        if all(
            len(success_sessions) == len(context_target_sessions)
            for success_sessions in target_successes.values()
        ):
            logger.debug("[QQSender] 本轮批次的 QQ 目标均已完成，跳过重复发送")
            return self._build_send_summary(
                context_target_sessions=context_target_sessions,
                target_successes=target_successes,
                target_failures={},
                deferred_batch_indexes=deferred_batch_indexes,
            )

        build_result = await build_processed_batches(
            sender=self,
            real_batches=real_batches,
            src_channel=src_channel,
            display_name=display_name,
            involved_channels=involved_channels,
            strip_links=strip_links,
            exclude_text_on_media=exclude_text_on_media,
        )
        processed_batches = build_result.processed_batches
        target_failures = build_result.target_failures

        use_big_merge = (qq_merge_threshold > 1) and (
            len(processed_batches) >= qq_merge_threshold
        )
        if use_big_merge and not is_mixed_big_merge:
            logger.info(
                f"[QQSender] 本次 {len(processed_batches)} 个逻辑单元 >= 阈值 {qq_merge_threshold}，转为整组合并转发"
            )

        media_cache = OneBotMediaCache()
        send_processed_batch_with_source = partial(
            self._send_processed_batch,
            source_channel=src_channel,
            album_merge_enabled=album_merge_enabled,
            media_cache=media_cache,
        )
        send_message_with_source = self._send_with_source(
            src_channel,
            media_cache=media_cache,
        )
        try:
            dispatch_result = await dispatch_processed_batches_to_targets(
                context_target_sessions=context_target_sessions,
                real_batch_count=len(real_batches),
                processed_batches=processed_batches,
                target_successes=target_successes,
                target_failures=target_failures,
                deferred_batch_indexes=deferred_batch_indexes,
                use_big_merge=use_big_merge,
                is_mixed_big_merge=is_mixed_big_merge,
                forward_cfg=forward_cfg,
                self_id=self_id,
                node_name=node_name,
                get_lock=self._get_lock,
                target_is_open=self._target_is_open,
                record_target_success=self._record_target_success,
                record_target_failure=self._record_target_failure,
                classify_send_error=self._classify_send_error,
                send_processed_batch_fn=send_processed_batch_with_source,
                send_message_fn=send_message_with_source,
                fail_fast_limit=fail_fast_limit,
                target_circuit_fail_threshold=target_circuit_fail_threshold,
                target_circuit_cooldown_sec=target_circuit_cooldown_sec,
                log_policy=self._log_policy,
            )
            target_successes = dispatch_result.target_successes
            target_failures = dispatch_result.target_failures
            deferred_batch_indexes = dispatch_result.deferred_batch_indexes
        finally:
            media_cache.clear()
            self._cleanup_processed_batches(processed_batches)

        return self._build_send_summary(
            context_target_sessions=context_target_sessions,
            target_successes=target_successes,
            target_failures=target_failures,
            deferred_batch_indexes=deferred_batch_indexes,
        )

    @staticmethod
    def _absolute_lexical_path(path: str | Path) -> Path:
        path_obj = Path(path)
        if not path_obj.is_absolute():
            path_obj = Path.cwd() / path_obj

        anchor = path_obj.anchor
        parts: list[str] = []
        for part in path_obj.parts:
            if part in {"", ".", anchor}:
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(part)
        return Path(anchor, *parts) if anchor else Path(*parts)

    def _is_plugin_data_file(self, path: str) -> bool:
        plugin_data_dir = getattr(self, "plugin_data_dir", None) or getattr(
            self.downloader, "plugin_data_dir", None
        )
        if not plugin_data_dir:
            return False
        try:
            plugin_entry_dir = self._absolute_lexical_path(plugin_data_dir)
            entry_path = self._absolute_lexical_path(path)
            plugin_real_dir = plugin_entry_dir.resolve()
            real_path = entry_path.resolve()
            entry_path.relative_to(plugin_entry_dir)
            real_path.relative_to(plugin_real_dir)
            return entry_path.is_file()
        except (OSError, RuntimeError, ValueError):
            return False

    def _cleanup_files(self, files: list[str]):
        """清理临时下载的文件"""
        for f in files:
            if self._is_plugin_data_file(f):
                try:
                    os.remove(f)
                except OSError as e:
                    logger.warning(f"[QQSender] 清理临时文件失败: {f} ({e})")
