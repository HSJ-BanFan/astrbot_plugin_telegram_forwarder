<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="resources/img/logo/preview-dark.png">
  <img src="resources/img/logo/preview-light.png" width="210" alt="AstrBot Telegram Forwarder Logo">
</picture>

# ✈️ 电报搬运工

<i>🚛 我们只是电报的搬运工 —— 为 AstrBot 打造的 Telegram 全媒体自动监控与智能转发插件</i>

<p>
  <img src="https://img.shields.io/badge/version-v0.9.2-0ea5e9?style=flat-square" alt="Version">
  <img src="https://img.shields.io/badge/license-AGPL--3.0-22c55e?style=flat-square" alt="License">
  <img src="https://img.shields.io/badge/python-3.10+-3b82f6?style=flat-square&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/AstrBot-%3E%3D4.26.0%2C%3C5-ff6b6b?style=flat-square" alt="AstrBot">
</p>

<p>
  <a href="#-5-分钟快速上手">快速上手</a> ·
  <a href="#-核心特性与架构">核心特性</a> ·
  <a href="#-效果预览">效果预览</a> ·
  <a href="#-指令帮助">指令帮助</a> ·
  <a href="#-web-管理页面">Web 控制台</a> ·
  <a href="#-配置说明">配置说明</a> ·
  <a href="#-常见问题">常见问题</a>
</p>

</div>

---

## 📖 简介

一款专为 [AstrBot](https://astrbot.app) 设计的 Telegram 频道/群组监控与自动转发插件。通过 Telethon 协议登录用户会话后，插件可持续监控指定的公开或已加入频道，将文字、图片（含原生多图相册）、音频、视频与文件经过多级安全过滤与合并整理后，可靠投递到 **QQ 群**（支持 OneBot 11 与 QQ 官方机器人）或 **目标 Telegram 频道**，并提供内嵌 Dashboard 与独立 Web 管理控制台。

---

## ⚡ 5 分钟快速上手

### 环境要求

- **AstrBot**：`>=4.26.0, <5`
- **Python**：`3.10+`
- **目标平台**：QQ 群转发需已接入 `aiocqhttp`（如 NapCat、LuckyLilliaBot 等 OneBot 11 实现端）或 `qq_official`；Telegram 目标转发共用已登录的 Telethon 会话。

### 四步完成部署

1. **安装插件**
   - **方式 A（推荐）**：在 AstrBot WebUI 插件市场搜索 `电报搬运工`（`astrbot_plugin_telegram_forwarder`）直接安装。
   - **方式 B（手动）**：将仓库克隆至 `data/plugins/astrbot_plugin_telegram_forwarder`，在 AstrBot 运行环境中安装 `requirements.txt` 依赖后重载插件。
2. **填写 Telegram API 凭证与代理**
   - 前往 [my.telegram.org](https://my.telegram.org) 获取 `api_id` 与 `api_hash`。
   - 若部署环境需要代理访问 Telegram，在 `proxy_config` 中填写协议（`socks5` / `http` / `socks4`）、IP/域名、端口及可选认证信息。
   - > Docker 部署且代理运行在宿主机时，代理主机请填写 `host.docker.internal`，不要填写 `127.0.0.1`。
3. **完成 Telegram 账号登录**（任选其一）
   - **Web 控制台登录（推荐）**：打开 AstrBot 插件 Dashboard 页面（或独立 Web 管理页），按向导填写手机号与**验证码原文**即可。
   - **聊天指令登录**：发送 `/tg login start <手机号>`，收到验证码后发送 `/tg login code <每位数字加 1 后的验证码>`（详见 [获取登录 Session](#2-获取登录-session)）。
   - **本地脚本生成**：在不便交互的服务器上，可本地运行 `python relogin.py` 生成 `user_session.session` 后在配置页上传。
4. **配置转发关系**
   - 进入 Web 控制台 **「转发关系」** 页面，将 Telegram 源频道拖拽连线至 QQ 目标群，或直接填写 `target_qq_session` / `target_channel` 并使用 `/tg add <频道用户名>` 添加频道。

---

## ✨ 核心特性与架构

### 工作流水线

```mermaid
flowchart LR
    TG["Telegram 来源频道"] --> Fetch["定时抓取与回溯\n(start_time / msg_limit)"]
    Fetch --> Album["相册聚合等待\n(album_settle_seconds)"]
    Album --> Merge["合并规则分组\n(KeywordNextNMerge)"]
    Merge --> Filter["多级过滤与查重\n(关键词 / 正则 / 剧透 / 二维码 / AI 视觉)"]
    Filter --> Dispatch{"目标分发"}
    Dispatch -->|QQ OneBot 11 / 官方| QQ["相册开关 · 大合并 · APK/文件兜底\n目标熔断 · 严格 ACK"]
    Dispatch -->|Telegram 频道| TGSend["Telethon 会话转发"]
    QQ --> Recall["定时自动撤回\n(auto_recall)"]
    TGSend --> Recall
```

### 核心能力一览

- **🌐 多平台目标同步**
  - **QQ 群转发**：兼容 OneBot 11 协议端（NapCat、LuckyLilliaBot 等）以及 QQ 官方机器人（支持在 Web 端手写 `平台ID:GroupMessage:group_openid`）。
  - **Telegram 频道转发**：直接通过已授权 Telethon 会话同步到目标频道或群组（支持 `@username` 与 `-100...` 数字 ID）。
- **🖼️ 相册与媒体精细控制**
  - **QQ 相册合并开关 (`qq_album_merge`)**：支持自由选择将 Telegram 原生 `grouped_id` 多图相册发为 **QQ 合并转发消息**（默认），或拍平为**一条带多张图片的普通消息**；含视频/音频/文件的混合相册自动走兼容拆分逻辑。
  - **大合并与自动降级**：达到 `qq_merge_threshold` 自动打包为大合并转发，遇 `retcode=1200` 等错误支持自动重试并降级逐条补发。
  - **相册完整等待**：通过 `album_settle_seconds` 与 `album_lookahead_limit` 防止媒体组被抓取窗口截断。
  - **APK 与文件兜底**：QQ 拒收 `.apk/.xapk/.apkm/.apks` 或普通大文件时，可按策略降级为公网直链或自动压缩为 `.zip` 发送。
- **🛡️ 内容安全与智能分组**
  - **基础规则引擎**：支持关键词黑名单、Python 正则、剧透/遮罩消息过滤、Markdown 链接剥离及跨频道转发查重。
  - **本地二维码 + AI 视觉双引擎**：内置 `zxing-cpp` 本地离线识别二维码（`风险二维码` / `全部二维码`），并可选接入 OpenAI 兼容视觉模型进行二次内容审核（严格 JSON 校验、接口异常 fail-open）。
  - **智能消息合并 (`merge_rules`)**：支持 `KeywordNextNMerge`（如预警词关联后续 N 条消息），整组过滤或整组打包，避免“前一条文字预警、后一条无文字图片”漏网。
- **⏱️ 队列韧性与生命周期防护**
  - **定时自动撤回 (`auto_recall`)**：支持 QQ / Telegram 独立配置发送后延迟撤回、最大待处理队列上限与失败重试策略，降低平台风控风险。
  - **熔断与严格 ACK**：支持目标连续失败快停、熔断冷却、严格 ACK 队列确认、指数退避重试、异常会话自动重建及夜间宵禁 (`curfew_time`)。
- **🖥️ 双入口 Web 控制台**
  - **AstrBot Dashboard 内嵌页**：复用 AstrBot 登录态，开箱即用免输 Token。
  - **独立 Flask Web 页**：保留独立端口访问与可视化拓扑连线、运行操作、配置/Session 导入导出与代理测试。

---

## 🚀 效果预览

### Web 管理控制台

<table>
  <tr>
    <td width="50%">
      <img src="resources/img/web-overview.png" alt="运行总览与实时队列控制" />
      <p align="center"><b>运行总览</b>：连接状态、发送统计、队列分布与手动抓取/暂停控制</p>
    </td>
    <td width="50%">
      <img src="resources/img/web-topology.png" alt="转发关系工作台与连线拓扑" />
      <p align="center"><b>转发关系工作台</b>：可视化拖拽配置 Telegram 频道与 QQ 群映射关系</p>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="resources/img/web-qq-strategy.png" alt="QQ 发送策略与相册合并开关" />
      <p align="center"><b>QQ 发送策略</b>：集中管理相册合并开关、大合并、媒体兜底与熔断阈值</p>
    </td>
    <td width="50%">
      <img src="resources/img/web-merge-rules.png" alt="消息合并规则配置" />
      <p align="center"><b>合并规则</b>：可视化编排 KeywordNextNMerge 规则与时间窗口</p>
    </td>
  </tr>
</table>

<details>
<summary><b>💬 查看 QQ 群实际转发消息效果示例</b></summary>
<br>
<p align="center">
  <img src="resources/img/preview.png" alt="QQ 群消息转发效果预览" width="760" />
</p>
</details>

---

## 🛠️ 指令帮助

所有指令均以 `/tg` 为命令组前缀：

| 指令 | 参数 | 功能说明 |
| :--- | :--- | :--- |
| `/tg add` | `<频道用户名>` | 添加需要监控的 Telegram 频道 |
| `/tg rm` | `<频道用户名>` | 移除已监控的 Telegram 频道 |
| `/tg ls` | - | 列出当前监控的频道及配置摘要 |
| `/tg check` | - | 立即触发一次抓取并发送待发送队列 |
| `/tg status` | - | 查看连接状态、调度器与转发成功率统计 |
| `/tg pause` | - | 暂停抓取和发送任务（保留待发送队列） |
| `/tg resume` | - | 恢复抓取和发送任务 |
| `/tg queue` | - | 查看待发送队列条数与频道分布 |
| `/tg clearqueue` | `[频道用户名\|all]` | 清空指定频道或全部待发送队列 |
| `/tg get` | `[global\|频道用户名]` | 查看全局或指定频道的完整配置（敏感字段自动脱敏） |
| `/tg set` | `<目标> <字段> <值>` | 在线修改全局（`global`）或指定频道配置项 |
| `/tg login start` | `[手机号]` | 发起 Telegram 登录并触发验证码发送 |
| `/tg login code` | `<验证码>` | 提交验证码（**在聊天命令中提交时需每位数字加 1 混淆**） |
| `/tg login password` | `<两步验证密码>` | 提交两步验证（2FA）密码 |
| `/tg login status` | - | 查看当前登录状态与进度 |
| `/tg login cancel` | - | 取消进行中的登录流程 |
| `/tg login reset` | - | 重置登录状态、清理缓存并重建连接 |
| `/tg debug` | `[on\|off\|status]` | 临时开启/关闭或查看 QQ 发送详细诊断日志 |
| `/tg help` | - | 显示内置指令帮助列表 |

---

## 🌐 Web 管理页面

插件提供两个共享同一套前端能力的服务入口：

1. **AstrBot Dashboard 内嵌页面**：进入 AstrBot WebUI ➔ 插件管理 ➔ 本插件详情 ➔ 打开 `dashboard` 页面。复用 AstrBot 管理员登录态，无需单独输入 Web Token，也无需额外映射端口。
2. **独立 Flask Web 管理页面**：适合旧版习惯或独立浏览器直连，默认监听：
   ```text
   http://127.0.0.1:8180/
   ```
   - 首次启动会自动生成随机访问 Token 并写入 `web_config.token`。
   - **Docker 部署提示**：容器内的 `127.0.0.1` 仅指向容器自身。如需宿主机访问独立页面，请将 `web_config.host` 改为 `0.0.0.0` 并映射端口（如 `-p 127.0.0.1:8180:8180` 或 `-p 8180:8180`）。
   - **验证码输入差异**：在 Web 页面或本地 `relogin.py` 提交验证码时，请直接输入 **Telegram 收到的验证码原文**；仅通过聊天指令 `/tg login code` 提交时才需要「每位数字加 1」。

<details>
<summary><b>🧑‍💻 开发者须知：前端源码与 Dashboard 产物同步</b></summary>
<br>

- `web/`：唯一手工维护的前端源码目录（独立 Flask 服务直接加载，改完刷新即生效）。
- `scripts/dashboard_overrides/`：Dashboard 插件页适配层（bridge 版 `api.js` 与模板 `index.html`）。
- `pages/dashboard/`：**自动生成产物，禁止直接手改**。修改前端后必须同步构建并校验：

```bash
python scripts/build_frontend.py          # 生成 pages/dashboard/
python scripts/build_frontend.py --check  # 校验产物与源一致（pytest 会强制检查）
```

</details>

---

## ⚙️ 配置说明

### 1. 基础与账号配置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `api_id` | `int` | `0` | **(必填)** Telegram API ID，从 [my.telegram.org](https://my.telegram.org) 获取 |
| `api_hash` | `string` | `""` | **(必填)** Telegram API Hash，从 [my.telegram.org](https://my.telegram.org) 获取 |
| `phone` | `string` | `""` | 登录手机号（国际格式如 `+86138...`），使用命令登录时可留空 |
| `proxy_config` | `object` | `socks5 / "" / 0` | 结构化代理配置（`protocol`、`host`、`port`、`username`、`password`），自动兼容旧版 `proxy` URL |
| `telegram_session` | `file` | `[]` | 上传本地生成的 `.session` 文件（规避验证码/人机拦截的首选方案） |
| `web_config` | `object` | `127.0.0.1:8180` | 独立 Flask 服务配置，含 `enabled`、`host`、`port`、`token`（修改 `host`/`port` 后重载生效） |
| `debug_enabled_default` | `bool` | `false` | 启动时默认开启 QQ 发送详细诊断日志（也可通过 `/tg debug` 临时切换） |

<details>
<summary><b>💡 申请 api_id / api_hash 时一直提示 ERROR 怎么办？</b></summary>
<br>

`my.telegram.org` 对高频机房/共享出口 IP 风控极严。如果创建应用一直提示 `ERROR`，通常只需临时切换浏览器出口 IP 即可（建议仅在浏览器侧处理，不改动整机系统网络）：

1. **方案一：使用 Firefox 浏览器免费 VPN（推荐、免额外配置）**
   - 可使用 Firefox 官方内置的免费 VPN（部分地区分阶段开放），或在 Firefox 扩展商店安装主流免费扩展（如 Proton VPN、Windscribe 等）。
   - 虽然这类出口未必是住宅 IP，但实测 IP 纯净度通常足以通过 `my.telegram.org` 验证，且**仅作用于 Firefox 浏览器内部流量**。
2. **方案二：在 Firefox 中单独配置自有代理 + 核验 IP 纯净度**
   - 打开 Firefox ➔ **设置** ➔ **常规** ➔ **网络设置** ➔ **设置** ➔ 选择 **「手动配置代理」**，填入 HTTP 代理主机与端口并勾选「也将此代理用于 HTTPS」（切勿把 `host:port:user:pass` 整串直接填进地址栏）。
   - 保存后访问任意页面输入代理账密认证，并可通过 IPPure 等工具确认出口为原生/住宅/低风险 IP 后再重试 `my.telegram.org`。

<table>
  <tr>
    <td width="50%">
      <img src="resources/img/firefox-proxy-settings.png" alt="Firefox 浏览器单独配置代理示例" />
      <p align="center">Firefox 手动配置独立代理示例</p>
    </td>
    <td width="50%">
      <img src="resources/img/ippure-check-result.png" alt="出口 IP 纯净度核验示例" />
      <p align="center">出口 IP 纯净度检测示例（避免高风险机房段）</p>
    </td>
  </tr>
</table>

</details>

---

### 2. 获取登录 Session

- **方案 A：Web 控制台登录（推荐）** —— 在 AstrBot Dashboard 或独立 Web 页的「Telegram 登录」界面按引导输入手机号与收到的**验证码原文**。
- **方案 B：内置聊天指令** —— 发送 `/tg login start <手机号>`，收到验证码后发送 `/tg login code <加密验证码>`：
  > [!CAUTION]
  > 为避免在 QQ 聊天记录中明文传输登录验证码，**请将验证码每一位数字加 1 后再发送**（`9` 变 `0`）。例如收到 `25691`，则发送 `/tg login code 36702`。
- **方案 C：本地工具离线生成** —— 若服务器触发人机验证，可在本地有网环境进入插件目录执行 `python relogin.py`（输入验证码**原文**），生成的 `user_session.session` 会保存至数据目录，或通过配置页 `telegram_session` 直接上传。

---

### 3. 目标平台配置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `target_qq_session` | `list[string]` | `[]` | 全局 QQ 目标会话列表（支持纯群号，或完整会话名 `平台ID:GroupMessage:群号`）。QQ 官方机器人无群列表 API，请填写 `平台ID:GroupMessage:group_openid` |
| `target_channel` | `string` | `""` | Telegram 目标频道（如 `@my_channel_name` 或 `-100xxxxxxx`） |

---

### 4. 源频道配置 (`source_channels`)

每个来源频道可独立配置以下参数（三态字段可选 `继承全局` / `开启` / `关闭`）：

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `channel_username` | `string` | - | **(必填)** 来源频道用户名（不带 `@`）或私有频道数字 ID |
| `target_qq_sessions` | `list` | `[]` | 专属 QQ 目标会话列表；非空时覆盖全局 `target_qq_session` |
| `start_time` | `string` | `""` | 历史补发起始日期（`YYYY-MM-DD`）；留空仅监听新消息 |
| `check_interval` | `int` | `0` | 专属抓取间隔（秒）；`0` 表示沿用全局 `check_interval` |
| `msg_limit` | `int` | `10` | 单次检测最大抓取条数（推荐 `5 ~ 20`） |
| `priority` | `int` | `0` | 发送优先级（`>=1` 时数值越大越优先，`0` 为最低） |
| `forward_types` | `list` | 全选 5 类 | 允许搬运的消息类型：`文字` / `图片` / `视频` / `音频` / `文件` |
| `max_file_size` | `float` | `0` | 除图片外单文件大小上限（MB），`0` 为不限制 |
| `exclude_text_on_media` | `string` | `"继承全局"` | 含媒体消息是否仅发送媒体不带文本（三态） |
| `ignore_global_filters` | `bool` | `false` | 开启后跳过全局关键词/正则过滤，仅执行本频道过滤规则 |
| `filter_keywords` | `list` | `[]` | 专属过滤关键词，命中后丢弃消息 |
| `filter_regex` | `string` | `""` | 专属 Python 正则过滤规则 |
| `filter_spoiler_messages` | `string` | `"继承全局"` | 是否过滤 Telegram 剧透/遮罩消息（三态） |
| `filter_qr_code_images` | `string` | `"继承全局"` | 是否过滤含二维码的图片；相册任一图片命中则跳过整组（三态） |
| `strip_markdown_links` | `string` | `"继承全局"` | 是否将 `[文本](链接)` 剥离为纯文本（三态） |
| `monitor_keywords` | `list` | `[]` | 监听关键词，命中后立即触发转发 |
| `monitor_regex` | `string` | `""` | 监听正则表达式，命中后立即触发转发 |

---

### 5. 全局转发配置 (`forward_config`)

#### 高频核心参数

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `check_interval` / `send_interval` | `int` | `60` / `60` | 全局抓取间隔 / 发送队列轮询周期（秒） |
| `batch_size_limit` | `int` | `3` | 单批次发送上限（`1~20`）；启用大合并时需 `>= qq_merge_threshold` |
| `qq_album_merge` | `bool` | `true` | 开启时 TG 原生纯图文相册发为 QQ 合并转发；关闭时拍平为单条普通图文消息 |
| `qq_merge_threshold` | `int` | `0` | QQ 大合并阈值（`<=1` 禁用）；待发消息数达到该值打包为合并转发 |
| `enable_deduplication` | `bool` | `true` | 多频道监控时的转发查重开关 |
| `use_channel_title` | `bool` | `true` | `From` 头部优先显示频道标题而非 ID |
| `curfew_time` | `string` | `""` | 宵禁时间段（如 `23:00-07:00`，支持跨天），时段内暂停抓取与发送 |

<details>
<summary><b>📦 展开全部全局配置分组明细（调度与队列 · 媒体兜底 · QQ 策略 · 内容安全 · 自动撤回）</b></summary>
<br>

#### A. 调度、队列与熔断

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `qq_send_logical_unit_budget` | `int` | `0` | 每轮最多处理的 QQ 逻辑单元数（单条=1、相册=1），`0` 不限制 |
| `retention_period` | `int` | `86400` | 待发送队列消息最大保留秒数，超时丢弃 |
| `send_result_strict_ack` | `bool` | `false` | 开启后仅在发送器明确确认成功时才移出队列 |
| `pending_retry_base_delay_sec` | `int` | `60` | 失败重试基础退避延迟（秒） |
| `pending_retry_max_delay_sec` | `int` | `1800` | 失败重试指数退避上限（秒） |
| `qq_target_fail_fast_consecutive_failures` | `int` | `3` | 同一 QQ 目标连续失败达到该值时，跳过本轮后续发送 |
| `target_circuit_fail_threshold` | `int` | `3` | 同一目标连续失败触发熔断的阈值 |
| `target_circuit_cooldown_sec` | `int` | `300` | 目标熔断冷却时间（秒） |
| `wrong_session_rebuild_enabled` | `bool` | `true` | 遇到 `wrong session ID` 等会话异常时自动清缓存重建一次 |

#### B. QQ 发送与相册控制

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `qq_big_merge_mode` | `string` | `"独立频道"` | 大合并聚合范围：`独立频道` / `混合所有频道` / `关闭` |
| `qq_big_merge_max_attempts` | `int` | `2` | 大合并遇 `res_id/retcode=1200` 等可重试错误的最大尝试次数（`1` 表示直接降级） |
| `qq_big_merge_retry_delay` | `float` | `2` | 两次大合并尝试之间的等待秒数（`0` 为立即重试） |
| `album_settle_seconds` | `int` | `8` | 抓到最新相册尾部后等待几秒再入队，避免半组拆发（`0` 禁用） |
| `album_lookahead_limit` | `int` | `20` | 批次截断相册时向后补拉同组消息的最大条数 |

#### C. 内容、媒体与失败兜底

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `forward_types` | `list` | 全选 5 类 | 全局允许转发类型：`文字` / `图片` / `视频` / `音频` / `文件` |
| `max_file_size` | `float` | `0` | 全局除图片外单媒体体积上限（MB），`0` 不限制 |
| `exclude_text_on_media` | `bool` | `false` | 包含媒体时是否隐藏文本说明（含标题与 `From` 头） |
| `strip_markdown_links` | `bool` | `false` | 全局剥离 `[文本](链接)` 中的链接部分，仅保留文本 |
| `filter_spoiler_messages` | `bool` | `false` | 全局跳过带 Telegram 剧透/遮罩标记的消息 |
| `apk_fallback_mode` | `string` | `"直链优先，失败转压缩包"` | QQ 拒收 APK/XAPK/APKM/APKS 时的策略：`关闭` / `直链` / `压缩包` / `直链优先，失败转压缩包` |
| `apk_direct_link_base_url` | `string` | `""` | APK 降级为直链时拼接文件名的公网基址（如 `https://files.example.com/apk/`） |
| `file_direct_link_base_url` | `string` | `""` | 非 APK 文件上传失败时拼接文件名的公网直链基址 |

#### D. 过滤、本地二维码与 AI 视觉审核

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `filter_keywords` | `list` | `[]` | 全局过滤关键词列表 |
| `filter_regex` | `string` | `#\s*NSFW\b\|(?:NSFW\|前方高能)\s*提前预警` | 全局 Python 正则过滤；配合合并规则时整组丢弃 |
| `filter_qr_code_images` | `bool` | `false` | 发送前过滤含二维码的图片（相册任一张命中整组跳过） |
| `qr_filter_enabled` | `bool` | `false` | 启用本地 `zxing-cpp` 二维码内容识别（优先于 AI 执行） |
| `qr_filter_mode` | `string` | `"风险二维码"` | `风险二维码`（匹配风险词）或 `全部二维码` |
| `qr_risk_keywords` | `list` | 内置网贷/博彩等词 | 风险模式下对二维码解码文本/URL 做大小写不敏感匹配 |
| `ai_filter_enabled` | `bool` | `false` | 启用 OpenAI 兼容视觉模型过滤（异常或无效输出时 fail-open 放行） |
| `ai_filter_base_url` | `string` | `""` | OpenAI 兼容接口基址，例如 `https://api.openai.com/v1` |
| `ai_filter_allow_private_endpoint` | `bool` | `false` | 仅在使用 Ollama/vLLM 等可信私网模型时开启；默认拒绝 IP 端点 |
| `ai_filter_api_key` | `string` | `""` | AI API Key（命令查询、Web 回显与日志均会脱敏） |
| `ai_filter_model` | `string` | `""` | 支持文字与图片输入的视觉模型名 |
| `ai_filter_prompt` | `string` | 内置内容安全提示词 | 自定义判断准则；插件会始终自动追加 `{"filter": bool, "msg": str}` 严格 JSON 约束 |
| `ai_filter_timeout` | `int` | `20` | AI 单次请求超时（`1~60` 秒） |
| `ai_filter_max_calls_per_cycle` | `int` | `5` | 单轮最多调用 AI 的消息数；超限后仍执行本地二维码过滤 |
| `content_filter_max_image_mb` | `int` | `5` | 内容安全分析（AI 与本地二维码）的单图大小上限（MB） |
| `monitor_keywords` | `list` | `[]` | 全局监听关键词（命中立即触发发送） |
| `monitor_regex` | `string` | `""` | 全局监听正则 |

#### E. 定时自动撤回 (`auto_recall`)

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `auto_recall.qq_enabled` | `bool` | `false` | 是否启用 QQ 目标消息发送后自动撤回 |
| `auto_recall.qq_delay_seconds` | `int` | `120` | QQ 自动撤回延迟秒数（`0` 为立即撤回） |
| `auto_recall.telegram_enabled` | `bool` | `false` | 是否启用 Telegram 目标消息发送后自动撤回 |
| `auto_recall.telegram_delay_seconds` | `int` | `120` | Telegram 自动撤回延迟秒数（`0` 为立即撤回） |
| `auto_recall.max_pending` | `int` | `1000` | 同时保留的待撤回任务上限，超出不再排队 |
| `auto_recall.on_error` | `string` | `"log"` | 撤回失败策略：`log`（记录日志放弃）或 `retry_once`（瞬态错误重试一次） |

</details>

---

### 6. 消息合并规则 (`merge_rules`)

用于将不规范频道的“多条关联消息”（例如先发文字预警、再发图片，或版本公告与后续附件）绑定为同一个逻辑组：

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `name` | `string` | `""` | 规则显示名称（留空时自动生成） |
| `channel` | `string` | - | 应用该规则的来源频道用户名（不带 `@`） |
| `rule_class` | `string` | `""` | 规则类，目前支持 `KeywordNextNMerge`（命中触发条件后合并后续 N 条） |
| `params.trigger_keywords` | `list` | `[]` | 触发关键词列表 |
| `params.trigger_regex` | `string` | `""` | 触发正则表达式 |
| `params.next_count` | `int` | `2` | 命中后向后关联的消息条数 |
| `params.time_window_seconds` | `int` | `60` | 等待后续消息的超时窗口（秒） |

> 默认内置一条 `xinjingdaily` 示例规则：命中 `NSFW/前方高能 + 提前预警` 时关联 15 秒内的下一条消息，再由全局 `filter_regex` 命中预警并将整组一并过滤，防止无文字图片漏发。

---

### 7. 跨环境部署：路径映射

> [!IMPORTANT]
> 当 **AstrBot** 与 **QQ 协议端（如 NapCat）** 运行在不同文件系统（例如分别位于不同 Docker 容器，或一个在宿主机、一个在 Docker）时，必须配置路径映射；否则视频、文件等以本地路径传递的媒体会报 `retcode=1200, no such file or directory`。

1. **只读挂载插件数据目录到协议端容器**：
   ```yaml
   volumes:
     - /path/to/astrbot/data/plugin_data:/plugin_data:ro
   ```
2. **在 AstrBot 中填写 `path_mapping`**：进入 AstrBot WebUI ➔ **配置** ➔ **其他配置** ➔ **平台设置** ➔ **路径映射**，按 `<AstrBot侧路径>:<协议端容器内路径>` 添加（Windows 路径建议用正斜杠，例如 `E:/astrbot/data/plugin_data:/plugin_data`）。
3. **重启确认**：日志出现 `[QQSender] Path mapping: '...' -> '/plugin_data/...'` 即表示生效。

---

## 💡 常见问题

- **Q: 为什么 Telegram 多图相册发到 QQ 变成了合并转发聊天记录，想发成一条普通多图消息怎么办？**
  - **A**: 将全局配置中的 `forward_config.qq_album_merge` 设为 `false`（可在 Web「转发策略 → QQ 发送」关闭，或发送 `/tg set global qq_album_merge false`）。关闭后，仅含文字与图片的原生相册会直接发成一条普通图文消息；含视频/音频/文件的混合相册仍保持安全拆分。
- **Q: QQ 官方机器人（`qq_official`）在 Web 端拉不到群列表怎么办？**
  - **A**: QQ 官方机器人 API 不提供自动拉取群列表接口，也受官方平台限制不支持合并转发节点。请在 Web 控制台「转发关系」手写输入框或配置项 `target_qq_session` 中填入完整会话名：`平台ID:GroupMessage:group_openid`。
- **Q: 音频链接不显示？**
  - **A**: 插件会将外链和语音分两条消息发送，请检查外链消息是否被群管或风控拦截。
- **Q: 大文件发送失败？**
  - **A**: 请核对 `forward_types`、`max_file_size` 以及目标平台单文件大小限制；QQ 发送会根据文件大小自动延长等待超时，超时不会自动重复发送以避免刷屏。
- **Q: 文件/音频发送报 `ENOENT: no such file or directory`？**
  - **A**: 多为 AstrBot 与协议端处于不同容器/文件系统所致，请按「[7. 跨环境部署：路径映射](#7-跨环境部署路径映射)」完成目录挂载与 `path_mapping` 配置。
- **Q: 更新插件会丢失登录会话和配置吗？**
  - **A**: 不会。所有会话与队列数据均持久化在 `data/plugin_data/astrbot_plugin_telegram_forwarder/`。

---

## ❤️ 支持

- [AstrBot 官方文档](https://astrbot.app)
- 遇到问题或功能建议，欢迎提交 [Issue](https://github.com/HSJ-BanFan/astrbot_plugin_telegram_forwarder/issues)

<div align="center">

**如果这个插件对你有帮助，欢迎点一个 ⭐ Star！**

</div>
