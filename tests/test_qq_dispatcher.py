"""qq_dispatcher 分发引擎单元测试。

聚焦可独立验证的发送策略单元：
- `_is_probably_delivered` 纯函数
- `dispatch_processed_batches_to_targets` 的普通发送路径（成功 / 熔断延后 / 失败快速止损 / 疑似已送达）
- `send_processed_batch` 的相册合并与普通发送路径

大合并（big-merge）的完整分块降级树过于重型，由 test_qq_sender.py 间接覆盖，此处不重复。
"""

import asyncio
import decimal
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import conftest as plugin_conftest

_repo_root = Path(__file__).resolve().parents[1]


def load_dispatcher_module():
    previous = plugin_conftest._register_mock_package_tree()
    try:
        full_name = "astrbot_plugin_telegram_forwarder.core.senders.qq_dispatcher"
        path = _repo_root / "core" / "senders" / "qq_dispatcher.py"
        spec = importlib.util.spec_from_file_location(full_name, str(path))
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = "astrbot_plugin_telegram_forwarder.core.senders"
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        return mod
    finally:
        plugin_conftest._restore_mock_package_tree(previous)


def _plain_component():
    """一个非 Record/File/Video 的组件替身，分发器会把它当作普通(common)组件。"""
    return SimpleNamespace()


def _batch(batch_index=0, nodes=None):
    return {
        "batch_index": batch_index,
        "nodes_data": nodes if nodes is not None else [[_plain_component()]],
    }


async def _nosleep(*_args, **_kwargs):
    """用于 monkeypatch asyncio.sleep，消除测试中的真实等待。"""
    return None


class TestIsProbablyDelivered:
    def test_confirmation_timeout_is_probable(self):
        m = load_dispatcher_module()
        assert m._is_probably_delivered("sendmsg_confirmation_timeout") is True

    def test_other_error_not_probable(self):
        m = load_dispatcher_module()
        assert m._is_probably_delivered("retcode_1200") is False


class TestBigMergeRetryPolicy:
    def test_policy_clamps_untrusted_config_values(self):
        m = load_dispatcher_module()

        assert m._resolve_big_merge_retry_policy(
            {
                "qq_big_merge_max_attempts": 999999,
                "qq_big_merge_retry_delay": 999999,
            }
        ) == (m.MAX_BIG_MERGE_ATTEMPTS, m.MAX_BIG_MERGE_RETRY_DELAY)

    def test_policy_replaces_non_finite_delay(self):
        m = load_dispatcher_module()

        assert m._resolve_big_merge_retry_policy(
            {"qq_big_merge_retry_delay": float("nan")}
        ) == (m.DEFAULT_BIG_MERGE_MAX_ATTEMPTS, m.DEFAULT_BIG_MERGE_RETRY_DELAY)

    @pytest.mark.parametrize(
        "attempts",
        [float("inf"), float("-inf"), decimal.Decimal("Infinity")],
    )
    def test_policy_survives_non_finite_attempts(self, attempts):
        """int(inf) 抛的是 OverflowError，不是 TypeError/ValueError。"""
        m = load_dispatcher_module()

        assert m._resolve_big_merge_retry_policy(
            {"qq_big_merge_max_attempts": attempts}
        ) == (m.DEFAULT_BIG_MERGE_MAX_ATTEMPTS, m.DEFAULT_BIG_MERGE_RETRY_DELAY)

    def test_policy_survives_non_finite_attempts_from_json_config(self):
        # json.loads 默认接受 Infinity 字面量，配置文件里可能真的出现。
        forward_cfg = json.loads('{"qq_big_merge_max_attempts": Infinity}')

        m = load_dispatcher_module()

        assert m._resolve_big_merge_retry_policy(forward_cfg) == (
            m.DEFAULT_BIG_MERGE_MAX_ATTEMPTS,
            m.DEFAULT_BIG_MERGE_RETRY_DELAY,
        )

    def test_policy_replaces_nan_attempts(self):
        m = load_dispatcher_module()

        assert m._resolve_big_merge_retry_policy(
            {"qq_big_merge_max_attempts": float("nan")}
        ) == (m.DEFAULT_BIG_MERGE_MAX_ATTEMPTS, m.DEFAULT_BIG_MERGE_RETRY_DELAY)


class TestDispatchSimplePath:
    @pytest.mark.asyncio
    async def test_single_target_success_records_success(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", _nosleep)
        m = load_dispatcher_module()
        send_batch = AsyncMock()
        successes = {0: set()}
        record_success = MagicMock()
        result = await m.dispatch_processed_batches_to_targets(
            context_target_sessions=["g1"],
            real_batch_count=1,
            processed_batches=[_batch()],
            target_successes=successes,
            target_failures={},
            deferred_batch_indexes=set(),
            use_big_merge=False,
            is_mixed_big_merge=False,
            forward_cfg={},
            self_id=123,
            node_name="bot",
            get_lock=lambda s: asyncio.Lock(),
            target_is_open=lambda s, now: False,
            record_target_success=record_success,
            record_target_failure=MagicMock(),
            classify_send_error=lambda e: "retcode_1200",
            send_processed_batch_fn=send_batch,
            send_message_fn=AsyncMock(),
            fail_fast_limit=3,
            target_circuit_fail_threshold=3,
            target_circuit_cooldown_sec=300,
        )
        send_batch.assert_awaited_once()
        assert "g1" in successes[0]
        record_success.assert_called_once_with("g1")
        assert result.deferred_batch_indexes == set()
        assert result.target_failures == {}

    @pytest.mark.asyncio
    async def test_circuit_open_defers_pending_batches(self):
        m = load_dispatcher_module()
        send_batch = AsyncMock()
        deferred = set()
        result = await m.dispatch_processed_batches_to_targets(
            context_target_sessions=["g1"],
            real_batch_count=1,
            processed_batches=[_batch()],
            target_successes={0: set()},
            target_failures={},
            deferred_batch_indexes=deferred,
            use_big_merge=False,
            is_mixed_big_merge=False,
            forward_cfg={},
            self_id=123,
            node_name="bot",
            get_lock=lambda s: asyncio.Lock(),
            target_is_open=lambda s, now: True,
            record_target_success=MagicMock(),
            record_target_failure=MagicMock(),
            classify_send_error=lambda e: "retcode_1200",
            send_processed_batch_fn=send_batch,
            send_message_fn=AsyncMock(),
            fail_fast_limit=3,
            target_circuit_fail_threshold=3,
            target_circuit_cooldown_sec=300,
        )
        send_batch.assert_not_awaited()
        assert 0 in deferred
        assert result.deferred_batch_indexes == {0}

    @pytest.mark.asyncio
    async def test_failure_records_error_and_stops_at_fail_fast(self):
        m = load_dispatcher_module()
        send_batch = AsyncMock(side_effect=RuntimeError("boom"))
        failures = {}
        record_failure = MagicMock()
        await m.dispatch_processed_batches_to_targets(
            context_target_sessions=["g1"],
            real_batch_count=1,
            processed_batches=[_batch()],
            target_successes={0: set()},
            target_failures=failures,
            deferred_batch_indexes=set(),
            use_big_merge=False,
            is_mixed_big_merge=False,
            forward_cfg={},
            self_id=123,
            node_name="bot",
            get_lock=lambda s: asyncio.Lock(),
            target_is_open=lambda s, now: False,
            record_target_success=MagicMock(),
            record_target_failure=record_failure,
            classify_send_error=lambda e: "retcode_1200",
            send_processed_batch_fn=send_batch,
            send_message_fn=AsyncMock(),
            fail_fast_limit=1,
            target_circuit_fail_threshold=3,
            target_circuit_cooldown_sec=300,
        )
        assert failures == {0: "retcode_1200"}
        record_failure.assert_called_once()
        # fail_fast_limit=1 → 失败一次后立即止损，不会重试
        assert send_batch.await_count == 1

    @pytest.mark.asyncio
    async def test_probable_delivery_error_counts_as_success(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", _nosleep)
        m = load_dispatcher_module()
        send_batch = AsyncMock(side_effect=RuntimeError("confirmation timeout"))
        successes = {0: set()}
        record_success = MagicMock()
        await m.dispatch_processed_batches_to_targets(
            context_target_sessions=["g1"],
            real_batch_count=1,
            processed_batches=[_batch()],
            target_successes=successes,
            target_failures={},
            deferred_batch_indexes=set(),
            use_big_merge=False,
            is_mixed_big_merge=False,
            forward_cfg={},
            self_id=123,
            node_name="bot",
            get_lock=lambda s: asyncio.Lock(),
            target_is_open=lambda s, now: False,
            record_target_success=record_success,
            record_target_failure=MagicMock(),
            classify_send_error=lambda e: "sendmsg_confirmation_timeout",
            send_processed_batch_fn=send_batch,
            send_message_fn=AsyncMock(),
            fail_fast_limit=3,
            target_circuit_fail_threshold=3,
            target_circuit_cooldown_sec=300,
        )
        assert "g1" in successes[0]
        record_success.assert_called_once_with("g1")

    @pytest.mark.asyncio
    async def test_empty_target_session_skipped(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", _nosleep)
        m = load_dispatcher_module()
        send_batch = AsyncMock()
        await m.dispatch_processed_batches_to_targets(
            context_target_sessions=["", "g1"],
            real_batch_count=1,
            processed_batches=[_batch()],
            target_successes={0: set()},
            target_failures={},
            deferred_batch_indexes=set(),
            use_big_merge=False,
            is_mixed_big_merge=False,
            forward_cfg={},
            self_id=123,
            node_name="bot",
            get_lock=lambda s: asyncio.Lock(),
            target_is_open=lambda s, now: False,
            record_target_success=MagicMock(),
            record_target_failure=MagicMock(),
            classify_send_error=lambda e: "retcode_1200",
            send_processed_batch_fn=send_batch,
            send_message_fn=AsyncMock(),
            fail_fast_limit=3,
            target_circuit_fail_threshold=3,
            target_circuit_cooldown_sec=300,
        )
        # 空字符串目标被跳过，只对 "g1" 发送一次
        send_batch.assert_awaited_once()


class TestDispatchConcurrency:
    @staticmethod
    def _fast_sleep(real_sleep):
        async def _sleep(delay, *args, **kwargs):
            if delay >= 0.1:
                return None
            return await real_sleep(delay, *args, **kwargs)

        return _sleep

    @pytest.mark.asyncio
    async def test_dispatch_runs_targets_concurrently_bounded_by_config(
        self, monkeypatch
    ):
        real_sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", self._fast_sleep(real_sleep))
        m = load_dispatcher_module()
        targets = ["g1", "g2", "g3", "g4"]
        release = asyncio.Event()
        two_started = asyncio.Event()
        active = 0
        max_active = 0
        started = []

        async def send_batch(*, target_session, **_kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            started.append(target_session)
            if active >= 2:
                two_started.set()
            await release.wait()
            active -= 1

        successes = {0: set()}
        task = asyncio.create_task(
            m.dispatch_processed_batches_to_targets(
                context_target_sessions=targets,
                real_batch_count=1,
                processed_batches=[_batch()],
                target_successes=successes,
                target_failures={},
                deferred_batch_indexes=set(),
                use_big_merge=False,
                is_mixed_big_merge=False,
                forward_cfg={"qq_target_send_concurrency": 2},
                self_id=123,
                node_name="bot",
                get_lock=lambda _session: asyncio.Lock(),
                target_is_open=lambda _target, _now: False,
                record_target_success=MagicMock(),
                record_target_failure=MagicMock(),
                classify_send_error=lambda _error: "send_failed",
                send_processed_batch_fn=send_batch,
                send_message_fn=AsyncMock(),
                fail_fast_limit=3,
                target_circuit_fail_threshold=3,
                target_circuit_cooldown_sec=300,
            )
        )
        try:
            await asyncio.wait_for(two_started.wait(), timeout=1)
            await asyncio.sleep(0.01)
            assert max_active == 2
            assert sorted(started) == ["g1", "g2"]
            release.set()
            result = await asyncio.wait_for(task, timeout=1)
        finally:
            release.set()

        assert max_active == 2
        assert result.target_successes == {0: set(targets)}
        assert result.target_failures == {}

    @pytest.mark.asyncio
    async def test_slow_failing_target_does_not_block_healthy_target(
        self, monkeypatch
    ):
        real_sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", self._fast_sleep(real_sleep))
        m = load_dispatcher_module()
        slow_started = asyncio.Event()
        slow_release = asyncio.Event()
        healthy_done = asyncio.Event()

        async def send_batch(*, target_session, **_kwargs):
            if target_session == "slow":
                slow_started.set()
                await slow_release.wait()
                raise RuntimeError("slow failed")
            healthy_done.set()

        successes = {0: set()}
        task = asyncio.create_task(
            m.dispatch_processed_batches_to_targets(
                context_target_sessions=["slow", "healthy"],
                real_batch_count=1,
                processed_batches=[_batch()],
                target_successes=successes,
                target_failures={},
                deferred_batch_indexes=set(),
                use_big_merge=False,
                is_mixed_big_merge=False,
                forward_cfg={"qq_target_send_concurrency": 2},
                self_id=123,
                node_name="bot",
                get_lock=lambda _session: asyncio.Lock(),
                target_is_open=lambda _target, _now: False,
                record_target_success=MagicMock(),
                record_target_failure=MagicMock(),
                classify_send_error=lambda _error: "slow_failed",
                send_processed_batch_fn=send_batch,
                send_message_fn=AsyncMock(),
                fail_fast_limit=3,
                target_circuit_fail_threshold=3,
                target_circuit_cooldown_sec=300,
            )
        )
        try:
            await asyncio.wait_for(slow_started.wait(), timeout=1)
            await asyncio.wait_for(healthy_done.wait(), timeout=1)
            assert "healthy" in successes[0]
            assert "slow" not in successes[0]
            slow_release.set()
            result = await asyncio.wait_for(task, timeout=1)
        finally:
            slow_release.set()

        assert result.target_successes == {0: {"healthy"}}
        assert result.target_failures == {0: "slow_failed"}

    @pytest.mark.asyncio
    async def test_target_failure_merge_order_follows_valid_target_order(
        self, monkeypatch
    ):
        real_sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", self._fast_sleep(real_sleep))
        m = load_dispatcher_module()
        second_failed = asyncio.Event()
        completion_order = []

        async def send_batch(*, target_session, **_kwargs):
            if target_session == "second_fast":
                completion_order.append(target_session)
                second_failed.set()
                raise RuntimeError("second_error")
            await second_failed.wait()
            completion_order.append(target_session)
            raise RuntimeError("first_error")

        failures = {}
        task = asyncio.create_task(
            m.dispatch_processed_batches_to_targets(
                context_target_sessions=["first_slow", "second_fast"],
                real_batch_count=1,
                processed_batches=[_batch()],
                target_successes={0: set()},
                target_failures=failures,
                deferred_batch_indexes=set(),
                use_big_merge=False,
                is_mixed_big_merge=False,
                forward_cfg={"qq_target_send_concurrency": 2},
                self_id=123,
                node_name="bot",
                get_lock=lambda _session: asyncio.Lock(),
                target_is_open=lambda _target, _now: False,
                record_target_success=MagicMock(),
                record_target_failure=MagicMock(),
                classify_send_error=lambda error: str(error),
                send_processed_batch_fn=send_batch,
                send_message_fn=AsyncMock(),
                fail_fast_limit=3,
                target_circuit_fail_threshold=3,
                target_circuit_cooldown_sec=300,
            )
        )

        result = await asyncio.wait_for(task, timeout=1)

        assert completion_order == ["second_fast", "first_slow"]
        assert result.target_failures == {0: "first_error"}
        assert failures == {0: "first_error"}

    @pytest.mark.asyncio
    async def test_dispatch_propagates_external_cancellation(self):
        m = load_dispatcher_module()
        started = 0
        two_started = asyncio.Event()
        child_cancelled = asyncio.Event()

        async def send_batch(*, target_session, **_kwargs):
            nonlocal started
            started += 1
            if started >= 2:
                two_started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                child_cancelled.set()
                raise

        task = asyncio.create_task(
            m.dispatch_processed_batches_to_targets(
                context_target_sessions=["g1", "g2"],
                real_batch_count=1,
                processed_batches=[_batch()],
                target_successes={0: set()},
                target_failures={},
                deferred_batch_indexes=set(),
                use_big_merge=False,
                is_mixed_big_merge=False,
                forward_cfg={"qq_target_send_concurrency": 2},
                self_id=123,
                node_name="bot",
                get_lock=lambda _session: asyncio.Lock(),
                target_is_open=lambda _target, _now: False,
                record_target_success=MagicMock(),
                record_target_failure=MagicMock(),
                classify_send_error=lambda _error: "send_failed",
                send_processed_batch_fn=send_batch,
                send_message_fn=AsyncMock(),
                fail_fast_limit=3,
                target_circuit_fail_threshold=3,
                target_circuit_cooldown_sec=300,
            )
        )
        await asyncio.wait_for(two_started.wait(), timeout=1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert child_cancelled.is_set()


class TestSendProcessedBatch:
    @pytest.mark.asyncio
    async def test_album_merge_when_should_merge(self):
        m = load_dispatcher_module()
        send_fn = AsyncMock()
        batch = _batch(nodes=[[_plain_component()], [_plain_component()]])
        await m.send_processed_batch(
            batch_data=batch,
            unified_msg_origin="umo",
            self_id=123,
            node_name="bot",
            target_session="g1",
            send_message_fn=send_fn,
            map_path=lambda p: p,
            should_merge=lambda bd: True,
            allow_forward_nodes=True,
        )
        send_fn.assert_awaited_once()
        assert send_fn.await_args.kwargs["send_kind"] == "album_merge"

    @pytest.mark.asyncio
    async def test_plain_send_when_not_merge(self):
        m = load_dispatcher_module()
        send_fn = AsyncMock()
        batch = _batch(nodes=[[_plain_component()]])
        await m.send_processed_batch(
            batch_data=batch,
            unified_msg_origin="umo",
            self_id=123,
            node_name="bot",
            target_session="g1",
            send_message_fn=send_fn,
            map_path=lambda p: p,
            should_merge=lambda bd: False,
            allow_forward_nodes=True,
        )
        send_fn.assert_awaited_once()
        assert send_fn.await_args.kwargs["send_kind"] == "plain"


@pytest.mark.parametrize(
    "enabled,native,nodes,audio,expected",
    [
        (True, True, ["Plain", "Image"], False, False),
        (False, False, ["Plain", "Image"], False, False),
        (False, True, ["Plain", "Image"], False, True),
        (False, True, ["Image", "Image"], False, True),
        (False, True, ["Plain", "Image"], True, False),
        (False, True, ["Image"], False, False),
        (False, True, [], False, False),
        (False, True, ["empty", "empty"], False, False),
        (False, True, ["empty", "Image"], False, True),
        (False, True, ["Image", "Video"], False, False),
        (False, True, ["Image", "Record"], False, False),
        (False, True, ["Image", "File"], False, False),
        (False, True, ["Image", "unknown"], False, False),
    ],
)
def test_should_flatten_album_nodes(enabled, native, nodes, audio, expected):
    import sys

    components = sys.modules["astrbot.api.message_components"]

    m = load_dispatcher_module()
    batch = _batch(
        nodes=[
            []
            if name == "empty"
            else [object() if name == "unknown" else getattr(components, name)()]
            for name in nodes
        ]
    )
    batch.update(is_native_album=native, contains_audio=audio)
    assert m.should_flatten_album_nodes(batch, album_merge_enabled=enabled) is expected
    assert m.should_flatten_album_nodes({}, album_merge_enabled=False) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_forward_nodes", [True, False])
@pytest.mark.parametrize("use_log_policy", [True, False])
async def test_flatten_album_preserves_order_including_fallback(
    allow_forward_nodes, use_log_policy
):
    from astrbot.api.message_components import Image, Plain

    m = load_dispatcher_module()
    expected = [Plain("caption"), Image(), Image()]
    batch = _batch(nodes=[expected[:2], expected[2:]])
    batch["is_native_album"] = True
    send_fn, merge_fn = AsyncMock(), MagicMock(return_value=True)
    policy = MagicMock() if use_log_policy else None
    await m.send_processed_batch(
        batch_data=batch,
        unified_msg_origin="umo",
        self_id=1,
        node_name="bot",
        target_session="g1",
        send_message_fn=send_fn,
        map_path=lambda p: p,
        should_merge=merge_fn,
        allow_forward_nodes=allow_forward_nodes,
        album_merge_enabled=False,
        log_policy=policy,
    )
    send_fn.assert_awaited_once()
    assert send_fn.await_args.kwargs == {"send_kind": "plain"}
    assert send_fn.await_args.args[1].chain == expected
    merge_fn.assert_not_called()
    if policy:
        policy.log_target_summary.assert_called_once()


@pytest.mark.asyncio
async def test_non_native_batch_still_merges_when_toggle_disabled():
    m = load_dispatcher_module()
    send_fn = AsyncMock()
    await m.send_processed_batch(
        batch_data=_batch(nodes=[[_plain_component()], [_plain_component()]]),
        unified_msg_origin="umo",
        self_id=1,
        node_name="bot",
        target_session="g1",
        send_message_fn=send_fn,
        map_path=lambda p: p,
        should_merge=lambda bd: True,
        album_merge_enabled=False,
    )
    send_fn.assert_awaited_once()
    assert send_fn.await_args.kwargs["send_kind"] == "album_merge"
