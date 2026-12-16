import { store } from './store.js';
import { apiRequest } from './api.js';
import { escapeHtml, motionEnabled } from './utils.js';
import { els, showToast, withAction, loadStatusOnly } from './context.js';

function runtimeStatusLabel(status) {
  if (status === "running") return "运行中";
  if (status === "success") return "完成";
  if (status === "failed") return "失败";
  if (status === "cancelled") return "已取消";
  return "未知";
}

function formatRuntimeTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (!Number.isNaN(date.getTime())) {
    return date.toLocaleTimeString("zh-CN", { hour12: false });
  }
  return String(value).replace("T", " ");
}

async function runButtonAction(button, action, doneMessage, options = {}) {
  if (!button || button.dataset.runtimeActionBusy === "true") return;
  const originalText = button.textContent;
  button.dataset.runtimeActionBusy = "true";
  button.disabled = true;
  if (options.loadingText) button.textContent = options.loadingText;
  try {
    await withAction(action, doneMessage, options);
  } finally {
    button.disabled = false;
    button.textContent = originalText;
    delete button.dataset.runtimeActionBusy;
  }
}

function bindRuntimeButton(button, handler) {
  if (!button || button.dataset.runtimeActionBound === "true") return;
  button.dataset.runtimeActionBound = "true";
  button.addEventListener("click", handler);
}

function bindEventOnce(element, eventName, key, handler) {
  if (!element || element.dataset[key] === "true") return;
  element.dataset[key] = "true";
  element.addEventListener(eventName, handler);
}

/* 数字滚动：数值变化时从旧值滚到新值，让指标卡"看得见变化" */
function animateMetricNumber(el, value) {
  const next = Number(value) || 0;
  const prevRaw = el.dataset.countValue;
  const prev = prevRaw == null ? null : Number(prevRaw);
  el.dataset.countValue = String(next);
  if (!motionEnabled() || prev == null || !Number.isFinite(prev) || prev === next) {
    el.textContent = String(next);
    return;
  }
  if (el._countTween) el._countTween.kill();
  const state = { value: prev };
  el._countTween = window.gsap.to(state, {
    value: next,
    duration: 0.4,
    ease: "power3.out",
    onUpdate: () => {
      el.textContent = String(Math.round(state.value));
    },
  });
}

export function renderRuntimeOperations(runtime) {
  const operations = Array.isArray(runtime.operations) ? runtime.operations : [];
  const active = operations.find((operation) => operation.status === "running");
  const isPaused = Boolean(runtime.paused);
  const hasSendBusy = Boolean(runtime.send_busy || runtime.global_send_busy);
  const busyNotes = [];
  if (runtime.capture_busy) busyNotes.push(isPaused ? "正在停止频道抓取" : "有频道正在抓取");
  if (hasSendBusy) busyNotes.push(isPaused ? "正在停止当前发送任务" : "发送任务正在执行，定时发送会自动跳过本轮");
  if (runtime.active_web_operations) busyNotes.push(`${runtime.active_web_operations} 个 Web 操作运行中`);

  if (els.runtimeMessage) {
    if (isPaused) {
      els.runtimeMessage.textContent = busyNotes.length
        ? `已暂停抓取与发送，${busyNotes.join("，")}`
        : "已暂停抓取与发送。";
    } else if (active) {
      els.runtimeMessage.textContent = `${active.label}：${active.message || "正在执行。"}`;
    } else if (busyNotes.length) {
      els.runtimeMessage.textContent = busyNotes.join("，");
    } else {
      els.runtimeMessage.textContent = "手动触发、暂停或恢复转发任务。";
    }
  }

  if (els.runtimeState) {
    const stateNotes = isPaused ? ["已暂停", ...busyNotes] : busyNotes;
    els.runtimeState.innerHTML = stateNotes.length
      ? stateNotes.map((note) => `<span class="runtime-chip active">${escapeHtml(note)}</span>`).join("")
      : '<span class="runtime-chip">当前没有 Web 运行任务</span>';
  }

  if (els.runtimeLog) {
    els.runtimeLog.innerHTML = operations.length
      ? operations
          .map((operation) => {
            const duration = Number.isFinite(operation.duration_ms)
              ? `${Math.max(1, Math.round(operation.duration_ms / 1000))}s`
              : "";
            const meta = [
              runtimeStatusLabel(operation.status),
              formatRuntimeTime(operation.finished_at || operation.started_at),
              duration,
            ].filter(Boolean).join(" · ");
            return `
              <div class="runtime-log-item ${escapeHtml(operation.status || "")}">
                <div>
                  <strong>${escapeHtml(operation.label || "运行任务")}</strong>
                  <span>${escapeHtml(operation.message || "")}</span>
                </div>
                <small>${escapeHtml(meta)}</small>
              </div>
            `;
          })
          .join("")
      : '<div class="list-empty"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10" /><polyline points="12 6 12 12 16 14" /></svg><span>暂无运行记录，Web 操作会显示在这里</span></div>';
  }
}

/* 队列列表增量更新与动画引擎：增量 Diff 更新 DOM 并驱动 GSAP 平滑动效 */
function updateQueueList(container, entries) {
  if (!container) return;

  if (!entries.length) {
    container.innerHTML = `<div class="list-empty"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14" /><polyline points="22 4 12 14.01 9 11.01" /></svg><span>队列已清空，暂无待发送消息</span></div>`;
    delete container.dataset.hasItems;
    return;
  }

  // If container had empty state or empty token, clear it first
  if (container.querySelector(".list-empty") || !container.dataset.hasItems) {
    container.replaceChildren();
    container.dataset.hasItems = "true";
  }

  const existingItems = Array.from(container.querySelectorAll(".queue-item"));
  const existingMap = new Map(existingItems.map(el => [el.dataset.channel, el]));
  const currentChannels = new Set(entries.map(([ch]) => ch));

  // 1. Remove obsolete items with fade-out animation
  existingItems.forEach((el) => {
    const ch = el.dataset.channel;
    if (!currentChannels.has(ch)) {
      if (window.gsap && motionEnabled()) {
        window.gsap.to(el, {
          opacity: 0,
          x: 15,
          duration: 0.3,
          ease: "power2.in",
          onComplete: () => el.remove()
        });
      } else {
        el.remove();
      }
    }
  });

  // 2. Add or update items
  let delay = 0;
  entries.forEach(([channel, count]) => {
    let el = existingMap.get(channel);
    if (el) {
      // Update existing item's count with rolling number animation
      const strong = el.querySelector("strong");
      const prevVal = Number(strong.textContent) || 0;
      const nextVal = Number(count) || 0;
      if (prevVal !== nextVal) {
        if (window.gsap && motionEnabled()) {
          const state = { value: prevVal };
          window.gsap.killTweensOf(strong);
          window.gsap.to(state, {
            value: nextVal,
            duration: 0.6,
            ease: "power2.out",
            onUpdate: () => {
              strong.textContent = String(Math.round(state.value));
            }
          });
        } else {
          strong.textContent = String(nextVal);
        }
      }
    } else {
      // Create new item
      el = document.createElement("div");
      el.className = "queue-item";
      el.dataset.channel = channel;
      el.innerHTML = `<span>${escapeHtml(channel)}</span><strong>${count}</strong>`;

      container.appendChild(el);

      // Animate new item entry
      if (window.gsap && motionEnabled()) {
        window.gsap.fromTo(el,
          { opacity: 0, x: -12 },
          { opacity: 1, x: 0, duration: 0.4, delay: delay, ease: "power2.out" }
        );
        delay += 0.05; // stagger delay
      }
    }
  });
}

function renderChannelHealth(health) {
  if (!els.channelHealthList) return;
  const entries = Object.entries(health || {});
  if (!entries.length) {
    els.channelHealthList.innerHTML = '<div class="diagnostic-empty">暂无频道健康记录</div>';
    return;
  }
  els.channelHealthList.innerHTML = entries
    .map(([channel, rawInfo]) => {
      const info = rawInfo && typeof rawInfo === "object" ? rawInfo : {};
      const status = String(info.status || "idle");
      const remaining = Math.max(0, Math.ceil(Number(info.flood_wait_remaining_sec) || 0));
      let label = "空闲";
      let tone = "neutral";
      if (status === "ok") {
        label = "正常";
        tone = "success";
      } else if (status === "flood_wait") {
        label = `限流冷却 ${remaining}s`;
        tone = "warning";
      } else if (status === "error") {
        label = "异常";
        tone = "danger";
      }
      const errorText = String(info.last_error || "").trim().slice(0, 120);
      return `
        <div class="health-item" data-health-channel="${escapeHtml(channel)}">
          <div class="health-item-main">
            <strong>${escapeHtml(channel)}</strong>
            <span class="status-pill ${tone}">${escapeHtml(label)}</span>
          </div>
          ${errorText ? `<small class="health-error">${escapeHtml(errorText)}</small>` : ""}
        </div>
      `;
    })
    .join("");
}

function renderCircuitList(circuits) {
  if (!els.circuitList) return;
  const entries = Object.entries(circuits || {});
  if (!entries.length) {
    els.circuitList.innerHTML = '<div class="diagnostic-empty">暂无开启或近期失败的 QQ 目标熔断</div>';
    return;
  }
  els.circuitList.innerHTML = entries
    .map(([target, rawInfo]) => {
      const info = rawInfo && typeof rawInfo === "object" ? rawInfo : {};
      const isOpen = Boolean(info.is_open);
      const failures = Number(info.consecutive_failures) || 0;
      const remaining = Math.max(0, Math.ceil(Number(info.remaining_sec) || 0));
      const label = isOpen ? `熔断中 ${remaining}s` : "近期失败";
      return `
        <div class="circuit-item" data-circuit-item="${escapeHtml(target)}">
          <div class="health-item-main">
            <strong>${escapeHtml(target)}</strong>
            <span class="status-pill ${isOpen ? "danger" : "warning"}">${escapeHtml(label)}</span>
          </div>
          <small class="health-error">连续失败 ${failures} 次${isOpen ? ` · 剩余 ${remaining}s` : ""}</small>
          <button class="btn btn-soft btn-small" type="button" data-reset-circuit="${escapeHtml(target)}">重置</button>
        </div>
      `;
    })
    .join("");
}

function renderQueueDetail(queue) {
  if (!els.queueDetailList) return;
  const items = Array.isArray(queue?.items) ? queue.items : [];
  const retryingItems = items.filter(
    (item) =>
      Number(item?.retry_count) > 0 ||
      Number(item?.retry_in_sec) > 0 ||
      Boolean(item?.last_error_type)
  );
  const displayItems = (retryingItems.length ? retryingItems : items).slice(0, 8);
  if (!displayItems.length) {
    els.queueDetailList.innerHTML = '<div class="diagnostic-empty">暂无待发送或重试中的队列项</div>';
    return;
  }
  els.queueDetailList.innerHTML = displayItems
    .map((item) => {
      const channel = String(item?.channel || "");
      const msgId = String(item?.id ?? "");
      const retryCount = Number(item?.retry_count) || 0;
      const retryIn = Math.max(0, Math.ceil(Number(item?.retry_in_sec) || 0));
      const errorType = String(item?.last_error_type || "").trim();
      const isRetrying = retryCount > 0 || retryIn > 0 || Boolean(errorType);
      const detailParts = [];
      if (errorType) detailParts.push(`原因: ${errorType}`);
      if (retryIn > 0) detailParts.push(`等待 ${retryIn}s`);
      if (!detailParts.length) detailParts.push("待发送");
      return `
        <div class="queue-detail-item ${isRetrying ? "is-retrying" : ""}">
          <div class="health-item-main">
            <strong>${escapeHtml(channel)} #${escapeHtml(msgId)}</strong>
            <span class="status-pill ${isRetrying ? "warning" : "success"}">${isRetrying ? `重试 ${retryCount} 次` : "待发送"}</span>
          </div>
          <small class="health-error">${escapeHtml(detailParts.join(" · "))}</small>
          <div class="queue-detail-actions">
            <button class="btn btn-soft btn-small" type="button" data-retry-queue="${escapeHtml(channel)}" data-retry-id="${escapeHtml(msgId)}">重试</button>
            <button class="btn btn-soft btn-small danger" type="button" data-remove-queue="${escapeHtml(channel)}" data-remove-id="${escapeHtml(msgId)}">移除</button>
          </div>
        </div>
      `;
    })
    .join("");
}

function syncDiagnosticOptions() {
  const config = store.state.config || {};
  const channelNames = [];
  const addChannel = (value) => {
    const text = String(value ?? "").trim();
    if (text && !channelNames.includes(text)) channelNames.push(text);
  };
  for (const channel of config.source_channels || []) {
    addChannel(channel?.channel_username);
  }
  for (const tgChannel of store.state.tgChannels || []) {
    addChannel(tgChannel?.username ?? tgChannel?.channel_username);
  }
  if (els.dryRunChannelOptions) {
    els.dryRunChannelOptions.innerHTML = channelNames
      .map((name) => `<option value="${escapeHtml(name)}"></option>`)
      .join("");
  }

  const targetLabels = new Map();
  const addTarget = (value, label = "") => {
    const text = String(value ?? "").trim();
    if (!text || targetLabels.has(text)) return;
    targetLabels.set(text, String(label || "").trim());
  };
  const rootTargets = config.target_qq_session;
  if (Array.isArray(rootTargets)) {
    rootTargets.forEach((target) => addTarget(target));
  } else if (typeof rootTargets === "string") {
    rootTargets.split(",").forEach((target) => addTarget(target));
  }
  for (const channel of config.source_channels || []) {
    const channelTargets = channel?.target_qq_sessions;
    if (Array.isArray(channelTargets)) {
      channelTargets.forEach((target) => addTarget(target));
    }
  }
  for (const group of store.state.qqGroups || []) {
    addTarget(group?.group_id, group?.group_name || "");
  }
  if (els.testSendTargetOptions) {
    els.testSendTargetOptions.innerHTML = Array.from(targetLabels.entries())
      .map(([value, label]) => `<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`)
      .join("");
  }
}

function renderDryRunResult(result) {
  if (!els.dryRunResult) return;
  const summary = result?.summary || {};
  const targets = result?.effective_targets || {};
  const qqTargets = Array.isArray(targets.qq) ? targets.qq.map(String) : [];
  const items = Array.isArray(result?.items) ? result.items : [];
  const metaParts = [
    `QQ：${qqTargets.length ? qqTargets.join("、") : "未设置"}`,
    `Telegram：${String(targets.telegram || "").trim() || "未设置"}`,
    `相册合并：${result?.album_merge ? "开启" : "关闭"}`,
  ];
  const note = String(result?.visual_filters_note || "").trim();
  const itemsHtml = items.length
    ? items
        .map((item) => {
          const filtered = item?.decision === "filtered";
          const reason = String(item?.reason || "规则命中");
          const badge = filtered ? `🚫 过滤 (${reason})` : "✅ 转发";
          const preview = String(item?.text_preview || "").trim();
          return `
            <div class="dryrun-item ${filtered ? "is-filtered" : ""}">
              <div class="health-item-main">
                <strong>${escapeHtml(badge)} #${escapeHtml(String(item?.id ?? ""))} [${escapeHtml(String(item?.type || "文字"))}]</strong>
                ${item?.monitored ? '<span class="status-pill warning">⚡ 监听命中</span>' : ""}
              </div>
              ${preview ? `<small>${escapeHtml(preview)}</small>` : ""}
            </div>
          `;
        })
        .join("")
    : '<div class="diagnostic-empty">没有可预览的消息</div>';
  els.dryRunResult.innerHTML = `
    <div class="dryrun-summary">
      <span class="status-pill info">共 ${Number(summary.total) || 0} 条</span>
      <span class="status-pill success">✅ 转发 ${Number(summary.would_forward) || 0}</span>
      <span class="status-pill warning">🚫 过滤 ${Number(summary.would_filter) || 0}</span>
      <span class="status-pill neutral">⚡ 监听命中 ${Number(summary.monitored_hits) || 0}</span>
    </div>
    <div class="dryrun-meta">${escapeHtml(metaParts.join(" · "))}</div>
    ${note ? `<div class="dryrun-note">${escapeHtml(note)}</div>` : ""}
    <div class="dryrun-items">${itemsHtml}</div>
  `;
}

async function handleResetCircuit(target, button) {
  const label = target === "all" ? "全部 QQ 目标" : target;
  const run = () => apiRequest("/api/runtime/reset-circuit", "POST", { target });
  if (button) {
    await runButtonAction(button, run, `已重置 ${label} 熔断。`, {
      refresh: "status",
      loadingText: "重置中",
    });
  } else {
    await withAction(run, `已重置 ${label} 熔断。`, { refresh: "status" });
  }
}

async function retryQueueItems(channel, msgId, button) {
  const payload = { send_now: true };
  if (channel) payload.channel = channel;
  if (msgId !== null && msgId !== undefined && msgId !== "") {
    payload.msg_id = Number(msgId);
  }
  const run = () => apiRequest("/api/runtime/retry-queue", "POST", payload);
  if (button) {
    await runButtonAction(button, run, "已重置重试退避并触发发送。", {
      refresh: "status",
      loadingText: "重试中",
    });
  } else {
    await withAction(run, "已重置重试退避并触发发送。", { refresh: "status" });
  }
}

async function runDryRunPreview() {
  const channel = String(els.dryRunChannelInput?.value || "").trim();
  if (!channel) {
    showToast("请填写要试跑的频道名。");
    return;
  }
  let limit = Number.parseInt(String(els.dryRunLimitInput?.value ?? "10"), 10);
  if (!Number.isFinite(limit)) limit = 10;
  limit = Math.max(1, Math.min(20, limit));
  if (els.dryRunLimitInput) els.dryRunLimitInput.value = String(limit);
  const button = els.runDryRunBtn;
  const originalText = button?.textContent || "";
  if (button) {
    button.disabled = true;
    button.textContent = "试跑中";
  }
  try {
    const result = await apiRequest("/api/runtime/dry-run", "POST", { channel, limit });
    renderDryRunResult(result);
  } catch (error) {
    const message = error?.message || "规则试跑失败。";
    if (els.dryRunResult) {
      els.dryRunResult.innerHTML = `<div class="diagnostic-error">${escapeHtml(message)}</div>`;
    }
    showToast(message);
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = originalText;
    }
  }
}

async function runTestSend() {
  const target = String(els.testSendTargetInput?.value || "").trim();
  if (!target) {
    showToast("请填写或选择 QQ 目标。");
    return;
  }
  if (!window.confirm(`确认向 QQ 目标 ${target} 发送测试消息？`)) return;
  const text = String(els.testSendTextInput?.value || "").trim();
  const button = els.runTestSendBtn;
  const originalText = button?.textContent || "";
  if (button) {
    button.disabled = true;
    button.textContent = "发送中";
  }
  try {
    const result = await apiRequest("/api/runtime/test-send", "POST", { target, text });
    const resolved = String(result?.target || target);
    const messageIds = Array.isArray(result?.message_ids) ? result.message_ids : [];
    if (els.testSendResult) {
      els.testSendResult.innerHTML = `<div class="diagnostic-success">✅ 已发送至 ${escapeHtml(resolved)}（消息 ID 数 ${messageIds.length}）</div>`;
    }
    showToast("测试消息已发送。");
    loadStatusOnly().catch(() => {});
  } catch (error) {
    const message = error?.message || "测试消息发送失败。";
    if (els.testSendResult) {
      els.testSendResult.innerHTML = `<div class="diagnostic-error">${escapeHtml(message)}</div>`;
    }
    showToast(message);
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = originalText;
    }
  }
}

export function renderStatus() {
  const status = store.state.status || {};
  const telegram = status.telegram || {};
  const runtime = status.runtime || {};
  const queue = status.queue || {};
  const me = telegram.me;

  if (els.telegramStatus) {
    let dotClass = "danger";
    let text = "未连接";
    if (telegram.session_invalid) {
      dotClass = "danger";
      text = "授权已失效，请重新登录";
    } else if (telegram.authorized) {
      dotClass = "success";
      text = `已授权${me?.username ? ` @${me.username}` : ""}`;
    } else if (telegram.connected) {
      dotClass = "warning";
      text = "已连接，未授权";
    }
    els.telegramStatus.innerHTML = `<span class="status-badge"><span class="status-dot ${dotClass}"></span>${escapeHtml(text)}</span>`;
  }
  if (els.schedulerStatus) {
    let dotClass = "danger";
    let text = "未启动";
    if (runtime.scheduler_running) {
      if (runtime.paused) {
        dotClass = "warning";
        text = "已暂停";
      } else {
        dotClass = "success";
        text = "运行中";
      }
    }
    els.schedulerStatus.innerHTML = `<span class="status-badge"><span class="status-dot ${dotClass}"></span>${escapeHtml(text)}</span>`;
  }
  if (els.channelCount) {
    animateMetricNumber(els.channelCount, status.channels?.count ?? 0);
  }
  if (els.queueCount) {
    animateMetricNumber(els.queueCount, queue.total ?? 0);
  }

  const stats = status.stats || {};
  if (els.statsForwardSuccess) {
    animateMetricNumber(els.statsForwardSuccess, stats.forward_success ?? 0);
  }
  if (els.statsForwardFailed) {
    animateMetricNumber(els.statsForwardFailed, stats.forward_failed ?? 0);
  }
  if (els.statsAcked) {
    animateMetricNumber(els.statsAcked, stats.acked_messages ?? 0);
  }
  if (els.statsDeferred) {
    animateMetricNumber(els.statsDeferred, stats.deferred_messages ?? 0);
  }
  if (els.statsForwardAttempts) {
    animateMetricNumber(els.statsForwardAttempts, stats.forward_attempts ?? 0);
  }
  if (els.statsFailedKeep) {
    animateMetricNumber(els.statsFailedKeep, stats.failed_messages ?? 0);
  }
  if (els.statsLastReset) {
    const resetAt = String(stats.last_reset || "").trim();
    els.statsLastReset.textContent = resetAt ? `统计起点 ${resetAt}` : "统计起点 —";
  }
  if (els.statsResetHint) {
    els.statsResetHint.textContent = "进程内累计计数；插件重启后清零。";
  }

  renderRuntimeOperations(runtime);

  if (els.queueList) {
    const entries = Object.entries(queue.by_channel || {});
    updateQueueList(els.queueList, entries);
  }
  renderChannelHealth(status.channels?.health || {});
  renderCircuitList(status.qq_circuits || {});
  renderQueueDetail(queue);
  syncDiagnosticOptions();

  if (motionEnabled()) {
    const dots = document.querySelectorAll(".metric-card .status-dot.success, .metric-card .status-dot.warning");
    if (dots.length) {
      window.gsap.killTweensOf(dots);
      window.gsap.to(dots, {
        scale: 1.25,
        opacity: 0.7,
        duration: 1.2,
        repeat: -1,
        yoyo: true,
        ease: "power1.inOut"
      });
    }
  }
}

export function initOverview() {
  bindRuntimeButton(els.runCheckBtn, () =>
    runButtonAction(
      els.runCheckBtn,
      () => apiRequest("/api/runtime/check", "POST"),
      "已开始后台执行。",
      { refresh: "status", loadingText: "执行中" }
    )
  );
  bindRuntimeButton(els.pauseBtn, () =>
    runButtonAction(
      els.pauseBtn,
      () => apiRequest("/api/runtime/pause", "POST"),
      "已暂停。",
      { refresh: "status", loadingText: "暂停中" }
    )
  );
  bindRuntimeButton(els.resumeBtn, () =>
    runButtonAction(
      els.resumeBtn,
      () => apiRequest("/api/runtime/resume", "POST"),
      "已恢复。",
      { refresh: "status", loadingText: "恢复中" }
    )
  );
  bindRuntimeButton(els.clearQueueBtn, () => {
    if (!window.confirm("确认清空全部待发送队列？")) return;
    runButtonAction(
      els.clearQueueBtn,
      () => apiRequest("/api/runtime/clear-queue", "POST", { target: "all" }),
      "队列已清空。",
      { refresh: "status", loadingText: "清空中" }
    );
  });
  bindRuntimeButton(els.resetAllCircuitsBtn, () =>
    handleResetCircuit("all", els.resetAllCircuitsBtn)
  );
  bindRuntimeButton(els.retryAllQueueBtn, () =>
    retryQueueItems("", null, els.retryAllQueueBtn)
  );
  bindRuntimeButton(els.runDryRunBtn, () => runDryRunPreview());
  bindRuntimeButton(els.runTestSendBtn, () => runTestSend());

  bindEventOnce(els.circuitList, "click", "overviewBound", (event) => {
    const button = event.target.closest("[data-reset-circuit]");
    if (!button) return;
    const target = button.dataset.resetCircuit || "";
    if (!target) return;
    handleResetCircuit(target, button);
  });
  bindEventOnce(els.queueDetailList, "click", "overviewBound", (event) => {
    const retryButton = event.target.closest("[data-retry-queue]");
    if (retryButton) {
      const channel = retryButton.dataset.retryQueue || "";
      const msgId = retryButton.dataset.retryId || "";
      retryQueueItems(channel, msgId, retryButton);
      return;
    }
    const removeButton = event.target.closest("[data-remove-queue]");
    if (!removeButton) return;
    const channel = removeButton.dataset.removeQueue || "";
    const msgId = removeButton.dataset.removeId || "";
    if (!channel || !msgId) return;
    if (!window.confirm(`确认从队列移除 ${channel} #${msgId}？`)) return;
    runButtonAction(
      removeButton,
      () =>
        apiRequest("/api/runtime/remove-queue-item", "POST", {
          channel,
          msg_id: Number(msgId),
        }),
      "已移除待发送消息。",
      { refresh: "status", loadingText: "移除中" }
    );
  });

  // subscribe to store changes to re-render status
  let lastStatus = store.state.status;
  store.subscribe((state) => {
    if (state.status === lastStatus) return;
    lastStatus = state.status;
    renderStatus();
  });
}
