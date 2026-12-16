from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_ASSETS = ROOT / "web" / "assets"
PAGE_ROOT = ROOT / "pages" / "dashboard"
PAGE_ASSETS = PAGE_ROOT / "assets"
IMPORT_RE = re.compile(
    r"""^\s*import\s+(?:[^'"]+\s+from\s+)?['"](?P<path>\.{1,2}/[^'"]+)['"]"""
)


def _load_build_frontend():
    spec = importlib.util.spec_from_file_location(
        "build_frontend", ROOT / "scripts" / "build_frontend.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_frontend = _load_build_frontend()
ASSET_VERSION = build_frontend.compute_version(build_frontend.generate_assets())


def test_overview_forward_stats_panel_is_wired() -> None:
    for root, asset_root in (
        (ROOT / "web", WEB_ASSETS),
        (PAGE_ROOT, PAGE_ASSETS),
    ):
        html = (root / "index.html").read_text(encoding="utf-8")
        assert 'class="panel overview-stats-panel"' in html
        assert "转发统计" in html
        for element_id in (
            "statsForwardSuccess",
            "statsForwardFailed",
            "statsAcked",
            "statsDeferred",
            "statsForwardAttempts",
            "statsFailedKeep",
            "statsLastReset",
        ):
            assert f'id="{element_id}"' in html
        app_text = (asset_root / "app.js").read_text(encoding="utf-8")
        overview_text = (asset_root / "js" / "ui_overview.js").read_text(encoding="utf-8")
        assert '"statsForwardSuccess"' in app_text
        assert "status.stats" in overview_text or "stats.forward_success" in overview_text
        assert "stats.forward_success" in overview_text
        assert "stats.acked_messages" in overview_text
        assert "stats.deferred_messages" in overview_text
        css_candidates = [
            asset_root / "style.css",
            asset_root / "css" / "components.css",
        ]
        css_blob = "\n".join(
            path.read_text(encoding="utf-8")
            for path in css_candidates
            if path.is_file()
        )
        assert ".overview-stats-panel" in css_blob or ".stats-grid" in css_blob


def test_dashboard_plugin_page_entry_exists() -> None:
    assert (PAGE_ROOT / "index.html").is_file()
    assert (PAGE_ROOT / "_page.json").is_file()


def test_dashboard_plugin_page_skips_legacy_token_auth() -> None:
    text = (PAGE_ROOT / "index.html").read_text(encoding="utf-8")

    assert 'id="authScreen"' not in text
    assert 'id="authForm"' not in text
    assert 'id="tokenInput"' not in text
    assert "访问 Token" not in text.split('id="appShell"', 1)[0]
    assert f'href="./assets/style.css?v={ASSET_VERSION}"' in text
    assert f'src="./assets/app.js?v={ASSET_VERSION}"' in text
    assert 'href="/assets/style.css"' not in text
    assert 'src="/assets/app.js"' not in text


def test_dashboard_plugin_page_loads_bridge_before_app() -> None:
    text = (PAGE_ROOT / "index.html").read_text(encoding="utf-8")

    bridge_pos = text.index('src="/api/plugin/page/bridge-sdk.js"')
    app_pos = text.index(f'src="./assets/app.js?v={ASSET_VERSION}"')
    assert bridge_pos < app_pos


def test_dashboard_plugin_page_title_i18n_exists() -> None:
    i18n_root = ROOT / ".astrbot-plugin" / "i18n"
    for locale in ("zh-CN", "en-US"):
        payload = json.loads((i18n_root / f"{locale}.json").read_text(encoding="utf-8"))
        assert payload["pages"]["dashboard"]["title"]
        assert payload["pages"]["dashboard"]["description"]


def test_frontend_relative_module_imports_resolve_for_all_entrypoints() -> None:
    asset_roots = [WEB_ASSETS, PAGE_ASSETS]
    for asset_root in asset_roots:
        assert (asset_root / "app.js").is_file()
    for asset_root in asset_roots:
        for source in [asset_root / "app.js", *(asset_root / "js").glob("*.js")]:
            text = source.read_text(encoding="utf-8")
            for match in IMPORT_RE.finditer(text):
                target = (source.parent / match.group("path")).resolve()
                assert target.is_file(), (
                    f"{source.relative_to(ROOT)} imports missing module "
                    f"{match.group('path')}"
                )


def test_entrypoints_boot_after_domcontentloaded_if_module_loads_late() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "app.js").read_text(encoding="utf-8")

        assert 'document.readyState === "loading"' in text
        assert (
            'document.addEventListener("DOMContentLoaded", boot, { once: true })'
            in text
        )
        assert "boot();" in text


def test_dashboard_page_uses_bridge_compatible_request_layer() -> None:
    text = (PAGE_ASSETS / "js" / "api.js").read_text(encoding="utf-8")

    assert "window.AstrBotPluginPage" in text
    assert 'window.location.pathname.startsWith("/api/plugin/page/content/")' in text
    assert "async function waitForDashboardBridge" in text
    assert "return `page/${legacyEndpoint}`" in text
    assert "bridge.apiGet(endpoint" in text
    assert "bridge.apiPost(endpoint" in text


def test_dashboard_page_has_visible_bridge_failure_state() -> None:
    context_text = (PAGE_ASSETS / "js" / "context.js").read_text(encoding="utf-8")
    app_text = (PAGE_ASSETS / "app.js").read_text(encoding="utf-8")

    assert "renderDashboardLoadError" in context_text
    assert "Dashboard 插件页加载失败" in context_text
    assert "data-dashboard-load-error" in context_text
    assert "catch (error)" in app_text
    assert "renderDashboardLoadError(error)" in app_text


def test_dashboard_page_boot_uses_aggregate_page_api() -> None:
    context_text = (PAGE_ASSETS / "js" / "context.js").read_text(encoding="utf-8")

    assert re.search(r'apiRequest\(\s*"/api/dashboard"', context_text)
    assert "dashboardPayload.status" in context_text
    assert "dashboardPayload.errors" in context_text
    assert "loadAll({ force = false }" in context_text
    assert "telegram.login_in_progress" in context_text


def test_send_code_does_not_resave_the_entire_stale_config_snapshot() -> None:
    """登录按钮只能保存已改动的登录字段，不能覆盖其它页面刚保存的配置。"""
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "js" / "ui_login.js").read_text(encoding="utf-8")

        assert "saveChangedLoginConfig" in text
        assert "await saveChangedLoginConfig();" in text
        send_code_block = re.search(
            r"sendCodeBtn.*?addEventListener\(\"click\".*?apiRequest\(\"/api/login/start\"",
            text,
            re.S,
        )
        assert send_code_block
        assert "saveConfig(" not in send_code_block.group(0)
        assert 'apiRequest("/api/config", "POST", { config: patch })' in text


def test_dashboard_page_uses_sandbox_safe_storage_helpers() -> None:
    utils_text = (PAGE_ASSETS / "js" / "utils.js").read_text(encoding="utf-8")
    assert "safeStorageGet" in utils_text
    assert "safeStorageSet" in utils_text
    assert "safeStorageRemove" in utils_text

    for source in [PAGE_ASSETS / "app.js", *(PAGE_ASSETS / "js").glob("*.js")]:
        if source.name == "utils.js":
            continue
        text = source.read_text(encoding="utf-8")
        assert "localStorage" not in text, (
            f"{source.relative_to(ROOT)} directly accesses localStorage"
        )


def test_dashboard_backend_registers_page_api_namespace() -> None:
    text = (ROOT / "main.py").read_text(encoding="utf-8")

    assert re.search(
        r"page_routes\s*=\s*\[.*?\"dashboard\"\s*,\s*self\.dashboard_page_dashboard",
        text,
        re.S,
    )
    assert 'f"/{PLUGIN_NAME}/page/{route}"' in text
    assert "async def dashboard_page_dashboard" in text
    assert '"qqGroups": qq_groups' in text
    assert '"tgChannels": tg_channels' in text


def test_overview_health_queue_and_diagnostics_are_wired() -> None:
    required_html_ids = (
        "channelHealthList",
        "circuitList",
        "resetAllCircuitsBtn",
        "queueDetailList",
        "retryAllQueueBtn",
        "dryRunChannelInput",
        "dryRunChannelOptions",
        "dryRunLimitInput",
        "runDryRunBtn",
        "dryRunResult",
        "testSendTargetInput",
        "testSendTargetOptions",
        "testSendTextInput",
        "runTestSendBtn",
        "testSendResult",
    )
    cached_ids = (
        "channelHealthList",
        "circuitList",
        "resetAllCircuitsBtn",
        "queueDetailList",
        "retryAllQueueBtn",
        "dryRunChannelInput",
        "dryRunLimitInput",
        "runDryRunBtn",
        "dryRunResult",
        "testSendTargetInput",
        "testSendTextInput",
        "runTestSendBtn",
        "testSendResult",
    )
    endpoints = (
        "/api/runtime/reset-circuit",
        "/api/runtime/retry-queue",
        "/api/runtime/remove-queue-item",
        "/api/runtime/dry-run",
        "/api/runtime/test-send",
    )
    for root, asset_root in (
        (ROOT / "web", WEB_ASSETS),
        (PAGE_ROOT, PAGE_ASSETS),
    ):
        html = (root / "index.html").read_text(encoding="utf-8")
        for element_id in required_html_ids:
            assert f'id="{element_id}"' in html
        assert "onclick=" not in html

        app_text = (asset_root / "app.js").read_text(encoding="utf-8")
        for element_id in cached_ids:
            assert f'"{element_id}"' in app_text

        overview_text = (asset_root / "js" / "ui_overview.js").read_text(
            encoding="utf-8"
        )
        for endpoint in endpoints:
            assert f'apiRequest("{endpoint}", "POST"' in overview_text
        assert "window.confirm(" in overview_text
        assert "data-reset-circuit" in overview_text
        assert "data-remove-queue" in overview_text
        assert "⚡ 监听命中" in overview_text

        config_text = (asset_root / "js" / "config.js").read_text(encoding="utf-8")
        assert 'key: "channel_fetch_concurrency"' in config_text
        assert 'key: "media_download_concurrency"' in config_text
        assert 'key: "qq_target_send_concurrency"' in config_text


def test_dashboard_page_stylesheet_is_self_contained() -> None:
    text = (PAGE_ASSETS / "style.css").read_text(encoding="utf-8")

    assert "@import" not in text
    assert ".app-shell" in text
    assert ".nav-item" in text


def test_topology_stage_adapts_to_dashboard_iframe_width() -> None:
    css_files = [
        WEB_ASSETS / "css" / "components.css",
        PAGE_ASSETS / "css" / "components.css",
        PAGE_ASSETS / "style.css",
    ]

    for css_file in css_files:
        text = css_file.read_text(encoding="utf-8")
        match = re.search(r"\.topology-stage\s*\{(?P<body>[^}]+)\}", text)
        assert match, f"{css_file.relative_to(ROOT)} missing .topology-stage rule"
        body = match.group("body")
        assert "width: 100%;" in body
        assert "min-width: 0;" in body
        assert "min-width: 920px" not in body


def test_editable_topology_canvas_expands_to_content_height() -> None:
    css_files = [
        WEB_ASSETS / "css" / "components.css",
        PAGE_ASSETS / "css" / "components.css",
        PAGE_ASSETS / "style.css",
    ]

    for css_file in css_files:
        text = css_file.read_text(encoding="utf-8")
        match = re.search(
            r"\.target-topology:not\(\.topology-readonly\)\s+\.topology-canvas\s*\{(?P<body>[^}]+)\}",
            text,
        )
        assert match, (
            f"{css_file.relative_to(ROOT)} missing editable topology canvas rule"
        )
        body = match.group("body")
        assert "max-height: none;" in body
        assert "overflow: hidden;" in body


def test_qq_official_manual_target_entry_points_are_visible() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        topology_text = (asset_root / "js" / "ui_topology.js").read_text(
            encoding="utf-8"
        )
        selector_text = (asset_root / "js" / "ui_selector.js").read_text(
            encoding="utf-8"
        )

        assert "data-topology-manual-qq-target" in topology_text
        assert "data-add-topology-manual-qq-target" in topology_text
        assert "QQ 官方机器人无法自动列群" in topology_text
        assert "data-manual-qq-target" in selector_text
        assert "data-add-manual-qq-target" in selector_text
        assert "手写完整 QQ 会话" in selector_text


def test_topology_edges_align_with_node_cards_at_any_width() -> None:
    css_files = [
        WEB_ASSETS / "css" / "components.css",
        PAGE_ASSETS / "css" / "components.css",
        PAGE_ASSETS / "style.css",
    ]

    for css_file in css_files:
        text = css_file.read_text(encoding="utf-8")
        stage = re.search(r"\.topology-stage\s*\{(?P<body>[^}]+)\}", text)
        assert stage, f"{css_file.relative_to(ROOT)} missing .topology-stage rule"
        assert "--topology-node-width:" in stage.group("body")
        assert "--topology-node-inset:" in stage.group("body")

        lines = re.search(r"\.topology-lines\s*\{(?P<body>[^}]+)\}", text)
        assert lines, f"{css_file.relative_to(ROOT)} missing .topology-lines rule"
        body = lines.group("body")
        assert (
            "left: calc(var(--topology-node-inset) + var(--topology-node-width));"
            in body
        )
        assert (
            "width: calc(100% - 2 * (var(--topology-node-inset) + var(--topology-node-width)));"
            in body
        )
        assert "overflow: visible;" in body

    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "js" / "ui_topology.js").read_text(encoding="utf-8")
        # SVG 画布已被 CSS 夹在两列卡片之间，x 轴 0→100 必须画满全幅才能贴合卡片边缘
        assert 'd="M 0 ${y1} C 35 ${y1}, 65 ${y2}, 100 ${y2}"' in text
        assert 'd="M 28' not in text


def test_dashboard_get_requests_do_not_send_empty_object_bodies() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        api_text = (asset_root / "js" / "api.js").read_text(encoding="utf-8")
        get_branch = re.search(
            r'if \(method\.toUpperCase\(\) === "GET"\) \{(?P<body>.*?)\n\s*\}',
            api_text,
            re.S,
        )
        assert get_branch, f"{asset_root.relative_to(ROOT)} missing GET bridge branch"
        assert "bridge.apiGet(endpoint, body);" in get_branch.group("body")
        assert "body || {}" not in get_branch.group("body")

        context_text = (asset_root / "js" / "context.js").read_text(encoding="utf-8")
        assert "force ? { force: 1 } : null" in context_text
        assert "force ? { force: 1 } : {}" not in context_text


def test_dashboard_override_keeps_get_body_passthrough() -> None:
    override_text = (
        ROOT / "scripts" / "dashboard_overrides" / "assets" / "js" / "api.js"
    ).read_text(encoding="utf-8")
    get_branch = re.search(
        r'if \(method\.toUpperCase\(\) === "GET"\) \{(?P<body>.*?)\n\s*\}',
        override_text,
        re.S,
    )
    assert get_branch
    assert "bridge.apiGet(endpoint, body);" in get_branch.group("body")
    assert "body || {}" not in get_branch.group("body")


def test_generated_dashboard_artifacts_in_sync_with_web_source() -> None:
    """pages/dashboard/ 是生成产物：改了 web/ 或 overrides 后必须重跑构建脚本。"""
    mismatches = build_frontend.build(check=True)
    assert not mismatches, (
        "Generated frontend artifacts drifted from web/ source. "
        "Run `python scripts/build_frontend.py`. Out of sync: " + ", ".join(mismatches)
    )


def test_both_index_html_reference_current_asset_version() -> None:
    web_text = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    page_text = (PAGE_ROOT / "index.html").read_text(encoding="utf-8")

    for text in (web_text, page_text):
        stamps = set(re.findall(r"\?v=([0-9A-Za-z._-]+)", text))
        assert stamps == {ASSET_VERSION}


def test_legacy_web_relative_module_imports_resolve() -> None:
    for source in [WEB_ASSETS / "app.js", *(WEB_ASSETS / "js").glob("*.js")]:
        text = source.read_text(encoding="utf-8")
        for match in IMPORT_RE.finditer(text):
            target = (source.parent / match.group("path")).resolve()
            assert target.is_file(), (
                f"{source.relative_to(ROOT)} imports missing module "
                f"{match.group('path')}"
            )


def test_app_entrypoint_stays_thin_after_module_split() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        app_lines = (asset_root / "app.js").read_text(encoding="utf-8").splitlines()
        assert len(app_lines) < 500
        for module_name in ("config.js", "ui_config.js", "ui_topology.js"):
            assert (asset_root / "js" / module_name).is_file()


def test_channel_collection_allows_explicit_channel_clear() -> None:
    text = (WEB_ASSETS / "js" / "ui_channels.js").read_text(encoding="utf-8")

    assert (
        'channel_username: (getText("channel_username") || current.channel_username)'
        not in text
    )
    assert (
        'const channelUsernameField = channelField(card, "channel_username");' in text
    )
    assert "normalizeChannelFieldValue(" in text


def test_topology_stage_drop_does_not_add_qq_payload_as_default_target() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "js" / "ui_topology.js").read_text(encoding="utf-8")

        assert 'payload.type === "tg"' in text
        assert 'payload.type === "qq"' in text
        assert "addTopologyDefaultTarget" not in text
        assert "请将 QQ 群拖到左侧 Telegram 频道节点上建立专属关系。" in text


def test_topology_nodes_expose_context_menu_removal_actions() -> None:
    targets = [
        (WEB_ASSETS / "js" / "ui_topology.js", WEB_ASSETS / "css" / "components.css"),
        (PAGE_ASSETS / "js" / "ui_topology.js", PAGE_ASSETS / "style.css"),
    ]

    for app_path, css_path in targets:
        app_text = app_path.read_text(encoding="utf-8")
        css_text = css_path.read_text(encoding="utf-8")

        assert 'addEventListener("contextmenu"' in app_text
        assert "removeTopologyChannel(index)" in app_text
        assert "removeTopologyTarget(node.dataset.topologyTargetKey)" in app_text
        assert 'data-topology-target-key="${escapeHtml(target.key)}"' in app_text
        assert 'document.addEventListener("pointermove", onPointerMove)' in app_text
        assert "anchorNode.contains(target) || menu.contains(target)" in app_text
        assert 'menu.classList.add("danger-only")' in app_text
        assert ".topology-context-menu" in css_text
        assert ".topology-context-menu.danger-only" in css_text
        assert "@keyframes topology-context-in" in css_text
        assert ".topology-context-menu button.danger::before" in css_text


def test_topology_target_removal_imports_selector_helpers() -> None:
    import_re = re.compile(
        r"import\s*\{(?P<names>[^}]+)\}\s*from\s*['\"]\.\/ui_selector\.js['\"]",
        re.S,
    )
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "js" / "ui_topology.js").read_text(encoding="utf-8")
        selector_imports = " ".join(
            match.group("names") for match in import_re.finditer(text)
        )

        assert "joinList" in selector_imports
        assert "renderQQTargetSelector" in selector_imports
        assert "removeTopologyTarget" in text


def test_forward_config_exposes_file_direct_link_base_url() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "js" / "config.js").read_text(encoding="utf-8")

        assert '"file_direct_link_base_url"' in text
        assert "普通文件直链基址" in text


def test_forward_config_exposes_ai_and_qr_filter_controls() -> None:
    required = (
        '"ai_filter_enabled"',
        '"ai_filter_base_url"',
        '"ai_filter_api_key"',
        'type: "password"',
        '"ai_filter_model"',
        '"ai_filter_prompt"',
        '"qr_filter_enabled"',
        '"qr_filter_mode"',
        '"qr_risk_keywords"',
    )
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        config_text = (asset_root / "js" / "config.js").read_text(encoding="utf-8")
        ui_text = (asset_root / "js" / "ui_config.js").read_text(encoding="utf-8")
        for marker in required:
            assert marker in config_text
        assert 'field.type === "password" ? "password"' in ui_text
        assert 'field.type === "textarea"' in ui_text


def test_status_polling_does_not_rerender_config_surfaces() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "app.js").read_text(encoding="utf-8")

        assert "let lastRenderedConfig = null;" in text
        assert "state.config !== lastRenderedConfig" in text
        assert "lastRenderedConfig = state.config;" in text


def test_raw_json_parse_failure_rejects_action() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "app.js").read_text(encoding="utf-8")

        assert "JSON 格式错误" in text
        assert re.search(
            r"catch \(error\) \{\s*showToast\(`JSON 格式错误：\$\{error\.message\}`\);\s*throw error;",
            text,
        )


def test_dashboard_bridge_api_preserves_request_timeout() -> None:
    # Dashboard override (and generated pages/dashboard copy) uses effectiveTimeout.
    page_text = (PAGE_ASSETS / "js" / "api.js").read_text(encoding="utf-8")
    assert "function withTimeout" in page_text
    assert "Promise.race" in page_text
    assert "bridgeRequest(path, method, body, effectiveTimeout)" in page_text

    # Standalone web api keeps the plain timeout form.
    web_text = (WEB_ASSETS / "js" / "api.js").read_text(encoding="utf-8")
    assert "function withTimeout" in web_text
    assert "Promise.race" in web_text
    assert "bridgeRequest(path, method, body, timeout)" in web_text


def test_proxy_test_controls_and_api_are_present_in_generated_frontends() -> None:
    for index_path in (ROOT / "web" / "index.html", PAGE_ROOT / "index.html"):
        text = index_path.read_text(encoding="utf-8")
        for element_id in (
            "proxyConnectivityBtn",
            "proxyConnectivityResult",
            "proxyQualityBtn",
            "proxyQualityResult",
        ):
            assert f'id="{element_id}"' in text

    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        app_text = (asset_root / "app.js").read_text(encoding="utf-8")
        login_text = (asset_root / "js" / "ui_login.js").read_text(encoding="utf-8")
        assert '"proxyConnectivityBtn"' in app_text
        assert '"proxyQualityBtn"' in app_text
        assert 'apiRequest("/api/proxy/test", "POST"' in login_text
        assert (
            'resultElement.textContent = success ? `${result.latency_ms} ms` : (result.message || "连接失败")'
            in login_text
        )
        assert 'resultElement.textContent = error.message || "连接失败"' in login_text
        assert 'error.message.includes("填写")' not in login_text
        assert 'button.addEventListener("click", async () =>' in login_text
        assert "button.textContent = originalText" in login_text
        assert 'button.dataset.proxyTestBound === "true"' in login_text
        assert 'button.dataset.proxyTestBound = "true"' in login_text
        proxy_handler = login_text.split("const runProxyTest =", 1)[1].split(
            "runProxyTest(els.proxyConnectivityBtn", 1
        )[0]
        assert "withButtonLoading" not in proxy_handler
        assert "loadAll" not in proxy_handler
        assert "showToast" not in proxy_handler
        assert 'dataset.loginBound !== "true"' in login_text
        assert 'dataset.loginBound = "true"' in login_text
        assert '["昵称"' in login_text or '["昵称",' in login_text
        assert '["姓名"' not in login_text
        assert "正在准备重新登录" in login_text
        index_html = (
            (ROOT / "web" / "index.html").read_text(encoding="utf-8")
            if asset_root == WEB_ASSETS
            else (PAGE_ROOT / "index.html").read_text(encoding="utf-8")
        )
        assert 'id="clearSessionBtn"' in index_html
        assert '"clearSessionBtn"' in app_text
        assert 'apiRequest("/api/login/clear-session", "POST")' in login_text
        assert "正在清空登录信息" in login_text
        assert "window.confirm" in login_text
        assert "确认清空本地 Telegram 登录信息" in login_text
        assert "function loginRefreshMode" in login_text
        assert 'result?.authorized ? "force" : "status"' in login_text
        assert 'loadAll({ force: true })' in login_text
        assert "refresh: loginRefreshMode" in login_text
        utils_text = (asset_root / "js" / "utils.js").read_text(encoding="utf-8")
        assert "function searchNeedleVariants" in utils_text
        assert "function fieldsMatchSearch" in utils_text
        selector_text = (asset_root / "js" / "ui_selector.js").read_text(encoding="utf-8")
        assert "fieldsMatchSearch" in selector_text
        topology_text = (asset_root / "js" / "ui_topology.js").read_text(encoding="utf-8")
        assert "fieldsMatchSearch" in topology_text
        context_text = (asset_root / "js" / "context.js").read_text(encoding="utf-8")
        assert 'typeof options.refresh === "function"' in context_text


def test_proxy_form_grid_responds_to_its_container_width() -> None:
    for css_path in (
        WEB_ASSETS / "css" / "components.css",
        PAGE_ASSETS / "css" / "components.css",
    ):
        text = css_path.read_text(encoding="utf-8")
        match = re.search(r"\.proxy-fields\s*\{(?P<body>.*?)\}", text, re.DOTALL)
        assert match is not None
        body = match.group("body")
        assert "min-inline-size: 0" in body
        assert "repeat(auto-fit" in body


def test_docker_network_hints_are_present() -> None:
    for index_path in (ROOT / "web" / "index.html", PAGE_ROOT / "index.html"):
        text = index_path.read_text(encoding="utf-8")
        assert "host.docker.internal" in text
        assert "0.0.0.0" in text

    schema_text = (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
    assert "host.docker.internal" in schema_text
    assert "Docker 部署需改为 0.0.0.0" in schema_text

    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "js" / "ui_config.js").read_text(encoding="utf-8")
        assert "本地回环地址，仅当前环境内可达" in text


def test_api_hash_input_requires_full_hex_value() -> None:
    for index_path in (ROOT / "web" / "index.html", PAGE_ROOT / "index.html"):
        text = index_path.read_text(encoding="utf-8")
        match = re.search(r'<input id="apiHashInput"(?P<attrs>[^>]+)>', text)
        assert match is not None
        attrs = match.group("attrs")
        assert 'minlength="32"' in attrs
        assert 'maxlength="32"' in attrs
        assert 'pattern="[0-9a-fA-F]{32}"' in attrs


def test_runtime_buttons_are_bound_once_and_disabled_while_running() -> None:
    for asset_root in (WEB_ASSETS, PAGE_ASSETS):
        text = (asset_root / "js" / "ui_overview.js").read_text(encoding="utf-8")

        assert "function runButtonAction" in text
        assert 'button.dataset.runtimeActionBusy === "true"' in text
        assert "button.disabled = true" in text
        assert "button.disabled = false" in text
        assert "function bindRuntimeButton" in text
        assert 'button.dataset.runtimeActionBound === "true"' in text
        assert 'button.dataset.runtimeActionBound = "true"' in text
        assert 'apiRequest("/api/runtime/check", "POST")' in text
        assert (
            'apiRequest("/api/runtime/clear-queue", "POST", { target: "all" })' in text
        )
