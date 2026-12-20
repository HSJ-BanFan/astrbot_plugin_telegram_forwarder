# 工程说明

本文件维护当前工程事实。Agent 入口见 [AGENTS.md](AGENTS.md)，领域术语见 [domain.md](docs/agents/domain.md)。

## 兼容与版本

- 基于 AstrBot 的 `astrbot.api.star.Star`，版本要求 `>=4.26.0,<5`。兼容事实取自 `metadata.yaml` 的 `astrbot_version`，修改支持下限需要单独的兼容性决策。
- `metadata.yaml` 声明版本 v0.9.2、作者 HSJ-BanFan&Foolllll，以及 `aiocqhttp` 和 `telegram` 平台。发布版本以元数据为准。
- README 声明 Python 3.10+ 支持下限。当前 Python CI 验证 3.11 和 3.12，未覆盖 3.10。CI 矩阵不等于支持下限，本说明不调整支持范围。
- `pyrightconfig.example.json` 是 `typeCheckingMode: basic` 的示例配置。当前 CI 没有 Pyright、其他类型检查或 Ruff 门禁，不能声称全链路严格类型检查已通过。

## 模块职责

插件监控 Telegram 来源频道或群组，按配置转发到 QQ 或 Telegram 目标。Web 管理控制台由 Flask 提供。

| 路径 | 职责 |
| --- | --- |
| `main.py` | `Main` 插件入口、命令与 Dashboard API 注册 |
| `core/forwarder.py` | 抓取调度、过滤合并与待发送队列 |
| `core/client.py` | Telethon 客户端与授权缓存 |
| `core/recall.py` | 自动撤回任务生命周期，当前接口见 ADR-001 补记 |
| `core/senders/qq.py` | `QQSender` 门面，调用 OneBot 适配器与媒体、熔断、分发、回退模块 |
| `core/senders/telegram.py` | Telegram 目标发送与撤回 |
| `core/filters/` | 消息黑名单、AI 审核与二维码风险过滤 |
| `core/mergers/` | 消息合并规则与组归属 |
| `common/` | 持久化、文本与实体解析工具 |
| `core/web_admin.py` | Web 管理服务与平台列表缓存接口 |
| `web/` | 手工维护的前端源文件 |
| `pages/dashboard/` | `scripts/build_frontend.py` 生成的 Dashboard 产物 |
| `tests/` | 使用合成数据和 mock 的离线测试 |

模块细节按改动读取 [core](core/CLAUDE.md)、[senders](core/senders/CLAUDE.md)、[filters](core/filters/CLAUDE.md)、[mergers](core/mergers/CLAUDE.md)、[common](common/CLAUDE.md) 或 [web](web/CLAUDE.md)。这些局部说明的历史数量快照不作为当前验收依据。

## 开发与 CI 命令

从完整 Git checkout 的仓库根目录运行以下命令。

```console
python -m pip install -r requirements.txt
python -m pip install pytest
python -m compileall core common tests main.py relogin.py
pytest -q
python scripts/check_docs.py
```

[Python CI](.github/workflows/python-ci.yml) 在 Ubuntu 的 Python 3.11 和 3.12 上安装依赖、编译源码并执行 `pytest -q`。独立 Windows job 使用 Python 3.12 隔离虚拟环境和 Node 22，执行 `verify.py --offline` 与 `launch_mock_web.py --self-test`，覆盖完整测试、一方 JS 语法和 mock WebAdmin 检查。完整验证器不接受跳过测试，因此在 Windows 上执行四个 junction 回归用例；checkout 获取完整 Git 引用供验证器读取 `origin/main`。虚拟环境与离线报告放在 runner 临时目录，报告作为 CI 产物上传，验证失败会阻断 job。另有 Python 3.12 的文档检查 job，仅使用标准库，无依赖安装。CI 不执行类型检查、Ruff 或覆盖率门禁。测试数量和覆盖率以当次输出为准。

前端修改只写入 `web/` 或 `scripts/dashboard_overrides/`，随后运行：

```console
python scripts/build_frontend.py
python scripts/build_frontend.py --check
```

`tests/test_web_frontend_assets.py` 检查生成产物与源文件同步，随全量 pytest 执行。
需要隔离验证时读取 [离线验证技能](.agents/skills/verify-telegram-forwarder/SKILL.md) 与 [Feature Map](.agents/skills/verify-telegram-forwarder/features/README.md)。合成测试通过不能证明真实 AstrBot 加载、账号登录或线上转发成功。

## 文档检查契约

`python scripts/check_docs.py` 只读检查 AGENTS 的必读文件链接、本文的仓库文件引用，以及 [显式登记表](docs/reference-checks.json) 中的元数据和必要类名、撤回策略。检查器读取 Python AST，不导入产品模块，不访问网络，不写入文件。错误包含文件、行号、不一致事实与修复提示。

登记表由维护者随说明变更更新，正则捕获当前事实。它不是通用 Markdown 爬虫，不验证任意自然语言陈述、外部 URL 或链接锚点。
ADR-001 仅校验有日期的当前补记，历史决策正文和初始 spec 保留历史语义。

审计真实历史 Git 文件导出时使用当前 checkout 的检查器和登记表：

```console
python scripts/check_docs.py --root <HISTORICAL_EXPORT> --historical
```

该模式跳过历史中尚不存在的 AGENTS 索引，并将 ADR 的校验范围切换为原决策段落。其他引用与事实检查仍执行。历史材料应从 Git 对象导出，`git archive` 因 `export-ignore` 会省略工程文档，不能充当本检查的完整输入。

## 工程约定

- 提交使用 Conventional Commits，例如 `fix: correct recall documentation`。
- 异步业务路径使用现有 `aiohttp` 接口，避免同步网络请求阻塞事件循环。Flask Web 管理服务有自己的线程边界，按现有实现处理。
- Ruff 可作本地格式化工具，运行前确认工具已安装。现有 CI 不强制该工具，也不声明 Python 3.12 为支持下限。
- 运行数据位于 `data/plugin_data/astrbot_plugin_telegram_forwarder/`，持久化沿用 `Storage.save()` 原子写入。
- 修改发送链路前读取相关模块与测试，新增媒体支持参考 `core/senders/qq_media.py`。生成的 `pages/dashboard/` 由构建脚本维护。

## 设计记录

当前已提交的决策在 [ADR 目录](docs/adr/)。自动撤回读取 [ADR-001 当前实现补记](docs/adr/ADR-001-auto-recall-lifecycle.md#4-当前实现补记2026-12-03)，[初始 spec](docs/specs/auto-recall-spec.md) 是历史方案。
Web 编辑器初始化读取 [ADR-004](docs/adr/ADR-004-web-editor-bootstrap.md) 和 [Web 模块说明](web/CLAUDE.md)。
异步与代码风格约定见本文件的工程约定。旧说明中的两份 `.claude/rules/` 文档和两份私人 Web 设计稿未提交，本文件使用上述仓库内说明替代引用。
