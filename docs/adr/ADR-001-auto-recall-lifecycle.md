# 🏛️ ADR-001: Telegram 与 QQ 消息自动撤回生命周期架构决策

## 1. 背景与业务痛点 (Context)
在 Telegram 频道消息向 QQ 群等平台转发的过程中，部分内容容易因长时间留存引发风控与举报风险。需要在消息转发成功后，提供可配置的生命周期定时自动撤回机制。

## 2. 决策方案 (Decision)
1. **解耦设计**：在 `core/recall.py` 中实现独立的 `AutoRecallManager` 与 `RecallTaskRegistry`，杜绝侵入式修改主转发流。
2. **协议适配**：
   - QQ 侧：通过 `core/senders/qq_onebot.py` 调用 OneBot 11 `delete_msg` 标准动作；
   - TG 侧：通过 `core/senders/telegram.py` 调用 Telethon `delete_messages`，并严格处理负数 Channel ID 转换。
3. **错误处理策略 (Error Policy)**：
   - 提供 `keep`（保留未撤回消息并告警）与 `retry_once` 容错策略。

## 3. 后果与收益 (Consequences)
- **正面收益**：558 项单测 100% 绿灯，完全解耦，配置支持热重载。
- **潜在约束**：QQ 消息受限于腾讯平台 2 分钟/撤回时效限制，超时将优雅记录日志而非抛出崩溃。

## 4. 当前实现补记（2026-12-03）

本节记录当前源码，以上决策正文保留原貌。历史类名、策略、测试数量和平台时效描述不作为当前接口或验收承诺。

- `core/recall.py` 定义 `RecallRegistry`，同时负责调度与任务所有权。`schedule(delay, recall_fn, receipt)` 返回任务或 `None`，达到容量或关闭后不安排新任务。
- 配置位置为 `forward_config.auto_recall`。`on_error` 仅接受 `log` 与 `retry_once`，其他值归一化为 `log`。后者只对瞬态撤回错误重试一次，终态错误与其他异常记录日志后结束。
- `reconfigure_from_config(config)` 更新策略并保留已有任务，`close()` 取消并等待未完成任务。它们的实现和限制以当前源码与 `tests/test_auto_recall.py` 为准。
- `core/senders/qq.py` 的 `QQSender` 是发送门面，`core/senders/qq_onebot.py` 的 `QQOneBotAdapter` 处理 OneBot 动作与回执。适配器的 `recall(receipt)` 调用 `delete_msg`。
- Telegram 目标由 `core/senders/telegram.py` 的 `TelegramSender` 处理。实际平台撤回成功与时效依赖平台权限和行为，离线测试不证明线上撤回成功。

初始 [自动撤回 spec](../specs/auto-recall-spec.md) 是历史方案。当前工程说明与检查命令见 [CLAUDE.md](../../CLAUDE.md)。
