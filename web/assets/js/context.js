import { store } from './store.js';
import { apiRequest, isDashboardPage } from './api.js';
import { safeStorageSet } from './utils.js';

export const els = {};

export function renderConfigDirtyIndicator() {
  if (els.configDirtyIndicator) {
    els.configDirtyIndicator.hidden = !store.state.configDirty && store.state.rawConfigDraft === null;
  }
}

export function markConfigDirty() {
  store.updateState({ configDirty: true, configRevision: store.state.configRevision + 1 });
  renderConfigDirtyIndicator();
}

export function captureDraftRevisions() {
  return { configRevision: store.state.configRevision, rawConfigRevision: store.state.rawConfigRevision };
}

export function markConfigSaved({ raw = false, ...revisions } = captureDraftRevisions()) {
  store.updateState({
    ...(store.state.configRevision === revisions.configRevision ? { configDirty: false } : {}),
    ...(raw && store.state.rawConfigRevision === revisions.rawConfigRevision ? { rawConfigDraft: null } : {}),
  });
  renderConfigDirtyIndicator();
}

export function applySavedConfig(config, revisions, { raw = false } = {}) {
  markConfigSaved({ ...revisions, raw });
  applyLoadedConfig(config);
}

function applyLoadedConfig(config) {
  if (store.state.configDirty) {
    collectCurrentForms({ validate: false });
  } else {
    store.updateState({ config });
  }
}

export function showToast(message) {
  if (els.toast) {
    els.toast.textContent = message;
    els.toast.classList.add("show");
    clearTimeout(showToast.timer);
    showToast.timer = setTimeout(() => els.toast.classList.remove("show"), 2800);
  }
}

export function renderDashboardLoadError(error) {
  const message = error?.message || "未知错误";
  const host = els.appShell?.querySelector(".content") || document.body;
  let panel = document.querySelector("[data-dashboard-load-error]");
  if (!panel) {
    panel = document.createElement("div");
    panel.className = "dashboard-load-error";
    panel.setAttribute("data-dashboard-load-error", "true");
    const topbar = host.querySelector?.(".topbar");
    if (topbar?.parentNode) {
      topbar.insertAdjacentElement("afterend", panel);
    } else {
      host.prepend(panel);
    }
  }
  panel.textContent = "";
  const title = document.createElement("strong");
  title.textContent = "Dashboard 插件页加载失败";
  const hint = document.createElement("span");
  hint.textContent = "请在 AstrBot Dashboard 控制台查看该插件页的网络请求和 Console 错误。";
  const detail = document.createElement("code");
  detail.textContent = message;
  panel.append(title, hint, detail);
  showToast(`Dashboard 插件页加载失败：${message}`);
}

function applyDashboardPayload(dashboardPayload) {
  const qqGroups = dashboardPayload.qqGroups || {};
  const tgChannels = dashboardPayload.tgChannels || {};
  store.updateState({
    status: dashboardPayload.status || {},
    qqGroups: Array.isArray(qqGroups.groups) ? qqGroups.groups : [],
    qqGroupsAvailable: Boolean(qqGroups.available),
    qqGroupsManualRequired: Boolean(qqGroups.manual_required),
    qqGroupsMessage: qqGroups.message || "",
    tgChannels: Array.isArray(tgChannels.channels) ? tgChannels.channels : [],
    tgChannelsAvailable: Boolean(tgChannels.available),
    tgChannelsPartial: Boolean(tgChannels.partial),
    tgChannelsMessage: tgChannels.message || "",
  });
  const errors = dashboardPayload.errors || {};
  const failedSections = Object.keys(errors);
  if (failedSections.length) {
    showToast(`部分 Dashboard 数据加载失败：${failedSections.join(", ")}`);
  }
}

export async function loadQQGroups({ force = false } = {}) {
  try {
    const data = await apiRequest(
      force ? "/api/qq/groups/refresh" : "/api/qq/groups",
      force ? "POST" : "GET",
      null,
      force ? 130000 : 30000
    );
    store.updateState({
      qqGroups: Array.isArray(data.groups) ? data.groups : [],
      qqGroupsAvailable: Boolean(data.available),
      qqGroupsManualRequired: Boolean(data.manual_required),
      qqGroupsMessage: data.message || "",
    });
    return data;
  } catch (error) {
    store.updateState({
      qqGroups: [],
      qqGroupsAvailable: false,
      qqGroupsManualRequired: false,
      qqGroupsMessage: error.message,
    });
    return {
      groups: [],
      available: false,
      manual_required: false,
      message: error.message,
    };
  }
}

export async function loadTGChannels({ force = false } = {}) {
  try {
    const data = await apiRequest(
      force ? "/api/tg/channels/refresh" : "/api/tg/channels",
      force ? "POST" : "GET",
      null,
      force ? 130000 : 30000
    );
    store.updateState({
      tgChannels: Array.isArray(data.channels) ? data.channels : [],
      tgChannelsAvailable: Boolean(data.available),
      tgChannelsPartial: Boolean(data.partial),
      tgChannelsMessage: data.message || "",
    });
    return data;
  } catch (error) {
    store.updateState({
      tgChannels: [],
      tgChannelsAvailable: false,
      tgChannelsPartial: false,
      tgChannelsMessage: error.message,
    });
    return { channels: [], available: false, message: error.message };
  }
}

export async function loadAll({ force = false } = {}, discardRevisions = null) {
  if (isDashboardPage()) {
    const dashboardPayload = await apiRequest(
      "/api/dashboard",
      "GET",
      force ? { force: 1 } : null,
      force ? 130000 : 45000
    );
    if (discardRevisions) markConfigSaved({ ...discardRevisions, raw: true });
    applyLoadedConfig(dashboardPayload.config || {});
    applyDashboardPayload(dashboardPayload);
    syncRuntimeStatusRefresh();
    if (renderAllCallback) renderAllCallback();
    return;
  }

  const [status, configData] = await Promise.all([
    apiRequest("/api/status"),
    apiRequest("/api/config"),
    loadQQGroups({ force }),
    loadTGChannels({ force }),
  ]);
  if (discardRevisions) markConfigSaved({ ...discardRevisions, raw: true });
  applyLoadedConfig(configData.config);
  store.updateState({ status });
  syncRuntimeStatusRefresh();
  if (renderAllCallback) renderAllCallback();
}

export async function loadStatusOnly() {
  if (store.state.runtimeRefreshInFlight) return;
  store.updateState({ runtimeRefreshInFlight: true });
  try {
    const status = await apiRequest("/api/status");
    store.updateState({ status });
  } finally {
    store.updateState({ runtimeRefreshInFlight: false });
    syncRuntimeStatusRefresh();
  }
}

function runtimeHasActiveWork() {
  const status = store.state.status || {};
  const runtime = status.runtime || {};
  const telegram = status.telegram || {};
  const operations = Array.isArray(runtime.operations) ? runtime.operations : [];
  // 登录流程和忙碌任务需要更快的状态刷新。
  return Boolean(
    telegram.login_in_progress ||
      runtime.active_web_operations ||
      runtime.capture_busy ||
      runtime.send_busy ||
      runtime.global_send_busy ||
      operations.some((operation) => operation.status === "running")
  );
}

export function runtimeNeedsStatusRefresh() {
  const status = store.state.status || {};
  return Boolean(status.telegram?.authorized || runtimeHasActiveWork());
}

export function syncRuntimeStatusRefresh() {
  if (!runtimeNeedsStatusRefresh() || !store.state.token || els.appShell.hidden) {
    if (store.state.runtimeRefreshTimer) {
      window.clearTimeout(store.state.runtimeRefreshTimer);
      store.updateState({ runtimeRefreshTimer: null, runtimeRefreshDelay: null });
    }
    return;
  }
  const delay = runtimeHasActiveWork() ? 2000 : 30000;
  if (store.state.runtimeRefreshTimer) {
    if (store.state.runtimeRefreshDelay === delay) return;
    window.clearTimeout(store.state.runtimeRefreshTimer);
  }
  const timer = window.setTimeout(async () => {
    store.updateState({ runtimeRefreshTimer: null, runtimeRefreshDelay: null });
    if (!store.state.token || els.appShell.hidden) return;
    try {
      await loadStatusOnly();
    } catch (error) {
      console.warn("Runtime status refresh failed:", error);
    }
  }, delay);
  store.updateState({ runtimeRefreshTimer: timer, runtimeRefreshDelay: delay });
}

let collectFormsCallback = null;
export function setCollectFormsCallback(cb) {
  collectFormsCallback = cb;
}

let renderAllCallback = null;
export function setRenderAllCallback(cb) {
  renderAllCallback = cb;
}

export function collectCurrentForms(options = {}) {
  return collectFormsCallback?.(options);
}

export function renderCurrentConfig() {
  return renderAllCallback?.();
}

export async function saveConfig({ quiet = false } = {}) {
  collectCurrentForms({ validate: true });
  const revisions = captureDraftRevisions();
  const submitted = JSON.parse(JSON.stringify(store.state.config));
  const result = await apiRequest("/api/config", "POST", { config: submitted });
  applySavedConfig(result.config, revisions);
  const newToken = result.config?.web_config?.token;
  if (newToken) {
    store.updateState({ token: newToken });
    safeStorageSet("telegram_forwarder_token", newToken);
  }
  if (!quiet) {
    showToast(result.web_restart_required ? "配置已保存，Web host/port 需重载插件生效。" : "配置已保存。");
  }
}

export async function withAction(action, doneMessage, options = {}) {
  let result;
  try {
    result = await action();
  } catch (error) {
    showToast(error.message);
    return null;
  }

  // action 已经成功落库/生效了，之后的刷新失败只影响页面数据新鲜度。
  // 不能和 action 共用一个 try，否则会把成功的操作报成失败。
  let refreshError = null;
  try {
    // refresh 可为函数：登录成功后按 authorized 决定是否 force 拉频道/群列表。
    const refresh =
      typeof options.refresh === "function"
        ? options.refresh(result)
        : (options.refresh ?? "all");
    if (refresh === "status") {
      await loadStatusOnly();
    } else if (refresh === "force") {
      await loadAll({ force: true });
    } else if (refresh !== false && refresh !== "none") {
      await loadAll();
    }
  } catch (error) {
    refreshError = error;
    console.warn("Post-action refresh failed:", error);
  }

  const doneText = result?.message || doneMessage;
  showToast(refreshError ? `${doneText}（页面刷新失败：${refreshError.message}）` : doneText);
  return result;
}

export async function withButtonLoading(button, label, action, doneMessage, options = {}) {
  const originalText = button.textContent;
  button.disabled = true;
  button.textContent = label;
  try {
    return await withAction(action, doneMessage, options);
  } finally {
    button.disabled = false;
    button.textContent = originalText;
  }
}

export async function enterApp() {
  if (els.authScreen) els.authScreen.hidden = true;
  if (els.appShell) els.appShell.hidden = false;
  await loadAll();
}

export function bindCardPhysics(el) {
  if (!el || !window.gsap) return;
  if (el.dataset.physicsBound === "true") return;
  el.dataset.physicsBound = "true";

  el.addEventListener("mouseenter", () => {
    window.gsap.to(el, {
      y: -4,
      boxShadow: "0 22px 48px rgba(45, 118, 166, 0.16)",
      duration: 0.3,
      ease: "power2.out"
    });
  });

  el.addEventListener("mouseleave", () => {
    window.gsap.to(el, {
      y: 0,
      boxShadow: "var(--shadow)",
      scale: 1,
      duration: 0.3,
      ease: "power2.out"
    });
  });

  el.addEventListener("mousedown", () => {
    window.gsap.to(el, {
      scale: 0.98,
      duration: 0.1,
      ease: "power1.out"
    });
  });

  el.addEventListener("mouseup", () => {
    window.gsap.to(el, {
      scale: 1,
      duration: 0.25,
      ease: "back.out(2)"
    });
  });
}
