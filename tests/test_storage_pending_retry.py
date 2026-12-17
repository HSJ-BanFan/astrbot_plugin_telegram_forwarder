import importlib.util
import json
import shutil
import sys
import uuid
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest


def _snapshot_modules(*names: str) -> dict[str, ModuleType | None]:
    return {name: sys.modules.get(name) for name in names}


def _restore_modules(snapshot: dict[str, ModuleType | None]) -> None:
    for name, value in snapshot.items():
        if value is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = value


def load_storage_module():
    root = Path(__file__).resolve().parents[1]
    module_path = root / "common" / "storage.py"
    snapshot = _snapshot_modules("astrbot", "astrbot.api")

    try:
        sys.modules["astrbot"] = MagicMock()
        api_module = ModuleType("astrbot.api")
        api_module.logger = MagicMock()
        sys.modules["astrbot.api"] = api_module

        spec = importlib.util.spec_from_file_location(
            "astrbot_plugin_telegram_forwarder.common.storage",
            module_path,
        )
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        _restore_modules(snapshot)


def test_load_storage_module_restores_astrbot_modules(monkeypatch):
    sentinel = object()
    monkeypatch.setitem(sys.modules, "astrbot", sentinel)
    monkeypatch.setitem(sys.modules, "astrbot.api", sentinel)

    load_storage_module()

    assert sys.modules["astrbot"] is sentinel
    assert sys.modules["astrbot.api"] is sentinel


def make_test_dir() -> Path:
    root = Path(__file__).resolve().parents[1] / ".pytest_tmp"
    root.mkdir(exist_ok=True)
    path = root / f"storage-retry-{uuid.uuid4().hex}"
    path.mkdir()
    return path


def test_storage_accepts_pathlike_data_file():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    data_path = tmp_dir / "data.json"
    try:
        storage = storage_module.Storage(data_path)

        storage.update_channel_id("demo", 123)

        assert data_path.is_file()
        reloaded = storage_module.Storage(data_path)
        assert reloaded.get_channel_name_by_id(123) == "demo"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_add_batch_initializes_retry_fields():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(str(tmp_dir / "data.json"))
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 1,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                }
            ],
        )

        item = storage.get_all_pending()[0]
        assert item["retry_count"] == 0
        assert item["next_retry_at"] == 0
        assert item["last_error_type"] == ""
        assert item["last_error_code"] == ""
        assert item["last_attempt_at"] == 0
        assert item["last_target_session"] == ""
        assert item["completed_qq_targets"] == []
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_get_all_pending_normalizes_legacy_items():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        data_path = tmp_dir / "data.json"
        data_path.write_text(
            json.dumps(
                {
                    "channels": {
                        "demo": {
                            "pending_queue": [
                                {
                                    "id": 2,
                                    "time": 200.0,
                                    "grouped_id": None,
                                    "is_cold_start": False,
                                    "is_monitored": True,
                                }
                            ]
                        }
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        storage = storage_module.Storage(str(data_path))
        item = storage.get_all_pending()[0]
        assert item["retry_count"] == 0
        assert item["next_retry_at"] == 0
        assert item["last_error_type"] == ""
        assert item["last_error_code"] == ""
        assert item["last_attempt_at"] == 0
        assert item["last_target_session"] == ""
        assert item["completed_qq_targets"] == []
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_get_all_pending_normalizes_malformed_completed_qq_targets():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        data_path = tmp_dir / "data.json"
        data_path.write_text(
            json.dumps(
                {
                    "channels": {
                        "demo": {
                            "pending_queue": [
                                {
                                    "id": 3,
                                    "time": 300.0,
                                    "completed_qq_targets": None,
                                },
                                {
                                    "id": 4,
                                    "time": 400.0,
                                    "completed_qq_targets": "target-a",
                                },
                                {
                                    "id": 5,
                                    "time": 500.0,
                                    "completed_qq_targets": [
                                        "target-a",
                                        None,
                                        "",
                                        "  ",
                                        123,
                                    ],
                                },
                            ]
                        }
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        storage = storage_module.Storage(str(data_path))
        items = {item["id"]: item for item in storage.get_all_pending()}

        assert items[3]["completed_qq_targets"] == []
        assert items[4]["completed_qq_targets"] == []
        assert items[5]["completed_qq_targets"] == ["target-a", "123"]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_mark_pending_retry_updates_targeted_items_only():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(str(tmp_dir / "data.json"))
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 11,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
                {
                    "id": 12,
                    "time": 101.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
            ],
        )

        storage.mark_pending_retry(
            "demo",
            [11],
            error_type="timeout",
            target_session="test:GroupMessage:1",
            base_delay=30,
            max_delay=300,
            attempted_at=1000.0,
        )

        items = {item["id"]: item for item in storage.get_all_pending()}
        assert items[11]["retry_count"] == 1
        assert items[11]["next_retry_at"] == 1030.0
        assert items[11]["last_error_type"] == "timeout"
        assert items[11]["last_error_code"] == ""
        assert items[11]["last_attempt_at"] == 1000.0
        assert items[11]["last_target_session"] == "test:GroupMessage:1"
        assert items[11]["completed_qq_targets"] == []
        assert items[12]["retry_count"] == 0
        assert items[12]["next_retry_at"] == 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_clear_pending_retry_resets_targeted_items_only():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(str(tmp_dir / "data.json"))
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 21,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                    "retry_count": 2,
                    "next_retry_at": 1060.0,
                    "last_error_type": "timeout",
                    "last_error_code": "",
                    "last_attempt_at": 1000.0,
                    "last_target_session": "test:GroupMessage:2",
                    "completed_qq_targets": ["test:GroupMessage:1"],
                },
                {
                    "id": 22,
                    "time": 101.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                    "retry_count": 1,
                    "next_retry_at": 1030.0,
                    "last_error_type": "timeout",
                    "last_error_code": "",
                    "last_attempt_at": 1000.0,
                    "last_target_session": "test:GroupMessage:3",
                },
            ],
        )

        storage.clear_pending_retry("demo", [21])

        items = {item["id"]: item for item in storage.get_all_pending()}
        assert items[21]["retry_count"] == 0
        assert items[21]["next_retry_at"] == 0
        assert items[21]["last_error_type"] == ""
        assert items[21]["last_error_code"] == ""
        assert items[21]["last_attempt_at"] == 0
        assert items[21]["last_target_session"] == ""
        assert items[21]["completed_qq_targets"] == []
        assert items[22]["retry_count"] == 1
        assert items[22]["next_retry_at"] == 1030.0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_mark_pending_tg_forwarded_persists_target_per_item():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        data_path = tmp_dir / "data.json"
        storage = storage_module.Storage(str(data_path))
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 31,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
                {
                    "id": 32,
                    "time": 101.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
            ],
        )

        storage.mark_pending_tg_forwarded("demo", [31], "tg-target")
        reloaded = storage_module.Storage(str(data_path))

        items = {item["id"]: item for item in reloaded.get_all_pending()}
        assert items[31]["last_tg_target"] == "tg-target"
        assert items[32]["last_tg_target"] == ""
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_mark_pending_qq_targets_completed_persists_deduped_targets():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        data_path = tmp_dir / "data.json"
        storage = storage_module.Storage(str(data_path))
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 41,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
                {
                    "id": 42,
                    "time": 101.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
            ],
        )

        storage.mark_pending_qq_targets_completed(
            "demo",
            [41],
            ["test:GroupMessage:1", "test:GroupMessage:1"],
        )
        storage.mark_pending_qq_targets_completed(
            "demo",
            [41],
            ["test:GroupMessage:2"],
        )

        reloaded = storage_module.Storage(str(data_path))
        items = {item["id"]: item for item in reloaded.get_all_pending()}
        assert items[41]["completed_qq_targets"] == [
            "test:GroupMessage:1",
            "test:GroupMessage:2",
        ]
        assert items[42]["completed_qq_targets"] == []
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_mark_pending_qq_targets_completed_ignores_blank_or_none_targets():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        data_path = tmp_dir / "data.json"
        storage = storage_module.Storage(str(data_path))
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 43,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                }
            ],
        )

        storage.mark_pending_qq_targets_completed(
            "demo",
            [43],
            [None, "", "  ", "target-a"],
        )

        reloaded = storage_module.Storage(str(data_path))
        item = reloaded.get_all_pending()[0]
        assert item["completed_qq_targets"] == ["target-a"]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_cleanup_expired_pending_returns_actual_source_keys(monkeypatch):
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        data_path = tmp_dir / "data.json"
        data_path.write_text(
            json.dumps(
                {
                    "channels": {
                        "channel-a": {
                            "pending_queue": [
                                {"id": 7, "time": 100.0},
                                {"id": 8, "time": 995.0},
                                {"id": 9, "time": 100.0, "is_cold_start": True},
                            ]
                        },
                        "channel-b": {"pending_queue": [{"id": 7, "time": 100.0}]},
                    }
                }
            ),
            encoding="utf-8",
        )
        storage = storage_module.Storage(data_path)
        clock_calls = []
        save_calls = []
        original_save = storage.save
        monkeypatch.setattr(
            storage_module.time,
            "time",
            lambda: clock_calls.append(1) or 1000.0,
        )
        monkeypatch.setattr(
            storage,
            "save",
            lambda: save_calls.append(1) or original_save(),
        )

        removed = storage.cleanup_expired_pending(10)

        assert removed == frozenset({("channel-a", 7), ("channel-b", 7)})
        assert len(clock_calls) == 1
        assert len(save_calls) == 1
        assert [
            (item["channel"], item["id"]) for item in storage.get_all_pending()
        ] == [("channel-a", 8), ("channel-a", 9)]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_cleanup_expired_pending_skips_save_when_nothing_expires(monkeypatch):
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(tmp_dir / "data.json")
        storage.add_batch_to_pending_queue(
            "demo",
            [{"id": 11, "time": 990.0, "is_cold_start": False}],
        )
        save_calls = []
        monkeypatch.setattr(
            storage_module.time,
            "time",
            lambda: 1000.0,
        )
        monkeypatch.setattr(storage, "save", lambda: save_calls.append(1))

        removed = storage.cleanup_expired_pending(10)

        assert removed == frozenset()
        assert save_calls == []
        assert storage.get_all_pending()[0]["id"] == 11
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_batch_save_is_reentrant_and_writes_once(monkeypatch):
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    data_path = tmp_dir / "data.json"
    try:
        storage = storage_module.Storage(data_path)
        storage.update_channel_id("demo", 11)
        fsync_calls = []
        original_fsync = storage_module.os.fsync

        def record_fsync(fd):
            fsync_calls.append(fd)
            return original_fsync(fd)

        monkeypatch.setattr(storage_module.os, "fsync", record_fsync)

        with storage.batch_save():
            storage.update_channel_id("demo", 22)
            with storage.batch_save():
                storage.add_batch_to_pending_queue(
                    "demo", [{"id": 1, "time": 1.0}]
                )
                storage.update_last_id("demo", 99)

            reloaded_inside = storage_module.Storage(data_path)
            assert reloaded_inside.get_channel_name_by_id(11) == "demo"
            assert reloaded_inside.get_all_pending() == []

        assert len(fsync_calls) == 1
        reloaded = storage_module.Storage(data_path)
        assert reloaded.get_channel_name_by_id(22) == "demo"
        assert reloaded.get_channel_name_by_id(11) is None
        assert reloaded.get_channel_data("demo")["last_post_id"] == 99
        assert reloaded.get_all_pending()[0]["id"] == 1
        assert not data_path.with_name("data.json.tmp").exists()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_batch_save_flushes_dirty_state_on_exception():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    data_path = tmp_dir / "data.json"
    try:
        storage = storage_module.Storage(data_path)
        with pytest.raises(RuntimeError, match="boom"):
            with storage.batch_save():
                storage.update_last_id("demo", 42)
                raise RuntimeError("boom")

        reloaded = storage_module.Storage(data_path)
        assert reloaded.get_channel_data("demo")["last_post_id"] == 42
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_channel_id_index_is_used_with_direct_mutation_fallback():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(tmp_dir / "data.json")
        storage.update_channel_id("demo", 123)

        class CountingChannels(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.items_calls = 0

            def items(self):
                self.items_calls += 1
                return super().items()

        channels = CountingChannels(storage.persistence["channels"])
        storage.persistence["channels"] = channels

        assert storage.get_channel_name_by_id(123) == "demo"
        assert channels.items_calls == 0

        channels["direct"] = {"channel_id": 456}
        assert storage.get_channel_name_by_id(456) == "direct"
        assert channels.items_calls == 1
        assert storage.get_channel_name_by_id(456) == "direct"
        assert channels.items_calls == 1

        channels["demo"]["channel_id"] = 789
        assert storage.get_channel_name_by_id(789) == "demo"
        assert channels.items_calls == 2
        assert storage.get_channel_name_by_id(123) is None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_empty_msg_ids_short_circuit_without_creating_channel(monkeypatch):
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(tmp_dir / "data.json")
        save_calls = []
        monkeypatch.setattr(storage, "save", lambda: save_calls.append(1))

        storage.remove_ids_from_pending("ghost", [])
        storage.mark_pending_retry(
            "ghost",
            [],
            error_type="timeout",
            target_session="target",
            base_delay=60,
            max_delay=300,
            attempted_at=1.0,
        )
        storage.clear_pending_retry("ghost", [])
        storage.mark_pending_tg_forwarded("ghost", [], "tg-target")
        storage.mark_pending_qq_targets_completed("ghost", [], ["qq-target"])
        storage.clear_pending_qq_targets_completed("ghost", [])

        assert save_calls == []
        assert "ghost" not in storage.persistence["channels"]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_reset_pending_retry_backoff_preserves_partial_delivery_progress():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    data_path = tmp_dir / "data.json"
    try:
        storage = storage_module.Storage(data_path)
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 1,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
                {
                    "id": 2,
                    "time": 200.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
            ],
        )
        storage.mark_pending_retry(
            "demo",
            [1],
            error_type="timeout",
            target_session="qq:GroupMessage:1",
            base_delay=60,
            max_delay=300,
            attempted_at=1000.0,
        )
        storage.mark_pending_tg_forwarded("demo", [1], "@tg_target")
        storage.mark_pending_qq_targets_completed(
            "demo", [1], ["aiocqhttp:GroupMessage:111"]
        )
        storage.mark_pending_retry(
            "demo",
            [2],
            error_type="sendmsg_confirmation_timeout",
            target_session="qq:GroupMessage:2",
            base_delay=60,
            max_delay=300,
            attempted_at=1000.0,
        )

        updated = storage.reset_pending_retry_backoff("demo", [1])

        assert updated == 1
        items = {item["id"]: item for item in storage.get_all_pending()}
        assert items[1]["retry_count"] == 0
        assert items[1]["next_retry_at"] == 0
        assert items[1]["last_error_type"] == ""
        assert items[1]["last_error_code"] == ""
        # Partial delivery progress must survive a retry-backoff reset.
        assert items[1]["last_tg_target"] == "@tg_target"
        assert items[1]["completed_qq_targets"] == ["aiocqhttp:GroupMessage:111"]
        assert items[2]["retry_count"] == 1
        assert items[2]["last_error_type"] == "sendmsg_confirmation_timeout"

        reloaded = storage_module.Storage(data_path)
        reloaded_items = {item["id"]: item for item in reloaded.get_all_pending()}
        assert reloaded_items[1]["completed_qq_targets"] == [
            "aiocqhttp:GroupMessage:111"
        ]
        assert reloaded_items[1]["last_tg_target"] == "@tg_target"
        assert reloaded_items[1]["retry_count"] == 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_reset_pending_retry_backoff_all_items_and_empty_ids():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(tmp_dir / "data.json")
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 11,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
                {
                    "id": 12,
                    "time": 200.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
            ],
        )
        storage.mark_pending_retry(
            "demo",
            [11, 12],
            error_type="timeout",
            target_session="qq:GroupMessage:1",
            base_delay=60,
            max_delay=300,
            attempted_at=1000.0,
        )
        storage.mark_pending_qq_targets_completed(
            "demo", [11], ["aiocqhttp:GroupMessage:111"]
        )

        assert storage.reset_pending_retry_backoff("demo", []) == 0
        assert storage.reset_pending_retry_backoff("missing", None) == 0
        assert storage.reset_pending_retry_backoff("demo", None) == 2
        items = {item["id"]: item for item in storage.get_all_pending()}
        assert all(item["retry_count"] == 0 for item in items.values())
        assert all(item["next_retry_at"] == 0 for item in items.values())
        assert items[11]["completed_qq_targets"] == ["aiocqhttp:GroupMessage:111"]
        assert storage.reset_pending_retry_backoff("demo", None) == 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_remove_pending_item_removes_only_targeted_item():
    storage_module = load_storage_module()
    tmp_dir = make_test_dir()
    try:
        storage = storage_module.Storage(tmp_dir / "data.json")
        storage.add_batch_to_pending_queue(
            "demo",
            [
                {
                    "id": 21,
                    "time": 100.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
                {
                    "id": 22,
                    "time": 200.0,
                    "grouped_id": None,
                    "is_cold_start": False,
                    "is_monitored": False,
                },
            ],
        )

        assert storage.remove_pending_item("demo", 999) is False
        assert storage.remove_pending_item("missing", 21) is False
        assert storage.remove_pending_item("demo", 21) is True
        assert storage.remove_pending_item("demo", 21) is False

        remaining = [item["id"] for item in storage.get_all_pending()]
        assert remaining == [22]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
