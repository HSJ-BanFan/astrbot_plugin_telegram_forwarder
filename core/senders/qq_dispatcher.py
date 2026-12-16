"""QQ 目标分发辅助函数。

该模块承接“已经预处理完成”的批次数据，并负责把它们发送到一个或多个 QQ 目标。
这里集中处理大合并、逐批降级、熔断跳过、失败快速停止等发送策略，
避免 `QQSender.send()` 主流程被大量分发表达式淹没。
"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import File, Node, Nodes, Record, Video

from .qq_batch_builder import ProcessedBatchData
from .qq_media import _patch_file_to_dict, should_flatten_album_nodes
from .qq_send_prep import positive_int
from .qq_types import SendMessageFn

PROBABLE_DELIVERY_ERROR_TYPES = {"sendmsg_confirmation_timeout"}
# NapCat 合并转发常见瞬时失败：已生成 res_id 但最终 message 为空。
# 仅对此类错误重试大合并；通用 retcode_1200（rich-media / 其它 1200）立即降级，
# 避免把“可能已送达或文件上传失败”的情况整包重发。
BIG_MERGE_RETRYABLE_ERROR_TYPES = {"resid_forward_empty"}
DEFAULT_BIG_MERGE_MAX_ATTEMPTS = 2
DEFAULT_BIG_MERGE_RETRY_DELAY = 2.0
MAX_BIG_MERGE_ATTEMPTS = 5
MAX_BIG_MERGE_RETRY_DELAY = 60.0


def _resolve_big_merge_retry_policy(forward_cfg: dict) -> tuple[int, float]:
    """解析大合并重试次数与间隔。

    Returns:
        (max_attempts, retry_delay_sec)。max_attempts 至少为 1。
    """
    raw_attempts = forward_cfg.get(
        "qq_big_merge_max_attempts", DEFAULT_BIG_MERGE_MAX_ATTEMPTS
    )
    try:
        # OverflowError: int(float("inf"))；JSON 配置里的 Infinity 字面量会解析成 inf。
        max_attempts = int(raw_attempts)
    except (TypeError, ValueError, OverflowError):
        max_attempts = DEFAULT_BIG_MERGE_MAX_ATTEMPTS
    max_attempts = min(MAX_BIG_MERGE_ATTEMPTS, max(1, max_attempts))

    raw_delay = forward_cfg.get(
        "qq_big_merge_retry_delay", DEFAULT_BIG_MERGE_RETRY_DELAY
    )
    try:
        retry_delay = float(raw_delay)
    except (TypeError, ValueError, OverflowError):
        retry_delay = DEFAULT_BIG_MERGE_RETRY_DELAY
    if not math.isfinite(retry_delay):
        retry_delay = DEFAULT_BIG_MERGE_RETRY_DELAY
    retry_delay = min(MAX_BIG_MERGE_RETRY_DELAY, max(0.0, retry_delay))
    return max_attempts, retry_delay


def _is_big_merge_retryable(error_type: str) -> bool:
    return error_type in BIG_MERGE_RETRYABLE_ERROR_TYPES


class SendProcessedBatchFn(Protocol):
    """发送单个已处理批次的可调用协议。"""

    def __call__(
        self,
        *,
        batch_data: ProcessedBatchData,
        unified_msg_origin: str,
        self_id: int,
        node_name: str,
        target_session: str,
        allow_forward_nodes: bool,
    ) -> Awaitable[None]: ...


class RecordTargetFailureFn(Protocol):
    """记录单个目标发送失败的可调用协议。"""

    def __call__(
        self,
        target_session: str,
        *,
        threshold: int,
        cooldown_sec: int,
        now_ts: float,
    ) -> None: ...


@dataclass
class DispatchResult:
    target_successes: dict[int, set[str]]
    target_failures: dict[int, str]
    deferred_batch_indexes: set[int]


def _is_probably_delivered(error_type: str) -> bool:
    return error_type in PROBABLE_DELIVERY_ERROR_TYPES


async def dispatch_processed_batches_to_targets(
    *,
    context_target_sessions: Sequence[str],
    real_batch_count: int,
    processed_batches: Sequence[ProcessedBatchData],
    target_successes: dict[int, set[str]],
    target_failures: dict[int, str],
    deferred_batch_indexes: set[int],
    use_big_merge: bool,
    is_mixed_big_merge: bool,
    forward_cfg: dict,
    self_id: int,
    node_name: str,
    get_lock: Callable[[str], asyncio.Lock],
    target_is_open: Callable[[str, float], bool],
    record_target_success: Callable[[str], None],
    record_target_failure: RecordTargetFailureFn,
    classify_send_error: Callable[[Exception], str],
    send_processed_batch_fn: SendProcessedBatchFn,
    send_message_fn: SendMessageFn,
    fail_fast_limit: int,
    target_circuit_fail_threshold: int,
    target_circuit_cooldown_sec: int,
    log_policy: object | None = None,
) -> DispatchResult:
    """把预处理后的批次发送到每一个 QQ 目标会话。

    这里是发送策略的核心入口：
    - 逐目标加锁，避免同一群并发写入
    - 熔断目标直接跳过并标记延后
    - 满足条件时走大合并发送，提高吞吐
    - 大合并失败后自动降级为逐批发送
    - 连续失败达到阈值后对当前目标快速止损
    """

    async def _dispatch_single_target(
        target_session: str,
    ) -> tuple[dict[int, str], set[int]]:
        local_failures: dict[int, str] = {}
        local_deferred: set[int] = set()
        lock = get_lock(target_session)
        async with lock:
            now_ts = time.time()
            if target_is_open(target_session, now_ts):
                pending_batch_indexes = {
                    batch_index
                    for batch_index in range(real_batch_count)
                    if target_session not in target_successes.get(batch_index, set())
                }
                if not pending_batch_indexes:
                    return local_failures, local_deferred
                logger.warning(
                    f"[QQSender] 目标 {target_session} 熔断冷却中，跳过本轮发送"
                )
                local_deferred.update(pending_batch_indexes)
                return local_failures, local_deferred

            unified_msg_origin = target_session

            if use_big_merge or is_mixed_big_merge:
                # ─── 大合并（包括混合模式） ───
                # 按批次边界拆块，避免同一组图片 / 相册 / 回复上下文被拆到不同块
                chunk_size = forward_cfg.get("qq_merge_chunk_size", 5)
                chunk_delay = forward_cfg.get("qq_merge_chunk_delay", 3)
                big_merge_max_attempts, big_merge_retry_delay = (
                    _resolve_big_merge_retry_policy(forward_cfg)
                )
                batch_chunks: list[list[ProcessedBatchData]] = []
                current_chunk_batches: list[ProcessedBatchData] = []
                current_chunk_nodes = 0
                for batch_data in processed_batches:
                    batch_node_count = len(batch_data["nodes_data"])
                    if (
                        current_chunk_nodes + batch_node_count > chunk_size
                        and current_chunk_batches
                    ):
                        batch_chunks.append(current_chunk_batches)
                        current_chunk_batches = []
                        current_chunk_nodes = 0
                    current_chunk_batches.append(batch_data)
                    current_chunk_nodes += batch_node_count
                if current_chunk_batches:
                    batch_chunks.append(current_chunk_batches)

                total_chunks = len(batch_chunks)
                consecutive_failures = 0
                for chunk_idx, chunk_batches in enumerate(batch_chunks, 1):
                    chunk_send_batches = [
                        batch_data
                        for batch_data in chunk_batches
                        if target_session
                        not in target_successes.get(batch_data["batch_index"], set())
                    ]
                    if not chunk_send_batches:
                        continue
                    chunk_nodes = []
                    chunk_batch_indexes = [
                        bd["batch_index"] for bd in chunk_send_batches
                    ]
                    for bd in chunk_send_batches:
                        chunk_nodes.extend(bd["nodes_data"])
                    # 视频可以先尝试进入大合并；如果 QQ 端拒收，外层异常处理会降级为逐批发送。
                    # 音频和普通文件仍然保守拆发，避免整块合并失败。
                    chunk_blocks_big_merge = any(
                        batch_data.get("contains_audio")
                        or any(
                            isinstance(component, (Record, File))
                            for node_components in batch_data["nodes_data"]
                            for component in node_components
                        )
                        for batch_data in chunk_send_batches
                    )
                    send_each_batch = chunk_blocks_big_merge or len(chunk_nodes) <= 1
                    if send_each_batch:
                        chunk_failed = False
                        for batch_data in chunk_send_batches:
                            batch_index = batch_data["batch_index"]
                            try:
                                await send_processed_batch_fn(
                                    batch_data=batch_data,
                                    unified_msg_origin=unified_msg_origin,
                                    self_id=self_id,
                                    node_name=node_name,
                                    target_session=target_session,
                                    allow_forward_nodes=False,
                                )
                                target_successes[batch_index].add(target_session)
                                record_target_success(target_session)
                            except Exception as e:
                                error_type = classify_send_error(e)
                                if _is_probably_delivered(error_type):
                                    target_successes[batch_index].add(target_session)
                                    record_target_success(target_session)
                                    logger.warning(
                                        f"[QQSender] 批次发送确认超时但 EventRet.result=0，"
                                        f"按已送达处理: batch_index={batch_index}, "
                                        f"target={target_session}, error={e!r}"
                                    )
                                    continue
                                chunk_failed = True
                                local_failures.setdefault(
                                    batch_index,
                                    error_type,
                                )
                                record_target_failure(
                                    target_session,
                                    threshold=target_circuit_fail_threshold,
                                    cooldown_sec=target_circuit_cooldown_sec,
                                    now_ts=time.time(),
                                )
                                logger.error(
                                    f"[QQSender] 批次发送失败: batch_index={batch_index}, "
                                    f"error_type={type(e).__name__}, error={e!r}"
                                )
                        if chunk_failed:
                            consecutive_failures += 1
                            if consecutive_failures >= fail_fast_limit:
                                remaining = sum(
                                    len(batch_data["nodes_data"])
                                    for chunk in batch_chunks[chunk_idx:]
                                    for batch_data in chunk
                                    if target_session
                                    not in target_successes.get(
                                        batch_data["batch_index"], set()
                                    )
                                )
                                logger.warning(
                                    f"[QQSender] 连续 {consecutive_failures} 块失败，"
                                    f"停止本目标剩余 {remaining} 个节点"
                                )
                                break
                            await asyncio.sleep(5)
                            continue
                        consecutive_failures = 0
                        if chunk_idx < total_chunks:
                            await asyncio.sleep(chunk_delay)
                        continue

                    big_merge_outcome = (
                        "pending"  # pending | success | probable_delivery | failed
                    )
                    last_big_merge_error: Exception | None = None
                    last_big_merge_error_type = "send_failed"
                    attempts_used = 0
                    for attempt in range(1, big_merge_max_attempts + 1):
                        attempts_used = attempt
                        try:
                            if len(chunk_nodes) > 1:
                                nodes_list = [
                                    Node(uin=self_id, name=node_name, content=nc)
                                    for nc in chunk_nodes
                                ]
                                message_chain = MessageChain()
                                message_chain.chain.append(Nodes(nodes_list))
                                await send_message_fn(
                                    unified_msg_origin,
                                    message_chain,
                                    send_kind="big_merge",
                                )
                            else:
                                await send_processed_batch_fn(
                                    batch_data=chunk_send_batches[0],
                                    unified_msg_origin=unified_msg_origin,
                                    self_id=self_id,
                                    node_name=node_name,
                                    target_session=target_session,
                                    allow_forward_nodes=False,
                                )
                            big_merge_outcome = "success"
                            break
                        except Exception as e:
                            error_type = classify_send_error(e)
                            if _is_probably_delivered(error_type):
                                for batch_index in chunk_batch_indexes:
                                    target_successes[batch_index].add(target_session)
                                record_target_success(target_session)
                                consecutive_failures = 0
                                logger.warning(
                                    f"[QQSender] 大合并发送确认超时但 EventRet.result=0，"
                                    f"按已送达处理: target={target_session}, "
                                    f"chunk={chunk_idx}/{total_chunks}, "
                                    f"batch_indexes={chunk_batch_indexes}, error={e!r}"
                                )
                                big_merge_outcome = "probable_delivery"
                                break
                            last_big_merge_error = e
                            last_big_merge_error_type = error_type
                            can_retry = (
                                _is_big_merge_retryable(error_type)
                                and attempt < big_merge_max_attempts
                            )
                            if can_retry:
                                logger.warning(
                                    f"[QQSender] 大合并转发到 {target_session} 失败 "
                                    f"(块 {chunk_idx}, 尝试 {attempt}/{big_merge_max_attempts}): "
                                    f"error_type={error_type}, error={e!r}，"
                                    f"{big_merge_retry_delay:.1f}s 后重试"
                                )
                                if big_merge_retry_delay > 0:
                                    await asyncio.sleep(big_merge_retry_delay)
                                continue
                            big_merge_outcome = "failed"
                            break
                    else:
                        # for 正常结束且未 break：重试耗尽
                        if big_merge_outcome == "pending":
                            big_merge_outcome = "failed"

                    if big_merge_outcome == "success":
                        for batch_index in chunk_batch_indexes:
                            target_successes[batch_index].add(target_session)
                        record_target_success(target_session)
                        consecutive_failures = 0
                        if not send_each_batch:
                            if log_policy is not None:
                                log_policy.log_merge_send(
                                    node_name=node_name,
                                    target=target_session,
                                    label=f"{'混合' if is_mixed_big_merge else ''}大合并转发",
                                    chunk_idx=chunk_idx,
                                    total_chunks=total_chunks,
                                    node_count=len(chunk_nodes),
                                    batch_count=len(chunk_send_batches),
                                )
                            else:
                                logger.info(
                                    f"[QQSender] {node_name} -> {target_session}: "
                                    f"{'混合' if is_mixed_big_merge else ''}大合并转发 "
                                    f"({chunk_idx}/{total_chunks}, 本块 {len(chunk_nodes)} 节点 / {len(chunk_send_batches)} 批次)"
                                )
                        if chunk_idx < total_chunks:
                            await asyncio.sleep(chunk_delay)
                        continue

                    if big_merge_outcome == "probable_delivery":
                        # 确认超时按已送达处理时，上面已写入 success，这里只推进块间延迟。
                        if chunk_idx < total_chunks:
                            await asyncio.sleep(chunk_delay)
                        continue

                    e = last_big_merge_error
                    error_type = last_big_merge_error_type
                    logger.warning(
                        f"[QQSender] 大合并转发到 {target_session} 失败 "
                        f"(块 {chunk_idx}, 已尝试 {attempts_used} 次): "
                        f"error_type={type(e).__name__ if e is not None else error_type}, "
                        f"error={e!r}，降级为按批次保守发送"
                    )
                    # 降级的目标是“尽可能保住可发送内容”，而不是维持原始的大合并形态。
                    # 因此后续会按批次逐个尝试，把失败影响限制在当前块内部。
                    chunk_failed = False
                    for fallback_pos, batch_data in enumerate(chunk_send_batches):
                        batch_index = batch_data["batch_index"]
                        has_more_fallback_batches = (
                            fallback_pos < len(chunk_send_batches) - 1
                        )
                        if target_session in target_successes.get(batch_index, set()):
                            continue
                        try:
                            await send_processed_batch_fn(
                                batch_data=batch_data,
                                unified_msg_origin=unified_msg_origin,
                                self_id=self_id,
                                node_name=node_name,
                                target_session=target_session,
                                allow_forward_nodes=False,
                            )
                            target_successes[batch_index].add(target_session)
                            record_target_success(target_session)
                            if has_more_fallback_batches:
                                await asyncio.sleep(chunk_delay)
                        except Exception as e2:
                            error_type = classify_send_error(e2)
                            if _is_probably_delivered(error_type):
                                target_successes[batch_index].add(target_session)
                                record_target_success(target_session)
                                logger.warning(
                                    f"[QQSender] 降级批次发送确认超时但 EventRet.result=0，"
                                    f"按已送达处理: batch_index={batch_index}, "
                                    f"target={target_session}, error={e2!r}"
                                )
                                if has_more_fallback_batches:
                                    await asyncio.sleep(chunk_delay)
                                continue
                            chunk_failed = True
                            local_failures.setdefault(
                                batch_index,
                                error_type,
                            )
                            record_target_failure(
                                target_session,
                                threshold=target_circuit_fail_threshold,
                                cooldown_sec=target_circuit_cooldown_sec,
                                now_ts=time.time(),
                            )
                            logger.error(
                                f"[QQSender] 降级批次发送失败: "
                                f"error_type={type(e2).__name__}, error={e2!r}"
                            )
                    if chunk_failed:
                        consecutive_failures += 1
                    else:
                        consecutive_failures = 0
                    if chunk_failed and consecutive_failures >= fail_fast_limit:
                        remaining = sum(
                            len(batch_data["nodes_data"])
                            for chunk in batch_chunks[chunk_idx:]
                            for batch_data in chunk
                            if target_session
                            not in target_successes.get(
                                batch_data["batch_index"], set()
                            )
                        )
                        logger.warning(
                            f"[QQSender] 连续 {consecutive_failures} 块失败，"
                            f"停止本目标剩余 {remaining} 个节点"
                        )
                        break
                    # 与 send_each_batch 一致：失败用固定冷却，成功用 chunk_delay。
                    if chunk_failed:
                        await asyncio.sleep(5)
                    elif chunk_idx < total_chunks:
                        await asyncio.sleep(chunk_delay)
            else:
                # 普通发送（逐个小相册 / 单条）
                consecutive_failures = 0
                for batch_data in processed_batches:
                    batch_index = batch_data["batch_index"]
                    if target_session in target_successes.get(batch_index, set()):
                        continue
                    try:
                        await send_processed_batch_fn(
                            batch_data=batch_data,
                            unified_msg_origin=unified_msg_origin,
                            self_id=self_id,
                            node_name=node_name,
                            target_session=target_session,
                            allow_forward_nodes=True,
                        )
                        target_successes[batch_index].add(target_session)
                        record_target_success(target_session)
                        consecutive_failures = 0
                        await asyncio.sleep(1)
                    except Exception as e:
                        error_type = classify_send_error(e)
                        if _is_probably_delivered(error_type):
                            target_successes[batch_index].add(target_session)
                            record_target_success(target_session)
                            consecutive_failures = 0
                            logger.warning(
                                f"[QQSender] 发送确认超时但 EventRet.result=0，"
                                f"按已送达处理: batch_index={batch_index}, "
                                f"target={target_session}, error={e!r}"
                            )
                            await asyncio.sleep(1)
                            continue
                        consecutive_failures += 1
                        local_failures.setdefault(
                            batch_index,
                            error_type,
                        )
                        record_target_failure(
                            target_session,
                            threshold=target_circuit_fail_threshold,
                            cooldown_sec=target_circuit_cooldown_sec,
                            now_ts=time.time(),
                        )
                        logger.error(f"[QQSender] 转发到 {target_session} 异常: {e}")
                        if consecutive_failures >= fail_fast_limit:
                            logger.warning(
                                f"[QQSender] 目标 {target_session} 连续失败 {consecutive_failures} 次，停止本目标后续批次"
                            )
                            break

        return local_failures, local_deferred

    target_concurrency = min(
        8, positive_int(forward_cfg.get("qq_target_send_concurrency", 3), 3)
    )
    valid_targets = [
        target_session for target_session in context_target_sessions if target_session
    ]
    target_results: list[tuple[dict[int, str], set[int]]] = []
    if len(valid_targets) <= 1 or target_concurrency <= 1:
        for target_session in valid_targets:
            target_results.append(await _dispatch_single_target(target_session))
    else:
        target_semaphore = asyncio.Semaphore(target_concurrency)

        async def _dispatch_bounded(
            target_session: str,
        ) -> tuple[dict[int, str], set[int]]:
            async with target_semaphore:
                return await _dispatch_single_target(target_session)

        tasks = [
            asyncio.create_task(_dispatch_bounded(target_session))
            for target_session in valid_targets
        ]
        try:
            target_results = list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    for local_failures, local_deferred in target_results:
        for batch_index, error_type in local_failures.items():
            target_failures.setdefault(batch_index, error_type)
        deferred_batch_indexes.update(local_deferred)

    return DispatchResult(
        target_successes=target_successes,
        target_failures=target_failures,
        deferred_batch_indexes=deferred_batch_indexes,
    )


async def send_processed_batch(
    *,
    batch_data: ProcessedBatchData,
    unified_msg_origin: str,
    self_id: int,
    node_name: str,
    target_session: str,
    send_message_fn: SendMessageFn,
    map_path: Callable[[str], str],
    should_merge: Callable[[ProcessedBatchData], bool],
    allow_forward_nodes: bool = True,
    album_merge_enabled: bool = True,
    handle_file_send_failure: Callable[
        [File, Exception, ProcessedBatchData, str, str], Awaitable[bool]
    ]
    | None = None,
    log_policy: object | None = None,
) -> None:
    """把单个预处理批次发送到单个 QQ 目标。

    该函数只处理“一个批次发给一个目标”的最小发送单元。
    它会根据批次内容选择合并发送、音频拆分发送或特殊媒体拆分发送，
    以尽量兼顾 QQ 平台兼容性与消息展示完整性。
    """

    def build_file_component(*, name: str | None, file_path: str) -> File:
        return File(name="" if name is None else str(name), file=file_path, url="")

    def set_source_path(component: File, source_path: str) -> None:
        try:
            object.__setattr__(component, "_tgf_source_path", source_path)
        except Exception:
            component.__dict__["_tgf_source_path"] = source_path

    def normalize_file_payload(component: File) -> File:
        if getattr(component, "file", None):
            return component
        compat_file = getattr(component, "file_", None)
        if compat_file:
            normalized = build_file_component(
                name=getattr(component, "name", None),
                file_path=compat_file,
            )
            if getattr(component, "file_", None) is not None:
                setattr(normalized, "file_", component.file_)
            for attr_name in ("_tgf_source_path",):
                attr_value = getattr(component, attr_name, None)
                if attr_value is None:
                    continue
                try:
                    object.__setattr__(normalized, attr_name, attr_value)
                except Exception:
                    normalized.__dict__[attr_name] = attr_value
            _patch_file_to_dict(normalized)
            return normalized
        return component

    def log_file_payload(component: File) -> None:
        logger.info(
            f"[QQSender] File payload -> {target_session}: "
            f"file={getattr(component, 'file', None)!r}, "
            f"file_={getattr(component, 'file_', None)!r}, "
            f"url={getattr(component, 'url', None)!r}, "
            f"name={getattr(component, 'name', None)!r}"
        )

    def safe_file_size(path: str | None) -> int | None:
        if not path:
            return None
        try:
            return Path(path).stat().st_size
        except OSError:
            return None

    def safe_file_exists(path: str | None) -> bool | None:
        if not path:
            return None
        try:
            return Path(path).is_file()
        except OSError:
            return False

    all_nodes_data = batch_data["nodes_data"]
    if should_flatten_album_nodes(batch_data, album_merge_enabled=album_merge_enabled):
        message_chain = MessageChain()
        for node_components in all_nodes_data:
            message_chain.chain.extend(node_components)
        await send_message_fn(unified_msg_origin, message_chain, send_kind="plain")
        label = f"单条普通消息 (相册拍平 {len(all_nodes_data)} 节点)"
        if log_policy is not None:
            log_policy.log_target_summary(
                node_name=node_name, target=target_session, label=label
            )
        else:
            logger.info(f"[QQSender] {node_name} -> {target_session}: {label}")
        return
    if allow_forward_nodes and should_merge(batch_data):
        message_chain = MessageChain()
        nodes_list = [
            Node(uin=self_id, name=node_name, content=nc) for nc in all_nodes_data
        ]
        message_chain.chain.append(Nodes(nodes_list))
        await send_message_fn(
            unified_msg_origin,
            message_chain,
            send_kind="album_merge",
        )
        if log_policy is not None:
            log_policy.log_merge_send(
                node_name=node_name,
                target=target_session,
                label="相册合并",
                chunk_idx=1,
                total_chunks=1,
                node_count=len(all_nodes_data),
                batch_count=1,
            )
        else:
            logger.info(
                f"[QQSender] {node_name} -> {target_session}: 相册合并 ({len(all_nodes_data)} 节点)"
            )
        return

    if batch_data.get("contains_audio"):

        async def send_common_components(components: list) -> None:
            if not components:
                return
            chain = MessageChain()
            chain.chain.extend(components)
            await send_message_fn(
                unified_msg_origin,
                chain,
                send_kind="plain",
            )

        deferred_common_nodes = []
        for node_components in all_nodes_data:
            common_components = []
            sent_audio = False
            for component in node_components:
                if isinstance(component, Record):
                    sent_audio = True
                    for deferred_components in deferred_common_nodes:
                        await send_common_components(deferred_components)
                    deferred_common_nodes.clear()
                    await send_common_components(common_components)
                    common_components.clear()

                    path = getattr(component, "path", None)
                    try:
                        chain = MessageChain([component])
                        await send_message_fn(
                            unified_msg_origin,
                            chain,
                            send_kind="audio_record",
                        )
                    except Exception as e:
                        if not path:
                            raise
                        logger.warning(
                            f"[QQSender] 语音条发送失败，继续发送源文件: target={target_session}, error_type={type(e).__name__}, error={e!r}"
                        )
                    if path:
                        mapped = map_path(path)
                        file_component = build_file_component(
                            name=Path(path).name,
                            file_path=mapped,
                        )
                        set_source_path(file_component, path)
                        _patch_file_to_dict(file_component)
                        log_file_payload(file_component)
                        file_chain = MessageChain([file_component])
                        try:
                            await send_message_fn(
                                unified_msg_origin,
                                file_chain,
                                send_kind="audio_file",
                            )
                        except Exception as fallback_error:
                            logger.error(
                                f"[QQSender] 音频源文件补发失败: target={target_session}, error_type={type(fallback_error).__name__}, error={fallback_error!r}"
                            )
                            raise
                else:
                    if isinstance(component, File):
                        component = normalize_file_payload(component)
                    common_components.append(component)
            if sent_audio:
                await send_common_components(common_components)
                continue
            if common_components:
                deferred_common_nodes.append(common_components)
        for deferred_components in deferred_common_nodes:
            await send_common_components(deferred_components)
        if log_policy is not None:
            log_policy.log_audio_split(
                node_name=node_name,
                target=target_session,
            )
        else:
            logger.info(
                f"[QQSender] {node_name} -> {target_session}: 单条消息 (音频已拆分补文件)"
            )
        return

    special_types = (Record, File, Video)
    batch_has_special = False
    for node_components in all_nodes_data:
        component_types = [type(component).__name__ for component in node_components]
        logger.debug(f"[QQSender] target={target_session} node_types={component_types}")
        has_special = any(isinstance(c, special_types) for c in node_components)
        if has_special:
            batch_has_special = True
            for c in node_components:
                if isinstance(c, special_types):
                    if isinstance(c, File):
                        c = normalize_file_payload(c)
                        log_file_payload(c)
                    if isinstance(c, Video):
                        source_path = getattr(
                            c, "_tgf_source_path", getattr(c, "path", None)
                        )
                        if log_policy is not None:
                            log_policy.log_special_media_ready(
                                target=target_session,
                                batch_index=batch_data.get("batch_index"),
                                node_types=component_types,
                                source_path=source_path,
                                payload_file=getattr(c, "file", None),
                                file_size=safe_file_size(source_path),
                                has_plain_text_same_batch=any(
                                    not isinstance(x, special_types)
                                    for x in node_components
                                ),
                            )
                        else:
                            logger.info(
                                f"[QQSender] Video special media ready: "
                                f"target={target_session}, "
                                f"batch_index={batch_data.get('batch_index')}, "
                                f"node_types={component_types}, "
                                f"source_path={source_path!r}, "
                                f"payload_file={getattr(c, 'file', None)!r}, "
                                f"file_size={safe_file_size(source_path)}, "
                                f"has_plain_text_same_batch={any(not isinstance(x, special_types) for x in node_components)}"
                            )
                    chain = MessageChain([c])
                    try:
                        await send_message_fn(
                            unified_msg_origin,
                            chain,
                            send_kind="special_media",
                        )
                    except Exception as send_error:
                        logger.warning(
                            f"[QQSender] Special media send failed: "
                            f"target={target_session}, "
                            f"batch_index={batch_data.get('batch_index')}, "
                            f"node_types={component_types}, "
                            f"type={type(c).__name__}, "
                            f"file={getattr(c, 'file', None)!r}, "
                            f"file_={getattr(c, 'file_', None)!r}, "
                            f"url={getattr(c, 'url', None)!r}, "
                            f"name={getattr(c, 'name', None)!r}, "
                            f"source_path={getattr(c, '_tgf_source_path', getattr(c, 'path', None))!r}, "
                            f"source_exists={safe_file_exists(getattr(c, '_tgf_source_path', getattr(c, 'path', None)))}, "
                            f"source_size={safe_file_size(getattr(c, '_tgf_source_path', getattr(c, 'path', None)))}, "
                            f"error_type={type(send_error).__name__}, error={send_error!r}"
                        )
                        if (
                            isinstance(c, File)
                            and handle_file_send_failure is not None
                            and await handle_file_send_failure(
                                c,
                                send_error,
                                batch_data,
                                unified_msg_origin,
                                target_session,
                            )
                        ):
                            continue
                        if isinstance(c, Video):
                            path = getattr(
                                c, "_tgf_source_path", getattr(c, "path", None)
                            )
                            if isinstance(send_error, asyncio.TimeoutError):
                                logger.warning(
                                    f"[QQSender] 视频发送超时，跳过本轮源文件补发以避免重复上传: "
                                    f"target={target_session}, source_path={path!r}, "
                                    f"file_size={safe_file_size(path)}, "
                                    f"error_type={type(send_error).__name__}, error={send_error!r}"
                                )
                                raise
                            if path:
                                mapped = map_path(path)
                                logger.warning(
                                    f"[QQSender] 视频发送失败，继续发送源文件: target={target_session}, "
                                    f"source_path={path!r}, mapped_path={mapped!r}, "
                                    f"file_size={safe_file_size(path)}, "
                                    f"error_type={type(send_error).__name__}, error={send_error!r}"
                                )
                                file_component = build_file_component(
                                    name=Path(path).name,
                                    file_path=mapped,
                                )
                                set_source_path(file_component, path)
                                _patch_file_to_dict(file_component)
                                log_file_payload(file_component)
                                try:
                                    await send_message_fn(
                                        unified_msg_origin,
                                        MessageChain([file_component]),
                                        send_kind="video_file",
                                    )
                                except Exception as fallback_error:
                                    logger.error(
                                        f"[QQSender] 视频源文件补发失败: target={target_session}, "
                                        f"source_path={path!r}, mapped_path={mapped!r}, "
                                        f"file_size={safe_file_size(path)}, "
                                        f"error_type={type(fallback_error).__name__}, error={fallback_error!r}"
                                    )
                                    raise
                                continue
                        raise
            common_components = [
                c for c in node_components if not isinstance(c, special_types)
            ]
            if common_components:
                chain = MessageChain()
                chain.chain.extend(common_components)
                await send_message_fn(
                    unified_msg_origin,
                    chain,
                    send_kind="plain",
                )
            continue

        message_chain = MessageChain()
        message_chain.chain.extend(node_components)
        await send_message_fn(
            unified_msg_origin,
            message_chain,
            send_kind="plain",
        )

    if batch_has_special:
        if log_policy is not None:
            log_policy.log_target_summary(
                node_name=node_name,
                target=target_session,
                label="单条消息 (已拆分特殊媒体)",
            )
        else:
            logger.info(
                f"[QQSender] {node_name} -> {target_session}: 单条消息 (已拆分特殊媒体)"
            )
        return

    if log_policy is not None:
        log_policy.log_target_summary(
            node_name=node_name,
            target=target_session,
            label="单条普通消息",
        )
    else:
        logger.info(f"[QQSender] {node_name} -> {target_session}: 单条普通消息")
