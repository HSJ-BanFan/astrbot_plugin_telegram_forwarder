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

  // subscribe to store changes to re-render status
  let lastStatus = store.state.status;
  store.subscribe((state) => {
    if (state.status === lastStatus) return;
    lastStatus = state.status;
    renderStatus();
  });
}
