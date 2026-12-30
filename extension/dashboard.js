/* 小云雀创作工作台 · 浏览器扩展控制台 (dashboard.js)
 * 纯 textContent DOM 渲染，支持任务进程监控、双向配置同步、热重载脚本编辑与快速任务测试。
 */
"use strict";

let connCfg = { host: "127.0.0.1", port: 18765, token: "" };
let loadedConfig = null;
let settingsDirty = false;
let emergencyStopped = false;
let pollTimer = null;
let toastTimer = null;

function $(id) {
  return document.getElementById(id);
}

function showToast(msg, durationMs = 3200) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.classList.add("hidden");
  }, durationMs);
}

function apiBase() {
  return `http://${connCfg.host || "127.0.0.1"}:${connCfg.port || 18765}`;
}

async function apiFetch(path, options = {}) {
  const headers = Object.assign(
    {
      "Content-Type": "application/json",
      "X-Bridge-Token": connCfg.token || "",
    },
    options.headers || {}
  );
  const resp = await fetch(apiBase() + path, Object.assign({}, options, { headers }));
  const text = await resp.text();
  let data = null;
  try {
    data = JSON.parse(text);
  } catch (e) {
    data = { raw: text };
  }
  if (!resp.ok) {
    throw new Error((data && data.error) || `HTTP ${resp.status}`);
  }
  return data;
}

function applyTheme(theme) {
  const t = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", t);
  $("btn-theme").textContent = t === "dark" ? "浅色模式" : "深色模式";
  chrome.storage.local.set({ dashboard_theme: t }).catch(() => {});
}

async function initConnectionConfig() {
  const data = await chrome.storage.local.get([
    "bridge_host",
    "bridge_port",
    "bridge_token",
    "bridgeHost",
    "bridgePort",
    "bridgeToken",
    "dashboard_theme",
  ]);
  connCfg = {
    host: data.bridge_host || data.bridgeHost || "127.0.0.1",
    port: Number(data.bridge_port || data.bridgePort) || 18765,
    token: String(data.bridge_token || data.bridgeToken || "").trim(),
  };
  $("conn-host").value = connCfg.host;
  $("conn-port").value = String(connCfg.port);
  $("conn-token").value = connCfg.token;
  applyTheme(data.dashboard_theme || "light");
}

function fillConfigForm(cfg, onlyIfUnfocused = false) {
  if (!cfg || !cfg.agent_defaults) return;
  loadedConfig = cfg;
  if (onlyIfUnfocused && settingsDirty) return;
  const active = document.activeElement;
  const setVal = (id, v) => {
    const el = $(id);
    if (!el) return;
    if (onlyIfUnfocused && el === active) return;
    el.value = v === undefined || v === null ? "" : String(v);
  };
  const setChk = (id, v) => {
    const el = $(id);
    if (!el) return;
    if (onlyIfUnfocused && el === active) return;
    el.checked = Boolean(v);
  };

  const a = cfg.agent_defaults || {};
  const b = cfg.bridge || {};
  const p = cfg.paths || {};

  setVal("cfg-agent-model", a.agent_model);
  setVal("cfg-image-model", a.image_model);
  setVal("cfg-video-model", a.video_model);
  setVal("cfg-image-ratio", a.image_ratio);
  setVal("cfg-image-res", a.image_resolution);
  setVal("cfg-video-ratio", a.video_ratio);
  setVal("cfg-video-res", a.video_resolution);
  setVal("cfg-audio-model", a.audio_model);
  setVal("cfg-mode", a.mode);

  setChk("cfg-disable-thinking", a.disable_thinking);
  setChk("cfg-disallow-skills", a.disallow_skills);
  setChk("cfg-allow-canvas", a.allow_canvas);
  setChk("cfg-allow-ffmpeg", a.allow_ffmpeg);
  setChk("cfg-auto-reject", a.auto_reject_suggestions);
  setChk("cfg-sticky-agent", a.sticky_single_agent);
  setChk("cfg-allow-video", b.allow_video_generation);

  setVal("cfg-poll-interval", a.poll_interval_seconds);
  setVal("cfg-task-timeout", a.task_timeout_seconds);
  setVal("cfg-max-replies", a.max_auto_replies);
  setVal("cfg-max-budget", b.max_image_budget_per_window);

  setVal("cfg-workspace-dir", p.workspace_dir);
  setVal("cfg-scripts-dir", p.scripts_dir);
  setVal("cfg-ffmpeg-path", p.ffmpeg_path);
  setVal("cfg-momentshift-path", p.momentshift_path);

  if (cfg.ui && cfg.ui.theme && !onlyIfUnfocused) {
    applyTheme(cfg.ui.theme);
  }
}

function collectConfigFromForm() {
  const base = loadedConfig ? JSON.parse(JSON.stringify(loadedConfig)) : {
    bridge: {},
    agent_defaults: {},
    paths: {},
    ui: {},
  };
  base.agent_defaults.agent_model = $("cfg-agent-model").value.trim() || "GLM 5.3";
  base.agent_defaults.image_model = $("cfg-image-model").value.trim();
  base.agent_defaults.video_model = $("cfg-video-model").value.trim();
  base.agent_defaults.image_ratio = $("cfg-image-ratio").value.trim();
  base.agent_defaults.image_resolution = $("cfg-image-res").value.trim();
  base.agent_defaults.video_ratio = $("cfg-video-ratio").value.trim();
  base.agent_defaults.video_resolution = $("cfg-video-res").value.trim();
  base.agent_defaults.audio_model = $("cfg-audio-model").value.trim();
  base.agent_defaults.mode = $("cfg-mode").value.trim() || "Agent模式";

  base.agent_defaults.disable_thinking = $("cfg-disable-thinking").checked;
  base.agent_defaults.disallow_skills = $("cfg-disallow-skills").checked;
  base.agent_defaults.allow_canvas = $("cfg-allow-canvas").checked;
  base.agent_defaults.allow_ffmpeg = $("cfg-allow-ffmpeg").checked;
  base.agent_defaults.auto_reject_suggestions = $("cfg-auto-reject").checked;
  base.agent_defaults.sticky_single_agent = $("cfg-sticky-agent").checked;
  base.bridge.allow_video_generation = $("cfg-allow-video").checked;

  base.agent_defaults.poll_interval_seconds = Number($("cfg-poll-interval").value) || 5;
  base.agent_defaults.task_timeout_seconds = Number($("cfg-task-timeout").value) || 600;
  base.agent_defaults.max_auto_replies = Number($("cfg-max-replies").value) || 4;
  base.bridge.max_image_budget_per_window = Number($("cfg-max-budget").value) || 30;

  base.paths.workspace_dir = $("cfg-workspace-dir").value.trim() || "workspace";
  base.paths.scripts_dir = $("cfg-scripts-dir").value.trim() || "scripts";
  base.paths.ffmpeg_path = $("cfg-ffmpeg-path").value.trim() || "ffmpeg";
  base.paths.momentshift_path = $("cfg-momentshift-path").value.trim();

  base.ui.theme = document.documentElement.getAttribute("data-theme") || "light";
  return base;
}

function renderAgents(agents) {
  const tbody = $("agents-tbody");
  tbody.textContent = "";
  if (!Array.isArray(agents) || agents.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 7;
    td.style.color = "var(--muted)";
    td.textContent = "当前尚无活跃 Agent 窗口。通过 CLI 运行 XYQ-Studio.exe run --agent <ID> 或在「快速任务派发」发起任务后，将自动创建隔离窗口。";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  for (const ag of agents) {
    const tr = document.createElement("tr");

    const tdId = document.createElement("td");
    tdId.style.fontWeight = "700";
    tdId.textContent = ag.agent_id || "-";
    tr.appendChild(tdId);

    const tdSt = document.createElement("td");
    const pill = document.createElement("span");
    pill.className = "pill " + (ag.status === "running" ? "warn" : ag.status === "detached" ? "err" : "ok");
    pill.textContent = ag.status || "idle";
    tdSt.appendChild(pill);
    tr.appendChild(tdSt);

    const tdWin = document.createElement("td");
    tdWin.textContent = `win=${ag.window_id || 0} / tab=${ag.tab_id || 0}`;
    tr.appendChild(tdWin);

    const tdThread = document.createElement("td");
    tdThread.textContent = ag.thread_id || "未绑定";
    tr.appendChild(tdThread);

    const tdTask = document.createElement("td");
    tdTask.textContent = ag.active_summary || ag.current_task || ag.last_error || "待命";
    tr.appendChild(tdTask);

    const tdCount = document.createElement("td");
    tdCount.textContent = `${ag.task_count ?? ag.completed_tasks ?? 0} / ${ag.auto_replies || 0}`;
    tr.appendChild(tdCount);

    const tdOps = document.createElement("td");
    const btnReset = document.createElement("button");
    btnReset.className = "btn sm";
    btnReset.textContent = "重置会话";
    btnReset.addEventListener("click", async () => {
      try {
        await apiFetch("/api/agent/reset", {
          method: "POST",
          body: JSON.stringify({ agent_id: ag.agent_id }),
        });
        showToast(`已重置 Agent [${ag.agent_id}] 粘性会话`);
        refreshDashboard();
      } catch (e) {
        showToast("重置失败: " + e.message);
      }
    });

    const btnClose = document.createElement("button");
    btnClose.className = "btn sm danger";
    btnClose.style.marginLeft = "6px";
    btnClose.textContent = "关闭窗口";
    btnClose.addEventListener("click", async () => {
      try {
        await apiFetch("/api/agent/close", {
          method: "POST",
          body: JSON.stringify({ agent_id: ag.agent_id }),
        });
        showToast(`已关闭 Agent [${ag.agent_id}] 独立窗口`);
        refreshDashboard();
      } catch (e) {
        showToast("关闭失败: " + e.message);
      }
    });

    tdOps.appendChild(btnReset);
    tdOps.appendChild(btnClose);
    tr.appendChild(tdOps);
    tbody.appendChild(tr);
  }
}

function renderLogs(logs) {
  const box = $("logs-list");
  box.textContent = "";
  if (!Array.isArray(logs) || logs.length === 0) {
    box.textContent = "暂无日志。";
    return;
  }
  const recent = logs.slice(-80).reverse();
  for (const item of recent) {
    const row = document.createElement("div");
    row.className = "log-row";

    const t = document.createElement("span");
    t.className = "log-time";
    t.textContent = item.time || "";

    const lvl = document.createElement("span");
    lvl.className = "log-lvl " + (item.level || "info");
    lvl.textContent = item.level || "info";

    const src = document.createElement("span");
    src.className = "log-src";
    src.textContent = `[${item.source || "sys"}]`;

    const msg = document.createElement("span");
    msg.textContent = item.message || "";

    row.appendChild(t);
    row.appendChild(lvl);
    row.appendChild(src);
    row.appendChild(msg);
    box.appendChild(row);
  }
}

async function refreshDashboard() {
  try {
    const [status, cfgResp, logsResp] = await Promise.all([
      apiFetch("/api/status"),
      apiFetch("/api/config"),
      apiFetch("/api/logs"),
    ]);

    emergencyStopped = Boolean(status.emergency_stopped);
    const pill = $("conn-pill");
    pill.className = "pill";
    if (emergencyStopped) {
      pill.textContent = "已紧急停止";
      pill.classList.add("err");
    } else if (status.connected) {
      pill.textContent = "已连接后端";
      pill.classList.add("ok");
    } else {
      pill.textContent = "后端在线 / 插件未连";
      pill.classList.add("warn");
    }
    $("btn-stop-toggle").textContent = emergencyStopped ? "解除停止" : "紧急停止";

    const ext = status.extension || {};
    $("kpi-conn").textContent = status.connected ? "在线" : "待连接";
    $("kpi-ext-ver").textContent = `扩展 v${ext.extension_version || "-"} · 端口 ${status.port || connCfg.port}`;

    $("kpi-credits").textContent =
      typeof ext.credits === "number" ? `${ext.credits} 积分` : "未读取";
    $("kpi-login").textContent = ext.logged_in ? "已登录小云雀" : "请在浏览器登录小云雀";

    const cfg = cfgResp && cfgResp.config ? cfgResp.config : null;
    if (cfg) {
      $("kpi-model").textContent = (cfg.agent_defaults && cfg.agent_defaults.agent_model) || "GLM 5.3";
      $("kpi-policy").textContent =
        cfg.agent_defaults && cfg.agent_defaults.disallow_skills
          ? "纯执行器 · 禁技能 · 拒建议"
          : "自定义执行策略";
      fillConfigForm(cfg, true);
    }

    const agents = Array.isArray(status.agents) ? status.agents : [];
    $("kpi-agents").textContent = String(agents.length);
    $("kpi-script-ver").textContent = `脚本: ${status.script_version || "-"}`;

    renderAgents(agents);
    renderLogs(logsResp && logsResp.logs);
  } catch (e) {
    const pill = $("conn-pill");
    pill.className = "pill err";
    pill.textContent = "无法连接后端 CLI";
    $("kpi-conn").textContent = "离线";
    $("kpi-ext-ver").textContent = e.message;
  }
}

async function loadScriptsEditor() {
  try {
    const resp = await apiFetch("/api/scripts");
    const b = resp && resp.bundle;
    if (!b) return;
    $("ed-selectors").value = b.selectors_raw || "";
    $("ed-driver").value = b.driver_js || "";
    $("scripts-meta").textContent = `版本 ${b.version || "-"} · 更新于 ${b.loaded_at || "-"}`;
  } catch (e) {
    showToast("读取脚本失败: " + e.message);
  }
}

function bindEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-tab");
      document.querySelectorAll(".nav-item").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $("tab-" + target).classList.add("active");
      if (target === "scripts") {
        loadScriptsEditor();
      } else if (target === "settings") {
        if (!settingsDirty) {
          apiFetch("/api/config")
            .then((r) => r && r.config && fillConfigForm(r.config, false))
            .catch(() => {});
        } else {
          showToast("当前有未保存的配置修改，请先保存或“从后端重载”");
        }
      }
    });
  });

  const settingsPanel = $("tab-settings");
  if (settingsPanel) {
    settingsPanel.querySelectorAll("input, select, textarea").forEach((el) => {
      el.addEventListener("input", () => {
        settingsDirty = true;
      });
      el.addEventListener("change", () => {
        settingsDirty = true;
      });
    });
  }

  $("btn-theme").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    const next = cur === "dark" ? "light" : "dark";
    applyTheme(next);
    if (loadedConfig) {
      loadedConfig.ui = Object.assign({}, loadedConfig.ui, { theme: next });
      apiFetch("/api/config", { method: "PUT", body: JSON.stringify(loadedConfig) }).catch(() => {});
    }
  });

  $("btn-conn-save").addEventListener("click", async () => {
    connCfg = {
      host: $("conn-host").value.trim() || "127.0.0.1",
      port: Number($("conn-port").value.trim()) || 18765,
      token: $("conn-token").value.trim(),
    };
    await chrome.runtime.sendMessage({
      type: "POPUP_SAVE_AND_RECONNECT",
      host: connCfg.host,
      port: connCfg.port,
      token: connCfg.token,
    });
    showToast("已保存连接参数并触发重连");
    setTimeout(refreshDashboard, 800);
  });

  $("btn-reload-scripts").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/scripts/reload", { method: "POST", body: "{}" });
      showToast(`脚本热重载成功 (${res.version || "ok"})`);
      refreshDashboard();
    } catch (e) {
      showToast("热重载失败: " + e.message);
    }
  });

  $("btn-stop-toggle").addEventListener("click", async () => {
    const next = !emergencyStopped;
    try {
      await apiFetch(next ? "/api/stop" : "/api/resume", { method: "POST", body: "{}" });
      showToast(next ? "已触发全局紧急停止" : "已解除紧急停止");
      refreshDashboard();
    } catch (e) {
      showToast("操作失败: " + e.message);
    }
  });

  $("btn-refresh-now").addEventListener("click", refreshDashboard);

  $("btn-clear-logs").addEventListener("click", async () => {
    try {
      await apiFetch("/api/logs/clear", { method: "POST", body: "{}" });
      renderLogs([]);
      showToast("日志已清空");
    } catch (e) {
      showToast("清空失败: " + e.message);
    }
  });

  $("btn-cfg-reload").addEventListener("click", async () => {
    try {
      const r = await apiFetch("/api/config");
      if (r && r.config) {
        settingsDirty = false;
        fillConfigForm(r.config, false);
        showToast("已从后端重新载入配置");
      }
    } catch (e) {
      showToast("重载配置失败: " + e.message);
    }
  });

  $("btn-cfg-save").addEventListener("click", async () => {
    try {
      if (!loadedConfig) {
        const r = await apiFetch("/api/config");
        if (!r || !r.config) throw new Error("后端未返回有效配置");
        fillConfigForm(r.config, false);
      }
      const next = collectConfigFromForm();
      const r = await apiFetch("/api/config", {
        method: "PUT",
        body: JSON.stringify(next),
      });
      if (r && r.config) {
        settingsDirty = false;
        fillConfigForm(r.config, false);
      }
      showToast("配置已保存至 config.json 并完成双向同步");
      refreshDashboard();
    } catch (e) {
      showToast("保存配置失败: " + e.message);
    }
  });

  $("btn-scripts-load").addEventListener("click", async () => {
    try {
      await apiFetch("/api/scripts/reload", { method: "POST", body: "{}" });
      showToast("已从磁盘重新读取并热重载脚本");
    } catch (e) {
      showToast("重新读取脚本失败: " + e.message);
    }
    loadScriptsEditor();
  });

  $("btn-scripts-save-sel").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/scripts/save", {
        method: "POST",
        body: JSON.stringify({
          name: "xyq_selectors.json",
          content: $("ed-selectors").value,
        }),
      });
      showToast(`xyq_selectors.json 已保存并热重载 (${res.version || "ok"})`);
      loadScriptsEditor();
    } catch (e) {
      showToast("保存 selectors 失败: " + e.message);
    }
  });

  $("btn-scripts-save-drv").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/scripts/save", {
        method: "POST",
        body: JSON.stringify({
          name: "xyq_driver.js",
          content: $("ed-driver").value,
        }),
      });
      showToast(`xyq_driver.js 已保存并热重载 (${res.version || "ok"})`);
      loadScriptsEditor();
    } catch (e) {
      showToast("保存 driver 失败: " + e.message);
    }
  });

  $("btn-inspect-dom").addEventListener("click", async () => {
    $("qr-output").textContent = "正在执行 inspect_dom…";
    try {
      const res = await apiFetch("/api/dispatch", {
        method: "POST",
        body: JSON.stringify({ action: "inspect_dom", payload: {} }),
      });
      $("qr-output").textContent = JSON.stringify(res, null, 2);
    } catch (e) {
      $("qr-output").textContent = "执行失败: " + e.message;
    }
  });

  $("btn-qr-run").addEventListener("click", async () => {
    const prompt = $("qr-prompt").value.trim();
    if (!prompt) {
      showToast("请先输入执行提示词");
      return;
    }
    $("qr-output").textContent = "任务已派发至小云雀 Agent 窗口，等待执行完成…";
    try {
      const ratio = $("qr-ratio").value.trim();
      const res = await apiFetch("/api/agent/run", {
        method: "POST",
        body: JSON.stringify({
          agent_id: $("qr-agent").value.trim() || "studio_ui",
          kind: $("qr-kind").value,
          prompt,
          image_ratio: ratio,
          video_ratio: ratio,
          new_session: $("qr-new-session").checked,
        }),
      });
      $("qr-output").textContent = JSON.stringify(res, null, 2);
      showToast(res.ok ? "任务执行完成" : "任务执行异常");
      refreshDashboard();
    } catch (e) {
      $("qr-output").textContent = "任务失败: " + e.message;
      showToast("派发失败: " + e.message);
    }
  });

  // Listen for real-time bidirectional config sync triggered by CLI (XYQ-Studio.exe config set)
  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "STUDIO_CONFIG_UPDATED" && msg.config) {
      const b = msg.config.bridge || {};
      const nextHost = String(b.host || connCfg.host || "127.0.0.1");
      const nextPort = Number(b.port) || connCfg.port;
      if (nextHost !== connCfg.host || nextPort !== connCfg.port) {
        connCfg.host = nextHost;
        connCfg.port = nextPort;
        if ($("conn-host") && document.activeElement !== $("conn-host")) $("conn-host").value = nextHost;
        if ($("conn-port") && document.activeElement !== $("conn-port")) $("conn-port").value = String(nextPort);
      }
      if (settingsDirty) {
        showToast("收到 CLI 配置变更，但当前有未保存修改；请先保存或点击“从后端重载”");
      } else {
        fillConfigForm(msg.config, true);
        showToast("已收到 CLI 配置变更并实时同步");
      }
      refreshDashboard();
    }
  });
}

(async function boot() {
  await initConnectionConfig();
  bindEvents();
  await refreshDashboard();
  pollTimer = setInterval(() => {
    if (!document.hidden) {
      refreshDashboard();
    }
  }, 2500);
})();
