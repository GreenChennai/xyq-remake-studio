"use strict";

const els = {
  pill: document.getElementById("state-pill"),
  btnDashboard: document.getElementById("btn-dashboard"),
  agentModel: document.getElementById("agent-model"),
  scriptVer: document.getElementById("script-ver"),
  usReady: document.getElementById("us-ready"),
  tabCount: document.getElementById("tab-count"),
  host: document.getElementById("host"),
  port: document.getElementById("port"),
  token: document.getElementById("token"),
  btnSave: document.getElementById("btn-save"),
  btnReload: document.getElementById("btn-reload"),
  btnStop: document.getElementById("btn-stop"),
  btnRefresh: document.getElementById("btn-refresh"),
  msg: document.getElementById("msg"),
};

let currentStopped = false;

async function sendRuntimeMessage(msg) {
  try {
    return await chrome.runtime.sendMessage(msg);
  } catch (e) {
    return { ok: false, error: String((e && e.message) || e) };
  }
}

function setMsg(text) {
  els.msg.textContent = text || "";
}

async function refresh() {
  const resp = await sendRuntimeMessage({ type: "POPUP_GET_STATUS" });
  if (!resp || !resp.ok) {
    setMsg("无法获取扩展状态" + (resp && resp.error ? "：" + resp.error : ""));
    return;
  }
  currentStopped = Boolean(resp.emergency_stopped);
  els.pill.className = "pill";
  if (currentStopped) {
    els.pill.textContent = "已紧急停止";
    els.pill.classList.add("err");
  } else if (resp.state === "connected") {
    els.pill.textContent = "已连接";
    els.pill.classList.add("ok");
  } else if (resp.state === "connecting") {
    els.pill.textContent = "连接中";
  } else {
    els.pill.textContent = "未连接";
    els.pill.classList.add("err");
  }

  const syncedModel =
    resp.studio_config &&
    resp.studio_config.agent_defaults &&
    resp.studio_config.agent_defaults.agent_model;
  els.agentModel.textContent = syncedModel || "GLM 5.3";
  els.scriptVer.textContent = resp.script_version || "未同步";
  els.usReady.textContent = resp.user_scripts_ready ? "已就绪 (Layer B)" : "仅配置热重载 (Layer A)";
  els.tabCount.textContent = String((resp.tabs || []).length);

  if (!els.host.value) els.host.value = resp.host || "127.0.0.1";
  if (!els.port.value) els.port.value = String(resp.port || 18765);
  if (!els.token.value) els.token.value = resp.token || "";

  els.btnStop.textContent = currentStopped ? "恢复运行" : "紧急停止";
  if (resp.last_error) {
    setMsg(resp.last_error);
  }
}

els.btnDashboard.addEventListener("click", async () => {
  await sendRuntimeMessage({ type: "OPEN_DASHBOARD" });
  window.close();
});

els.btnSave.addEventListener("click", async () => {
  setMsg("正在保存并重新连接...");
  const resp = await sendRuntimeMessage({
    type: "POPUP_SAVE_AND_RECONNECT",
    host: els.host.value.trim() || "127.0.0.1",
    port: Number(els.port.value.trim()) || 18765,
    token: els.token.value.trim(),
  });
  setMsg(resp && resp.ok ? "已触发重连" : "保存失败" + (resp && resp.error ? "：" + resp.error : ""));
  setTimeout(refresh, 700);
});

els.btnReload.addEventListener("click", async () => {
  setMsg("正在请求 Go 服务热重载脚本...");
  const resp = await sendRuntimeMessage({ type: "POPUP_RELOAD_SCRIPTS" });
  if (resp && resp.ok) {
    setMsg("热重载成功：" + ((resp.data && resp.data.version) || "已同步"));
  } else {
    setMsg("热重载失败：" + ((resp && resp.error) || "请确认 Go 服务在线"));
  }
  setTimeout(refresh, 500);
});

els.btnStop.addEventListener("click", async () => {
  const next = !currentStopped;
  const resp = await sendRuntimeMessage({ type: "POPUP_EMERGENCY_STOP", stopped: next });
  if (resp && resp.ok) {
    setMsg(next ? "已触发紧急停止" : "已恢复运行");
  } else {
    setMsg("操作失败" + (resp && resp.error ? "：" + resp.error : ""));
  }
  setTimeout(refresh, 400);
});

els.btnRefresh.addEventListener("click", refresh);

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "STUDIO_CONFIG_UPDATED") {
    refresh();
  }
});

refresh();
