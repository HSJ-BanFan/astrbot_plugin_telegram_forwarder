# Issue #86：Telegram 原生相册 QQ 单条普通消息开关与本地 OneBot 11 WS 验证

## 0. 背景与目标

对应 [Issue #86](https://github.com/HSJ-BanFan/astrbot_plugin_telegram_forwarder/issues/86)：
希望增加开关，使 Telegram 相册（多图）转发到 QQ 时发成一条普通消息，而不是合并转发。

已确定的边界：

1. qq_album_merge: false 仅针对 Telegram 原生相册：两条以上消息共享同一个有效 grouped_id。
   KeywordNextNMerge 等合并规则组成的多帖批次保持既有行为。
2. 提供 scripts/mock_onebot11_ws.py，既能一键运行真实回环 WebSocket 自测，
   也能以 Forward-WS Server / Reverse-WS Client 接入本机 AstrBot 的 aiocqhttp。
3. 本说明与功能代码一同提交在特性分支上。

## 1. 现状根因

core/senders/qq_batch_builder.py 的 build_processed_batches() 将每条 Telegram 消息构造成独立节点，
N 张图通常产生 N 个节点。qq_media.py 的 should_merge_batch_nodes() 在节点数大于 1 且没有
Record、File、Video 时返回真。qq_dispatcher.py 的 send_processed_batch() 将节点封装成
Nodes，以 send_kind="album_merge" 发送；普通分发路径允许合并节点。

QQOneBotAdapter.send() 已支持单个 MessageChain 包含 [Plain, Image, Image, ...]。
没有 Node、Nodes、File 时，会发送一次 send_group_msg，其 params.message 数组保留
文字段和多个图片段的顺序。因此新功能复用既有适配器、发送超时、熔断和自动撤回机制。

## 2. 详细设计与改动清单

### 2.1 原生相册识别与批次标记

在 core/senders/qq_batch_builder.py 增加纯函数
is_native_telegram_album(msgs: Sequence[object]) -> bool：

- 长度不超过 1，返回假。
- 任意消息带真值 _merge_rule_class 或 _merge_group_id，返回假，防止内存直传规则批次误判。
- 每条消息的 getattr(msg, "grouped_id", None) 都必须有效：None、布尔值、空字符串不合法。
- 所有有效 ID 相同时返回真，否则返回假。比较保持 ID 原值，不强制转换类型。

core/forwarder.py 的 pending 队列会将 _merge_group_id or m.grouped_id 写入队列的 grouped_id，
但发送阶段重新拉取的 Telethon 消息保留的是原生 msg.grouped_id。原生相册可被识别，
规则合并的普通消息（原生 ID 缺失或不同）不会被识别成相册。

ProcessedBatchData 继承包含既有必填字段的 _ProcessedBatchDataRequired，
以 total=False 声明可选字段 is_native_album: bool，兼容既有未传字段的字典与 Python 3.10。
ProcessedBatch 新增 is_native_album: bool = False，as_batch_data() 输出该字段。
build_processed_batches() 对每个原始 msgs 调用识别函数，将结果写入批次。

### 2.2 配置解析

在 core/senders/qq_send_prep.py 增加
resolve_album_merge_enabled(forward_cfg: Mapping[str, object]) -> bool：

| 输入 | 结果 |
| --- | --- |
| 缺失或 None | True，保持默认行为 |
| 布尔值 | 原值 |
| 字符串经 strip().lower() 为 false / 0 / no / n / off / 关闭 / 关 / 否 | False |
| 字符串经规范化为 true / 1 / yes / y / on / 开启 / 开 / 是 | True |
| 无法识别的字符串 | 回退 True |
| 其他类型 | bool(raw) |

### 2.3 拍平条件

在 core/senders/qq_media.py 增加
should_flatten_album_nodes(batch_data, *, album_merge_enabled: bool) -> bool，
仅在以下条件全部满足时返回真：

1. 相册合并开关关闭。
2. bool(batch_data.get("is_native_album", False)) 为真。
3. batch_data.get("nodes_data", []) 有两个以上节点。
4. contains_audio 为假。
5. 所有节点合计至少有一个组件，且每个组件都是 Plain 或 Image。

严格白名单排除 Video、Record、File 及任何未知组件；全空节点不发送空消息。
空节点与非空图文节点共存时，只要总体非空且满足其他条件，就可以拍平。

### 2.4 分发执行

core/senders/qq_dispatcher.py 的 send_processed_batch() 新增可选关键字参数
album_merge_enabled: bool = True，在 allow_forward_nodes and should_merge(batch_data)
判断之前执行拍平：

~~~python
if should_flatten_album_nodes(batch_data, album_merge_enabled=album_merge_enabled):
    message_chain = MessageChain()
    for node_components in all_nodes_data:
        message_chain.chain.extend(node_components)
    await send_message_fn(unified_msg_origin, message_chain, send_kind="plain")
    label = f"单条普通消息 (相册拍平 {len(all_nodes_data)} 节点)"
    if log_policy is not None:
        log_policy.log_target_summary(node_name=node_name, target=target_session, label=label)
    else:
        logger.info(f"[QQSender] {node_name} -> {target_session}: {label}")
    return
~~~

设计原因与行为边界：

- 普通路径的 allow_forward_nodes=True 和大合并降级/单批路径的 False 都先执行拍平，
  避免关闭开关时降级成 N 条气泡。
- 默认开启时不触发拍平，原有行为保持。
- use_big_merge=True 的多帖大合并由 qq_merge_threshold 等开关控制，与本开关正交；
  本开关不会禁用成功的大合并。
- 规则批次不拍平，继续按既有合并逻辑发送。
- 含视频、音频、文件的原生相册保留特殊媒体拆分与回退逻辑。
- 复用 send_message_fn(..., send_kind="plain")，撤回、超时、目标熔断和日志策略保持兼容。

QQSender._send_processed_batch() 透传默认开启的参数。QQSender.send() 从全局
forward_config 解析开关，通过 partial(self._send_processed_batch, source_channel=src_channel,
album_merge_enabled=album_merge_enabled) 绑定。SendProcessedBatchFn Protocol 签名保持不变，
避免改变既有分发 mock。

### 2.5 配置 Schema、Web 控制台与命令

在 _conf_schema.json 的 forward_config.items，靠近 qq_big_merge_retry_delay 添加：

~~~json
"qq_album_merge": {
    "description": "QQ 相册合并转发",
    "type": "bool",
    "default": true,
    "hint": "开启（默认）：Telegram 原生多图相册转发到 QQ 时打包为合并转发消息；关闭：仅含文字和图片的 Telegram 原生相册（同一 grouped_id）拍平为一条普通图文消息发送，含视频/音频/文件的相册与合并规则批次不受影响"
}
~~~

web/assets/js/config.js 的 FORWARD_GROUPS、id: "qq" 分组添加
{ key: "qq_album_merge", label: "QQ 相册合并转发", type: "bool", defaultValue: true }。
运行 python scripts/build_frontend.py 生成 pages/dashboard/，禁止手改生成文件；
随后运行 python scripts/build_frontend.py --check。

core/commands.py 的全局 /tg get 帮助、/tg set 示例字典和字段处理器同步添加开关。
使用方式为 /tg set global qq_album_merge false 或 true，布尔解析与现有字段一致。
开关属于全局转发配置，不增加频道级开关。

### 2.6 本地 Mock OneBot 11 WS 工具

scripts/mock_onebot11_ws.py 仅依赖标准库与已有 aiohttp，不新增 requirements 依赖。
.gitattributes 已将 scripts/ 标为 export-ignore，安装归档不携带此开发工具。

仅允许回环地址，默认绑定 127.0.0.1；不读取真实账号、会话或配置目录，
不启动真实 AstrBot 或 Telethon 客户端。控制台将 base64://... 内容替换为字节数与字符数摘要。
显式指定的 JSONL 文件按追加方式记录完整请求和响应，用于本地报文检查。

#### 自测模式

~~~console
python scripts/mock_onebot11_ws.py --self-test
python scripts/mock_onebot11_ws.py --self-test --out <EXTERNAL_DIR>/onebot-capture.jsonl
~~~

启动 127.0.0.1:0 的真实 aiohttp WS Server，以真实 WS Client 实现 bot.call_action，
驱动实际 QQSender、批次构造、分发器与 QQOneBotAdapter。宿主 AstrBot/Telethon 类型使用
最小合成替身；媒体为临时目录中由内存生成的合法 1×1 PNG 和伪 MP4，场景间重新生成，
发送器继续执行真实临时文件清理。替身不是实际 AstrBot 加载验证。

| 场景 | 配置与输入 | 报文断言 |
| --- | --- | --- |
| 1 | 原生 2 图 + 配文，开启 | 一次 send_group_forward_msg，2 个 node，零次普通发送 |
| 2 | 原生 2 图 + 配文，关闭 | 一次 send_group_msg，顺序 [text, image, image]，零次合并发送 |
| 3 | 两条 grouped_id=None 图文规则批次，关闭 | 仍一次 send_group_forward_msg，2 个 node |
| 4 | 原生 1 图 + 1 视频，关闭 | 多次 send_group_msg，零次合并发送，保留特殊媒体拆分 |

打印包含 scenario、action、segment types、PASS/FAIL 的表格及最终 JSON 汇总。
四场景全部通过退出 0，任何失败退出非 0。自测不以假的 context.send_message 替代 WS 发送。

#### Forward-WS Server

~~~console
python scripts/mock_onebot11_ws.py --listen
python scripts/mock_onebot11_ws.py --listen 127.0.0.1:6199 --token <LOCAL_TEST_TOKEN> --log-file <EXTERNAL_DIR>/forward.jsonl
~~~

本机 AstrBot 配置为 OneBot 正向 WS，指向 ws://127.0.0.1:6199/ws。可选
--self-id 10001、--group-id 123456、--group-name MockTestGroup；默认值同示例。
可选 token 通过 Bearer 头或 access_token 校验，错误返回 HTTP 401。

接收并记录 JSON action，响应 get_login_info、get_group_list、get_stranger_info、
send_group_msg、send_group_forward_msg、send_private_msg、send_private_forward_msg、
delete_msg，保留请求 echo，发送响应包含递增的合成 message_id。
也响应状态、版本、常见能力查询；未知 action 返回合法失败响应，不假装已实现。

#### Reverse-WS Client

~~~console
python scripts/mock_onebot11_ws.py --connect ws://127.0.0.1:6199/ws --token <LOCAL_TEST_TOKEN> --heartbeat-interval 30 --log-file <EXTERNAL_DIR>/reverse.jsonl
~~~

本机真实 AstrBot 开启 aiocqhttp 反向 WS 监听，工具模拟 NapCat / LLOneBot 连入。
请求带 X-Self-ID、X-Client-Role: Universal 及可选 Authorization: Bearer <token>。
连接后发送 lifecycle(connect)，按正数有限的间隔发送 heartbeat meta event，
interval 使用毫秒，响应并抓取 AstrBot 下发 action。身份、群信息和日志参数与正向模式一致。
Ctrl+C 关闭连接及后台心跳；工具不会替用户修改真实 AstrBot 配置。

## 3. 测试与验收矩阵

| 文件 | 必须覆盖 |
| --- | --- |
| tests/test_qq_dispatcher.py | 开关开/关、原生/非原生、单/多/空节点、音频标记、Video/Record/File/未知组件、纯图文白名单；完整顺序与一次 plain 发送；allow_forward_nodes=False 仍拍平；非原生仍合并；日志策略与默认日志 |
| tests/test_qq_sender.py | 原生 ID 同/异/缺失/布尔/空字符串、规则标记；配置缺失/None/布尔/字符串/其他类型；默认原生相册保持合并；关闭后单条图文、exclude_text 下仅两图；非原生保持合并；图+视频保持拆分；真实 message_id 撤回登记 |
| tests/test_default_config_examples.py | Schema 字段存在，type 为 bool，default 为 True |
| tests/test_commands_debug.py | /tg set global qq_album_merge false/true 与中文布尔写入、帮助 |
| tests/test_mock_onebot11_ws.py | 自测 CLI 的四场景、退出码和 JSONL；正向 WS token、标准 action、echo、非法 JSON；反向 WS headers、lifecycle、heartbeat 与 action；拒绝非回环地址 |

## 4. 环境、约束与交付

使用协调者提供的项目虚拟环境 Python（已包含 pytest、aiohttp 等依赖），
在 Windows runner 上传入 -B -X utf8。本次验证环境使用 Python 3.12，
仓库继续支持 Python 3.10+。Ruff 沿用行宽 120，全异步业务路径不引入 requests。

不修改 CLAUDE.md；不手改 pages/dashboard/；不向远端 push 或创建 PR。
将所有改动在当前特性分支提交为 Conventional Commit，交协调者审查。

必须真实执行并在外部交付报告保留命令输出：

~~~console
python scripts/build_frontend.py
python scripts/build_frontend.py --check
ruff format --check .
ruff check .
python -m pytest tests/ -q
python scripts/mock_onebot11_ws.py --self-test
git status
git diff --stat
~~~

使用 feat(qq): add qq_album_merge toggle and local mock OneBot 11 WS verifier 等提交说明。
离线通过证明本地合成消息和 OneBot 报文行为，不能替代实际 AstrBot 加载、
真实 Telegram 抓取、QQ 平台送达或实际撤回验收；工具的正向/反向模式为后续本机实测提供抓包入口。
