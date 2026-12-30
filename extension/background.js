/* 小云雀 Bridge 中继 v3.1 — MV3 Service Worker (background.js)
 *
 * 核心职责：
 *  1. 维持与本地纯后端 Go 服务 (ws://127.0.0.1:<port>/ws?token=...) 的长连接与保活重连
 *  2. 双向配置同步：接收 Go 后端推送的 hello_ack.config 与 config_sync，写入 storage 并实时广播至控制台 UI
 *  3. 多 Agent 独立窗口隔离调度：open_agent_window / close_window / navigate_tab / list_tabs
 *  4. 双层热重载：Layer A (selectors JSON) + Layer B (chrome.userScripts driver JS)
 *  5. 严格按 tab_id 路由指令，绝不抢占其他 Agent 窗口焦点
 */
"use strict";

const EXT_VERSION = "3.1.0";
const DEFAULT_HOST = "127.0.0.1";
const DEFAULT_PORT = 18765;
const KEEPALIVE_ALARM = "xyq_bridge_keepalive_v3";
const XYQ_HOME_URL = "https://www.xiaoyunque.com/home?tab_name=home";
const XYQ_URL_PATTERNS = ["https://www.xiaoyunque.com/*", "https://xiaoyunque.com/*"];

let ws = null;
let wsState = "disconnected";
let reconnectTimer = null;
let reconnectDelayMs = 1500;
let emergencyStopped = false;
let currentBundle = null;
let studioConfig = null;
let userScriptsReady = false;
let lastError = "";
let lastConnectedAt = "";
let connectingPromise = null;
let bundleChain = Promise.resolve();
let lastAppliedBundleKey = "";
let pendingBundleKey = "";

function isUserScriptsAvailable() {
  try {
    return typeof chrome.userScripts !== "undefined" && chrome.userScripts !== null;
  } catch (e) {
    return false;
  }
}

async function loadConfig() {
  const data = await chrome.storage.local.get([
    "bridge_host",
    "bridge_port",
    "bridge_token",
    "bridgeHost",
    "bridgePort",
    "bridgeToken",
    "script_bundle",
    "studio_config",
  ]);
  if (data.script_bundle && !currentBundle) {
    currentBundle = data.script_bundle;
  }
  if (data.studio_config && !studioConfig) {
    studioConfig = data.studio_config;
  }
  const host = data.bridge_host || data.bridgeHost || DEFAULT_HOST;
  const port = Number(data.bridge_port || data.bridgePort) || DEFAULT_PORT;
  const token = String(data.bridge_token || data.bridgeToken || "").trim();
  return { host, port, token };
}

async function saveConfig(cfg) {
  const host = cfg.host || DEFAULT_HOST;
  const port = Number(cfg.port) || DEFAULT_PORT;
  const token = String(cfg.token || "").trim();
  await chrome.storage.local.set({
    bridge_host: host,
    bridge_port: port,
    bridge_token: token,
    bridgeHost: host,
    bridgePort: port,
    bridgeToken: token,
  });
}

function triggerReconnect(delayMs = 800) {
  reconnectDelayMs = delayMs;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (ws) {
    const old = ws;
    ws = null;
    wsState = "disconnected";
    updateBadge();
    old.onopen = null;
    old.onmessage = null;
    old.onerror = null;
    old.onclose = null;
    try {
      old.close();
    } catch (e) {}
  }
  scheduleReconnect();
}

async function handleStudioConfigSync(cfg) {
  if (!cfg || typeof cfg !== "object") return;
  studioConfig = cfg;
  await chrome.storage.local.set({ studio_config: cfg });
  chrome.runtime.sendMessage({ type: "STUDIO_CONFIG_UPDATED", config: cfg }).catch(() => {});
  if (cfg.bridge && typeof cfg.bridge === "object") {
    const cur = await loadConfig();
    const nextHost = String(cfg.bridge.host || cur.host || DEFAULT_HOST);
    const nextPort = Number(cfg.bridge.port) || cur.port;
    if (nextHost !== cur.host || nextPort !== cur.port) {
      await saveConfig({ host: nextHost, port: nextPort, token: cur.token });
      triggerReconnect(800);
    }
  }
}

function sendWS(obj) {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    return false;
  }
  try {
    ws.send(JSON.stringify(obj));
    return true;
  } catch (e) {
    return false;
  }
}

function updateBadge() {
  try {
    if (emergencyStopped) {
      chrome.action.setBadgeText({ text: "STOP" });
      chrome.action.setBadgeBackgroundColor({ color: "#B83A3A" });
    } else if (wsState === "connected") {
      chrome.action.setBadgeText({ text: "ON" });
      chrome.action.setBadgeBackgroundColor({ color: "#3D7A5A" });
    } else if (wsState === "connecting") {
      chrome.action.setBadgeText({ text: "..." });
      chrome.action.setBadgeBackgroundColor({ color: "#C96442" });
    } else {
      chrome.action.setBadgeText({ text: "OFF" });
      chrome.action.setBadgeBackgroundColor({ color: "#6E6A63" });
    }
  } catch (e) {}
}

async function queryXYQTabs() {
  const tabs = await chrome.tabs.query({ url: XYQ_URL_PATTERNS });
  return tabs.map((t) => ({
    tab_id: t.id,
    window_id: t.windowId,
    url: t.url || "",
    title: t.title || "",
    active: Boolean(t.active),
  }));
}

function withTimeout(promise, ms, label) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(Object.assign(new Error((label || "operation") + " timeout (" + ms + "ms)"), { code: "TAB_TIMEOUT" }));
    }, ms);
    Promise.resolve(promise).then(
      (val) => {
        clearTimeout(timer);
        resolve(val);
      },
      (err) => {
        clearTimeout(timer);
        reject(err);
      }
    );
  });
}

async function ensureContentScript(tabId) {
  try {
    const resp = await withTimeout(chrome.tabs.sendMessage(tabId, { type: "XYQ_PING" }), 2500, "ping");
    if (resp && resp.pong) {
      return true;
    }
  } catch (e) {}
  try {
    await withTimeout(
      chrome.scripting.executeScript({
        target: { tabId },
        files: ["content_xyq.js"],
      }),
      4000,
      "inject_content_script"
    );
    return true;
  } catch (e) {
    return false;
  }
}

async function pushBundleToTab(tabId, bundle) {
  if (!bundle || !tabId) return { ok: false, reason: "no_bundle_or_tab" };
  await ensureContentScript(tabId);
  let layerA = false;
  let layerB = false;
  try {
    const resp = await withTimeout(
      chrome.tabs.sendMessage(tabId, {
        type: "XYQ_HOT_RELOAD_BUNDLE",
        bundle,
      }),
      3500,
      "push_bundle"
    );
    layerA = Boolean(resp && resp.ok);
  } catch (e) {
    layerA = false;
  }

  if (bundle.driver_js && isUserScriptsAvailable()) {
    try {
      if (typeof chrome.userScripts.execute === "function") {
        await withTimeout(
          chrome.userScripts.execute({
            target: { tabId },
            world: "MAIN",
            js: [{ code: bundle.driver_js }],
          }),
          3000,
          "user_scripts_execute"
        );
        layerB = true;
        userScriptsReady = true;
      }
    } catch (e) {
      layerB = false;
    }
  }
  return { ok: layerA, layer_a: layerA, layer_b: layerB };
}

async function doApplyScriptBundle(bundle) {
  currentBundle = bundle;
  await chrome.storage.local.set({ script_bundle: bundle });

  let registeredUserScript = false;
  if (bundle.driver_js && isUserScriptsAvailable()) {
    try {
      await withTimeout(chrome.userScripts.unregister({ ids: ["xyq_hot_driver"] }), 2000, "us_unregister").catch(() => {});
      await withTimeout(
        chrome.userScripts.register([
          {
            id: "xyq_hot_driver",
            matches: XYQ_URL_PATTERNS,
            js: [{ code: bundle.driver_js }],
            runAt: "document_idle",
            world: "MAIN",
          },
        ]),
        2500,
        "us_register"
      );
      registeredUserScript = true;
      userScriptsReady = true;
    } catch (e) {
      registeredUserScript = false;
      userScriptsReady = false;
    }
  }

  const tabs = await queryXYQTabs();
  let updatedTabs = 0;
  let layerBTabs = 0;
  for (const t of tabs) {
    const r = await pushBundleToTab(t.tab_id, bundle);
    if (r.layer_a) updatedTabs++;
    if (r.layer_b) layerBTabs++;
  }

  return {
    ok: true,
    script_version: bundle.version || "",
    tabs_total: tabs.length,
    tabs_updated: updatedTabs,
    layer_b_tabs: layerBTabs,
    user_scripts_registered: registeredUserScript,
    user_scripts_ready: userScriptsReady,
  };
}

function applyScriptBundle(bundle) {
  if (!bundle) {
    return Promise.resolve({ ok: false, error: "empty bundle" });
  }
  const key = [bundle.version || "", bundle.selectors_sha256 || "", bundle.driver_sha256 || ""].join("|");
  if (key && (key === lastAppliedBundleKey || key === pendingBundleKey)) {
    return Promise.resolve({ ok: true, script_version: bundle.version || "", skipped: true });
  }
  pendingBundleKey = key;
  bundleChain = bundleChain
    .catch(() => {})
    .then(async () => {
      if (key && key === lastAppliedBundleKey) {
        return { ok: true, script_version: bundle.version || "", skipped: true };
      }
      const res = await doApplyScriptBundle(bundle);
      if (key) lastAppliedBundleKey = key;
      return res;
    })
    .catch((err) => ({ ok: false, error: String(err) }))
    .finally(() => {
      if (pendingBundleKey === key) pendingBundleKey = "";
    });
  return bundleChain;
}

async function waitForTabComplete(tabId, timeoutMs = 20000) {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (tab && tab.status === "complete") {
    return tab;
  }
  return new Promise((resolve) => {
    let done = false;
    const timer = setTimeout(async () => {
      if (done) return;
      done = true;
      chrome.tabs.onUpdated.removeListener(listener);
      resolve(await chrome.tabs.get(tabId).catch(() => null));
    }, timeoutMs);

    function listener(updatedId, info, updatedTab) {
      if (updatedId === tabId && info.status === "complete") {
        if (done) return;
        done = true;
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(listener);
        resolve(updatedTab);
      }
    }
    chrome.tabs.onUpdated.addListener(listener);
  });
}

async function resolveTargetTab(payload) {
  if (payload && payload.tab_id) {
    const t = await chrome.tabs.get(Number(payload.tab_id)).catch(() => null);
    if (t) return t;
    const err = new Error("指定的标签页不存在或已关闭 (tab_id=" + payload.tab_id + ")");
    err.code = "TAB_NOT_FOUND";
    throw err;
  }
  const tabs = await chrome.tabs.query({ url: XYQ_URL_PATTERNS });
  if (tabs.length === 0) {
    const err = new Error("未找到已打开的小云雀标签页");
    err.code = "NO_XYQ_TAB";
    throw err;
  }
  const active = tabs.find((t) => t.active);
  return active || tabs[0];
}

async function handleCommand(msg) {
  const reqId = msg.request_id || "";
  const action = String(msg.action || "");
  const payload = msg.payload || {};

  try {
    if (emergencyStopped && !["resume", "inspect_dom", "list_tabs", "check_login"].includes(action)) {
      throw Object.assign(new Error("扩展处于紧急停止状态"), { code: "EMERGENCY_STOPPED" });
    }

    let result;
    switch (action) {
      case "list_tabs": {
        const tabs = await queryXYQTabs();
        result = { tabs, count: tabs.length };
        break;
      }

      case "open_agent_window": {
        const targetUrl = payload.url || XYQ_HOME_URL;
        const focused = Boolean(payload.focused);
        const win = await chrome.windows.create({
          url: targetUrl,
          focused,
          type: "normal",
          width: Number(payload.width) || 1280,
          height: Number(payload.height) || 860,
        });
        const firstTab = win && win.tabs && win.tabs[0];
        if (!firstTab || !firstTab.id) {
          throw Object.assign(new Error("创建独立浏览器窗口后未获取到标签页"), { code: "WINDOW_CREATE_FAILED" });
        }
        const loadedTab = await waitForTabComplete(firstTab.id, 22000);
        if (currentBundle) {
          await pushBundleToTab(firstTab.id, currentBundle);
        } else {
          await ensureContentScript(firstTab.id);
        }
        result = {
          agent_id: payload.agent_id || "",
          window_id: win.id,
          tab_id: firstTab.id,
          url: (loadedTab && loadedTab.url) || targetUrl,
        };
        break;
      }

      case "close_window": {
        let closed = false;
        if (payload.window_id) {
          await chrome.windows.remove(Number(payload.window_id)).catch(() => {});
          closed = true;
        } else if (payload.tab_id) {
          await chrome.tabs.remove(Number(payload.tab_id)).catch(() => {});
          closed = true;
        }
        result = { closed };
        break;
      }

      case "navigate_tab": {
        const tab = await resolveTargetTab(payload);
        const targetUrl = payload.url || XYQ_HOME_URL;
        await chrome.tabs.update(tab.id, {
          url: targetUrl,
          active: Boolean(payload.focus),
        });
        const loaded = payload.wait !== false ? await waitForTabComplete(tab.id, 22000) : tab;
        if (currentBundle) {
          await pushBundleToTab(tab.id, currentBundle);
        }
        result = {
          tab_id: tab.id,
          window_id: tab.windowId,
          url: (loaded && loaded.url) || targetUrl,
        };
        break;
      }

      case "reload_scripts": {
        result = await applyScriptBundle(payload.bundle);
        break;
      }

      case "resume": {
        emergencyStopped = false;
        updateBadge();
        const tabs = await queryXYQTabs();
        for (const t of tabs) {
          chrome.tabs.sendMessage(t.tab_id, { type: "XYQ_SET_EMERGENCY_STOP", stopped: false }).catch(() => {});
        }
        result = { emergency_stopped: false };
        break;
      }

      default: {
        const tab = await resolveTargetTab(payload);
        await ensureContentScript(tab.id);
        if (currentBundle) {
          await withTimeout(
            chrome.tabs.sendMessage(tab.id, { type: "XYQ_HOT_RELOAD_BUNDLE", bundle: currentBundle }),
            3000,
            "sync_bundle"
          ).catch(() => {});
        }
        const resp = await withTimeout(
          chrome.tabs.sendMessage(tab.id, {
            type: "XYQ_ACTION",
            action,
            payload,
          }),
          50000,
          "action_" + action
        );
        if (!resp) {
          throw Object.assign(new Error("内容脚本未返回响应"), { code: "CONTENT_NO_RESPONSE" });
        }
        if (!resp.ok) {
          throw Object.assign(new Error(resp.error || "内容脚本执行失败"), {
            code: resp.error_code || "CONTENT_ERROR",
          });
        }
        result = resp.result || {};
        result.tab_id = tab.id;
        result.window_id = tab.windowId;
        break;
      }
    }

    sendWS({
      type: "result",
      request_id: reqId,
      ok: true,
      result,
    });
  } catch (err) {
    sendWS({
      type: "result",
      request_id: reqId,
      ok: false,
      error_code: (err && err.code) || "COMMAND_FAILED",
      error: (err && err.message) || String(err),
    });
  }
}

async function sendHello() {
  const tabs = await queryXYQTabs();
  const activeTab = tabs.find((t) => t.active) || tabs[0];
  const activeTabId = activeTab ? activeTab.tab_id : 0;
  const activeTabUrl = activeTab ? activeTab.url : "";

  sendWS({
    type: "hello",
    extension_version: EXT_VERSION,
    user_scripts_ready: isUserScriptsAvailable(),
    script_version: (currentBundle && currentBundle.version) || "",
    logged_in: false,
    credits: null,
    tab_id: activeTabId,
    tab_url: activeTabUrl,
    tabs,
  });

  if (tabs.length > 0) {
    try {
      await ensureContentScript(activeTabId);
      const chk = await withTimeout(
        chrome.tabs.sendMessage(activeTabId, {
          type: "XYQ_ACTION",
          action: "check_login",
          payload: {},
        }),
        4000,
        "hello_check_login"
      );
      if (chk && chk.ok && chk.result) {
        sendWS({
          type: "hello",
          extension_version: EXT_VERSION,
          user_scripts_ready: isUserScriptsAvailable(),
          script_version: (currentBundle && currentBundle.version) || "",
          logged_in: Boolean(chk.result.logged_in),
          credits: typeof chk.result.credits === "number" ? chk.result.credits : null,
          tab_id: activeTabId,
          tab_url: activeTabUrl,
          tabs,
        });
      }
    } catch (e) {}
  }
}

function connectBridge() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return Promise.resolve();
  }
  if (connectingPromise) {
    return connectingPromise;
  }
  connectingPromise = (async () => {
    try {
      const cfg = await loadConfig();
      if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        return;
      }
      if (!cfg.token) {
        wsState = "disconnected";
        lastError = "未配置配对令牌，请在扩展弹窗或控制台输入本地 Go 服务令牌";
        updateBadge();
        return;
      }

      wsState = "connecting";
      lastError = "";
      updateBadge();

      const hostPart = cfg.host.includes(":") && !cfg.host.startsWith("[") ? `[${cfg.host}]` : cfg.host;
      const url = `ws://${hostPart}:${cfg.port}/ws?token=${encodeURIComponent(cfg.token)}`;
      let sock;
      try {
        sock = new WebSocket(url);
      } catch (e) {
        wsState = "disconnected";
        lastError = String(e);
        updateBadge();
        scheduleReconnect();
        return;
      }
      ws = sock;

      sock.onopen = () => {
        if (ws !== sock) return;
        wsState = "connected";
        reconnectDelayMs = 1500;
        lastError = "";
        lastConnectedAt = new Date().toISOString();
        updateBadge();
        sendHello();
      };

      sock.onmessage = async (ev) => {
        if (ws !== sock) return;
        let msg;
        try {
          msg = JSON.parse(ev.data);
        } catch (e) {
          return;
        }
        switch (msg.type) {
          case "hello_ack":
            emergencyStopped = Boolean(msg.emergency_stopped);
            updateBadge();
            if (msg.config) {
              await handleStudioConfigSync(msg.config);
            }
            if (msg.script_bundle) {
              await applyScriptBundle(msg.script_bundle);
            }
            break;
          case "config_sync":
            if (msg.config) {
              await handleStudioConfigSync(msg.config);
            }
            break;
          case "ping":
            sendWS({ type: "pong", ts: Date.now() });
            break;
          case "command":
            handleCommand(msg);
            break;
          case "emergency_stop":
            emergencyStopped = true;
            updateBadge();
            (await queryXYQTabs()).forEach((t) => {
              chrome.tabs.sendMessage(t.tab_id, { type: "XYQ_SET_EMERGENCY_STOP", stopped: true }).catch(() => {});
            });
            break;
          case "resume":
            emergencyStopped = false;
            updateBadge();
            (await queryXYQTabs()).forEach((t) => {
              chrome.tabs.sendMessage(t.tab_id, { type: "XYQ_SET_EMERGENCY_STOP", stopped: false }).catch(() => {});
            });
            break;
        }
      };

      sock.onerror = () => {
        if (ws !== sock) return;
        lastError = "无法连接到本地 Go 服务 (ws://" + cfg.host + ":" + cfg.port + ")";
      };

      sock.onclose = () => {
        if (ws !== sock) return;
        ws = null;
        wsState = "disconnected";
        updateBadge();
        scheduleReconnect();
      };
    } finally {
      connectingPromise = null;
    }
  })();
  return connectingPromise;
}

function scheduleReconnect() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
  }
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectBridge();
  }, reconnectDelayMs);
  reconnectDelayMs = Math.min(reconnectDelayMs * 1.5, 10000);
}

async function openOrFocusDashboard() {
  const dashUrl = chrome.runtime.getURL("dashboard.html");
  const tabs = await chrome.tabs.query({ url: dashUrl });
  if (tabs.length > 0 && tabs[0].id) {
    await chrome.tabs.update(tabs[0].id, { active: true });
    if (tabs[0].windowId) {
      await chrome.windows.update(tabs[0].windowId, { focused: true }).catch(() => {});
    }
    return;
  }
  await chrome.tabs.create({ url: dashUrl });
}

chrome.windows.onRemoved.addListener((windowId) => {
  sendWS({
    type: "event",
    event: "window_removed",
    payload: { window_id: windowId },
  });
});

chrome.tabs.onRemoved.addListener((tabId) => {
  sendWS({
    type: "event",
    event: "tab_removed",
    payload: { tab_id: tabId },
  });
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  if (changeInfo.status === "complete" && tab && tab.url && tab.url.includes("xiaoyunque.com")) {
    if (currentBundle) {
      pushBundleToTab(tabId, currentBundle).catch(() => {});
    }
  }
});

chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === KEEPALIVE_ALARM) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      connectBridge();
    } else {
      sendWS({ type: "heartbeat", ts: Date.now() });
    }
  }
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    if (!msg || !msg.type) {
      sendResponse({ ok: false });
      return;
    }
    switch (msg.type) {
      case "POPUP_GET_STATUS": {
        const cfg = await loadConfig();
        const tabs = await queryXYQTabs();
        sendResponse({
          ok: true,
          extension_version: EXT_VERSION,
          state: wsState,
          emergency_stopped: emergencyStopped,
          user_scripts_ready: isUserScriptsAvailable(),
          script_version: (currentBundle && currentBundle.version) || "未同步",
          last_error: lastError,
          last_connected_at: lastConnectedAt,
          host: cfg.host,
          port: cfg.port,
          token: cfg.token,
          studio_config: studioConfig,
          tabs,
        });
        break;
      }
      case "OPEN_DASHBOARD": {
        await openOrFocusDashboard();
        sendResponse({ ok: true });
        break;
      }
      case "POPUP_SAVE_AND_RECONNECT": {
        await saveConfig({ host: msg.host, port: msg.port, token: msg.token });
        if (reconnectTimer) {
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
        if (ws) {
          const old = ws;
          ws = null;
          old.onopen = null;
          old.onmessage = null;
          old.onerror = null;
          old.onclose = null;
          try {
            old.close();
          } catch (e) {}
        }
        reconnectDelayMs = 1000;
        await connectBridge();
        sendResponse({ ok: true });
        break;
      }
      case "POPUP_RELOAD_SCRIPTS": {
        const cfg = await loadConfig();
        try {
          const resp = await fetch(`http://${cfg.host}:${cfg.port}/api/scripts/reload`, {
            method: "POST",
            headers: { "X-Bridge-Token": cfg.token },
          });
          const data = await resp.json();
          sendResponse({ ok: resp.ok, data });
        } catch (e) {
          sendResponse({ ok: false, error: String(e) });
        }
        break;
      }
      case "POPUP_EMERGENCY_STOP": {
        emergencyStopped = Boolean(msg.stopped);
        updateBadge();
        const cfg = await loadConfig();
        const endpoint = emergencyStopped ? "/api/emergency-stop" : "/api/resume";
        await fetch(`http://${cfg.host}:${cfg.port}${endpoint}`, {
          method: "POST",
          headers: { "X-Bridge-Token": cfg.token },
        }).catch(() => {});
        sendResponse({ ok: true, emergency_stopped: emergencyStopped });
        break;
      }
      case "XYQ_CONTENT_EVENT": {
        sendWS({
          type: "event",
          event: msg.event,
          payload: msg.payload || {},
        });
        sendResponse({ ok: true });
        break;
      }
      default:
        sendResponse({ ok: false, error: "unknown_message" });
    }
  })();
  return true;
});

chrome.runtime.onInstalled.addListener(() => {
  connectBridge();
});
chrome.runtime.onStartup.addListener(() => {
  connectBridge();
});

connectBridge();
