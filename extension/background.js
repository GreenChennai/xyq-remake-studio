/* 小云雀 Bridge 中继 v2.0 - MV3 Service Worker (background.js)
 *
 * 职责：
 *  1. 连接本地 WebSocket (ws://127.0.0.1:<port>/ws?token=...)，chrome.alarms 保活 + 指数退避重连
 *  2. 完整浏览器标签页控制：list_tabs / open_tab / switch_tab / close_tab / reload_tab / navigate_tab
 *  3. 按 tab_id 精准路由多标签并发任务，实时跟踪 activeTasks 并推送事件给 Bridge 与 Popup
 *  4. 桌面通知（chrome.notifications）：任务开始/完成/失败/紧急停止/连接变更提醒
 *  5. 背景页登录态拉取图片与音频素材并转 base64 回传
 *  6. 默认彻底禁止视频生成（硬锁），同时允许只读模型与积分探测（discover_models_and_pricing）
 */
"use strict";

var DEFAULT_CONFIG = {
  bridgeHost: "127.0.0.1",
  bridgePort: 18765,
  bridgeToken: "",
  notificationsEnabled: true,
};

var VIDEO_TEXT_RE = /视频|video/i;
var READONLY_INSPECT_ACTIONS = {
  discover_models_and_pricing: true,
  inspect_dom: true,
  inspect_task_center: true,
  get_credits: true,
  get_progress: true,
  check_login: true,
  list_tabs: true,
  open_tab: true,
  switch_tab: true,
  close_tab: true,
  reload_tab: true,
  navigate_tab: true,
};
var VIDEO_STATE_FIELDS = [
  "task_type",
  "mode",
  "media_type",
  "generation_type",
  "output_type",
  "kind",
  "preference",
  "prefer",
  "target_type",
];
var VIDEO_TRUTHY_FIELDS = [
  "allow_video",
  "video",
  "video_generation",
  "generate_video",
  "video_preference",
  "prefer_video",
  "use_video",
];
var VIDEO_CLICK_FIELDS = [
  "click_text",
  "target_text",
  "preference_label",
  "button_text",
  "mode_label",
  "label",
];

var ws = null;
var wsState = "disconnected";
var reconnectAttempt = 0;
var reconnectTimer = null;
var pendingRequests = new Map();
var activeTasks = new Map(); // requestId -> {request_id, action, tab_id, prompt, started_at}
var recentTasks = [];
var stopping = false;
var config = Object.assign({}, DEFAULT_CONFIG);
var lastHello = null;
var lastCredits = null;
var serverPolicy = { allow_video_generation: false };

function sleep(ms) {
  return new Promise(function (resolve) {
    setTimeout(resolve, ms);
  });
}

function isVideoCommand(action, payload) {
  var act = String(action || "").toLowerCase();
  if (!act) {
    return true;
  }
  if (READONLY_INSPECT_ACTIONS[act]) {
    return false;
  }
  if (act.indexOf("video") !== -1) {
    return true;
  }
  if (!payload || typeof payload !== "object") {
    return false;
  }
  var i;
  for (i = 0; i < VIDEO_STATE_FIELDS.length; i++) {
    var v = payload[VIDEO_STATE_FIELDS[i]];
    if (typeof v === "string" && VIDEO_TEXT_RE.test(v)) {
      return true;
    }
  }
  for (i = 0; i < VIDEO_TRUTHY_FIELDS.length; i++) {
    if (payload[VIDEO_TRUTHY_FIELDS[i]]) {
      return true;
    }
  }
  for (i = 0; i < VIDEO_CLICK_FIELDS.length; i++) {
    var tv = payload[VIDEO_CLICK_FIELDS[i]];
    if (typeof tv === "string" && VIDEO_TEXT_RE.test(tv)) {
      return true;
    }
  }
  if (Array.isArray(payload.clicks)) {
    for (i = 0; i < payload.clicks.length; i++) {
      var item = payload.clicks[i];
      if (typeof item === "string" && VIDEO_TEXT_RE.test(item)) {
        return true;
      }
      if (item && typeof item === "object") {
        var values = Object.keys(item).map(function (k) {
          return item[k];
        });
        for (var j = 0; j < values.length; j++) {
          if (typeof values[j] === "string" && VIDEO_TEXT_RE.test(values[j])) {
            return true;
          }
        }
      }
    }
  }
  return false;
}

function isXYQUrl(url) {
  return /^https?:\/\/([^/]+\.)?xiaoyunque\.com(\/|$)/i.test(String(url || ""));
}

function notifyDesktop(title, message, silent) {
  if (!config.notificationsEnabled) {
    return;
  }
  if (!chrome.notifications || typeof chrome.notifications.create !== "function") {
    return;
  }
  try {
    var id = "xyq_" + Date.now() + "_" + Math.floor(Math.random() * 10000);
    chrome.notifications.create(id, {
      type: "basic",
      iconUrl:
        "data:image/svg+xml;base64," +
        btoa(
          '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" rx="14" fill="#2563eb"/><text x="32" y="40" font-size="20" font-weight="bold" text-anchor="middle" fill="#fff" font-family="sans-serif">XYQ</text></svg>'
        ),
      title: String(title || "小云雀 Bridge"),
      message: String(message || "").slice(0, 220),
      silent: !!silent,
    });
  } catch (e) {
    // 忽略通知权限异常
  }
}

async function loadConfig() {
  try {
    var stored = await chrome.storage.local.get(Object.keys(DEFAULT_CONFIG));
    config = {
      bridgeHost: stored.bridgeHost || DEFAULT_CONFIG.bridgeHost,
      bridgePort: Number(stored.bridgePort || DEFAULT_CONFIG.bridgePort),
      bridgeToken: String(stored.bridgeToken || ""),
      notificationsEnabled:
        stored.notificationsEnabled === undefined ? true : !!stored.notificationsEnabled,
    };
  } catch (e) {
    config = Object.assign({}, DEFAULT_CONFIG);
  }
  return config;
}

async function listTabs(includeAll) {
  var tabs = await chrome.tabs.query({});
  var filtered = includeAll
    ? tabs
    : tabs.filter(function (t) {
        return isXYQUrl(t.url);
      });
  return filtered.map(function (t) {
    return {
      id: t.id,
      window_id: t.windowId,
      title: t.title || "",
      url: t.url || "",
      active: !!t.active,
      status: t.status || "",
      pinned: !!t.pinned,
      is_xyq: isXYQUrl(t.url),
    };
  });
}

async function waitForTabComplete(tabId, timeoutMs) {
  var deadline = Date.now() + (timeoutMs || 15000);
  while (Date.now() < deadline) {
    try {
      var tab = await chrome.tabs.get(tabId);
      if (tab && tab.status === "complete") {
        await sleep(600);
        return tab;
      }
    } catch (e) {
      return null;
    }
    await sleep(300);
  }
  try {
    return await chrome.tabs.get(tabId);
  } catch (e) {
    return null;
  }
}

async function resolveTargetTab(payload) {
  payload = payload || {};
  if (payload.tab_id !== undefined && payload.tab_id !== null && payload.tab_id !== "") {
    var targetId = Number(payload.tab_id);
    try {
      var specific = await chrome.tabs.get(targetId);
      if (specific && isXYQUrl(specific.url)) {
        if (payload.focus) {
          try {
            await chrome.tabs.update(specific.id, { active: true });
          } catch (e) {}
        }
        return specific;
      }
    } catch (e) {
      return null;
    }
    return null;
  }
  var tabs = await chrome.tabs.query({});
  var xyqTabs = tabs.filter(function (t) {
    return isXYQUrl(t.url);
  });
  if (!xyqTabs.length) {
    return null;
  }
  var active = xyqTabs.find(function (t) {
    return t.active;
  });
  var target = active || xyqTabs[0];
  if (payload.focus !== false) {
    try {
      await chrome.tabs.update(target.id, { active: true });
    } catch (e) {}
  }
  return target;
}

function wsSend(payload) {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    return false;
  }
  try {
    ws.send(JSON.stringify(payload));
    return true;
  } catch (e) {
    return false;
  }
}

function recordTask(record) {
  record.time = new Date().toISOString();
  recentTasks.push(record);
  if (recentTasks.length > 50) {
    recentTasks = recentTasks.slice(-50);
  }
  try {
    chrome.storage.local.set({ bridgeRecentTasks: recentTasks });
  } catch (e) {}
}

async function buildHello() {
  var xyqTabs = [];
  try {
    xyqTabs = await listTabs(false);
  } catch (e) {
    xyqTabs = [];
  }
  var hello = {
    type: "hello",
    extension_version: chrome.runtime.getManifest().version,
    tab_url: "",
    logged_in: false,
    tab_id: null,
    tabs: xyqTabs,
    credits: lastCredits,
  };
  try {
    var tab = await resolveTargetTab({ focus: false });
    if (tab) {
      hello.tab_url = tab.url || "";
      hello.tab_id = tab.id;
      try {
        var resp = await Promise.race([
          chrome.tabs.sendMessage(tab.id, { type: "command", action: "check_login", payload: {} }),
          sleep(1500).then(function () {
            return null;
          }),
        ]);
        if (resp && resp.ok && resp.result) {
          hello.logged_in = !!resp.result.logged_in;
          if (resp.result.credits !== undefined && resp.result.credits !== null) {
            lastCredits = resp.result.credits;
            hello.credits = lastCredits;
          }
        }
      } catch (e) {
        hello.logged_in = false;
      }
    }
  } catch (e) {}
  lastHello = hello;
  return hello;
}

function scheduleReconnect() {
  if (reconnectTimer) {
    return;
  }
  var delay = Math.min(30000, 1000 * Math.pow(2, Math.min(reconnectAttempt, 5)));
  reconnectAttempt += 1;
  wsState = "reconnecting";
  reconnectTimer = setTimeout(function () {
    reconnectTimer = null;
    connectWS();
  }, delay);
}

var wsConnectSeq = 0;

function closeWS() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (ws) {
    try {
      ws.onopen = null;
      ws.onclose = null;
      ws.onerror = null;
      ws.onmessage = null;
      ws.close();
    } catch (e) {}
    ws = null;
  }
  rejectAllPending("EXTENSION_RECONNECTING", "WebSocket 正在重连，旧请求已取消");
}

async function broadcastResumeToTabs() {
  var tabs = [];
  try {
    tabs = (await chrome.tabs.query({})).filter(function (t) {
      return isXYQUrl(t.url);
    });
  } catch (e) {
    tabs = [];
  }
  for (var i = 0; i < tabs.length; i++) {
    try {
      await chrome.tabs.sendMessage(tabs[i].id, { type: "resume" });
    } catch (e) {}
  }
}

async function connectWS(force) {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    if (!force) {
      return;
    }
    closeWS();
  }
  var mySeq = ++wsConnectSeq;
  await loadConfig();
  if (mySeq !== wsConnectSeq) {
    return;
  }
  if (!config.bridgeToken) {
    wsState = "no_token";
    return;
  }
  var host = config.bridgeHost || "127.0.0.1";
  var port = config.bridgePort || 18765;
  var url =
    "ws://" + host + ":" + port + "/ws?token=" + encodeURIComponent(config.bridgeToken);
  wsState = "connecting";
  var socket;
  try {
    socket = new WebSocket(url);
  } catch (e) {
    wsState = "error";
    scheduleReconnect();
    return;
  }
  if (mySeq !== wsConnectSeq) {
    try { socket.close(); } catch (e) {}
    return;
  }
  ws = socket;

  socket.onopen = async function () {
    if (ws !== socket) {
      return;
    }
    wsState = "connected";
    reconnectAttempt = 0;
    recordTask({ action: "ws_connected", ok: true });
    var hello = await buildHello();
    if (ws === socket) {
      wsSend(hello);
    }
  };

  socket.onmessage = function (event) {
    if (ws !== socket) {
      return;
    }
    var msg;
    try {
      msg = JSON.parse(event.data);
    } catch (e) {
      return;
    }
    if (!msg || typeof msg !== "object") {
      return;
    }
    if (msg.type === "hello_ack") {
      serverPolicy.allow_video_generation = !!msg.allow_video_generation;
      stopping = !!msg.emergency_stopped;
    } else if (msg.type === "command") {
      handleBridgeCommand(msg);
    } else if (msg.type === "emergency_stop") {
      emergencyStop(true).then(function (res) {
        wsSend({
          type: "result",
          request_id: msg.request_id || "",
          ok: true,
          result: res,
        });
      });
    } else if (msg.type === "resume") {
      stopping = false;
      broadcastResumeToTabs();
      recordTask({ action: "resume", ok: true });
      notifyDesktop("小云雀 Bridge 已恢复", "已解除紧急停止锁定，可继续执行任务。", true);
    } else if (msg.type === "ping") {
      wsSend({ type: "pong" });
    }
  };

  socket.onerror = function () {
    if (ws !== socket) {
      return;
    }
    wsState = "error";
  };

  socket.onclose = function () {
    if (ws !== socket) {
      return;
    }
    ws = null;
    wsState = "disconnected";
    rejectAllPending("EXTENSION_DISCONNECTED", "WebSocket 连接已断开");
    scheduleReconnect();
  };
}

function rejectAllPending(code, message) {
  pendingRequests.forEach(function (entry) {
    try {
      var err = new Error(message);
      err.code = code;
      entry.reject(err);
    } catch (e) {}
  });
  pendingRequests.clear();
  activeTasks.clear();
}

async function sendToTabWithRetry(tabId, message, requestId) {
  function sendOnce() {
    return new Promise(function (resolve, reject) {
      var entry = { reject: reject, tabId: tabId };
      pendingRequests.set(requestId, entry);
      chrome.tabs.sendMessage(tabId, message).then(
        function (response) {
          pendingRequests.delete(requestId);
          resolve(response);
        },
        function (err) {
          pendingRequests.delete(requestId);
          reject(err);
        }
      );
    });
  }
  try {
    return await sendOnce();
  } catch (firstErr) {
    if (firstErr && firstErr.code === "EMERGENCY_STOPPED") {
      throw firstErr;
    }
    try {
      await chrome.scripting.executeScript({
        target: { tabId: tabId },
        files: ["content_xyq.js"],
      });
      await sleep(300);
      return await sendOnce();
    } catch (secondErr) {
      throw secondErr;
    }
  }
}

function arrayBufferToBase64(buffer) {
  var bytes = new Uint8Array(buffer);
  var chunkSize = 0x8000;
  var binary = "";
  for (var i = 0; i < bytes.length; i += chunkSize) {
    var chunk = bytes.subarray(i, i + chunkSize);
    binary += String.fromCharCode.apply(null, chunk);
  }
  return btoa(binary);
}

function guessMimeFromName(name) {
  var lower = String(name || "").toLowerCase();
  if (lower.indexOf(".jpg") !== -1 || lower.indexOf(".jpeg") !== -1) {
    return "image/jpeg";
  }
  if (lower.indexOf(".webp") !== -1) {
    return "image/webp";
  }
  if (lower.indexOf(".gif") !== -1) {
    return "image/gif";
  }
  if (lower.indexOf(".mp3") !== -1) {
    return "audio/mpeg";
  }
  if (lower.indexOf(".wav") !== -1) {
    return "audio/wav";
  }
  if (lower.indexOf(".m4a") !== -1 || lower.indexOf(".aac") !== -1) {
    return "audio/mp4";
  }
  return "image/png";
}

function extFromMime(mime) {
  var m = String(mime || "").toLowerCase();
  if (m.indexOf("jpeg") !== -1) return ".jpg";
  if (m.indexOf("webp") !== -1) return ".webp";
  if (m.indexOf("gif") !== -1) return ".gif";
  if (m.indexOf("mpeg") !== -1 || m.indexOf("mp3") !== -1) return ".mp3";
  if (m.indexOf("wav") !== -1) return ".wav";
  if (m.indexOf("mp4") !== -1 || m.indexOf("aac") !== -1 || m.indexOf("m4a") !== -1) return ".m4a";
  return ".png";
}

function sanitizeFileName(name, fallback) {
  var base = String(name || "").split("?")[0].split("#")[0];
  base = base.replace(/[^A-Za-z0-9._-]/g, "_");
  if (!base || base === "_" || base.indexOf(".") === -1) {
    return fallback;
  }
  return base;
}

var ALLOWED_MEDIA_HOST_KEYWORDS = [
  "byteimg",
  "volces",
  "ibytedtos",
  "toutiaoimg",
  "pstatp",
  "xiaoyunque",
  "bytecdn",
];
var MAX_ASSET_FETCH_BYTES = 25 * 1024 * 1024;

function validateMediaFetchUrl(rawUrl) {
  var u = String(rawUrl || "").trim();
  if (!u) throw new Error("空素材 URL");
  if (u.indexOf("data:") === 0 || u.indexOf("blob:") === 0) return { parsed: null, isXyq: false };
  var parsed;
  try {
    parsed = new URL(u);
  } catch (e) {
    throw new Error("非法素材 URL");
  }
  if (parsed.protocol !== "https:") {
    throw new Error("安全拦截：仅允许 https 媒体链接");
  }
  var host = (parsed.hostname || "").toLowerCase();
  if (!host || host === "localhost" || host === "127.0.0.1" || host === "::1" || host.endsWith(".local")) {
    throw new Error("安全拦截：禁止抓取本机或内网地址");
  }
  var parts = host.split(".");
  var sld = parts.length >= 2 ? parts[parts.length - 2] : "";
  var allowed = ALLOWED_MEDIA_HOST_KEYWORDS.some(function (kw) {
    return sld.indexOf(kw) !== -1;
  });
  if (!allowed) {
    throw new Error("安全拦截：域名不在媒体 CDN 白名单内 (" + host + ")");
  }
  return { parsed: parsed, isXyq: sld.indexOf("xiaoyunque") !== -1 };
}

async function fetchAssetAsBase64(url, index, filenameHint) {
  if (!url) {
    throw new Error("空素材 URL");
  }
  if (String(url).indexOf("data:") === 0) {
    var parts = String(url).split(",", 2);
    var meta = parts[0] || "";
    var mimeFromData = (meta.match(/data:([^;]+)/) || [])[1] || "image/png";
    var b64 = parts[1] || "";
    var ext = extFromMime(mimeFromData);
    return {
      url: url,
      filename: filenameHint || "generated_" + Date.now() + "_" + index + ext,
      mime_type: mimeFromData,
      base64: b64,
      size_bytes: Math.floor((b64.length * 3) / 4),
    };
  }

  var check = validateMediaFetchUrl(url);
  var response = null;
  var lastErr = null;
  var attempts = check.isXyq
    ? [
        { credentials: "include", cache: "no-store" },
        { credentials: "omit", cache: "no-store" },
      ]
    : [{ credentials: "omit", cache: "no-store" }];
  for (var i = 0; i < attempts.length; i++) {
    try {
      response = await fetch(url, attempts[i]);
      if (response.ok) {
        break;
      }
      lastErr = new Error("HTTP " + response.status);
    } catch (e) {
      lastErr = e;
      response = null;
    }
  }
  if (!response || !response.ok) {
    throw lastErr || new Error("素材拉取失败");
  }
  var blob = await response.blob();
  var buffer = await blob.arrayBuffer();
  if (buffer.byteLength > MAX_ASSET_FETCH_BYTES) {
    throw new Error("素材体积超过 25MB 安全上限 (" + buffer.byteLength + " bytes)");
  }
  var base64 = arrayBufferToBase64(buffer);
  var mime = blob.type || guessMimeFromName(url) || "image/png";
  var ext = extFromMime(mime);
  var pathName = "";
  try {
    pathName = new URL(url, "https://www.xiaoyunque.com").pathname.split("/").pop() || "";
  } catch (e) {
    pathName = "";
  }
  var filename =
    filenameHint ||
    sanitizeFileName(pathName, "generated_" + Date.now() + "_" + index + ext);
  if (filename.indexOf(".") === -1) {
    filename += ext;
  }
  return {
    url: url,
    filename: filename,
    mime_type: mime,
    base64: base64,
    size_bytes: buffer.byteLength,
  };
}

async function fetchAssets(urls) {
  var assets = [];
  var errors = [];
  for (var i = 0; i < urls.length; i++) {
    try {
      var asset = await fetchAssetAsBase64(urls[i], i);
      assets.push(asset);
    } catch (e) {
      errors.push({ url: urls[i], error: String((e && e.message) || e) });
    }
  }
  return { assets: assets, errors: errors };
}

async function handleTabAction(action, payload) {
  payload = payload || {};
  if (action === "list_tabs") {
    var tabs = await listTabs(!!payload.all);
    return { tabs: tabs, count: tabs.length };
  }
  if (action === "open_tab") {
    var targetUrl = String(payload.url || "https://www.xiaoyunque.com/home");
    if (!isXYQUrl(targetUrl)) {
      throw Object.assign(new Error("仅允许打开 www.xiaoyunque.com 域名页面"), {
        code: "INVALID_URL",
      });
    }
    var created = await chrome.tabs.create({
      url: targetUrl,
      active: payload.active !== false,
    });
    var ready = payload.wait !== false ? await waitForTabComplete(created.id, 15000) : created;
    var t = ready || created;
    return {
      tab_id: t.id,
      window_id: t.windowId,
      url: t.url || targetUrl,
      title: t.title || "",
      active: !!t.active,
      status: t.status || "",
    };
  }
  if (action === "switch_tab") {
    var tabId = Number(payload.tab_id);
    if (!tabId) {
      throw Object.assign(new Error("switch_tab 需要 tab_id"), { code: "MISSING_TAB_ID" });
    }
    var updated = await chrome.tabs.update(tabId, { active: true });
    if (payload.focus_window && updated && updated.windowId) {
      try {
        await chrome.windows.update(updated.windowId, { focused: true });
      } catch (e) {}
    }
    return {
      tab_id: updated.id,
      url: updated.url || "",
      title: updated.title || "",
      active: !!updated.active,
    };
  }
  if (action === "close_tab") {
    var closeId = Number(payload.tab_id);
    if (!closeId) {
      throw Object.assign(new Error("close_tab 需要 tab_id"), { code: "MISSING_TAB_ID" });
    }
    var existing = await chrome.tabs.get(closeId);
    if (!existing) {
      return { closed: false, tab_id: closeId };
    }
    if (!payload.force && !isXYQUrl(existing.url)) {
      throw Object.assign(new Error("安全保护：默认仅允许关闭小云雀标签页"), {
        code: "NON_XYQ_TAB",
      });
    }
    await chrome.tabs.remove(closeId);
    return { closed: true, tab_id: closeId, url: existing.url || "" };
  }
  if (action === "reload_tab") {
    var target = await resolveTargetTab({ tab_id: payload.tab_id, focus: false });
    if (!target) {
      throw Object.assign(new Error("未找到可刷新的小云雀标签页"), { code: "NO_XYQ_TAB" });
    }
    await chrome.tabs.reload(target.id, { bypassCache: !!payload.bypass_cache });
    var reloaded = payload.wait !== false ? await waitForTabComplete(target.id, 15000) : target;
    return {
      tab_id: target.id,
      url: (reloaded && reloaded.url) || target.url || "",
      title: (reloaded && reloaded.title) || target.title || "",
      reloaded: true,
    };
  }
  if (action === "navigate_tab") {
    var navUrl = String(payload.url || "");
    if (!isXYQUrl(navUrl)) {
      throw Object.assign(new Error("仅允许导航至 www.xiaoyunque.com 域名页面"), {
        code: "INVALID_URL",
      });
    }
    var navTab = await resolveTargetTab({ tab_id: payload.tab_id, focus: payload.focus === true });
    if (!navTab) {
      return await handleTabAction("open_tab", { url: navUrl, active: payload.focus !== false });
    }
    await chrome.tabs.update(navTab.id, { url: navUrl });
    var doneTab = payload.wait !== false ? await waitForTabComplete(navTab.id, 15000) : navTab;
    return {
      tab_id: navTab.id,
      url: (doneTab && doneTab.url) || navUrl,
      title: (doneTab && doneTab.title) || "",
      navigated: true,
    };
  }
  return null;
}

async function handleBridgeCommand(msg) {
  var requestId = msg.request_id || "req_" + Date.now();
  var action = String(msg.action || "");
  var payload = msg.payload || {};
  var startedAt = Date.now();
  var respond = function (obj) {
    wsSend({
      type: "result",
      request_id: requestId,
      ok: !!obj.ok,
      result: obj.result,
      error: obj.error,
      message: obj.message,
    });
  };

  // 硬锁：默认拒绝任何视频生成/视频偏好指令（只读探测除外）
  if (!serverPolicy.allow_video_generation && isVideoCommand(action, payload)) {
    recordTask({
      request_id: requestId,
      action: action,
      ok: false,
      error: "VIDEO_GENERATION_BLOCKED",
    });
    notifyDesktop("小云雀 Bridge 安全拦截", "已拒绝视频生成指令：" + action, false);
    respond({
      ok: false,
      error: "VIDEO_GENERATION_BLOCKED",
      message: "安全红线：扩展硬锁拒绝视频生成/视频偏好指令",
    });
    return;
  }

  if (
    stopping &&
    action !== "cancel_task" &&
    action !== "check_login" &&
    action !== "inspect_dom" &&
    action !== "list_tabs"
  ) {
    respond({ ok: false, error: "EMERGENCY_STOPPED", message: "紧急停止已触发" });
    return;
  }

  try {
    // 1) 标签页管理指令（背景页直接执行）
    if (
      action === "list_tabs" ||
      action === "open_tab" ||
      action === "switch_tab" ||
      action === "close_tab" ||
      action === "reload_tab" ||
      action === "navigate_tab"
    ) {
      var tabRes = await handleTabAction(action, payload);
      recordTask({ request_id: requestId, action: action, ok: true, tab_id: tabRes.tab_id });
      respond({ ok: true, result: tabRes });
      return;
    }

    // 2) 素材下载指令
    if (action === "download_assets") {
      var urls = [];
      if (Array.isArray(payload.urls)) {
        urls = payload.urls.slice();
      } else if (Array.isArray(payload.assets)) {
        urls = payload.assets
          .map(function (a) {
            return typeof a === "string" ? a : a && a.url;
          })
          .filter(Boolean);
      } else if (typeof payload.url === "string") {
        urls = [payload.url];
      }
      if (!urls.length) {
        respond({ ok: false, error: "EMPTY_URLS", message: "download_assets 需要 urls 列表" });
        return;
      }
      var downloaded = await fetchAssets(urls);
      recordTask({
        request_id: requestId,
        action: action,
        ok: downloaded.assets.length > 0,
        count: downloaded.assets.length,
      });
      respond({ ok: true, result: downloaded });
      return;
    }

    // 3) 路由到目标小云雀标签页（支持多标签并发）
    var tab = await resolveTargetTab(payload);
    if (!tab) {
      respond({
        ok: false,
        error: "NO_XYQ_TAB",
        message: payload.tab_id
          ? "指定标签页不存在或非小云雀页面 (tab_id=" + payload.tab_id + ")"
          : "未找到已打开的小云雀标签页 (www.xiaoyunque.com)",
      });
      return;
    }

    var isHeavyTask =
      action === "generate_image" || action === "generate_audio" || action === "agent_chat";
    if (isHeavyTask) {
      activeTasks.set(requestId, {
        request_id: requestId,
        action: action,
        tab_id: tab.id,
        prompt: String(payload.prompt || "").slice(0, 60),
        model: String(payload.model || ""),
        started_at: new Date().toISOString(),
      });
      wsSend({
        type: "event",
        event: "task_started",
        data: {
          request_id: requestId,
          action: action,
          tab_id: tab.id,
          prompt: String(payload.prompt || "").slice(0, 60),
          model: String(payload.model || ""),
        },
      });
      notifyDesktop(
        "任务开始 · " + action,
        "Tab #" + tab.id + (payload.model ? " [" + payload.model + "]" : "") + " " + String(payload.prompt || "").slice(0, 50),
        true
      );
    }

    var response = await sendToTabWithRetry(
      tab.id,
      { type: "command", request_id: requestId, action: action, payload: payload },
      requestId
    );
    activeTasks.delete(requestId);

    if (!response) {
      if (isHeavyTask) {
        notifyDesktop("任务失败 · " + action, "内容脚本未返回结果 (Tab #" + tab.id + ")", false);
      }
      respond({ ok: false, error: "NO_RESPONSE", message: "内容脚本未返回结果" });
      return;
    }
    if (!response.ok) {
      recordTask({
        request_id: requestId,
        action: action,
        tab_id: tab.id,
        ok: false,
        error: response.error || "TAB_ERROR",
      });
      if (isHeavyTask) {
        notifyDesktop(
          "任务失败 · " + action,
          (response.error || "ERROR") + ": " + String(response.message || "").slice(0, 80),
          false
        );
      }
      respond({
        ok: false,
        error: response.error || "TAB_ERROR",
        message: response.message || "",
      });
      return;
    }

    var result = response.result || {};
    result.tab_id = tab.id;
    if (result.credits !== undefined && result.credits !== null) {
      lastCredits = result.credits;
    } else if (result.credits_after !== undefined && result.credits_after !== null) {
      lastCredits = result.credits_after;
    }

    // 生图 / 音频 / Agent 完成后在背景页用登录态拉取素材转 base64
    if (action === "generate_image" || action === "agent_chat" || action === "generate_audio") {
      var mediaUrls = result.audio_urls || result.images || result.urls || [];
      if (Array.isArray(mediaUrls) && mediaUrls.length) {
        var fetched = await fetchAssets(mediaUrls);
        result.assets = fetched.assets;
        if (fetched.errors.length) {
          result.asset_fetch_errors = fetched.errors;
        }
      }
    }

    var elapsedSec = ((Date.now() - startedAt) / 1000).toFixed(1);
    recordTask({
      request_id: requestId,
      action: action,
      tab_id: tab.id,
      ok: true,
      count: result.count,
      elapsed_s: Number(elapsedSec),
    });
    if (isHeavyTask) {
      notifyDesktop(
        "任务完成 · " + action,
        "Tab #" + tab.id + " 成功产出 " + (result.count || 0) + " 个素材，耗时 " + elapsedSec + "s",
        false
      );
      wsSend({
        type: "event",
        event: "task_completed",
        data: {
          request_id: requestId,
          action: action,
          tab_id: tab.id,
          count: result.count || 0,
          elapsed_s: Number(elapsedSec),
          credits: lastCredits,
        },
      });
    }
    respond({ ok: true, result: result });
  } catch (err) {
    activeTasks.delete(requestId);
    var code = (err && err.code) || "BACKGROUND_ERROR";
    var errMsg = (err && err.message) || String(err);
    recordTask({ request_id: requestId, action: action, ok: false, error: code });
    if (action === "generate_image" || action === "generate_audio") {
      notifyDesktop("任务异常 · " + action, code + ": " + errMsg.slice(0, 80), false);
    }
    respond({
      ok: false,
      error: code,
      message: errMsg,
    });
  }
}

async function emergencyStop(fromBridge) {
  stopping = true;
  rejectAllPending("EMERGENCY_STOPPED", "全局紧急停止已触发");
  var tabs = [];
  try {
    tabs = (await chrome.tabs.query({})).filter(function (t) {
      return isXYQUrl(t.url);
    });
  } catch (e) {
    tabs = [];
  }
  var notified = 0;
  for (var i = 0; i < tabs.length; i++) {
    try {
      await chrome.tabs.sendMessage(tabs[i].id, { type: "emergency_stop" });
      notified += 1;
    } catch (e) {}
  }
  recordTask({
    action: "emergency_stop",
    ok: true,
    notified: notified,
    from_bridge: !!fromBridge,
  });
  notifyDesktop("紧急停止已触发", "已通知 " + notified + " 个小云雀标签页停止当前操作。", false);
  return {
    ok: true,
    stopped: true,
    notified_tabs: notified,
    message: "全局紧急停止已触发",
  };
}

async function getStatus() {
  await loadConfig();
  var xyqTabs = [];
  try {
    xyqTabs = await listTabs(false);
  } catch (e) {
    xyqTabs = [];
  }
  var currentTab = xyqTabs.find(function (t) {
    return t.active;
  }) || xyqTabs[0] || null;
  var runningList = [];
  activeTasks.forEach(function (v) {
    runningList.push(v);
  });
  return {
    ok: true,
    version: chrome.runtime.getManifest().version,
    ws_connected: !!(ws && ws.readyState === WebSocket.OPEN),
    ws_state: wsState,
    config: {
      host: config.bridgeHost,
      port: config.bridgePort,
      token_configured: !!config.bridgeToken,
      token_preview: config.bridgeToken
        ? config.bridgeToken.slice(0, 4) + "..." + config.bridgeToken.slice(-4)
        : "",
      notifications_enabled: config.notificationsEnabled,
    },
    credits: lastCredits,
    current_tab: currentTab,
    tabs: xyqTabs,
    last_hello: lastHello,
    pending_count: pendingRequests.size,
    active_tasks: runningList,
    stopping: stopping,
    allow_video_generation: !!serverPolicy.allow_video_generation,
    recent_tasks: recentTasks.slice(-15),
  };
}

chrome.alarms.onAlarm.addListener(function (alarm) {
  if (alarm.name !== "bridge-keepalive") {
    return;
  }
  if (ws && ws.readyState === WebSocket.OPEN) {
    wsSend({ type: "ping" });
  } else if (!ws || ws.readyState === WebSocket.CLOSED) {
    connectWS();
  }
});

chrome.runtime.onInstalled.addListener(function () {
  chrome.alarms.create("bridge-keepalive", { periodInMinutes: 0.5 });
  loadConfig().then(function () {
    connectWS();
  });
});

chrome.runtime.onStartup.addListener(function () {
  chrome.alarms.create("bridge-keepalive", { periodInMinutes: 0.5 });
  loadConfig().then(function () {
    connectWS();
  });
});

chrome.storage.onChanged.addListener(function (changes, area) {
  if (area !== "local") {
    return;
  }
  if (changes.notificationsEnabled) {
    config.notificationsEnabled = !!changes.notificationsEnabled.newValue;
  }
  if (changes.bridgeHost || changes.bridgePort || changes.bridgeToken) {
    reconnectAttempt = 0;
    loadConfig().then(function () {
      connectWS(true);
    });
  }
});

chrome.tabs.onUpdated.addListener(function (tabId, changeInfo, tab) {
  if (!tab || !isXYQUrl(tab.url)) {
    return;
  }
  if (changeInfo.status === "complete" && ws && ws.readyState === WebSocket.OPEN) {
    buildHello().then(function (hello) {
      wsSend(hello);
    });
  }
});

chrome.runtime.onMessage.addListener(function (message, sender, sendResponse) {
  if (!message || typeof message !== "object") {
    return false;
  }
  var type = message.type || "";
  if (type === "get_status") {
    getStatus().then(sendResponse);
    return true;
  }
  if (type === "reconnect") {
    reconnectAttempt = 0;
    loadConfig().then(function () {
      connectWS(true).then(function () {
        sendResponse({ ok: true });
      });
    });
    return true;
  }
  if (type === "emergency_stop") {
    emergencyStop(false).then(sendResponse);
    return true;
  }
  if (type === "resume") {
    stopping = false;
    recordTask({ action: "resume", ok: true });
    broadcastResumeToTabs()
      .then(function (notified) {
        sendResponse({ ok: true, stopping: false, notified_tabs: notified });
      })
      .catch(function () {
        sendResponse({ ok: true, stopping: false });
      });
    return true;
  }
  if (type === "save_config") {
    var update = {};
    if (message.host !== undefined) {
      update.bridgeHost = String(message.host || DEFAULT_CONFIG.bridgeHost);
    }
    if (message.port !== undefined) {
      update.bridgePort = Number(message.port) || DEFAULT_CONFIG.bridgePort;
    }
    if (message.token !== undefined) {
      update.bridgeToken = String(message.token || "").trim();
    }
    if (message.notificationsEnabled !== undefined) {
      update.notificationsEnabled = !!message.notificationsEnabled;
    }
    chrome.storage.local.set(update).then(function () {
      sendResponse({ ok: true });
    });
    return true;
  }
  if (type === "popup_tab_action") {
    handleTabAction(message.action, message.payload || {})
      .then(function (res) {
        sendResponse({ ok: true, result: res });
      })
      .catch(function (err) {
        sendResponse({ ok: false, error: (err && err.message) || String(err) });
      });
    return true;
  }
  if (type === "popup_upload_files") {
    (async function () {
      try {
        var tab = await resolveTargetTab({ tab_id: message.tab_id, focus: true });
        if (!tab) {
          sendResponse({ ok: false, error: "未找到已打开的小云雀标签页" });
          return;
        }
        var resp = await sendToTabWithRetry(
          tab.id,
          {
            type: "command",
            request_id: "popup_upload_" + Date.now(),
            action: "upload_files",
            payload: { files: message.files || [] },
          },
          "popup_upload_" + Date.now()
        );
        sendResponse(resp || { ok: false, error: "上传无响应" });
      } catch (e) {
        sendResponse({ ok: false, error: (e && e.message) || String(e) });
      }
    })();
    return true;
  }
  if (type === "popup_refresh_credits") {
    (async function () {
      try {
        var tab = await resolveTargetTab({ focus: false });
        if (!tab) {
          sendResponse({ ok: false, error: "未找到小云雀标签页" });
          return;
        }
        var resp = await sendToTabWithRetry(
          tab.id,
          {
            type: "command",
            request_id: "popup_credits_" + Date.now(),
            action: "get_credits",
            payload: {},
          },
          "popup_credits_" + Date.now()
        );
        if (resp && resp.ok && resp.result && resp.result.credits !== undefined) {
          lastCredits = resp.result.credits;
        }
        sendResponse(resp || { ok: false });
      } catch (e) {
        sendResponse({ ok: false, error: (e && e.message) || String(e) });
      }
    })();
    return true;
  }
  return false;
});

chrome.alarms.create("bridge-keepalive", { periodInMinutes: 0.5 });
loadConfig().then(function () {
  chrome.storage.local.get(["bridgeRecentTasks"], function (res) {
    if (res && Array.isArray(res.bridgeRecentTasks)) {
      recentTasks = res.bridgeRecentTasks.slice(-50);
    }
  });
  connectWS();
});
