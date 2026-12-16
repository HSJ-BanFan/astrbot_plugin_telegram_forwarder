from contextlib import contextmanager
import json
import os
import time
from pathlib import Path

from astrbot.api import logger


class Storage:
    """
    数据持久化管理类
    """

    @staticmethod
    def _normalize_target_sessions(value) -> list[str]:
        if not isinstance(value, (list, tuple, set)):
            return []
        normalized: list[str] = []
        for target in value:
            if target is None:
                continue
            target_str = str(target).strip()
            if target_str:
                normalized.append(target_str)
        return normalized

    @staticmethod
    def _normalize_pending_item(msg: dict) -> dict:
        return {
            "id": msg["id"],
            "time": msg["time"],
            "grouped_id": msg.get("grouped_id"),
            "merge_rule_class": msg.get("merge_rule_class", ""),
            "is_cold_start": msg.get("is_cold_start", False),
            "is_monitored": msg.get("is_monitored", False),
            "retry_count": msg.get("retry_count", 0),
            "next_retry_at": msg.get("next_retry_at", 0),
            "last_error_type": msg.get("last_error_type", ""),
            "last_error_code": msg.get("last_error_code", ""),
            "last_attempt_at": msg.get("last_attempt_at", 0),
            "last_target_session": msg.get("last_target_session", ""),
            "last_tg_target": msg.get("last_tg_target", ""),
            "completed_qq_targets": Storage._normalize_target_sessions(
                msg.get("completed_qq_targets", [])
            ),
        }

    def __init__(self, data_file: str | Path):
        """
        初始化存储管理器
        """
        self.data_file = Path(data_file)
        self._channel_id_index: dict[int, str] = {}
        self._batch_depth = 0
        self._dirty = False
        self.persistence = self._load()

    def _load(self) -> dict:
        """从文件加载持久化数据"""
        default_data = {"channels": {}}
        data = default_data

        if self.data_file.exists():
            try:
                with self.data_file.open(encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                logger.warning(f"[Storage] 无法加载数据文件: {e}，将使用默认配置")
                data = default_data

        self._channel_id_index = {}
        channels = data.get("channels", {}) if isinstance(data, dict) else {}
        if isinstance(channels, dict):
            for name, info in channels.items():
                if not isinstance(info, dict):
                    continue
                channel_id = info.get("channel_id")
                if isinstance(channel_id, int) and not isinstance(channel_id, bool):
                    self._channel_id_index.setdefault(channel_id, name)
        return data

    def save(self):
        """保存当前数据到文件"""
        if self._batch_depth > 0:
            self._dirty = True
            return
        self._write_atomic()

    def _write_atomic(self) -> None:
        tmp_file = self.data_file.with_name(f"{self.data_file.name}.tmp")
        try:
            with tmp_file.open("w", encoding="utf-8") as f:
                json.dump(self.persistence, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            tmp_file.replace(self.data_file)
        except OSError as e:
            logger.error(f"[Storage] 保存数据失败: {e}")
            try:
                if tmp_file.exists():
                    tmp_file.unlink()
            except Exception:
                pass

    @contextmanager
    def batch_save(self):
        """把嵌套期间的所有保存合并为一次原子落盘。"""
        self._batch_depth += 1
        try:
            yield
        finally:
            self._batch_depth -= 1
            if self._batch_depth == 0 and self._dirty:
                self._dirty = False
                self._write_atomic()

    def get_channel_data(self, channel_name: str) -> dict:
        """获取频道的持久化数据"""
        if channel_name not in self.persistence["channels"]:
            self.persistence["channels"][channel_name] = {
                "last_post_id": 0,
                "channel_id": None,  # 记录频道的数字 ID，用于转发查重
                "pending_queue": [],
            }

        if "pending_queue" not in self.persistence["channels"][channel_name]:
            self.persistence["channels"][channel_name]["pending_queue"] = []

        if "channel_id" not in self.persistence["channels"][channel_name]:
            self.persistence["channels"][channel_name]["channel_id"] = None

        return self.persistence["channels"][channel_name]

    def update_channel_id(self, channel_name: str, channel_id: int):
        """更新频道的数字 ID"""
        data = self.get_channel_data(channel_name)
        old_channel_id = data.get("channel_id")
        if data.get("channel_id") != channel_id:
            data["channel_id"] = channel_id
            if (
                old_channel_id is not None
                and self._channel_id_index.get(old_channel_id) == channel_name
            ):
                self._channel_id_index.pop(old_channel_id, None)
            if channel_id is not None:
                self._channel_id_index[channel_id] = channel_name
            self.save()
            logger.debug(f"[Storage] 更新频道 {channel_name} 的数字 ID 为 {channel_id}")
        elif channel_id is not None:
            self._channel_id_index.setdefault(channel_id, channel_name)

    def get_channel_name_by_id(self, channel_id: int) -> str | None:
        """根据数字 ID 获取频道名"""
        channels = self.persistence.get("channels", {})
        if not isinstance(channels, dict):
            return None

        channel_name = self._channel_id_index.get(channel_id)
        if channel_name is not None:
            info = channels.get(channel_name)
            if isinstance(info, dict) and info.get("channel_id") == channel_id:
                return channel_name
            self._channel_id_index.pop(channel_id, None)

        for name, info in channels.items():
            if isinstance(info, dict) and info.get("channel_id") == channel_id:
                self._channel_id_index.setdefault(channel_id, name)
                return name
        return None

    def add_to_pending_queue(
        self,
        channel_name: str,
        msg_id: int,
        timestamp: float,
        grouped_id: int | None = None,
        is_cold_start: bool = False,
        is_monitored: bool = False,
    ):
        """添加单条消息到待发送队列"""
        added = self.add_batch_to_pending_queue(
            channel_name,
            [
                {
                    "id": msg_id,
                    "time": timestamp,
                    "grouped_id": grouped_id,
                    "is_cold_start": is_cold_start,
                    "is_monitored": is_monitored,
                }
            ],
        )
        if not added:
            logger.debug(f"[Storage] 消息 {msg_id} 已在队列中，跳过。")

    def add_batch_to_pending_queue(self, channel_name: str, messages: list) -> int:
        """批量添加消息到待发送队列，减少高频落盘开销"""
        data = self.get_channel_data(channel_name)
        existing_ids = {m["id"] for m in data["pending_queue"]}
        added_count = 0

        for msg in messages:
            msg_id = msg["id"]
            if msg_id in existing_ids:
                continue

            data["pending_queue"].append(self._normalize_pending_item(msg))
            existing_ids.add(msg_id)
            added_count += 1

        if added_count > 0:
            self.save()
            logger.debug(
                f"[Storage] 批量写入 {channel_name} 待发送队列: +{added_count} "
                f"(当前队列大小: {len(data['pending_queue'])})"
            )
        return added_count

    def update_pending_queue(self, channel_name: str, queue: list):
        """更新频道的待发送队列"""
        data = self.get_channel_data(channel_name)
        old_len = len(data["pending_queue"])
        data["pending_queue"] = queue
        self.save()
        if old_len != len(queue):
            logger.debug(
                f"[Storage] 更新 {channel_name} 队列长度: {old_len} -> {len(queue)}"
            )

    def get_all_pending(self) -> list:
        """获取所有频道的所有待发送消息"""
        all_pending = []
        for channel_name, info in self.persistence.get("channels", {}).items():
            for msg in info.get("pending_queue", []):
                normalized = self._normalize_pending_item(msg)
                all_pending.append({"channel": channel_name, **normalized})
        return all_pending

    def remove_ids_from_pending(self, channel_name: str, msg_ids: list):
        """从待发送队列中移除指定 ID 的消息"""
        id_set = set(msg_ids)
        if not id_set:
            return
        data = self.get_channel_data(channel_name)
        original_len = len(data["pending_queue"])
        data["pending_queue"] = [
            m for m in data["pending_queue"] if m["id"] not in id_set
        ]
        if len(data["pending_queue"]) != original_len:
            self.save()
            logger.debug(
                f"[Storage] 从 {channel_name} 队列移除了 {original_len - len(data['pending_queue'])} 条消息"
            )

    def mark_pending_retry(
        self,
        channel_name: str,
        msg_ids: list[int],
        *,
        error_type: str,
        target_session: str,
        base_delay: int,
        max_delay: int,
        attempted_at: float,
    ) -> None:
        id_set = set(msg_ids)
        if not id_set:
            return
        data = self.get_channel_data(channel_name)
        changed = False
        for item in data["pending_queue"]:
            if item["id"] not in id_set:
                continue
            normalized = self._normalize_pending_item(item)
            retry_count = normalized["retry_count"] + 1
            delay = min(base_delay * (2 ** (retry_count - 1)), max_delay)
            item.update(
                {
                    "retry_count": retry_count,
                    "next_retry_at": attempted_at + delay,
                    "last_error_type": error_type,
                    "last_error_code": "",
                    "last_attempt_at": attempted_at,
                    "last_target_session": target_session,
                }
            )
            changed = True
        if changed:
            self.save()

    def clear_pending_retry(self, channel_name: str, msg_ids: list[int]) -> None:
        id_set = set(msg_ids)
        if not id_set:
            return
        data = self.get_channel_data(channel_name)
        changed = False
        for item in data["pending_queue"]:
            if item["id"] not in id_set:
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
            changed = True
        if changed:
            self.save()

    def mark_pending_tg_forwarded(
        self, channel_name: str, msg_ids: list[int], target_channel: str
    ) -> None:
        id_set = set(msg_ids)
        if not id_set:
            return
        data = self.get_channel_data(channel_name)
        changed = False
        for item in data["pending_queue"]:
            if item["id"] not in id_set:
                continue
            item["last_tg_target"] = target_channel
            changed = True
        if changed:
            self.save()

    def mark_pending_qq_targets_completed(
        self, channel_name: str, msg_ids: list[int], target_sessions: list[str]
    ) -> None:
        id_set = set(msg_ids)
        if not id_set:
            return
        completed_targets = self._normalize_target_sessions(target_sessions)
        if not completed_targets:
            return
        data = self.get_channel_data(channel_name)
        changed = False
        for item in data["pending_queue"]:
            if item["id"] not in id_set:
                continue
            current = self._normalize_pending_item(item)["completed_qq_targets"]
            merged = list(dict.fromkeys([*current, *completed_targets]))
            if merged == current:
                continue
            item["completed_qq_targets"] = merged
            changed = True
        if changed:
            self.save()

    def clear_pending_qq_targets_completed(
        self, channel_name: str, msg_ids: list[int]
    ) -> None:
        id_set = set(msg_ids)
        if not id_set:
            return
        data = self.get_channel_data(channel_name)
        changed = False
        for item in data["pending_queue"]:
            if item["id"] not in id_set:
                continue
            if item.get("completed_qq_targets"):
                item["completed_qq_targets"] = []
                changed = True
        if changed:
            self.save()

    def reset_pending_retry_backoff(
        self, channel_name: str, msg_ids: list[int] | None = None
    ) -> int:
        """Clear retry backoff without discarding partial delivery progress."""
        channel_data = self.persistence.get("channels", {}).get(channel_name)
        if not isinstance(channel_data, dict):
            return 0

        id_set = set(msg_ids) if msg_ids is not None else None
        if id_set is not None and not id_set:
            return 0

        updated = 0
        for item in channel_data.get("pending_queue", []):
            if id_set is not None and item.get("id") not in id_set:
                continue
            needs_reset = (
                item.get("retry_count", 0) != 0
                or item.get("next_retry_at", 0) != 0
                or bool(item.get("last_error_type", ""))
                or bool(item.get("last_error_code", ""))
            )
            if not needs_reset:
                continue
            item.update(
                {
                    "retry_count": 0,
                    "next_retry_at": 0,
                    "last_error_type": "",
                    "last_error_code": "",
                }
            )
            updated += 1

        if updated:
            self.save()
        return updated

    def remove_pending_item(self, channel_name: str, msg_id: int) -> bool:
        """Remove one pending item and report whether it existed."""
        channel_data = self.persistence.get("channels", {}).get(channel_name)
        if not isinstance(channel_data, dict):
            return False
        pending_queue = channel_data.get("pending_queue", [])
        if not any(item.get("id") == msg_id for item in pending_queue):
            return False
        self.remove_ids_from_pending(channel_name, [msg_id])
        return True

    def cleanup_expired_pending(
        self,
        retention_seconds: int,
    ) -> frozenset[tuple[str, int]]:
        """清理过期消息并返回本次实际移除的消息身份。"""
        now = time.time()
        removed: set[tuple[str, int]] = set()
        for channel_name, info in self.persistence.get("channels", {}).items():
            old_queue = info.get("pending_queue", [])
            new_queue = []
            for item in old_queue:
                if item.get("is_cold_start", False) or (
                    now - item["time"] <= retention_seconds
                ):
                    new_queue.append(item)
                else:
                    removed.add((channel_name, item["id"]))
            if len(new_queue) != len(old_queue):
                info["pending_queue"] = new_queue

        if removed:
            self.save()
            logger.debug(f"[Storage] 全局清理了 {len(removed)} 条过期消息。")
        return frozenset(removed)

    def reset_inactive_channels(self, active_channels: list):
        """
        将不在 active_channels 列表中的频道的 last_post_id 清零。
        这确保了如果将来重新启用这些频道，冷启动逻辑能正确触发。
        """
        changed = False
        for channel_name, info in self.persistence.get("channels", {}).items():
            if channel_name not in active_channels:
                if info.get("last_post_id", 0) != 0:
                    info["last_post_id"] = 0
                    logger.info(
                        f"[Storage] 频道 {channel_name} 当前未被监控，已重置其 last_post_id 为 0"
                    )
                    changed = True

        if changed:
            self.save()

    def update_last_id(self, channel_name: str, last_id: int):
        """
        更新频道的最后处理消息ID

        Args:
            channel_name: 频道名称或ID
            last_id: 最后处理的消息ID

        行为：
            - 立即保存到文件，确保持久化
            - 如果频道不存在，自动创建
        """
        # 确保频道存在
        if channel_name not in self.persistence["channels"]:
            self.persistence["channels"][channel_name] = {}

        # 更新最后消息ID
        self.persistence["channels"][channel_name]["last_post_id"] = last_id

        # 立即保存到文件
        self.save()
