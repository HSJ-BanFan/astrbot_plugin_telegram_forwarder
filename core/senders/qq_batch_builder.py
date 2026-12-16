"""QQ 发送前的批次预处理辅助函数。

该模块负责把 Telegram 批次消息整理成 QQ 可直接发送的节点结构，
包括：前缀头部、回复预览、文本清洗、媒体下载后的组件拼装，以及批次级失败记录。
这样发送器后续只需要关心“怎么发”，而不必重复处理“怎么组装”。
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypedDict

from telethon.tl.types import Message

from astrbot.api import logger
from astrbot.api.message_components import (
    BaseMessageComponent,
    File,
    Plain,
    Record,
    Video,
)

from ...common.text_tools import clean_telegram_text, is_numeric_channel_id
from .qq_send_prep import positive_int

if TYPE_CHECKING:
    from .qq import QQSender


class _ProcessedBatchDataRequired(TypedDict):
    """QQ 批次数据中既有的必填字段。"""

    batch_index: int
    nodes_data: list[list[BaseMessageComponent]]
    local_files: list[str]
    contains_audio: bool


class ProcessedBatchData(_ProcessedBatchDataRequired, total=False):
    """分发阶段可直接消费的批次数据结构。

    这是 `QQSender` 各子模块之间共享的稳定中间表示：
    - `batch_index`：逻辑批次索引
    - `nodes_data`：已整理好的 QQ 节点组件列表
    - `local_files`：该批次下载产生的本地临时文件
    - `contains_audio`：是否包含需要特殊发送顺序处理的音频
    """

    is_native_album: bool


@dataclass(frozen=True)
class ProcessedBatch:
    """单个 Telegram 批次转换后的 QQ 节点结果。

    这是 `ProcessedBatchData` 的 dataclass 形式，便于在预处理阶段先以更清晰的属性访问方式组织数据，
    最终再转换成与旧分发代码兼容的字典结构。
    """

    batch_index: int
    nodes_data: list[list[BaseMessageComponent]]
    local_files: list[str]
    contains_audio: bool
    is_native_album: bool = False

    def as_batch_data(self) -> ProcessedBatchData:
        """转换为现有 QQSender 分发流程继续使用的字典结构。"""
        return {
            "batch_index": self.batch_index,
            "nodes_data": self.nodes_data,
            "local_files": self.local_files,
            "contains_audio": self.contains_audio,
            "is_native_album": self.is_native_album,
        }


@dataclass(frozen=True)
class BuildBatchesResult:
    """批次预处理阶段的返回结果。

    除了成功构造出的批次外，这里还会携带预处理阶段就已经确认的失败项，
    这样分发阶段无需再次区分“构造失败”与“发送失败”。
    """

    processed_batches: list[ProcessedBatchData]
    target_failures: dict[int, str] = field(default_factory=dict)


def is_native_telegram_album(msgs: Sequence[object]) -> bool:
    """识别共享原生 grouped_id 的多条消息，排除规则合并批次。"""
    if len(msgs) <= 1:
        return False
    grouped_ids = []
    for msg in msgs:
        if getattr(msg, "_merge_rule_class", None) or getattr(
            msg, "_merge_group_id", None
        ):
            return False
        grouped_id = getattr(msg, "grouped_id", None)
        if grouped_id is None or isinstance(grouped_id, bool) or grouped_id == "":
            return False
        grouped_ids.append(grouped_id)
    return all(grouped_id == grouped_ids[0] for grouped_id in grouped_ids)


def message_expects_downloadable_media(msg: Message) -> bool:
    """消息是否携带应下载的图片/视频/音频/文件媒体。

    下载失败时不应退化为只发 caption；贴纸等 QQ 无法展示的类型不在此列。
    """
    if not getattr(msg, "media", None):
        return False
    if getattr(msg, "sticker", None):
        return False
    skip_attr_names = {
        "DocumentAttributeAnimated",
        "DocumentAttributeCustomEmoji",
    }
    document = getattr(getattr(msg, "media", None), "document", None)
    if document is not None and any(
        getattr(attr, "type", None) == "animated"
        or type(attr).__name__ in skip_attr_names
        for attr in getattr(document, "attributes", []) or []
    ):
        return False
    return bool(
        getattr(msg, "photo", None)
        or getattr(msg, "video", None)
        or getattr(msg, "audio", None)
        or getattr(msg, "voice", None)
        or getattr(msg, "document", None)
        or getattr(msg, "file", None)
    )


async def build_processed_batches(
    *,
    sender: "QQSender",
    real_batches: list[list[Message]],
    src_channel: str,
    display_name: str | None,
    involved_channels: list[str] | None,
    strip_links: bool,
    exclude_text_on_media: bool,
) -> BuildBatchesResult:
    """把 Telegram 逻辑批次转换为 QQ 可分发的批次数据。

    这里的职责是把“消息内容组织”一次性做完：
    文本清洗、引用预览、头部拼接、媒体下载与组件转换都发生在这里。
    经过该函数后，分发器只需要按既定策略发送，不再关心单条消息如何组装。
    """
    if involved_channels and len(involved_channels) > 1:
        formatted = [
            ch if is_numeric_channel_id(ch) else f"@{ch.lstrip('@')}"
            for ch in sorted(involved_channels)
        ]
        if len(formatted) <= 4:
            channels_str = " ".join(formatted)
        else:
            channels_str = " ".join(formatted[:4]) + f" 等{len(formatted) - 4}个频道"
        header = f"From {channels_str}:"
        logger.debug(f"[QQSender] 混合大合并 From: {header}")
    else:
        header_name = display_name or src_channel
        if not header_name.startswith("@") and not is_numeric_channel_id(
            header_name.lstrip("@")
        ):
            header_name = f"@{header_name}"
        header = f"From {header_name}:"

    processed_batches = []
    target_failures: dict[int, str] = {}
    header_added = False
    forward_cfg = sender.config.get("forward_config", {})
    download_concurrency = min(
        8,
        positive_int(forward_cfg.get("media_download_concurrency", 3), 3),
    )

    for batch_index, msgs in enumerate(real_batches):
        all_local_files = []
        all_nodes_data = []
        media_download_failed = False
        batch_header_added = False
        header_added_before_batch = header_added
        try:
            reply_preview_cache = await sender._prefetch_reply_previews(
                msgs, src_channel, strip_links=strip_links
            )
            def assemble_message(msg: Message, files: list[str]) -> None:
                nonlocal header_added, batch_header_added
                current_node_components = []
                text_parts = []
                if msg.text:
                    cleaned = clean_telegram_text(msg.text, strip_links=strip_links)
                    if cleaned:
                        text_parts.append(cleaned)

                media_components = []
                for fpath in files:
                    media_components.extend(sender._dispatch_media_file(fpath))

                should_exclude_text = exclude_text_on_media and bool(files)

                reply_header = getattr(msg, "reply_to", None)
                reply_id = getattr(reply_header, "reply_to_msg_id", None)
                reply_preview = None
                if reply_id is not None:
                    reply_preview = reply_preview_cache.get(reply_id)
                if reply_preview and not should_exclude_text:
                    text_parts.insert(0, reply_preview)

                # 头部只在“第一条真正发出的消息”前加一次。
                # 不能用原始 i==0：首条若因媒体下载失败被跳过，后续成功消息仍需 From 头。
                # 也不能在“仅 header 节点”被丢弃前就把 flag 置 True。
                add_header_this_time = False
                if not should_exclude_text:
                    if involved_channels and len(involved_channels) > 1:
                        if not header_added:
                            add_header_this_time = True
                    elif not batch_header_added:
                        add_header_this_time = True

                if add_header_this_time:
                    if text_parts:
                        text_parts[0] = f"{header}\n​{text_parts[0]}"
                    else:
                        current_node_components.append(Plain(f"{header}\n​"))

                if not should_exclude_text:
                    for t in text_parts:
                        current_node_components.append(Plain(t + "\n"))

                # 部分特殊媒体（视频、语音、文件）在 QQ 侧和纯文本混发时表现不稳定，
                # 因此这里会把“文本节点”和“特殊媒体节点”拆开，降低发送失败概率。
                _node_special_media = [
                    c for c in media_components if isinstance(c, (Video, Record, File))
                ]
                if not should_exclude_text and text_parts and _node_special_media:
                    if current_node_components:
                        all_nodes_data.append(current_node_components)
                        if add_header_this_time:
                            header_added = True
                            batch_header_added = True
                        add_header_this_time = False
                    current_node_components = []

                current_node_components.extend(media_components)

                if current_node_components:
                    is_only_header = (
                        len(current_node_components) == 1
                        and isinstance(current_node_components[0], Plain)
                        and current_node_components[0].text.strip("​\n") in [header, ""]
                    )
                    if not is_only_header:
                        all_nodes_data.append(current_node_components)
                        if add_header_this_time:
                            header_added = True
                            batch_header_added = True

            if len(msgs) > 1 and download_concurrency > 1:
                download_semaphore = asyncio.Semaphore(download_concurrency)

                async def download_one(msg: Message) -> list[str]:
                    async with download_semaphore:
                        return await sender.downloader.download_media(
                            msg, max_size_mb=getattr(msg, "_max_file_size", 0)
                        )

                download_tasks = [
                    asyncio.create_task(download_one(msg)) for msg in msgs
                ]
                task_indexes = {
                    task: index for index, task in enumerate(download_tasks)
                }

                def collect_finished_files() -> list[str]:
                    collected: list[str] = []
                    for task in download_tasks:
                        if task.cancelled():
                            continue
                        try:
                            if task.exception() is not None:
                                continue
                            files = task.result()
                        except asyncio.CancelledError:
                            continue
                        if files:
                            collected.extend(files)
                    return collected

                failure_type: str | None = None
                pending = set(download_tasks)
                try:
                    while pending and failure_type is None:
                        done, pending = await asyncio.wait(
                            pending, return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in sorted(done, key=task_indexes.__getitem__):
                            index = task_indexes[task]
                            try:
                                files = task.result()
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                failure_type = sender._classify_send_error(exc)
                                logger.error(
                                    f"[QQSender] 预处理消息批次异常: {exc}"
                                )
                                break
                            if (
                                message_expects_downloadable_media(msgs[index])
                                and not files
                            ):
                                failure_type = "media_download_failed"
                                logger.warning(
                                    f"[QQSender] 消息 {getattr(msgs[index], 'id', '?')} 媒体下载失败，"
                                    "跳过整条（不发送纯文字 caption）"
                                )
                                break

                    if failure_type is not None and pending:
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                except asyncio.CancelledError:
                    for task in download_tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*download_tasks, return_exceptions=True)
                    sender._cleanup_files(collect_finished_files())
                    raise

                if failure_type is not None:
                    sender._cleanup_files(collect_finished_files())
                    header_added = header_added_before_batch
                    target_failures.setdefault(batch_index, failure_type)
                    continue

                files_by_index = [task.result() for task in download_tasks]
                all_local_files.extend(
                    fpath for files in files_by_index for fpath in files
                )
                for msg, files in zip(msgs, files_by_index):
                    assemble_message(msg, files)
            else:
                for msg in msgs:
                    files = await sender.downloader.download_media(
                        msg, max_size_mb=getattr(msg, "_max_file_size", 0)
                    )
                    if message_expects_downloadable_media(msg) and not files:
                        media_download_failed = True
                        logger.warning(
                            f"[QQSender] 消息 {getattr(msg, 'id', '?')} 媒体下载失败，"
                            "跳过整条（不发送纯文字 caption）"
                        )
                        continue
                    all_local_files.extend(files)
                    assemble_message(msg, files)

            if media_download_failed:
                # 一个逻辑批次必须原子发送。若只发送成功构建的部分，发送汇总会把
                # 整个 batch_index 标为成功，失败媒体随后将从 pending 中永久丢失。
                sender._cleanup_files(all_local_files)
                header_added = header_added_before_batch
                target_failures.setdefault(batch_index, "media_download_failed")
            elif all_nodes_data:
                processed_batches.append(
                    ProcessedBatch(
                        batch_index=batch_index,
                        nodes_data=all_nodes_data,
                        local_files=all_local_files,
                        contains_audio=sender._batch_contains_audio(all_nodes_data),
                        is_native_album=is_native_telegram_album(msgs),
                    ).as_batch_data()
                )
            else:
                target_failures.setdefault(batch_index, "preprocess_empty")
        except Exception as e:
            logger.error(f"[QQSender] 预处理消息批次异常: {e}")
            target_failures.setdefault(batch_index, sender._classify_send_error(e))
            sender._cleanup_files(all_local_files)

    return BuildBatchesResult(
        processed_batches=processed_batches,
        target_failures=target_failures,
    )
