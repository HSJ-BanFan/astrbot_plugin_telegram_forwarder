import asyncio
import filecmp
import hashlib
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.web import error_response, json_response, request

try:
    from astrbot.core.utils import path_utils as astrbot_path_utils
except ImportError:
    from astrbot.core.utils import astrbot_path as astrbot_path_utils

from .common.storage import Storage
from .core.client import TelegramClientWrapper
from .core.commands import PluginCommands
from .core.forwarder import Forwarder

PLUGIN_NAME = "astrbot_plugin_telegram_forwarder"


def _get_plugin_data_dir() -> Path:
    plugin_data_root = Path(astrbot_path_utils.get_astrbot_plugin_data_path()).resolve()
    plugin_data_dir = (
        plugin_data_root
        if plugin_data_root.name == PLUGIN_NAME
        else plugin_data_root / PLUGIN_NAME
    )
    plugin_data_dir.mkdir(parents=True, exist_ok=True)
    return plugin_data_dir.resolve()


class Main(star.Star):
    """Telegram 转发插件主类。"""

    # 重启后先暖缓存，再开始抓取/下载，避免一启动就和 Web 抢 Telethon。
    STARTUP_GRACE_SECONDS = 60
    # 频道/群组列表缓存 1 小时；获取超时 120s（慢链路也能扫全）。
    CACHE_REFRESH_SECONDS = 3600
    CACHE_WARM_TIMEOUT_SECONDS = 130
    DOWNLOAD_CACHE_CLEANUP_SECONDS = 3600
    TELEGRAM_STATUS_REFRESH_SECONDS = 30
    # 启动时后台连接 Telegram 的单次尝试预算与重试间隔。
    # 离线/无代理时绝不阻塞 AstrBot 主服务启动；连接成功后再激活调度器。
    STARTUP_CONNECT_TIMEOUT_SECONDS = 20
    STARTUP_CONNECT_RETRY_SECONDS = 30

    def _resolve_uploaded_session_path(self, uploaded_session_path: str) -> str | None:
        plugin_dir = self.plugin_data_dir.resolve()
        uploaded_path = Path(uploaded_session_path)
        if uploaded_path.is_absolute():
            return None
        candidate = (plugin_dir / uploaded_path).resolve()
        try:
            candidate.relative_to(plugin_dir)
        except ValueError:
            return None
        if candidate.suffix != ".session" or not candidate.is_file():
            return None
        return str(candidate)

    @staticmethod
    def _file_sha256(path: str | Path) -> str:
        """计算文件内容的 SHA-256 摘要。

        Args:
            path: 目标文件路径。

        Returns:
            十六进制摘要字符串。

        Raises:
            OSError: 文件无法读取时。
        """
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _write_session_source_marker(marker_path: Path, digest: str) -> None:
        """原子写入上传会话文件的同步指纹（.tmp + replace）。"""
        try:
            tmp_path = marker_path.with_name(marker_path.name + ".tmp")
            tmp_path.write_text(digest, encoding="utf-8")
            tmp_path.replace(marker_path)
        except Exception as e:
            logger.warning(f"[Main] 写入会话同步指纹失败: {e}")

    def _is_uploaded_session_already_synced(
        self,
        marker_path: Path,
        uploaded_digest: str,
        full_uploaded_path: str,
        target_session_path: Path,
    ) -> bool:
        """判断上传的会话文件是否已同步过，无需再次覆盖目标文件。

        优先比对同步指纹：同一份上传文件同步过一次后，即使目标文件
        随后被 Telethon schema 自愈修改，也不再回拷旧文件（否则每次
        启动都会重新引入不兼容 schema，形成"覆盖→修复"死循环）。

        Args:
            marker_path: 同步指纹文件路径。
            uploaded_digest: 上传文件当前内容的 SHA-256。
            full_uploaded_path: 上传文件的绝对路径。
            target_session_path: 目标会话文件路径。

        Returns:
            True 表示可跳过本次同步。
        """
        try:
            if (
                marker_path.exists()
                and marker_path.read_text(encoding="utf-8").strip() == uploaded_digest
            ):
                logger.debug("[Main] 上传会话文件与上次同步一致，跳过同步。")
                return True
        except Exception as e:
            logger.warning(f"[Main] 读取会话同步指纹失败: {e}")

        try:
            if filecmp.cmp(full_uploaded_path, target_session_path, shallow=False):
                logger.debug("[Main] 会话文件未变化，跳过同步。")
                # 为存量部署补写指纹，让后续的 schema 自愈不再触发回拷。
                self._write_session_source_marker(marker_path, uploaded_digest)
                return True
        except Exception as e:
            logger.warning(f"[Main] 比较会话文件失败: {e}")
        return False

    def _sync_uploaded_session_file(self) -> None:
        """按配置把上传的 Telegram 会话文件同步到插件数据目录。

        使用 copyfile 做内容级复制（copy2 会附带 chmod/utime 元数据操作，
        在 NAS/Docker 挂载卷上常因权限触发 Errno 1 Operation not permitted）。
        """
        session_files = self.config.get("telegram_session", [])
        if not (isinstance(session_files, list) and session_files):
            return

        uploaded_session_path = session_files[0]
        full_uploaded_path = self._resolve_uploaded_session_path(uploaded_session_path)
        if not full_uploaded_path:
            logger.warning(
                f"[Main] 配置中的会话文件路径不存在: {uploaded_session_path}"
            )
            return

        target_session_path = self.plugin_data_dir / "user_session.session"
        marker_path = self.plugin_data_dir / "user_session.session.source.sha256"

        try:
            uploaded_digest = self._file_sha256(full_uploaded_path)
        except Exception as e:
            logger.warning(f"[Main] 读取上传会话文件失败: {e}")
            return

        if target_session_path.exists() and self._is_uploaded_session_already_synced(
            marker_path, uploaded_digest, full_uploaded_path, target_session_path
        ):
            return

        try:
            shutil.copyfile(full_uploaded_path, target_session_path)
            self._write_session_source_marker(marker_path, uploaded_digest)
            logger.debug(f"[Main] 已从上传配置同步会话文件: {target_session_path}")
            # 客户端缓存键使用不带 .session 后缀的 user_session。
            session_key_path = self.plugin_data_dir / "user_session"
            TelegramClientWrapper.clear_cache(str(session_key_path))
            logger.debug("[Main] 会话文件已更新，已清理客户端缓存。")
        except Exception as e:
            logger.error(f"[Main] 同步会话文件失败 (可能被占用): {e}")

    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        """初始化插件并装配运行时组件。"""
        super().__init__(context)
        self.context = context
        self.config = config
        self.bot = None
        self._runtime_bootstrap_task = None
        self._cache_warm_task = None
        self._startup_connect_task = None
        self._web_loop = None
        self.web_admin_server = None

        # 设置插件数据目录。
        self.plugin_data_dir = _get_plugin_data_dir()

        # 初始化核心组件。
        self.storage = Storage(self.plugin_data_dir / "data.json")

        # 按配置同步上传的 Telegram 会话文件。
        self._sync_uploaded_session_file()

        # TelegramClientWrapper 负责管理 Telegram 客户端连接状态。
        self.client_wrapper = TelegramClientWrapper(self.config, self.plugin_data_dir)

        # Forwarder 负责消息转发编排。
        self.forwarder = Forwarder(
            self.context,
            self.config,
            self.storage,
            self.client_wrapper,
            self.plugin_data_dir,
        )

        # 初始化调度器。
        self.scheduler = AsyncIOScheduler()
        # 下载缓存清理不依赖 Telegram 授权，插件初始化后即可运行。
        self._schedule_download_cache_cleanup_job()

        # 初始化命令处理器。
        self.command_handler = PluginCommands(
            context, config, self.forwarder, self.scheduler
        )

        # 必要配置缺失时输出警告。
        if not self.config.get("api_id") or not self.config.get("api_hash"):
            logger.warning(
                "Telegram Forwarder: 缺少 api_id 或 api_hash，请在配置中填写。"
            )

        self._register_dashboard_web_apis()

    def _register_dashboard_web_apis(self) -> None:
        legacy_routes = [
            (
                "auth/check",
                self.dashboard_auth_check,
                ["POST"],
                "验证 Dashboard Page 访问",
            ),
            ("status", self.dashboard_status, ["GET"], "读取运行状态"),
            ("config", self.dashboard_get_config, ["GET"], "读取配置"),
            ("config", self.dashboard_save_config, ["POST"], "保存配置"),
            ("proxy/test", self.dashboard_proxy_test, ["POST"], "测试代理连接"),
            ("qq/groups", self.dashboard_qq_groups, ["GET"], "加载 QQ 群列表"),
            (
                "qq/groups/refresh",
                self.dashboard_qq_groups_refresh,
                ["POST"],
                "刷新 QQ 群列表",
            ),
            (
                "tg/channels",
                self.dashboard_tg_channels,
                ["GET"],
                "加载 Telegram 频道列表",
            ),
            (
                "tg/channels/refresh",
                self.dashboard_tg_channels_refresh,
                ["POST"],
                "刷新 Telegram 频道列表",
            ),
            ("export/config", self.dashboard_export_config, ["GET"], "导出配置"),
            ("import/config", self.dashboard_import_config, ["POST"], "导入配置"),
            (
                "export/session",
                self.dashboard_export_session,
                ["GET"],
                "导出 Telegram 登录信息",
            ),
            (
                "import/session",
                self.dashboard_import_session,
                ["POST"],
                "导入 Telegram 登录信息",
            ),
            (
                "login/clear-session",
                self.dashboard_clear_login_session,
                ["POST"],
                "清空 Telegram 登录信息",
            ),
            (
                "login/status",
                self.dashboard_login_status,
                ["GET"],
                "检查 Telegram 登录状态",
            ),
            (
                "login/start",
                self.dashboard_login_start,
                ["POST"],
                "发送 Telegram 登录验证码",
            ),
            (
                "login/code",
                self.dashboard_login_code,
                ["POST"],
                "提交 Telegram 登录验证码",
            ),
            (
                "login/password",
                self.dashboard_login_password,
                ["POST"],
                "提交 Telegram 两步验证密码",
            ),
            (
                "login/cancel",
                self.dashboard_login_cancel,
                ["POST"],
                "取消 Telegram 登录流程",
            ),
            (
                "login/reset",
                self.dashboard_login_reset,
                ["POST"],
                "重置 Telegram 登录流程",
            ),
            ("runtime/check", self.dashboard_runtime_check, ["POST"], "立即抓取并发送"),
            ("runtime/pause", self.dashboard_runtime_pause, ["POST"], "暂停抓取与发送"),
            (
                "runtime/resume",
                self.dashboard_runtime_resume,
                ["POST"],
                "恢复抓取与发送",
            ),
            (
                "runtime/clear-queue",
                self.dashboard_runtime_clear_queue,
                ["POST"],
                "清空待发送队列",
            ),
            (
                "runtime/reset-circuit",
                self.dashboard_runtime_reset_circuit,
                ["POST"],
                "重置 QQ 目标熔断",
            ),
            (
                "runtime/retry-queue",
                self.dashboard_runtime_retry_queue,
                ["POST"],
                "重试待发送队列",
            ),
            (
                "runtime/remove-queue-item",
                self.dashboard_runtime_remove_queue_item,
                ["POST"],
                "移除待发送消息",
            ),
            (
                "runtime/dry-run",
                self.dashboard_runtime_dry_run,
                ["POST"],
                "规则试跑预览",
            ),
            (
                "runtime/test-send",
                self.dashboard_runtime_test_send,
                ["POST"],
                "发送测试消息",
            ),
        ]
        page_routes = [
            (
                "dashboard",
                self.dashboard_page_dashboard,
                ["GET"],
                "读取 Dashboard Page 聚合数据",
            ),
            *legacy_routes,
        ]
        for route, handler, methods, desc in legacy_routes:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/{route}",
                handler,
                methods,
                desc,
            )
        for route, handler, methods, desc in page_routes:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/page/{route}",
                handler,
                methods,
                desc,
            )

    def _ensure_web_admin_server(self):
        if self.web_admin_server is not None:
            return self.web_admin_server

        from .core.web_admin import WebAdminServer

        loop = self._web_loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = asyncio.get_event_loop()
            self._web_loop = loop
        self.web_admin_server = WebAdminServer(self, loop)
        return self.web_admin_server

    @staticmethod
    def _dashboard_ok(data=None, message: str = ""):
        return json_response({"ok": True, "message": message, "data": data or {}})

    @staticmethod
    def _dashboard_error(exc: Exception):
        return error_response(str(exc), status_code=400)

    async def _dashboard_payload(self) -> dict:
        payload = await request.json(default={})
        return payload if isinstance(payload, dict) else {}

    async def _dashboard_call(self, operation):
        try:
            return self._dashboard_ok(await operation())
        except Exception as exc:
            logger.error(f"[DashboardPage] API 调用失败: {exc}", exc_info=True)
            return self._dashboard_error(exc)

    async def _dashboard_section(
        self, name: str, operation, default, errors: dict, timeout: float = 8.0
    ):
        try:
            data = await asyncio.wait_for(operation(), timeout=timeout)
            return default if data is None else data
        except asyncio.TimeoutError:
            message = f"{name} 加载超时"
            logger.warning(f"[DashboardPage] {message}")
            errors[name] = message
            return default
        except Exception as exc:
            logger.warning(
                f"[DashboardPage] {name} 数据加载失败: {exc}",
                exc_info=True,
            )
            errors[name] = str(exc)
            return default

    async def dashboard_page_dashboard(self):
        server = self._ensure_web_admin_server()
        errors = {}
        force = False
        try:
            raw_force = None
            if hasattr(request, "args") and request.args is not None:
                raw_force = request.args.get("force")
            if (
                raw_force is None
                and hasattr(request, "query")
                and request.query is not None
            ):
                raw_force = request.query.get("force")
            if raw_force is None:
                # Dashboard bridge 可能把 force 放在 GET body/params 里
                try:
                    payload = await self._dashboard_payload()
                except Exception:
                    payload = {}
                if isinstance(payload, dict):
                    raw_force = payload.get("force")
            force = str(raw_force or "").strip().lower() in {"1", "true", "yes"}
        except Exception:
            force = False

        async def _qq():
            return await server.list_qq_groups(force=force)

        async def _tg():
            return await server.list_tg_channels(force=force)

        # 分段超时：配置直接读；群/频道 force 刷新给 120s 获取预算。
        status, config_data, qq_groups, tg_channels = await asyncio.gather(
            self._dashboard_section(
                "status", server.get_status, {}, errors, timeout=5.0
            ),
            self._dashboard_section(
                "config", server.get_config, {"config": {}}, errors, timeout=3.0
            ),
            self._dashboard_section(
                "qq_groups",
                _qq,
                {"groups": [], "available": False, "message": "QQ 群列表加载失败。"},
                errors,
                timeout=120.0 if force else 10.0,
            ),
            self._dashboard_section(
                "tg_channels",
                _tg,
                {
                    "channels": [],
                    "available": False,
                    "message": "Telegram 频道列表加载失败。",
                },
                errors,
                timeout=120.0 if force else 10.0,
            ),
        )
        return self._dashboard_ok(
            {
                "status": status if isinstance(status, dict) else {},
                "config": (
                    config_data.get("config", {})
                    if isinstance(config_data, dict)
                    else {}
                ),
                "qqGroups": qq_groups if isinstance(qq_groups, dict) else {},
                "tgChannels": tg_channels if isinstance(tg_channels, dict) else {},
                "errors": errors,
            }
        )

    async def dashboard_auth_check(self):
        return self._dashboard_ok({"authorized": True})

    async def dashboard_status(self):
        return await self._dashboard_call(self._ensure_web_admin_server().get_status)

    async def dashboard_get_config(self):
        return await self._dashboard_call(self._ensure_web_admin_server().get_config)

    async def dashboard_save_config(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().save_config(payload)
        )

    async def dashboard_proxy_test(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().test_proxy(payload)
        )

    async def dashboard_qq_groups(self):
        return await self._dashboard_call(
            self._ensure_web_admin_server().list_qq_groups
        )

    async def dashboard_qq_groups_refresh(self):
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().list_qq_groups(force=True)
        )

    async def dashboard_tg_channels(self):
        return await self._dashboard_call(
            self._ensure_web_admin_server().list_tg_channels
        )

    async def dashboard_tg_channels_refresh(self):
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().list_tg_channels(force=True)
        )

    async def dashboard_export_config(self):
        return await self._dashboard_call(self._ensure_web_admin_server().export_config)

    async def dashboard_import_config(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().import_config(payload)
        )

    async def dashboard_export_session(self):
        return await self._dashboard_call(
            self._ensure_web_admin_server().export_session
        )

    async def dashboard_import_session(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().import_session(payload)
        )

    async def dashboard_clear_login_session(self):
        return await self._dashboard_call(
            self._ensure_web_admin_server().clear_login_session
        )

    async def dashboard_login_status(self):
        return await self._dashboard_call(
            self._ensure_web_admin_server().get_login_status
        )

    async def dashboard_login_start(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().login_start(payload)
        )

    async def dashboard_login_code(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().login_code(payload)
        )

    async def dashboard_login_password(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().login_password(payload)
        )

    async def dashboard_login_cancel(self):
        return await self._dashboard_call(self._ensure_web_admin_server().login_cancel)

    async def dashboard_login_reset(self):
        return await self._dashboard_call(self._ensure_web_admin_server().login_reset)

    async def dashboard_runtime_check(self):
        return await self._dashboard_call(self._ensure_web_admin_server().runtime_check)

    async def dashboard_runtime_pause(self):
        return await self._dashboard_call(self._ensure_web_admin_server().runtime_pause)

    async def dashboard_runtime_resume(self):
        return await self._dashboard_call(
            self._ensure_web_admin_server().runtime_resume
        )

    async def dashboard_runtime_clear_queue(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().runtime_clear_queue(payload)
        )

    async def dashboard_runtime_reset_circuit(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().runtime_reset_circuit(payload)
        )

    async def dashboard_runtime_retry_queue(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().runtime_retry_queue(payload)
        )

    async def dashboard_runtime_remove_queue_item(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().runtime_remove_queue_item(payload)
        )

    async def dashboard_runtime_dry_run(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().runtime_dry_run(payload)
        )

    async def dashboard_runtime_test_send(self):
        payload = await self._dashboard_payload()
        return await self._dashboard_call(
            lambda: self._ensure_web_admin_server().runtime_test_send(payload)
        )

    def _start_web_admin_server(self) -> None:
        try:
            self._ensure_web_admin_server().start()
        except Exception as e:
            logger.error(f"Telegram Forwarder Web 管理页面启动失败: {e}")

    def _configured_qq_targets(self) -> list[str]:
        server = self.web_admin_server
        if server is not None and hasattr(server, "_configured_qq_targets"):
            return list(server._configured_qq_targets())
        return []

    def _configured_tg_channel_refs(self) -> list[str]:
        server = self.web_admin_server
        if server is not None and hasattr(server, "_configured_tg_channel_refs"):
            return list(server._configured_tg_channel_refs())
        refs: list[str] = []
        for channel_cfg in self.config.get("source_channels", []) or []:
            if not isinstance(channel_cfg, dict):
                continue
            name = str(channel_cfg.get("channel_username") or "").strip()
            if name:
                refs.append(name)
        return refs

    async def warm_runtime_caches(self, *, force: bool = False) -> dict[str, Any]:
        """启动/定时预热 Web 必要缓存：账号资料、QQ 群、TG 频道。

        不触发抓取/下载。前端默认读这些缓存；需要最新数据时再点刷新。
        """
        server = self._ensure_web_admin_server()
        result: dict[str, Any] = {
            "me": None,
            "qq_groups": None,
            "tg_channels": None,
            "errors": {},
        }

        async def _section(name: str, operation):
            try:
                return await asyncio.wait_for(
                    operation(), timeout=self.CACHE_WARM_TIMEOUT_SECONDS
                )
            except Exception as exc:
                logger.warning(f"[Main] 预热缓存 {name} 失败: {exc}")
                result["errors"][name] = str(exc)
                return None

        me, qq_groups, tg_channels = await asyncio.gather(
            _section("me", lambda: server._refresh_telegram_me(timeout=8.0)),
            _section(
                "qq_groups",
                lambda: server.qq_group_cache.list_groups(
                    self._configured_qq_targets(), force=force
                ),
            ),
            _section(
                "tg_channels",
                lambda: server.tg_channel_cache.list_channels(
                    self._configured_tg_channel_refs(), force=force
                ),
            ),
        )
        result["me"] = me
        result["qq_groups"] = qq_groups
        result["tg_channels"] = tg_channels
        if not result["errors"]:
            logger.info("[Main] 运行时缓存预热完成。")
        else:
            logger.warning(
                f"[Main] 运行时缓存预热完成（部分失败）: {list(result['errors'])}"
            )
        return result

    def _schedule_cache_refresh_job(self) -> None:
        if not self.scheduler:
            return
        # 已有任务时保留原 next_run_time，避免每次 activate 都把小时刷新再推后。
        if self.scheduler.get_job("telegram_forwarder_cache_refresh"):
            return
        self.scheduler.add_job(
            self.warm_runtime_caches,
            "interval",
            seconds=self.CACHE_REFRESH_SECONDS,
            max_instances=1,
            coalesce=True,
            kwargs={"force": True},
            id="telegram_forwarder_cache_refresh",
            replace_existing=False,
            next_run_time=datetime.now()
            + timedelta(seconds=self.CACHE_REFRESH_SECONDS),
        )

    def _schedule_download_cache_cleanup_job(self) -> None:
        if not self.scheduler or self.scheduler.get_job(
            "telegram_forwarder_download_cache_cleanup"
        ) is not None:
            return
        downloader = getattr(self.forwarder, "downloader", None)
        cleanup = getattr(downloader, "cleanup_stale_files", None)
        if not callable(cleanup):
            return
        self.scheduler.add_job(
            cleanup,
            "interval",
            seconds=self.DOWNLOAD_CACHE_CLEANUP_SECONDS,
            max_instances=1,
            coalesce=True,
            id="telegram_forwarder_download_cache_cleanup",
            replace_existing=False,
            next_run_time=datetime.now()
            + timedelta(seconds=self.DOWNLOAD_CACHE_CLEANUP_SECONDS),
        )

    async def _run_telegram_status_check_job(self) -> None:
        server = self._ensure_web_admin_server()
        if getattr(server, "_telegram_session_invalid", False):
            wrapper = getattr(self, "client_wrapper", None)
            if wrapper is None or not wrapper.is_authorized():
                return
        await server._refresh_telegram_me(timeout=8.0)

    async def _await_cache_warm(self) -> None:
        """让首轮抓取/发送等预热跑完，避免两边抢同一条 Telethon 连接。

        预热自身已有 `CACHE_WARM_TIMEOUT_SECONDS` 上限，这里再兜一层超时：
        预热卡住也绝不能把抓取/发送永久挡在门外。用 `asyncio.wait` 而非
        `wait_for`，超时不取消预热任务，也不会把预热的异常抛到调度任务里。
        """
        task = self._cache_warm_task
        if task is None or task.done():
            return
        done, _pending = await asyncio.wait(
            {task}, timeout=self.CACHE_WARM_TIMEOUT_SECONDS
        )
        if not done:
            logger.warning("[Main] 缓存预热未在超时内完成，先行启动抓取/发送。")

    async def _run_check_updates_job(self):
        await self._await_cache_warm()
        wrapper = getattr(self, "client_wrapper", None)
        if wrapper is not None and not wrapper.is_authorized():
            return
        await self.forwarder.check_updates()

    async def _run_send_pending_job(self):
        await self._await_cache_warm()
        wrapper = getattr(self, "client_wrapper", None)
        if wrapper is not None and not wrapper.is_authorized():
            return
        await self.forwarder.send_pending_messages()

    async def activate_runtime_after_authorized(self, startup_grace: int | None = None):
        """Start or refresh runtime jobs after Telegram authorization succeeds."""
        if not self.client_wrapper.is_authorized():
            return False

        if startup_grace is None:
            startup_grace = self.STARTUP_GRACE_SECONDS

        # 预热在后台跑（调用方可能是等 HTTP 响应的登录接口，不能在这里阻塞），
        # 首轮抓取/发送再通过 `_await_cache_warm()` 等它，避免抢 Telethon。
        if not self._cache_warm_task or self._cache_warm_task.done():

            async def _warm_then_log():
                try:
                    await self.warm_runtime_caches(force=True)
                except Exception as exc:
                    logger.warning(f"[Main] 启动缓存预热失败: {exc}")

            self._cache_warm_task = asyncio.create_task(_warm_then_log())

        if hasattr(self.forwarder, "qq_sender") and (
            not self._runtime_bootstrap_task or self._runtime_bootstrap_task.done()
        ):

            async def _bootstrap_runtime_later():
                await asyncio.sleep(startup_grace)
                try:
                    await self.forwarder.qq_sender.initialize_runtime()
                except Exception as e:
                    logger.debug(
                        f"[Main] QQ sender runtime delayed bootstrap failed: {e}"
                    )

            self._runtime_bootstrap_task = asyncio.create_task(
                _bootstrap_runtime_later()
            )

        forward_config = self.config.get("forward_config", {})
        check_interval = forward_config.get("check_interval", 60)
        send_interval = forward_config.get("send_interval", 60)

        check_start_time = datetime.now() + timedelta(seconds=startup_grace)
        self.scheduler.add_job(
            self._run_check_updates_job,
            "interval",
            seconds=check_interval,
            max_instances=1,
            coalesce=True,
            next_run_time=check_start_time,
            id="telegram_forwarder_check_updates",
            replace_existing=True,
        )

        send_start_time = datetime.now() + timedelta(seconds=startup_grace + 5)
        self.scheduler.add_job(
            self._run_send_pending_job,
            "interval",
            seconds=send_interval,
            max_instances=1,
            coalesce=True,
            next_run_time=send_start_time,
            id="telegram_forwarder_send_pending",
            replace_existing=True,
        )

        self.scheduler.add_job(
            self._run_telegram_status_check_job,
            "interval",
            seconds=self.TELEGRAM_STATUS_REFRESH_SECONDS,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now()
            + timedelta(seconds=self.TELEGRAM_STATUS_REFRESH_SECONDS),
            id="telegram_forwarder_telegram_status_refresh",
            replace_existing=True,
        )

        self._schedule_cache_refresh_job()

        if not self.scheduler.running:
            self.scheduler.start()

        logger.info("Telegram Forwarder 已成功启动并激活调度器。")
        logger.info(
            f" - 抓取任务: 每 {check_interval}s 执行一次 (首次执行: {check_start_time.strftime('%H:%M:%S')}，需等缓存预热完成)"
        )
        logger.info(
            f" - 发送任务: 每 {send_interval}s 执行一次 (首次执行: {send_start_time.strftime('%H:%M:%S')})"
        )
        logger.info(
            f" - 缓存刷新: 每 {self.CACHE_REFRESH_SECONDS}s 执行一次（启动先预热，前端默认读缓存）"
        )
        logger.info(
            f" - Telegram 授权校验: 每 {self.TELEGRAM_STATUS_REFRESH_SECONDS}s 执行一次"
        )
        source_channels = self.config.get("source_channels", [])
        channel_names: list[str] = []
        if isinstance(source_channels, list):
            for channel_cfg in source_channels:
                if not isinstance(channel_cfg, dict):
                    continue
                channel_name = str(channel_cfg.get("channel_username") or "").strip()
                if channel_name:
                    channel_names.append(channel_name)
        logger.info(
            f"正在监控频道: {', '.join(channel_names) if channel_names else '无'}"
        )
        return True

    async def initialize(self):
        """启动插件运行时（不阻塞 AstrBot 主服务启动）。"""
        self._web_loop = asyncio.get_running_loop()
        self._start_web_admin_server()
        if not self.scheduler.running:
            self.scheduler.start()

        # 后台完成 Telegram 连接与授权：离线/无代理时由 _bootstrap_after_connect
        # 按节流持续重试，连接成功后再激活抓取/发送任务，避免同步等待阻塞 AstrBot 主 WebUI。
        if self.client_wrapper.client:
            self._startup_connect_task = asyncio.create_task(
                self._bootstrap_after_connect()
            )
        else:
            logger.warning(
                "Telegram 客户端未初始化，抓取/发送任务未启动。请配置 api_id/api_hash。"
            )

    async def _bootstrap_after_connect(self) -> None:
        """后台连接 → 授权检查 → 激活调度器。

        每次连接尝试有超时上限（STARTUP_CONNECT_TIMEOUT_SECONDS），失败按
        STARTUP_CONNECT_RETRY_SECONDS 节流重试；代理恢复后自动完成启动，
        无需重启 AstrBot 或手动触发。
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                await asyncio.wait_for(
                    self.client_wrapper.start(),
                    timeout=self.STARTUP_CONNECT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"[Main] 连接 Telegram 超时（第 {attempt} 次），"
                    f"{self.STARTUP_CONNECT_RETRY_SECONDS}s 后重试..."
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    f"[Main] 连接 Telegram 失败（第 {attempt} 次）: {e!r}，"
                    f"{self.STARTUP_CONNECT_RETRY_SECONDS}s 后重试..."
                )
            else:
                if self.client_wrapper.is_authorized():
                    logger.info("Telegram 客户端授权状态: 已授权")
                    await self.activate_runtime_after_authorized()
                    return
                if self.client_wrapper.is_connected():
                    logger.error(
                        "Telegram 客户端未授权，定时任务未启动。"
                        "请检查 session 文件或 api_id/api_hash。"
                    )
                    return
                logger.warning(
                    f"[Main] Telegram 客户端连接未就绪（第 {attempt} 次），"
                    f"{self.STARTUP_CONNECT_RETRY_SECONDS}s 后重试..."
                )
            await asyncio.sleep(self.STARTUP_CONNECT_RETRY_SECONDS)

    async def terminate(self):
        """关闭插件时清理资源。"""
        logger.debug("[Main] 正在停止插件...")

        if self.web_admin_server:
            self.web_admin_server.stop()
            self.web_admin_server = None

        # 取消后台启动连接任务。
        if self._startup_connect_task and not self._startup_connect_task.done():
            self._startup_connect_task.cancel()
            try:
                await self._startup_connect_task
            except asyncio.CancelledError:
                pass

        # 取消延迟运行时引导任务。
        if self._runtime_bootstrap_task and not self._runtime_bootstrap_task.done():
            self._runtime_bootstrap_task.cancel()
            try:
                await self._runtime_bootstrap_task
            except asyncio.CancelledError:
                pass

        if self._cache_warm_task and not self._cache_warm_task.done():
            self._cache_warm_task.cancel()
            try:
                await self._cache_warm_task
            except asyncio.CancelledError:
                pass

        # 0. 停止转发逻辑。
        if hasattr(self, "forwarder"):
            self.forwarder.stop()

        # 1. 停止调度器。
        if self.scheduler.running:
            logger.debug("[Main] 正在关闭调度器...")
            self.scheduler.pause()
            self.scheduler.shutdown(wait=False)
            logger.debug("[Main] 调度器已关闭。")
        if hasattr(self, "forwarder"):
            try:
                await self.forwarder.shutdown(timeout=10.0)
            except Exception as e:
                logger.warning(f"[Main] 等待 Forwarder 关闭时遇到异常: {e}")

        # 2. 客户端断开策略。
        if self.client_wrapper and self.client_wrapper.client:
            session_path = str(self.plugin_data_dir / "user_session")
            logger.debug(f"[Main] 正在安全断开客户端连接: {session_path}")
            try:
                # 等待足够时间，让基于 SQLite 的 Telethon session 完成刷盘。
                await self.client_wrapper.disconnect(timeout=5.0)
                logger.debug("[Main] 客户端已安全断开连接。")
            except asyncio.TimeoutError:
                logger.warning("[Main] 安全断开客户端连接超时，强制清理缓存。")
            except Exception as e:
                logger.debug(f"[Main] 断开连接时遇到异常 (通常不影响下次启动): {e}")
            finally:
                # 始终清理缓存，确保下次插件加载时重建客户端。
                from .core.client import TelegramClientWrapper

                await TelegramClientWrapper.disconnect_and_clear_cache(session_path)

        logger.info("Telegram Forwarder 已停止")


# ================= 命令 =================


@filter.command_group("tg")
@filter.permission_type(filter.PermissionType.ADMIN)
def tg(self):
    """管理 Telegram Forwarder 插件。"""
    pass


@tg.command("add")
async def add_channel(self, event: AstrMessageEvent, channel: str):
    """添加监控频道。"""
    async for result in self.command_handler.add_channel(event, channel):
        yield result


@tg.command("rm")
async def remove_channel(self, event: AstrMessageEvent, channel: str):
    """移除监控频道。"""
    async for result in self.command_handler.remove_channel(event, channel):
        yield result


@tg.command("ls")
async def list_channels(self, event: AstrMessageEvent):
    """列出监控频道。"""
    async for result in self.command_handler.list_channels(event):
        yield result


@tg.command("check")
async def force_check(self, event: AstrMessageEvent):
    """立即触发一次抓取和发送周期。"""
    async for result in self.command_handler.force_check(event):
        yield result


@tg.command("status")
async def status(self, event: AstrMessageEvent):
    """查看插件运行状态。"""
    async for result in self.command_handler.show_status(event):
        yield result


@tg.command("pause")
async def pause(self, event: AstrMessageEvent):
    """暂停抓取和发送任务。"""
    async for result in self.command_handler.pause(event):
        yield result


@tg.command("resume")
async def resume(self, event: AstrMessageEvent):
    """恢复抓取和发送任务。"""
    async for result in self.command_handler.resume(event):
        yield result


@tg.command("queue")
async def queue(self, event: AstrMessageEvent):
    """查看待发送队列。"""
    async for result in self.command_handler.show_queue(event):
        yield result


@tg.command("clearqueue")
async def clearqueue(self, event: AstrMessageEvent, target: str | None = None):
    """清空待发送队列。"""
    async for result in self.command_handler.clear_queue(event, target):
        yield result


@tg.command("get")
async def get(self, event: AstrMessageEvent, target: str = ""):
    """查看频道配置。"""
    async for result in self.command_handler.get_config(event, target):
        yield result


@tg.command("set")
async def set_config(self, event: AstrMessageEvent, args: str = ""):
    """更新频道配置。"""
    full_text = event.message_str.strip()
    prefix_variants = ["/tg set", "tg set"]
    cmd_text = full_text
    for p in prefix_variants:
        if full_text.lower().startswith(p):
            cmd_text = full_text[len(p) :].strip()
            break

    parts = cmd_text
    async for result in self.command_handler.set_config(event, parts):
        yield result


@tg.command("login")
async def login(self, event: AstrMessageEvent, args: str = ""):
    """通过 bot 执行 Telegram 登录流程。"""
    full_text = event.message_str.strip()
    prefix_variants = ["/tg login", "tg login"]
    cmd_text = full_text
    for p in prefix_variants:
        if full_text.lower().startswith(p):
            cmd_text = full_text[len(p) :].strip()
            break

    async for result in self.command_handler.handle_login(event, cmd_text):
        yield result


@tg.command("debug")
async def debug(self, event: AstrMessageEvent, action: str | None = None):
    """管理 QQ 发送诊断日志。"""
    async for result in self.command_handler.debug(event, action):
        yield result


@tg.command("resetcircuit")
async def reset_circuit(self, event: AstrMessageEvent, target: str | None = None):
    """重置 QQ 目标熔断状态。"""
    async for result in self.command_handler.reset_circuit(event, target):
        yield result


@tg.command("retry")
async def retry_pending(
    self, event: AstrMessageEvent, args: str | None = None
):
    """重置待发送消息的重试退避。"""
    full_text = event.message_str.strip()
    cmd_text = (args or "").strip()
    for prefix in ("/tg retry", "tg retry"):
        if full_text.lower().startswith(prefix):
            cmd_text = full_text[len(prefix) :].strip()
            break
    async for result in self.command_handler.retry_pending(event, cmd_text):
        yield result


@tg.command("dryrun")
async def dry_run(self, event: AstrMessageEvent, args: str | None = None):
    """只读试跑频道过滤与合并规则。"""
    full_text = event.message_str.strip()
    cmd_text = (args or "").strip()
    for prefix in ("/tg dryrun", "tg dryrun"):
        if full_text.lower().startswith(prefix):
            cmd_text = full_text[len(prefix) :].strip()
            break
    async for result in self.command_handler.dry_run(event, cmd_text):
        yield result


@tg.command("help")
async def show_help(self, event: AstrMessageEvent):
    """显示插件命令帮助。"""
    async for result in self.command_handler.show_help(event):
        yield result
