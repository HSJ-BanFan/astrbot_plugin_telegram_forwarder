import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.send_report import (
    CaptureReason,
    CheckUpdatesReport,
    SendReport,
    SendTerminalReason,
)


class FakeConfig(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.save_config = MagicMock()


class DummyStringSession:
    def __init__(self, *args, **kwargs):
        self.auth_key = None

    @staticmethod
    def save(session):
        return ""


class DummyTelegramClientWrapper:
    @staticmethod
    def clear_cache(session_path):
        return None

    @staticmethod
    def _ensure_compatible_session_schema(session_path):
        return None

    @staticmethod
    async def disconnect_and_clear_cache(session_path):
        return None


class FakePlatformMeta:
    def __init__(self, platform_id="aiocqhttp", name="aiocqhttp"):
        self.id = platform_id
        self.name = name


class FakeQQClient:
    def __init__(self, groups):
        self.groups = groups
        self.calls = 0

    async def call_action(self, action):
        self.calls += 1
        assert action == "get_group_list"
        return {"data": self.groups}


class FakeQQPlatform:
    def __init__(self, client, platform_id="aiocqhttp"):
        self.client = client
        self._meta = FakePlatformMeta(platform_id, "aiocqhttp")

    def meta(self):
        return self._meta

    def get_client(self):
        return self.client


class FakeTGClient:
    def __init__(self, dialogs=None, *, connected=True, authorized=True):
        self.dialogs = dialogs or []
        self.connected = connected
        self.authorized = authorized
        self.calls = 0

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return self.authorized

    def iter_dialogs(self):
        self.calls += 1

        async def iterate():
            for dialog in self.dialogs:
                yield dialog

        return iterate()


def fake_dialog(
    *,
    title,
    entity_id,
    username="",
    is_channel=True,
    is_user=False,
    megagroup=False,
    broadcast=True,
    participants_count=None,
):
    entity = SimpleNamespace(
        id=entity_id,
        username=username,
        title=title,
        megagroup=megagroup,
        broadcast=broadcast,
        participants_count=participants_count,
    )
    return SimpleNamespace(
        title=title,
        entity=entity,
        is_channel=is_channel,
        is_user=is_user,
    )


def _package(name: str, path: Path | None = None) -> ModuleType:
    module = ModuleType(name)
    module.__path__ = [] if path is None else [str(path)]
    return module


def load_web_admin_module() -> ModuleType:
    root = Path(__file__).resolve().parents[1]
    module_path = root / "core" / "web_admin.py"
    module_name = "astrbot_plugin_telegram_forwarder.core.web_admin"

    stubbed_modules = {
        "telethon": MagicMock(),
        "telethon.errors": SimpleNamespace(
            FloodWaitError=Exception,
            PhoneCodeExpiredError=Exception,
            PhoneCodeInvalidError=Exception,
            SessionPasswordNeededError=Exception,
        ),
        "telethon.sessions": SimpleNamespace(StringSession=DummyStringSession),
        "astrbot": MagicMock(),
        "astrbot.api": SimpleNamespace(logger=MagicMock()),
        "astrbot_plugin_telegram_forwarder": _package(
            "astrbot_plugin_telegram_forwarder", root
        ),
        "astrbot_plugin_telegram_forwarder.core": _package(
            "astrbot_plugin_telegram_forwarder.core", root / "core"
        ),
        "astrbot_plugin_telegram_forwarder.core.client": SimpleNamespace(
            TelegramClientWrapper=DummyTelegramClientWrapper
        ),
    }

    with patch.dict(sys.modules, stubbed_modules):
        sys.modules.pop(module_name, None)
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = "astrbot_plugin_telegram_forwarder.core"
        assert spec.loader is not None
        spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def web_admin_module():
    return load_web_admin_module()


@pytest.fixture
def web_admin(web_admin_module):
    loop = asyncio.new_event_loop()
    plugin = SimpleNamespace(
        config=FakeConfig(
            {
                "web_config": {
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": 8180,
                    "token": "secret-token",
                }
            }
        ),
        client_wrapper=SimpleNamespace(is_authorized=MagicMock(return_value=False)),
        command_handler=SimpleNamespace(_paused=False),
        activate_runtime_after_authorized=AsyncMock(),
    )
    server = web_admin_module.WebAdminServer(plugin, loop)
    server._run_on_loop = lambda coro, timeout=45.0: loop.run_until_complete(coro)
    try:
        yield SimpleNamespace(
            server=server,
            plugin=plugin,
            module=web_admin_module,
            loop=loop,
        )
    finally:
        loop.close()


def test_web_request_log_entry_suppresses_successful_static_assets(web_admin_module):
    assert web_admin_module._web_request_log_entry("GET", "/assets/app.js", 200) is None


def test_web_request_log_entry_describes_runtime_actions(web_admin_module):
    level, message = web_admin_module._web_request_log_entry(
        "POST",
        "/api/runtime/resume",
        "200",
    )

    assert level == "info"
    assert "恢复抓取与发送" in message
    assert "成功 200" in message
    assert "POST /api/runtime/resume" in message


def test_web_request_log_entry_keeps_failed_static_assets(web_admin_module):
    level, message = web_admin_module._web_request_log_entry(
        "GET",
        "/assets/missing.css?v=1",
        404,
    )

    assert level == "warning"
    assert "加载静态资源 missing.css" in message
    assert "失败 404" in message
    assert "GET /assets/missing.css" in message


def test_web_request_handler_uses_readable_logger(web_admin):
    handler = object.__new__(web_admin.server._request_handler_cls)
    handler.command = "POST"
    handler.path = "/api/runtime/resume"
    web_admin.module.logger.reset_mock()

    handler.log_request(200, "-")

    web_admin.module.logger.info.assert_called_once()
    assert "恢复抓取与发送" in web_admin.module.logger.info.call_args.args[0]


def test_auth_check_accepts_header_and_body_tokens(web_admin):
    client = web_admin.server.app.test_client()

    x_token = client.post(
        "/api/auth/check",
        headers={"X-Admin-Token": "secret-token"},
    )
    assert x_token.status_code == 200
    assert x_token.get_json()["data"]["authorized"] is True

    bearer = client.post(
        "/api/auth/check",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert bearer.status_code == 200
    assert bearer.get_json()["data"]["authorized"] is True

    body = client.post("/api/auth/check", json={"token": "secret-token"})
    assert body.status_code == 200
    assert body.get_json()["data"]["authorized"] is True


def test_query_token_is_not_accepted(web_admin):
    client = web_admin.server.app.test_client()

    auth_check = client.post("/api/auth/check?token=secret-token")
    assert auth_check.status_code == 200
    assert auth_check.get_json()["data"]["authorized"] is False

    protected = client.get("/api/status?token=secret-token")
    assert protected.status_code == 401


def test_status_uses_cached_telegram_state_without_rpc(web_admin):
    client = SimpleNamespace(
        is_user_authorized=AsyncMock(),
        get_me=AsyncMock(),
    )
    wrapper = SimpleNamespace(
        client=client,
        is_connected=MagicMock(return_value=True),
        is_authorized=MagicMock(return_value=True),
    )
    web_admin.plugin.client_wrapper = wrapper
    web_admin.plugin.forwarder = SimpleNamespace(
        storage=SimpleNamespace(get_all_pending=MagicMock(return_value=[])),
        stats={},
        _send_dispatch_lock=asyncio.Lock(),
        _global_send_lock=asyncio.Lock(),
        _channel_locks={},
    )
    web_admin.plugin.scheduler = SimpleNamespace(
        running=True,
        get_jobs=MagicMock(return_value=[]),
    )
    web_admin.server._telegram_me_cache = {
        "id": 12345,
        "username": "demo_user",
        "first_name": "Demo",
        "last_name": None,
        "phone": "8613800000000",
    }

    result = asyncio.run(web_admin.server.get_status())

    assert result["telegram"]["connected"] is True
    assert result["telegram"]["authorized"] is True
    assert result["telegram"]["me"]["id"] == 12345
    assert result["telegram"]["me"]["username"] == "demo_user"
    assert result["telegram"]["me"].get("cached") is not True
    assert "stats" in result
    assert isinstance(result["stats"], dict)
    client.is_user_authorized.assert_not_awaited()
    client.get_me.assert_not_awaited()


def test_status_with_empty_profile_cache_does_not_trigger_rpc(web_admin):
    client = SimpleNamespace(
        is_user_authorized=AsyncMock(),
        get_me=AsyncMock(),
    )
    wrapper = SimpleNamespace(
        client=client,
        is_connected=MagicMock(return_value=True),
        is_authorized=MagicMock(return_value=True),
    )
    web_admin.plugin.client_wrapper = wrapper
    web_admin.plugin.forwarder = SimpleNamespace(
        storage=SimpleNamespace(get_all_pending=MagicMock(return_value=[])),
        stats={},
        _send_dispatch_lock=asyncio.Lock(),
        _global_send_lock=asyncio.Lock(),
        _channel_locks={},
    )
    web_admin.plugin.scheduler = SimpleNamespace(
        running=True,
        get_jobs=MagicMock(return_value=[]),
    )
    web_admin.server._telegram_me_cache = None

    result = asyncio.run(web_admin.server.get_status())

    assert result["telegram"]["authorized"] is True
    assert result["telegram"]["me"] is None
    client.is_user_authorized.assert_not_awaited()
    client.get_me.assert_not_awaited()


def test_refresh_telegram_me_updates_status_cache(web_admin):
    me = SimpleNamespace(
        id=99,
        username="nick",
        first_name="小明",
        last_name="",
        phone="8613111111111",
    )
    client = SimpleNamespace(
        is_connected=MagicMock(return_value=True),
        is_user_authorized=AsyncMock(return_value=True),
        get_me=AsyncMock(return_value=me),
    )
    wrapper = SimpleNamespace(
        client=client,
        is_connected=MagicMock(return_value=True),
        is_authorized=MagicMock(return_value=True),
        _authorized=False,
    )
    web_admin.plugin.client_wrapper = wrapper

    profile = asyncio.run(web_admin.server._refresh_telegram_me())

    assert profile == {
        "id": 99,
        "username": "nick",
        "first_name": "小明",
        "last_name": "",
        "phone": "8613111111111",
    }
    assert web_admin.server._telegram_me_cache == profile
    client.get_me.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_login_status", [False, True])
async def test_auth_key_conflict_clears_cached_authorization_and_profile(
    web_admin, use_login_status
):
    class AuthKeyDuplicatedError(Exception):
        pass

    client = SimpleNamespace(
        is_user_authorized=AsyncMock(return_value=True),
        get_me=AsyncMock(
            side_effect=AuthKeyDuplicatedError(
                "The authorization key (session file) was used under two different "
                "IP addresses simultaneously, and can no longer be used."
            )
        ),
    )
    wrapper = SimpleNamespace(
        client=client,
        _authorized=True,
        is_connected=MagicMock(return_value=True),
    )
    wrapper.is_authorized = lambda: wrapper._authorized and wrapper.is_connected()
    wrapper.mark_unauthorized = lambda: setattr(wrapper, "_authorized", False)
    web_admin.plugin.client_wrapper = wrapper
    web_admin.server._telegram_me_cache = {"id": 123, "username": "stale"}

    if use_login_status:
        result = await web_admin.server.get_login_status()
        assert result["authorized"] is False
    else:
        assert await web_admin.server._refresh_telegram_me() is None

    cached = web_admin.server._cached_login_status()
    assert wrapper._authorized is False
    assert web_admin.server._telegram_me_cache is None
    assert cached["authorized"] is False
    assert cached["session_invalid"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("use_login_status", [False, True])
async def test_empty_telegram_profile_clears_authorization(
    web_admin, use_login_status
):
    client = SimpleNamespace(
        is_user_authorized=AsyncMock(return_value=True),
        get_me=AsyncMock(return_value=None),
    )
    wrapper = SimpleNamespace(
        client=client,
        _authorized=True,
        is_connected=MagicMock(return_value=True),
    )
    wrapper.is_authorized = lambda: wrapper._authorized and wrapper.is_connected()
    wrapper.mark_unauthorized = lambda: setattr(wrapper, "_authorized", False)
    web_admin.plugin.client_wrapper = wrapper
    web_admin.server._telegram_me_cache = {"id": 123, "username": "stale"}

    if use_login_status:
        result = await web_admin.server.get_login_status()
        assert result["authorized"] is False
    else:
        assert await web_admin.server._refresh_telegram_me() is None

    assert wrapper._authorized is False
    assert web_admin.server._telegram_me_cache is None


def test_normalize_merge_rules_keeps_valid_rules(web_admin):
    rule = {
        "__template_key": "custom",
        "name": " Rule ",
        "channel": "@channel-a",
        "rule_class": "KeywordNextNMerge",
        "params": {"next_count": 2},
    }

    assert web_admin.server._normalize_merge_rules([rule]) == [
        {
            "__template_key": "custom",
            "name": "Rule",
            "channel": "channel-a",
            "rule_class": "KeywordNextNMerge",
            "params": {"next_count": 2},
        }
    ]


def retired_channel_rule():
    return {
        "__template_key": "default",
        "name": "Legacy channel rule",
        "channel": "private-example",
        "rule_class": "SomeACGPreviewPlusOriginal",
        "params": {"time_window_seconds": 10},
    }


def test_get_config_hides_retired_rule_without_mutating_stored_rules(web_admin):
    generic = {
        "channel": "example",
        "rule_class": "KeywordNextNMerge",
        "params": {"next_count": 2},
    }
    unknown = {
        "channel": "example",
        "rule_class": "CustomMerge",
        "params": {"custom": "retain"},
    }
    retired = retired_channel_rule()
    web_admin.plugin.config["merge_rules"] = [retired, generic, unknown]

    response = web_admin.server.app.test_client().get(
        "/api/config", headers={"X-Admin-Token": "secret-token"}
    )

    assert response.status_code == 200
    assert response.get_json()["data"]["config"]["merge_rules"] == [generic, unknown]
    assert web_admin.plugin.config["merge_rules"] == [retired, generic, unknown]
    web_admin.plugin.config.save_config.assert_not_called()


def test_save_config_omits_retired_rule_and_preserves_generic_rule(web_admin):
    generic = {
        "__template_key": "default",
        "name": "User rule",
        "channel": "example",
        "rule_class": "KeywordNextNMerge",
        "params": {
            "trigger_keywords": ["start"],
            "next_count": 2,
            "time_window_seconds": 60,
        },
    }
    response = web_admin.server.app.test_client().post(
        "/api/config",
        headers={"X-Admin-Token": "secret-token"},
        json={"merge_rules": [retired_channel_rule(), generic]},
    )

    assert response.status_code == 200
    assert web_admin.plugin.config["merge_rules"] == [generic]
    assert response.get_json()["data"]["config"]["merge_rules"] == [generic]
    web_admin.plugin.config.save_config.assert_called_once()


def test_normalize_merge_rules_defaults_none_params(web_admin):
    assert web_admin.server._normalize_merge_rules([{"params": None}]) == [
        {
            "__template_key": "default",
            "name": "",
            "channel": "",
            "rule_class": "",
            "params": {},
        }
    ]


@pytest.mark.parametrize(
    "value",
    [
        {"not": "a list"},
        ["bad-rule"],
        [{"params": "bad"}],
        [{"params": ["bad"]}],
    ],
)
def test_normalize_merge_rules_rejects_malformed_values(web_admin, value):
    with pytest.raises(web_admin.module.WebAdminError):
        web_admin.server._normalize_merge_rules(value)


def test_save_config_rejects_malformed_merge_rules(web_admin):
    client = web_admin.server.app.test_client()

    response = client.post(
        "/api/config",
        headers={"X-Admin-Token": "secret-token"},
        json={"merge_rules": ["bad-rule"]},
    )

    assert response.status_code == 400
    web_admin.plugin.config.save_config.assert_not_called()


def test_proxy_config_migrates_legacy_url(web_admin):
    config = web_admin.server.normalize_proxy_config(
        None,
        "socks5://adm%40in:sec%3Aret@proxy.example.com:12311",
    )

    assert config == {
        "protocol": "socks5",
        "host": "proxy.example.com",
        "port": 12311,
        "username": "adm@in",
        "password": "sec:ret",
    }


@pytest.mark.parametrize(
    ("url", "protocol"),
    [
        ("https://proxy.example.com:8443", "http"),
        ("socks5h://proxy.example.com:1080", "socks5"),
        ("socks4a://proxy.example.com:1080", "socks4"),
    ],
)
def test_proxy_config_migrates_legacy_protocol_aliases(web_admin, url, protocol):
    config = web_admin.server.normalize_proxy_config(None, url)

    assert config["protocol"] == protocol


@pytest.mark.parametrize(
    "url",
    [
        "ftp://proxy.example.com:1080",
        "http+unix://proxy.example.com:1080",
        "socks6://proxy.example.com:1080",
    ],
)
def test_proxy_config_rejects_unknown_legacy_protocol(web_admin, url):
    with pytest.raises(web_admin.module.WebAdminError, match="代理协议"):
        web_admin.server.normalize_proxy_config(None, url)


def test_proxy_config_to_url_encodes_credentials(web_admin):
    url = web_admin.server.proxy_config_to_url(
        {
            "protocol": "socks5",
            "host": "proxy.example.com",
            "port": 12311,
            "username": "adm@in",
            "password": "sec:ret",
        }
    )

    assert url == "socks5://adm%40in:sec%3Aret@proxy.example.com:12311"


def test_proxy_config_to_url_brackets_ipv6_host(web_admin):
    url = web_admin.server.proxy_config_to_url(
        {
            "protocol": "socks5",
            "host": "::1",
            "port": 1080,
            "username": "",
            "password": "",
        }
    )

    assert url == "socks5://[::1]:1080"


def test_proxy_config_credentials_preserve_whitespace(web_admin):
    config = web_admin.server.normalize_proxy_config(
        {
            "protocol": "socks5",
            "host": "proxy.example.com",
            "port": 12311,
            "username": " user ",
            "password": " secret ",
        }
    )

    assert config["username"] == " user "
    assert config["password"] == " secret "
    assert (
        web_admin.server.proxy_config_to_url(config)
        == "socks5://%20user%20:%20secret%20@proxy.example.com:12311"
    )


def test_save_config_persists_structured_proxy_and_legacy_url(web_admin):
    web_admin.server._rebuild_client = AsyncMock()
    result = asyncio.run(
        web_admin.server.save_config(
            {
                "config": {
                    "proxy": "socks5://stale:stale@old.example.com:1080",
                    "proxy_config": {
                        "protocol": "socks5",
                        "host": "127.0.0.1",
                        "port": 12311,
                        "username": "admin",
                        "password": "secret",
                    },
                }
            }
        )
    )

    assert web_admin.plugin.config["proxy_config"]["host"] == "127.0.0.1"
    assert web_admin.plugin.config["proxy"] == "socks5://admin:secret@127.0.0.1:12311"
    assert result["config"]["proxy_config"]["port"] == 12311
    web_admin.server._rebuild_client.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_save_config_rejects_malformed_api_hash(web_admin):
    web_admin.server._rebuild_client = AsyncMock()
    with pytest.raises(web_admin.module.WebAdminError, match="32 位十六进制"):
        await web_admin.server.save_config({"config": {"api_hash": "too-short"}})


@pytest.mark.asyncio
async def test_save_config_preserves_valid_api_hash(web_admin):
    api_hash = "0123456789abcdef0123456789abcdef"
    web_admin.server._rebuild_client = AsyncMock()

    await web_admin.server.save_config({"config": {"api_hash": api_hash}})

    assert web_admin.plugin.config["api_hash"] == api_hash
    web_admin.server._rebuild_client.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_save_config_rejects_falsey_nonstring_api_hash(web_admin):
    """0 / False 必须被当作非法值拒绝，而不是被 str(value or '') 转成空串清空配置。"""
    web_admin.server._rebuild_client = AsyncMock()
    for bad in (0, False):
        with pytest.raises(web_admin.module.WebAdminError, match="32 位十六进制"):
            await web_admin.server.save_config({"config": {"api_hash": bad}})
    web_admin.server._rebuild_client.assert_not_awaited()


def test_save_config_legacy_proxy_replaces_existing_structured_proxy(web_admin):
    web_admin.plugin.config.update(
        {
            "proxy": "socks5://old.example.com:1080",
            "proxy_config": {
                "protocol": "socks5",
                "host": "old.example.com",
                "port": 1080,
                "username": "",
                "password": "",
            },
        }
    )
    web_admin.server._rebuild_client = AsyncMock()

    asyncio.run(
        web_admin.server.save_config(
            {"config": {"proxy": "https://new.example.com:8443"}}
        )
    )

    assert web_admin.plugin.config["proxy_config"] == {
        "protocol": "http",
        "host": "new.example.com",
        "port": 8443,
        "username": "",
        "password": "",
    }
    assert web_admin.plugin.config["proxy"] == "http://new.example.com:8443"
    web_admin.server._rebuild_client.assert_awaited_once_with()


def test_save_config_rejects_unpaired_proxy_credentials(web_admin):
    with pytest.raises(
        web_admin.module.WebAdminError, match="用户名和密码必须同时填写"
    ):
        asyncio.run(
            web_admin.server.save_config(
                {
                    "config": {
                        "proxy_config": {
                            "protocol": "socks5",
                            "host": "127.0.0.1",
                            "port": 12311,
                            "username": "admin",
                            "password": "",
                        }
                    }
                }
            )
        )

    web_admin.plugin.config.save_config.assert_not_called()


def test_get_config_masks_ai_filter_key(web_admin):
    web_admin.plugin.config["forward_config"] = {
        "ai_filter_api_key": "sk-real-secret-key",
        "ai_filter_enabled": True,
    }

    result = asyncio.run(web_admin.server.get_config())

    fwd = result["config"]["forward_config"]
    assert fwd["ai_filter_api_key"] == "[REDACTED]"
    assert fwd["ai_filter_enabled"] is True


def test_get_config_masks_proxy_password_and_legacy_credentials(web_admin):
    web_admin.plugin.config.update(
        {
            "proxy": "socks5://admin:secret@proxy.example.com:1080",
            "proxy_config": {
                "protocol": "socks5",
                "host": "proxy.example.com",
                "port": 1080,
                "username": "admin",
                "password": "secret",
            },
        }
    )

    result = asyncio.run(web_admin.server.get_config())["config"]

    assert result["proxy_config"]["username"] == "admin"
    assert result["proxy_config"]["password"] == "[REDACTED]"
    assert result["proxy"] == "socks5://proxy.example.com:1080"
    assert "admin:secret" not in str(result)


def test_save_config_proxy_placeholder_preserves_existing_password(web_admin):
    web_admin.plugin.config.update(
        {
            "proxy": "socks5://admin:secret@proxy.example.com:1080",
            "proxy_config": {
                "protocol": "socks5",
                "host": "proxy.example.com",
                "port": 1080,
                "username": "admin",
                "password": "secret",
            },
        }
    )

    result = asyncio.run(
        web_admin.server.save_config(
            {
                "config": {
                    "proxy_config": {
                        "protocol": "socks5",
                        "host": "proxy.example.com",
                        "port": 1080,
                        "username": "admin",
                        "password": "[REDACTED]",
                    }
                }
            }
        )
    )

    assert web_admin.plugin.config["proxy_config"]["password"] == "secret"
    assert web_admin.plugin.config["proxy"] == (
        "socks5://admin:secret@proxy.example.com:1080"
    )
    assert result["config"]["proxy_config"]["password"] == "[REDACTED]"
    assert result["config"]["proxy"] == "socks5://proxy.example.com:1080"


def test_proxy_test_placeholder_uses_existing_password(web_admin):
    web_admin.plugin.config.update(
        {
            "proxy": "socks5://admin:secret@proxy.example.com:1080",
            "proxy_config": {
                "protocol": "socks5",
                "host": "proxy.example.com",
                "port": 1080,
                "username": "admin",
                "password": "secret",
            },
        }
    )
    web_admin.server._probe_proxy_sync = MagicMock(
        return_value={"success": True, "status": "ok", "latency_ms": 1}
    )

    asyncio.run(
        web_admin.server.test_proxy(
            {
                "mode": "connectivity",
                "proxy_config": {
                    "protocol": "socks5",
                    "host": "proxy.example.com",
                    "port": 1080,
                    "username": "admin",
                    "password": "[REDACTED]",
                },
            }
        )
    )

    proxy_config = web_admin.server._probe_proxy_sync.call_args.args[0]
    assert proxy_config["password"] == "secret"


def test_export_config_masks_ai_filter_key(web_admin):
    web_admin.plugin.config["forward_config"] = {
        "ai_filter_api_key": "sk-export-secret",
    }

    result = asyncio.run(web_admin.server.export_config())

    assert result["config"]["forward_config"]["ai_filter_api_key"] == "[REDACTED]"


def test_save_config_placeholder_preserves_ai_filter_key(web_admin):
    web_admin.plugin.config["forward_config"] = {
        "ai_filter_api_key": "sk-old-secret",
        "ai_filter_enabled": False,
    }

    asyncio.run(
        web_admin.server.save_config(
            {
                "config": {
                    "forward_config": {
                        "ai_filter_api_key": "[REDACTED]",
                        "ai_filter_enabled": True,
                    }
                }
            }
        )
    )

    fwd = web_admin.plugin.config["forward_config"]
    assert fwd["ai_filter_api_key"] == "sk-old-secret"
    assert fwd["ai_filter_enabled"] is True


def test_proxy_test_endpoint_requires_auth(web_admin):
    client = web_admin.server.app.test_client()

    response = client.post(
        "/api/proxy/test",
        json={"mode": "connectivity", "proxy_config": {}},
    )

    assert response.status_code == 401


def test_probe_proxy_connectivity_reports_latency(web_admin):
    fake_socket = MagicMock()
    with (
        patch.object(
            web_admin.module.socket, "create_connection", return_value=fake_socket
        ) as create_connection,
        patch.object(
            web_admin.module.time,
            "perf_counter",
            side_effect=[1.0, 1.0, 1.025],
        ),
    ):
        result = web_admin.server._probe_proxy_sync(
            {
                "protocol": "socks5",
                "host": "proxy.example.com",
                "port": 1080,
                "username": "",
                "password": "",
            },
            "connectivity",
            8.0,
        )

    assert result == {"success": True, "status": "ok", "latency_ms": 25}
    create_connection.assert_called_once_with(("proxy.example.com", 1080), timeout=8.0)
    fake_socket.close.assert_called_once_with()


def test_probe_proxy_quality_connects_to_telegram_through_authenticated_proxy(
    web_admin,
):
    proxy_socket = MagicMock()
    tls_socket = MagicMock()
    ssl_context = MagicMock()
    ssl_context.wrap_socket.return_value = tls_socket

    with (
        patch.object(web_admin.module.socks, "socksocket", return_value=proxy_socket),
        patch.object(
            web_admin.module.ssl, "create_default_context", return_value=ssl_context
        ),
        patch.object(
            web_admin.module.time,
            "perf_counter",
            side_effect=[1.0, 1.0, 1.0, 1.042],
        ),
    ):
        result = web_admin.server._probe_proxy_sync(
            {
                "protocol": "socks5",
                "host": "proxy.example.com",
                "port": 1080,
                "username": "admin",
                "password": "secret",
            },
            "quality",
            8.0,
        )

    assert result == {"success": True, "status": "ok", "latency_ms": 42}
    proxy_socket.set_proxy.assert_called_once_with(
        web_admin.module.socks.SOCKS5,
        "proxy.example.com",
        1080,
        rdns=True,
        username="admin",
        password="secret",
    )
    proxy_socket.connect.assert_called_once_with(("api.telegram.org", 443))
    ssl_context.wrap_socket.assert_called_once_with(
        proxy_socket, server_hostname="api.telegram.org"
    )
    tls_socket.close.assert_called_once_with()


def test_probe_http_proxy_quality_sends_connect_with_basic_auth(web_admin):
    proxy_socket = MagicMock()
    proxy_socket.recv.return_value = b"HTTP/1.1 200 Connection established\r\n\r\n"
    tls_socket = MagicMock()
    ssl_context = MagicMock()
    ssl_context.wrap_socket.return_value = tls_socket

    with (
        patch.object(
            web_admin.module.socket, "create_connection", return_value=proxy_socket
        ),
        patch.object(
            web_admin.module.ssl, "create_default_context", return_value=ssl_context
        ),
        patch.object(
            web_admin.module.time,
            "perf_counter",
            # started, create_connection timeout, settimeout before send,
            # loop settimeout, final wrap settimeout, latency
            side_effect=[1.0, 1.0, 1.0, 1.0, 1.0, 1.050],
        ),
    ):
        result = web_admin.server._probe_proxy_sync(
            {
                "protocol": "http",
                "host": "proxy.example.com",
                "port": 8080,
                "username": "admin",
                "password": "secret",
            },
            "quality",
            8.0,
        )

    assert result == {"success": True, "status": "ok", "latency_ms": 50}
    request = proxy_socket.sendall.call_args.args[0]
    assert b"CONNECT api.telegram.org:443 HTTP/1.1" in request
    assert b"Proxy-Authorization: Basic YWRtaW46c2VjcmV0" in request
    assert b"Basic ***" not in request
    ssl_context.wrap_socket.assert_called_once_with(
        proxy_socket, server_hostname="api.telegram.org"
    )
    tls_socket.close.assert_called_once_with()


def test_probe_proxy_timeout_returns_timeout_status(web_admin):
    with patch.object(
        web_admin.module.socket,
        "create_connection",
        side_effect=TimeoutError("timed out"),
    ):
        result = web_admin.server._probe_proxy_sync(
            {
                "protocol": "http",
                "host": "proxy.example.com",
                "port": 8080,
                "username": "",
                "password": "",
            },
            "connectivity",
            8.0,
        )

    assert result == {
        "success": False,
        "status": "timeout",
        "latency_ms": None,
        "message": "连接超时，请检查代理地址、端口和防火墙。",
    }


def test_probe_proxy_connection_refused_returns_docker_loopback_hint(web_admin):
    with patch.object(
        web_admin.module.socket,
        "create_connection",
        side_effect=ConnectionRefusedError("connection refused"),
    ):
        result = web_admin.server._probe_proxy_sync(
            {
                "protocol": "socks5",
                "host": "127.0.0.1",
                "port": 7897,
                "username": "",
                "password": "",
            },
            "connectivity",
            8.0,
        )

    assert result["success"] is False
    assert result["status"] == "connection_refused"
    assert result["latency_ms"] is None
    assert "host.docker.internal" in result["message"]


def test_probe_proxy_uses_single_timeout_budget(web_admin):
    proxy_socket = MagicMock()
    proxy_socket.recv.return_value = b"HTTP/1.1 200 Connection established\r\n\r\n"
    with (
        patch.object(
            web_admin.module.socket, "create_connection", return_value=proxy_socket
        ),
        patch.object(
            web_admin.module.time,
            "perf_counter",
            side_effect=[1.0, 1.0, 8.5, 9.1],
        ),
    ):
        result = web_admin.server._probe_proxy_sync(
            {
                "protocol": "http",
                "host": "proxy.example.com",
                "port": 8080,
                "username": "",
                "password": "",
            },
            "quality",
            8.0,
        )

    assert result == {
        "success": False,
        "status": "timeout",
        "latency_ms": None,
        "message": "连接超时，请检查代理地址、端口和防火墙。",
    }


def test_proxy_test_rejects_invalid_mode(web_admin):
    with pytest.raises(web_admin.module.WebAdminError, match="测试类型无效"):
        asyncio.run(
            web_admin.server.test_proxy(
                {
                    "mode": "unknown",
                    "proxy_config": {
                        "protocol": "socks5",
                        "host": "proxy.example.com",
                        "port": 1080,
                    },
                }
            )
        )


def test_qq_groups_requires_auth(web_admin):
    client = web_admin.server.app.test_client()

    response = client.get("/api/qq/groups")

    assert response.status_code == 401


def test_qq_groups_returns_live_groups(web_admin):
    qq_client = FakeQQClient(
        [
            {
                "group_id": 12345,
                "group_name": "Main Group",
                "member_count": 12,
                "max_member_count": 500,
            }
        ]
    )
    web_admin.plugin.context = SimpleNamespace(
        platform_manager=SimpleNamespace(
            platform_insts=[FakeQQPlatform(qq_client, "qq-platform")]
        )
    )
    client = web_admin.server.app.test_client()

    response = client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert response.status_code == 200
    assert payload["available"] is True
    assert payload["groups"] == [
        {
            "group_id": "12345",
            "group_name": "Main Group",
            "avatar": "https://p.qlogo.cn/gh/12345/12345/640",
            "member_count": 12,
            "max_member_count": 500,
            "source": "live",
            "platform_id": "qq-platform",
            "session": "qq-platform:GroupMessage:12345",
        }
    ]


def test_qq_group_api_failure_uses_failure_cooldown(web_admin):
    failing_client = SimpleNamespace(
        call_action=AsyncMock(side_effect=RuntimeError("QQ API unavailable"))
    )
    web_admin.plugin.context = SimpleNamespace(
        platform_manager=SimpleNamespace(
            platform_insts=[FakeQQPlatform(failing_client, "qq-platform")]
        )
    )
    client = web_admin.server.app.test_client()

    first = client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    second = client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    payload = first.get_json()["data"]

    assert first.status_code == 200
    assert second.status_code == 200
    assert payload["available"] is False
    assert payload["message"] == "QQ group list request failed."
    assert failing_client.call_action.await_count == 1


def test_qq_groups_prefers_aiocqhttp_adapter_when_available(web_admin, monkeypatch):
    class PreferredQQPlatform(FakeQQPlatform):
        pass

    monkeypatch.setitem(
        web_admin.server.qq_group_cache._iter_qq_platforms.__globals__,
        "AiocqhttpAdapter",
        PreferredQQPlatform,
    )
    duck_client = FakeQQClient([{"group_id": 12345, "group_name": "Duck Typed Group"}])
    preferred_client = FakeQQClient(
        [{"group_id": 12345, "group_name": "Adapter Group"}]
    )
    web_admin.plugin.context = SimpleNamespace(
        platform_manager=SimpleNamespace(
            platform_insts=[
                FakeQQPlatform(duck_client, "duck-platform"),
                PreferredQQPlatform(preferred_client, "adapter-platform"),
            ]
        )
    )
    client = web_admin.server.app.test_client()

    response = client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert response.status_code == 200
    assert payload["groups"][0]["group_name"] == "Adapter Group"
    assert payload["groups"][0]["platform_id"] == "adapter-platform"


def test_qq_groups_refresh_forces_client_call(web_admin):
    qq_client = FakeQQClient([{"group_id": 12345, "group_name": "Main Group"}])
    web_admin.plugin.context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[FakeQQPlatform(qq_client)])
    )
    client = web_admin.server.app.test_client()

    client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    client.post("/api/qq/groups/refresh", headers={"X-Admin-Token": "secret-token"})

    assert qq_client.calls == 2


def test_qq_groups_keeps_configured_numeric_fallback(web_admin):
    web_admin.plugin.config["target_qq_session"] = ["12345", "bad"]
    web_admin.plugin.config["source_channels"] = [
        {"channel_username": "src", "target_qq_sessions": ["p:GroupMessage:67890"]}
    ]
    client = web_admin.server.app.test_client()

    response = client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert payload["available"] is False
    assert [group["group_id"] for group in payload["groups"]] == ["12345", "67890"]
    assert {group["source"] for group in payload["groups"]} == {"configured"}


def test_qq_groups_keeps_official_openid_session_and_marks_manual_mode(web_admin):
    target = (
        "default_1906433733:"
        "GroupMessage:35D268C5BC2B9A04321625F380F13643"
    )
    official_platform = SimpleNamespace(
        meta=lambda: FakePlatformMeta("default_1906433733", "qq_official"),
        get_client=lambda: None,
    )
    web_admin.plugin.config["target_qq_session"] = [target]
    web_admin.plugin.context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[official_platform])
    )
    client = web_admin.server.app.test_client()

    response = client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert response.status_code == 200
    assert payload["manual_required"] is True
    assert "手写完整" in payload["message"]
    assert payload["groups"][0]["session"] == target
    assert (
        payload["groups"][0]["group_id"]
        == "35D268C5BC2B9A04321625F380F13643"
    )


def test_qq_groups_handles_missing_platform(web_admin):
    web_admin.plugin.context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[])
    )
    client = web_admin.server.app.test_client()

    response = client.get("/api/qq/groups", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert response.status_code == 200
    assert payload["available"] is False
    assert payload["groups"] == []


def test_tg_channels_requires_auth(web_admin):
    client = web_admin.server.app.test_client()

    response = client.get("/api/tg/channels")

    assert response.status_code == 401


def test_tg_channels_returns_dialog_channels(web_admin):
    tg_client = FakeTGClient(
        [
            fake_dialog(
                title="Public Channel",
                entity_id=111,
                username="public_channel",
                participants_count=42,
            ),
            fake_dialog(
                title="Private Supergroup",
                entity_id=222,
                username="",
                megagroup=True,
                broadcast=False,
            ),
            fake_dialog(
                title="User Chat",
                entity_id=333,
                is_channel=False,
                is_user=True,
                broadcast=False,
            ),
        ]
    )
    web_admin.plugin.client_wrapper.client = tg_client
    web_admin.plugin.client_wrapper.is_authorized = MagicMock(return_value=True)
    client = web_admin.server.app.test_client()

    response = client.get("/api/tg/channels", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert response.status_code == 200
    assert payload["available"] is True
    assert payload["channels"] == [
        {
            "id": "222",
            "title": "Private Supergroup",
            "username": "",
            "channel_ref": "-100222",
            "kind": "supergroup",
            "source": "live",
            "member_count": None,
        },
        {
            "id": "111",
            "title": "Public Channel",
            "username": "public_channel",
            "channel_ref": "public_channel",
            "kind": "channel",
            "source": "live",
            "member_count": 42,
        },
    ]


def test_tg_channels_refresh_forces_dialog_reload(web_admin):
    tg_client = FakeTGClient([fake_dialog(title="Channel", entity_id=111)])
    web_admin.plugin.client_wrapper.client = tg_client
    web_admin.plugin.client_wrapper.is_authorized = MagicMock(return_value=True)
    client = web_admin.server.app.test_client()

    client.get("/api/tg/channels", headers={"X-Admin-Token": "secret-token"})
    client.post("/api/tg/channels/refresh", headers={"X-Admin-Token": "secret-token"})

    assert tg_client.calls == 2


def test_tg_channels_handles_unauthorized_client(web_admin):
    tg_client = FakeTGClient([fake_dialog(title="Channel", entity_id=111)])
    tg_client.authorized = False
    web_admin.plugin.client_wrapper.client = tg_client
    web_admin.plugin.client_wrapper.is_authorized = MagicMock(return_value=False)
    client = web_admin.server.app.test_client()

    response = client.get("/api/tg/channels", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert response.status_code == 200
    assert payload["available"] is False
    assert payload["channels"] == []


def test_tg_channels_keeps_configured_fallback(web_admin):
    web_admin.plugin.config["source_channels"] = [
        {"channel_username": "@configured_channel"},
        {"channel_username": "-100987654"},
    ]
    client = web_admin.server.app.test_client()

    response = client.get("/api/tg/channels", headers={"X-Admin-Token": "secret-token"})
    payload = response.get_json()["data"]

    assert payload["available"] is False
    assert [channel["channel_ref"] for channel in payload["channels"]] == [
        "-100987654",
        "configured_channel",
    ]
    assert {channel["source"] for channel in payload["channels"]} == {"configured"}


def test_save_config_preserves_manual_qq_sessions(web_admin):
    client = web_admin.server.app.test_client()

    response = client.post(
        "/api/config",
        headers={"X-Admin-Token": "secret-token"},
        json={
            "target_qq_session": [
                "12345",
                "platform:GroupMessage:67890",
                "platform:FriendMessage:42",
            ]
        },
    )

    assert response.status_code == 200
    assert web_admin.plugin.config["target_qq_session"] == [
        "12345",
        "platform:GroupMessage:67890",
        "platform:FriendMessage:42",
    ]


def test_save_config_preserves_manual_tg_channel_refs(web_admin):
    client = web_admin.server.app.test_client()

    response = client.post(
        "/api/config",
        headers={"X-Admin-Token": "secret-token"},
        json={
            "source_channels": [
                {"channel_username": "https://t.me/manual_channel"},
                {"channel_username": "-100987654321"},
            ]
        },
    )

    assert response.status_code == 200
    assert [
        item["channel_username"] for item in web_admin.plugin.config["source_channels"]
    ] == ["https://t.me/manual_channel", "-100987654321"]


def test_channel_empty_targets_means_inherit_default(web_admin):
    result = web_admin.server._normalize_source_channels(
        [{"channel_username": "src", "target_qq_sessions": ""}]
    )

    assert result[0]["target_qq_sessions"] == []


@pytest.mark.asyncio
async def test_runtime_check_forces_fetch_then_sends(web_admin):
    calls = []

    async def check_updates(*, force=False):
        calls.append(("check", force))

    async def send_pending_messages(*, force_immediate=False):
        calls.append(("send", force_immediate))

    captured = []
    web_admin.plugin.forwarder = SimpleNamespace(
        _stopping=True,
        check_updates=AsyncMock(side_effect=check_updates),
        send_pending_messages=AsyncMock(side_effect=send_pending_messages),
    )
    original_track = web_admin.server._track_runtime_task

    def capture_task(coro, operation=None):
        captured.append((coro, operation))

    web_admin.server._track_runtime_task = capture_task

    result = await web_admin.server.runtime_check()
    await captured[0][0]
    web_admin.server._finish_runtime_operation(
        captured[0][1],
        "success",
        "执行完成。",
    )

    web_admin.server._track_runtime_task = original_track
    assert result["message"] == "已开始后台执行：强制抓取后发送。"
    assert result["operation"]["status"] == "running"
    assert web_admin.plugin.forwarder._stopping is False
    web_admin.plugin.forwarder.check_updates.assert_awaited_once_with(force=True)
    web_admin.plugin.forwarder.send_pending_messages.assert_awaited_once_with(
        force_immediate=True
    )
    assert calls == [("check", True), ("send", True)]
    assert web_admin.server._runtime_operation_snapshots()[0]["status"] == "success"


@pytest.mark.asyncio
async def test_runtime_check_reports_expired_queue_without_send_attempts(web_admin):
    pending = []
    expired = frozenset(("expired_channel", message_id) for message_id in range(5))

    async def check_updates(*, force=False):
        return CheckUpdatesReport(
            reason=CaptureReason.COMPLETED,
            added_count=5,
        )

    async def send_pending_messages(*, force_immediate=False):
        pending.clear()
        return SendReport(
            reason=SendTerminalReason.NO_ELIGIBLE_RECORDS,
            queue_size_at_start=5,
            remaining_count=0,
            expired=expired,
        )

    web_admin.plugin.forwarder = SimpleNamespace(
        _stopping=False,
        storage=SimpleNamespace(get_all_pending=lambda: pending),
        stats={"forward_attempts": 10, "forward_success": 8, "forward_failed": 2},
        check_updates=check_updates,
        send_pending_messages=send_pending_messages,
    )
    web_admin.plugin.scheduler = None
    web_admin.plugin.client_wrapper.is_connected = lambda: False

    await web_admin.server.runtime_check()
    await asyncio.gather(*web_admin.server._runtime_tasks)
    status = await web_admin.server.get_status()
    operation = status["runtime"]["operations"][0]
    message = operation["message"]

    assert status["queue"]["total"] == 0
    assert "抓取新增 5 条" in message
    assert "尝试发送 0 条" in message
    assert "过期清理 5 条，未进入发送" in message
    assert "过滤移除 0 条" in message
    assert "失败保留 0 条" in message
    assert "延后保留 0 条" in message
    assert "剩余 0 条" in message
    assert "retention_period" in message
    assert "本轮待发送队列已处理完" not in message
    assert operation["result"]["expired_count"] == 5
    assert operation["result"]["attempted_count"] == 0


@pytest.mark.asyncio
async def test_runtime_check_ignores_concurrent_global_stats_mutation(web_admin):
    stats = {"forward_attempts": 10, "forward_success": 8, "forward_failed": 2}

    async def check_updates(*, force=False):
        return CheckUpdatesReport(added_count=1)

    async def send_pending_messages(*, force_immediate=False):
        stats.update(
            forward_attempts=999,
            forward_success=888,
            forward_failed=777,
        )
        return SendReport(
            reason=SendTerminalReason.COMPLETED,
            queue_size_at_start=1,
            remaining_count=0,
            attempted=frozenset({("test_channel", 1)}),
            acknowledged=frozenset({("test_channel", 1)}),
        )

    web_admin.plugin.forwarder = SimpleNamespace(
        _stopping=False,
        storage=SimpleNamespace(get_all_pending=list),
        stats=stats,
        check_updates=check_updates,
        send_pending_messages=send_pending_messages,
    )
    web_admin.plugin.scheduler = None
    web_admin.plugin.client_wrapper.is_connected = lambda: False

    await web_admin.server.runtime_check()
    await asyncio.gather(*web_admin.server._runtime_tasks)
    status = await web_admin.server.get_status()
    operation = status["runtime"]["operations"][0]

    assert operation["status"] == "success"
    assert "尝试发送 1 条" in operation["message"]
    assert "确认移除 1 条" in operation["message"]
    assert "尝试发送 999 条" not in operation["message"]
    assert operation["result"]["attempted_count"] == 1
    assert operation["result"]["acknowledged_count"] == 1


@pytest.mark.asyncio
async def test_runtime_check_combines_nested_and_manual_reports(web_admin):
    monitored = SendReport(
        reason=SendTerminalReason.COMPLETED,
        queue_size_at_start=1,
        remaining_count=0,
        attempted=frozenset({("test_channel", 7)}),
        acknowledged=frozenset({("test_channel", 7)}),
    )
    manual = SendReport(
        reason=SendTerminalReason.COMPLETED,
        queue_size_at_start=2,
        remaining_count=1,
        attempted=frozenset({("test_channel", 7), ("test_channel", 8)}),
        acknowledged=frozenset({("test_channel", 7)}),
        failed_retained=frozenset({("test_channel", 8)}),
    )

    async def check_updates(*, force=False):
        return CheckUpdatesReport(added_count=2, immediate_send=monitored)

    async def send_pending_messages(*, force_immediate=False):
        return manual

    web_admin.plugin.forwarder = SimpleNamespace(
        _stopping=False,
        storage=SimpleNamespace(get_all_pending=list),
        stats={"forward_attempts": 0},
        check_updates=check_updates,
        send_pending_messages=send_pending_messages,
    )
    web_admin.plugin.scheduler = None
    web_admin.plugin.client_wrapper.is_connected = lambda: False

    await web_admin.server.runtime_check()
    await asyncio.gather(*web_admin.server._runtime_tasks)
    operation = (await web_admin.server.get_status())["runtime"]["operations"][0]

    assert operation["result"]["added_count"] == 2
    assert operation["result"]["attempted_count"] == 2
    assert operation["result"]["acknowledged_count"] == 1
    assert operation["result"]["failed_retained_count"] == 1
    assert operation["result"]["remaining_count"] == 1
    assert "失败保留 1 条" in operation["message"]


@pytest.mark.asyncio
async def test_runtime_check_rejects_when_paused(web_admin):
    web_admin.plugin.command_handler._paused = True
    web_admin.plugin.forwarder = SimpleNamespace(
        _stopping=True,
        check_updates=AsyncMock(),
        send_pending_messages=AsyncMock(),
    )

    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_check()

    assert web_admin.plugin.forwarder._stopping is True
    web_admin.plugin.forwarder.check_updates.assert_not_awaited()
    web_admin.plugin.forwarder.send_pending_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_check_reuses_running_operation(web_admin):
    running = web_admin.server._new_runtime_operation(
        "立即抓取发送",
        "正在发送待发送队列。",
    )
    web_admin.plugin.forwarder = SimpleNamespace(
        _stopping=True,
        check_updates=AsyncMock(),
        send_pending_messages=AsyncMock(),
    )
    web_admin.server._track_runtime_task = MagicMock()

    result = await web_admin.server.runtime_check()

    assert result["message"] == "已有立即抓取发送任务在执行。"
    assert result["operation"]["id"] == running["id"]
    assert len(web_admin.server._runtime_operations) == 1
    assert web_admin.plugin.forwarder._stopping is True
    web_admin.plugin.forwarder.check_updates.assert_not_awaited()
    web_admin.plugin.forwarder.send_pending_messages.assert_not_awaited()
    web_admin.server._track_runtime_task.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_pause_requests_active_send_stop(web_admin):
    request_stop = MagicMock(return_value=1)
    web_admin.plugin.forwarder = SimpleNamespace(
        _stopping=False,
        request_stop=request_stop,
    )
    web_admin.plugin.scheduler = SimpleNamespace(
        running=True,
        pause=MagicMock(),
    )

    result = await web_admin.server.runtime_pause()

    assert web_admin.plugin.command_handler._paused is True
    request_stop.assert_called_once_with()
    web_admin.plugin.scheduler.pause.assert_not_called()
    assert "已请求停止 1 个在途发送任务" in result["message"]


@pytest.mark.asyncio
async def test_runtime_clear_queue_uses_forwarder_queue_clear(web_admin):
    clear_pending_queue = AsyncMock(
        return_value={
            "target": "all",
            "cleared": 3,
            "cancelled_sends": 1,
            "fast_forwarded": 2,
            "fast_forward_failed": ["failed_channel"],
        }
    )
    web_admin.plugin.forwarder = SimpleNamespace(
        clear_pending_queue=clear_pending_queue,
    )

    result = await web_admin.server.runtime_clear_queue({"target": "all"})

    clear_pending_queue.assert_awaited_once_with("all")
    assert result["cleared"] == 3
    assert result["cancelled_sends"] == 1
    assert result["fast_forwarded"] == 2
    assert result["fast_forward_failed"] == ["failed_channel"]
    assert "已清空所有待发送队列（3 条）" in result["message"]
    assert "已请求取消 1 个在途发送任务" in result["message"]
    assert "已同步 2 个频道到最新消息" in result["message"]
    assert "failed_channel" in result["message"]


def _status_forwarder_stub(**overrides):
    pending = overrides.pop("pending", [])
    forwarder = SimpleNamespace(
        storage=SimpleNamespace(get_all_pending=MagicMock(return_value=pending)),
        stats={},
        _send_dispatch_lock=asyncio.Lock(),
        _global_send_lock=asyncio.Lock(),
        _channel_locks={},
        **overrides,
    )
    return forwarder


def test_status_includes_health_circuits_and_queue_snapshot(web_admin):
    health = {
        "demo": {
            "status": "flood_wait",
            "flood_wait_remaining_sec": 30.0,
            "last_error": "FloodWait (30s)",
        }
    }
    circuits = {
        "aiocqhttp:GroupMessage:1": {
            "consecutive_failures": 3,
            "is_open": True,
            "open_until": 200.0,
            "remaining_sec": 100.0,
        }
    }
    queue_items = [
        {
            "channel": "demo",
            "id": 9,
            "retry_count": 2,
            "retry_in_sec": 45.0,
            "last_error_type": "timeout",
        }
    ]
    web_admin.plugin.client_wrapper = SimpleNamespace(
        client=None,
        is_connected=MagicMock(return_value=True),
        is_authorized=MagicMock(return_value=False),
    )
    web_admin.plugin.scheduler = None
    web_admin.plugin.forwarder = _status_forwarder_stub(
        pending=[{"channel": "demo", "id": 9}],
        get_channel_health_snapshot=MagicMock(return_value=health),
        qq_sender=SimpleNamespace(
            get_target_circuit_snapshot=MagicMock(return_value=circuits)
        ),
        get_queue_items_snapshot=MagicMock(
            return_value={
                "total": 1,
                "retrying_count": 1,
                "items": queue_items,
            }
        ),
    )

    result = asyncio.run(web_admin.server.get_status())

    assert result["channels"]["health"] == health
    assert result["qq_circuits"] == circuits
    assert result["queue"]["total"] == 1
    assert result["queue"]["retrying_count"] == 1
    assert result["queue"]["items"] == queue_items
    web_admin.plugin.forwarder.get_queue_items_snapshot.assert_called_once_with(
        limit=50
    )


def test_status_gracefully_handles_missing_snapshot_helpers(web_admin):
    web_admin.plugin.client_wrapper = SimpleNamespace(
        client=None,
        is_connected=MagicMock(return_value=False),
        is_authorized=MagicMock(return_value=False),
    )
    web_admin.plugin.scheduler = None
    web_admin.plugin.forwarder = _status_forwarder_stub(pending=[])

    result = asyncio.run(web_admin.server.get_status())

    assert result["channels"]["health"] == {}
    assert result["qq_circuits"] == {}
    assert result["queue"]["retrying_count"] == 0
    assert result["queue"]["items"] == []


@pytest.mark.asyncio
async def test_runtime_reset_circuit_all_and_single(web_admin):
    reset = MagicMock(side_effect=[2, 1])
    web_admin.plugin.forwarder = SimpleNamespace(
        qq_sender=SimpleNamespace(reset_target_circuit=reset)
    )

    all_result = await web_admin.server.runtime_reset_circuit({"target": "all"})
    single_result = await web_admin.server.runtime_reset_circuit(
        {"target": "aiocqhttp:GroupMessage:1"}
    )

    assert reset.call_args_list[0].args == (None,)
    assert reset.call_args_list[1].args == ("aiocqhttp:GroupMessage:1",)
    assert all_result["cleared"] == 2
    assert all_result["target"] == "all"
    assert "清除 2 个" in all_result["message"]
    assert single_result["cleared"] == 1
    assert single_result["target"] == "aiocqhttp:GroupMessage:1"
    operations = web_admin.server._runtime_operation_snapshots()
    assert operations[0]["label"] == "重置 QQ 熔断"
    assert operations[0]["status"] == "success"


@pytest.mark.asyncio
async def test_runtime_reset_circuit_requires_qq_sender(web_admin):
    web_admin.plugin.forwarder = SimpleNamespace(qq_sender=None)

    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_reset_circuit({"target": "all"})


@pytest.mark.asyncio
async def test_runtime_retry_queue_validates_and_triggers_send(web_admin):
    retry = MagicMock(return_value=2)
    send = AsyncMock(return_value=None)
    web_admin.plugin.forwarder = SimpleNamespace(
        retry_pending_items=retry,
        send_pending_messages=send,
    )

    result = await web_admin.server.runtime_retry_queue(
        {"channel": "@demo", "msg_id": "5", "send_now": True}
    )
    await asyncio.gather(*list(web_admin.server._runtime_tasks))

    retry.assert_called_once_with("demo", 5)
    send.assert_awaited_once_with(force_immediate=True)
    assert result["retried"] == 2
    assert result["send_triggered"] is True
    assert "已触发立即发送" in result["message"]

    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_retry_queue({"msg_id": "abc"})

    retry.reset_mock()
    send.reset_mock()
    no_send = await web_admin.server.runtime_retry_queue({"send_now": False})
    retry.assert_called_once_with(None, None)
    send.assert_not_awaited()
    assert no_send["retried"] == 2
    assert no_send["send_triggered"] is False


@pytest.mark.asyncio
async def test_runtime_remove_queue_item_validates_and_removes(web_admin):
    remove = MagicMock(side_effect=[True, False])
    web_admin.plugin.forwarder = SimpleNamespace(remove_pending_item=remove)

    removed = await web_admin.server.runtime_remove_queue_item(
        {"channel": "@demo", "msg_id": 7}
    )
    missing = await web_admin.server.runtime_remove_queue_item(
        {"channel": "demo", "msg_id": "8"}
    )

    assert remove.call_args_list[0].args == ("demo", 7)
    assert remove.call_args_list[1].args == ("demo", 8)
    assert removed == {
        "removed": True,
        "channel": "demo",
        "msg_id": 7,
        "message": "已从 demo 的待发送队列移除消息 #7。",
    }
    assert missing["removed"] is False
    assert "未找到待移除的消息" in missing["message"]

    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_remove_queue_item({"msg_id": 7})
    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_remove_queue_item(
            {"channel": "demo", "msg_id": "bad"}
        )
    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_remove_queue_item(
            {"channel": "demo", "msg_id": 0}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_msg_id", [7.9, 7.0, "7.9", True, False])
@pytest.mark.parametrize(
    ("handler_name", "forwarder_attr"),
    [
        ("runtime_retry_queue", "retry_pending_items"),
        ("runtime_remove_queue_item", "remove_pending_item"),
    ],
)
async def test_runtime_queue_handlers_reject_non_integer_msg_id(
    web_admin, handler_name, forwarder_attr, bad_msg_id
):
    action = MagicMock(return_value=1)
    web_admin.plugin.forwarder = SimpleNamespace(**{forwarder_attr: action})
    handler = getattr(web_admin.server, handler_name)

    with pytest.raises(web_admin.module.WebAdminError):
        await handler({"channel": "demo", "msg_id": bad_msg_id})

    action.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_dry_run_clamps_limit_and_validates_channel(web_admin):
    dry_run = AsyncMock(
        return_value={
            "channel": "demo",
            "summary": {"total": 0},
            "items": [],
        }
    )
    web_admin.plugin.forwarder = SimpleNamespace(dry_run_channel=dry_run)

    result = await web_admin.server.runtime_dry_run(
        {"channel": "@demo", "limit": 99}
    )
    await web_admin.server.runtime_dry_run({"channel": "demo", "limit": -3})

    assert dry_run.call_args_list[0].args == ("demo",)
    assert dry_run.call_args_list[0].kwargs == {"limit": 20}
    assert dry_run.call_args_list[1].kwargs == {"limit": 1}
    assert result["channel"] == "demo"

    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_dry_run({})
    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_dry_run({"channel": "demo", "limit": "bad"})


@pytest.mark.asyncio
async def test_runtime_test_send_records_operation_and_validates(web_admin):
    send_test = AsyncMock(
        return_value={
            "target": "aiocqhttp:GroupMessage:123",
            "message_ids": ["1"],
            "text": "hi",
        }
    )
    web_admin.plugin.forwarder = SimpleNamespace(send_test_message=send_test)

    result = await web_admin.server.runtime_test_send(
        {"target": " 123 ", "text": "  hi  "}
    )

    send_test.assert_awaited_once_with("123", text="hi")
    assert result["target"] == "aiocqhttp:GroupMessage:123"
    operation = web_admin.server._runtime_operation_snapshots()[0]
    assert operation["label"] == "发送测试消息"
    assert operation["status"] == "success"
    assert "aiocqhttp:GroupMessage:123" in operation["message"]

    with pytest.raises(web_admin.module.WebAdminError):
        await web_admin.server.runtime_test_send({})

    send_test.side_effect = RuntimeError("send failed")
    with pytest.raises(RuntimeError, match="send failed"):
        await web_admin.server.runtime_test_send({"target": "123"})
    failed_operation = web_admin.server._runtime_operation_snapshots()[0]
    assert failed_operation["status"] == "failed"


@pytest.mark.parametrize(
    "path",
    [
        "/api/runtime/reset-circuit",
        "/api/runtime/retry-queue",
        "/api/runtime/remove-queue-item",
        "/api/runtime/dry-run",
        "/api/runtime/test-send",
    ],
)
def test_followup_runtime_routes_require_auth(web_admin, path):
    response = web_admin.server.app.test_client().post(path, json={})

    assert response.status_code == 401


def test_followup_runtime_routes_work_through_flask(web_admin):
    web_admin.plugin.forwarder = SimpleNamespace(
        qq_sender=SimpleNamespace(reset_target_circuit=MagicMock(return_value=1)),
        retry_pending_items=MagicMock(return_value=1),
        remove_pending_item=MagicMock(return_value=True),
        dry_run_channel=AsyncMock(
            return_value={
                "channel": "demo",
                "effective_targets": {"qq": [], "telegram": ""},
                "album_merge": True,
                "visual_filters_note": "",
                "summary": {
                    "total": 0,
                    "would_forward": 0,
                    "would_filter": 0,
                    "monitored_hits": 0,
                },
                "items": [],
            }
        ),
        send_test_message=AsyncMock(
            return_value={
                "target": "aiocqhttp:GroupMessage:1",
                "message_ids": ["1"],
                "text": "hi",
            }
        ),
    )
    client = web_admin.server.app.test_client()
    headers = {"X-Admin-Token": "secret-token"}
    requests = [
        ("/api/runtime/reset-circuit", {"target": "all"}),
        ("/api/runtime/retry-queue", {"channel": "demo", "msg_id": 1}),
        ("/api/runtime/remove-queue-item", {"channel": "demo", "msg_id": 1}),
        ("/api/runtime/dry-run", {"channel": "demo", "limit": 5}),
        ("/api/runtime/test-send", {"target": "aiocqhttp:GroupMessage:1"}),
    ]

    for path, payload in requests:
        response = client.post(path, headers=headers, json=payload)
        body = response.get_json()
        assert response.status_code == 200, (path, body)
        assert body["ok"] is True
        assert body["data"]

    bad = client.post(
        "/api/runtime/remove-queue-item", headers=headers, json={"channel": "demo"}
    )
    assert bad.status_code == 400
    assert bad.get_json()["ok"] is False


@pytest.mark.parametrize(
    ("path", "forwarder_attr"),
    [
        ("/api/runtime/retry-queue", "retry_pending_items"),
        ("/api/runtime/remove-queue-item", "remove_pending_item"),
    ],
)
def test_runtime_queue_routes_reject_decimal_msg_id(
    web_admin, path, forwarder_attr
):
    action = MagicMock(return_value=1)
    web_admin.plugin.forwarder = SimpleNamespace(**{forwarder_attr: action})
    client = web_admin.server.app.test_client()

    response = client.post(
        path,
        headers={"X-Admin-Token": "secret-token"},
        json={"channel": "demo", "msg_id": 7.9},
    )

    assert response.status_code == 400
    assert response.get_json()["ok"] is False
    action.assert_not_called()


def test_main_registers_followup_dashboard_and_command_routes():
    main_text = (Path(__file__).resolve().parents[1] / "main.py").read_text(
        encoding="utf-8"
    )

    for route in (
        "runtime/reset-circuit",
        "runtime/retry-queue",
        "runtime/remove-queue-item",
        "runtime/dry-run",
        "runtime/test-send",
    ):
        assert f'"{route}"' in main_text
    for handler in (
        "dashboard_runtime_reset_circuit",
        "dashboard_runtime_retry_queue",
        "dashboard_runtime_remove_queue_item",
        "dashboard_runtime_dry_run",
        "dashboard_runtime_test_send",
    ):
        assert f"async def {handler}" in main_text
        assert f"self.{handler}" in main_text
    for command in ("resetcircuit", "retry", "dryrun"):
        assert f'@tg.command("{command}")' in main_text


def test_static_assets_serving(web_admin):
    client = web_admin.server.app.test_client()

    # 验证主页面
    r = client.get("/")
    assert r.status_code == 200
    assert b"<!doctype html>" in r.data.lower()

    # 验证静态资源
    paths = [
        "/assets/style.css",
        "/assets/css/variables.css",
        "/assets/css/base.css",
        "/assets/css/components.css",
        "/assets/css/section-channels.css",
        "/assets/app.js",
        "/assets/js/context.js",
        "/assets/js/config.js",
        "/assets/js/api.js",
        "/assets/js/store.js",
        "/assets/js/utils.js",
        "/assets/js/ui_config.js",
        "/assets/js/ui_overview.js",
        "/assets/js/ui_login.js",
        "/assets/js/ui_selector.js",
        "/assets/js/ui_channels.js",
        "/assets/js/ui_topology.js",
    ]
    for path in paths:
        assert client.get(path).status_code == 200, (
            f"Static asset {path} failed to resolve"
        )


def test_normalize_proxy_config_rejects_invalid_legacy_url(web_admin):
    with pytest.raises(web_admin.module.WebAdminError, match="代理 URL 格式无效"):
        web_admin.server.normalize_proxy_config(None, "socks5://proxy.example.com:not-a-port")


def test_probe_http_proxy_quality_applies_deadline_on_fragmented_recv(web_admin):
    proxy_socket = MagicMock()
    # drip-fed CONNECT response; each recv must re-apply remaining timeout
    proxy_socket.recv.side_effect = [
        b"HTTP/1.1 200 Connection",
        b" established\r\n\r\n",
    ]
    tls_socket = MagicMock()
    ssl_context = MagicMock()
    ssl_context.wrap_socket.return_value = tls_socket
    with (
        patch.object(web_admin.module.socket, "create_connection", return_value=proxy_socket),
        patch.object(web_admin.module.ssl, "create_default_context", return_value=ssl_context),
        patch.object(
            web_admin.module.time,
            "perf_counter",
            # started, create_connection, settimeout before send,
            # recv1 remaining, recv2 remaining, wrap settimeout, latency
            side_effect=[1.0, 1.0, 1.0, 1.1, 1.2, 1.3, 1.050],
        ),
    ):
        result = web_admin.server._probe_proxy_sync(
            {
                "protocol": "http",
                "host": "proxy.example.com",
                "port": 8080,
                "username": "",
                "password": "",
            },
            "quality",
            8.0,
        )
    assert result["success"] is True
    assert proxy_socket.recv.call_count == 2
    # settimeout called before each recv (plus earlier pre-send / wrap)
    assert proxy_socket.settimeout.call_count >= 3


@pytest.mark.asyncio
async def test_refresh_telegram_me_times_out_without_hanging(web_admin):
    async def slow_get_me():
        await asyncio.sleep(1.0)
        return SimpleNamespace(id=1, username="x", first_name="a", last_name="", phone="")

    client = SimpleNamespace(
        is_connected=MagicMock(return_value=True),
        is_user_authorized=AsyncMock(return_value=True),
        get_me=AsyncMock(side_effect=slow_get_me),
    )
    wrapper = SimpleNamespace(
        client=client,
        is_connected=MagicMock(return_value=True),
        is_authorized=MagicMock(return_value=True),
        ensure_connected=AsyncMock(return_value=True),
        _authorized=True,
    )
    web_admin.plugin.client_wrapper = wrapper
    web_admin.server._telegram_me_cache = None

    started = asyncio.get_event_loop().time()
    profile = await web_admin.server._refresh_telegram_me(timeout=0.05)
    elapsed = asyncio.get_event_loop().time() - started

    assert profile is None
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_import_session_clears_stale_me_cache(web_admin, tmp_path):
    old_profile = {
        "id": 111,
        "username": "old_user",
        "first_name": "Old",
        "last_name": "",
        "phone": "8613000000000",
    }
    new_me = SimpleNamespace(
        id=222,
        username="new_user",
        first_name="New",
        last_name="",
        phone="8613111111111",
    )
    client = SimpleNamespace(
        is_connected=MagicMock(return_value=True),
        is_user_authorized=AsyncMock(return_value=True),
        get_me=AsyncMock(return_value=new_me),
    )
    wrapper = SimpleNamespace(
        plugin_data_dir=str(tmp_path),
        client=client,
        is_connected=MagicMock(return_value=True),
        is_authorized=MagicMock(return_value=True),
        ensure_connected=AsyncMock(return_value=True),
        disconnect=AsyncMock(),
        _authorized=True,
        _mark_authorized_if_needed=AsyncMock(),
        _session_path=MagicMock(return_value=str(tmp_path / "user_session")),
    )

    def _init_client():
        wrapper.client = client

    wrapper._init_client = _init_client
    web_admin.plugin.client_wrapper = wrapper
    web_admin.plugin.activate_runtime_after_authorized = AsyncMock(return_value=True)
    web_admin.server._telegram_me_cache = old_profile
    web_admin.server._write_string_session = MagicMock()
    web_admin.server._discard_login_attempt = AsyncMock()
    web_admin.server._session_files = MagicMock(return_value=[])

    result = await web_admin.server.import_session(
        {"string_session": "AQAD-fake-session", "phone": "8613111111111"}
    )

    assert result["authorized"] is True
    assert web_admin.server._telegram_me_cache is not None
    assert web_admin.server._telegram_me_cache["id"] == 222
    assert web_admin.server._telegram_me_cache["username"] == "new_user"
    client.get_me.assert_awaited()


@pytest.mark.asyncio
async def test_clear_login_session_removes_files_and_me_cache(
    web_admin, tmp_path, monkeypatch
):
    session_file = tmp_path / "user_session.session"
    session_file.write_text("dead-session", encoding="utf-8")
    client = SimpleNamespace(
        is_connected=MagicMock(return_value=True),
    )
    wrapper = SimpleNamespace(
        plugin_data_dir=str(tmp_path),
        client=client,
        is_connected=MagicMock(return_value=True),
        is_authorized=MagicMock(return_value=True),
        disconnect=AsyncMock(),
        _authorized=True,
        _init_client=MagicMock(),
    )
    web_admin.plugin.client_wrapper = wrapper
    web_admin.server._telegram_me_cache = {"id": 1, "username": "old"}
    web_admin.server._login_data = {"phone": "+861000"}
    web_admin.server._discard_login_attempt = AsyncMock()

    async def run_inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    to_thread = AsyncMock(side_effect=run_inline)
    monkeypatch.setattr(web_admin.module.asyncio, "to_thread", to_thread)

    result = await web_admin.server.clear_login_session()

    assert result["cleared"] is True
    assert result["authorized"] is False
    assert web_admin.server._telegram_me_cache is None
    assert web_admin.server._login_data == {}
    assert not session_file.exists()
    assert wrapper._authorized is False
    wrapper._init_client.assert_called_once()
    web_admin.server._discard_login_attempt.assert_awaited()
    to_thread.assert_awaited_once()


@pytest.mark.asyncio
async def test_clear_login_session_keeps_file_when_backup_fails(
    web_admin, tmp_path, monkeypatch
):
    session_file = tmp_path / "user_session.session"
    session_file.write_text("dead-session", encoding="utf-8")
    client = SimpleNamespace(is_connected=MagicMock(return_value=False))
    wrapper = SimpleNamespace(
        plugin_data_dir=str(tmp_path),
        client=client,
        is_connected=MagicMock(return_value=False),
        is_authorized=MagicMock(return_value=False),
        disconnect=AsyncMock(),
        _authorized=False,
        _init_client=MagicMock(),
    )
    web_admin.plugin.client_wrapper = wrapper
    web_admin.server._telegram_me_cache = {"id": 1}
    web_admin.server._login_data = {"phone": "+861000"}
    web_admin.server._discard_login_attempt = AsyncMock()

    def boom_copy(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(web_admin.module.shutil, "copyfile", boom_copy)

    result = await web_admin.server.clear_login_session()

    assert result["cleared"] is True
    assert result["backup_dir"] == ""
    assert session_file.exists()
    assert session_file.read_text(encoding="utf-8") == "dead-session"


@pytest.mark.asyncio
async def test_login_start_auto_clears_on_auth_key_duplicated(web_admin, tmp_path):
    class AuthKeyDuplicatedError(Exception):
        pass

    good_client = SimpleNamespace(
        is_user_authorized=AsyncMock(return_value=False),
        is_connected=MagicMock(return_value=True),
    )
    bad_client = SimpleNamespace(
        is_user_authorized=AsyncMock(return_value=False),
        is_connected=MagicMock(return_value=True),
    )
    official = SimpleNamespace(
        plugin_data_dir=str(tmp_path),
        client=bad_client,
        ensure_connected=AsyncMock(return_value=True),
        send_login_code=AsyncMock(
            side_effect=AuthKeyDuplicatedError(
                "The authorization key (session file) was used under two different IP addresses simultaneously"
            )
        ),
        _mark_authorized_if_needed=AsyncMock(),
        is_authorized=MagicMock(return_value=False),
        is_connected=MagicMock(return_value=True),
        disconnect=AsyncMock(),
        _authorized=False,
        _init_client=MagicMock(),
    )
    temp_wrapper = SimpleNamespace(
        client=good_client,
        ensure_connected=AsyncMock(return_value=True),
        send_login_code=AsyncMock(return_value="hash-ok"),
        _mark_authorized_if_needed=AsyncMock(),
        is_authorized=MagicMock(return_value=False),
        is_connected=MagicMock(return_value=True),
        disconnect=AsyncMock(),
        _session_path=MagicMock(return_value=str(tmp_path / "web_login_tmp" / "user_session")),
    )
    web_admin.plugin.client_wrapper = official
    web_admin.plugin.config["phone"] = ""
    web_admin.server._ensure_wrapper_ready = AsyncMock(return_value=official)
    web_admin.server._ensure_login_wrapper_ready = AsyncMock(return_value=temp_wrapper)
    web_admin.server._discard_login_attempt = AsyncMock()
    web_admin.server.clear_login_session = AsyncMock(
        return_value={"cleared": True, "authorized": False, "message": "cleared"}
    )

    result = await web_admin.server.login_start({"phone": "+8613800138000"})

    assert result["code_sent"] is True
    assert result["authorized"] is False
    web_admin.server.clear_login_session.assert_awaited()
    temp_wrapper.send_login_code.assert_awaited_once_with("+8613800138000")
    official.send_login_code.assert_awaited()
    assert web_admin.server._login_data.get("replace_existing") is True


@pytest.mark.asyncio
async def test_login_start_translates_invalid_api_credentials(web_admin):
    client = SimpleNamespace(is_user_authorized=AsyncMock(return_value=False))
    wrapper = SimpleNamespace(
        client=client,
        ensure_connected=AsyncMock(return_value=True),
        send_login_code=AsyncMock(
            side_effect=ValueError(
                "The api_id/api_hash combination is invalid (caused by SendCodeRequest)"
            )
        ),
    )
    web_admin.plugin.config["api_hash"] = "0123456789abcdef0123456789abcdef"
    web_admin.server._ensure_wrapper_ready = AsyncMock(return_value=wrapper)
    flood_wait_error = type("FloodWaitError", (Exception,), {})

    with (
        patch.object(web_admin.module, "FloodWaitError", flood_wait_error),
        pytest.raises(web_admin.module.WebAdminError, match="API ID / Hash 不匹配"),
    ):
        await web_admin.server.login_start({"phone": "+8613800138000"})
