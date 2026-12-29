/* 小云雀 Bridge 中继 v2.0 - Popup 逻辑 (popup.js) */
(function () {
  "use strict";

  var els = {
    wsDot: document.getElementById("wsDot"),
    wsText: document.getElementById("wsText"),
    creditNum: document.getElementById("creditNum"),
    tabCountNum: document.getElementById("tabCountNum"),
    activeCountNum: document.getElementById("activeCountNum"),
    activeTasksBox: document.getElementById("activeTasksBox"),
    tabListBox: document.getElementById("tabListBox"),
    newTabBtn: document.getElementById("newTabBtn"),
    refreshCreditsBtn: document.getElementById("refreshCreditsBtn"),
    dropZone: document.getElementById("dropZone"),
    quickFileInput: document.getElementById("quickFileInput"),
    portInput: document.getElementById("portInput"),
    tokenInput: document.getElementById("tokenInput"),
    notifyToggle: document.getElementById("notifyToggle"),
    saveBtn: document.getElementById("saveBtn"),
    reconnectBtn: document.getElementById("reconnectBtn"),
    toast: document.getElementById("toast"),
    taskList: document.getElementById("taskList"),
    videoLockBadge: document.getElementById("videoLockBadge"),
    stopBtn: document.getElementById("stopBtn"),
    resumeBtn: document.getElementById("resumeBtn"),
  };

  var pollTimer = null;
  var loadedConfig = false;

  function showToast(text, isErr) {
    els.toast.textContent = text || "";
    els.toast.className = "toast" + (isErr ? " err" : "");
    if (text) {
      setTimeout(function () {
        if (els.toast.textContent === text) {
          els.toast.textContent = "";
        }
      }, 3500);
    }
  }

  function renderTabs(tabs) {
    els.tabListBox.innerHTML = "";
    if (!tabs || !tabs.length) {
      els.tabListBox.innerHTML = '<div class="hint">未检测到小云雀标签页，点击右上角「+ 新建标签」打开</div>';
      return;
    }
    tabs.forEach(function (t) {
      var row = document.createElement("div");
      row.className = "tab-item" + (t.active ? " active" : "");

      var meta = document.createElement("div");
      meta.className = "tab-meta";
      var title = document.createElement("div");
      title.className = "tab-title";
      title.textContent = "#" + t.id + " · " + (t.title || "小云雀");
      var url = document.createElement("div");
      url.className = "tab-url";
      url.textContent = (t.url || "").replace(/^https?:\/\/www\.xiaoyunque\.com/, "");
      meta.appendChild(title);
      meta.appendChild(url);

      var actions = document.createElement("div");
      actions.className = "row";

      var swBtn = document.createElement("button");
      swBtn.className = "btn-ghost btn-xs";
      swBtn.textContent = t.active ? "当前" : "切换";
      swBtn.disabled = !!t.active;
      swBtn.addEventListener("click", async function () {
        await chrome.runtime.sendMessage({
          type: "popup_tab_action",
          action: "switch_tab",
          payload: { tab_id: t.id },
        });
        refreshStatus();
      });

      var rlBtn = document.createElement("button");
      rlBtn.className = "btn-ghost btn-xs";
      rlBtn.textContent = "刷新";
      rlBtn.addEventListener("click", async function () {
        await chrome.runtime.sendMessage({
          type: "popup_tab_action",
          action: "reload_tab",
          payload: { tab_id: t.id, wait: false },
        });
        showToast("已刷新标签 #" + t.id);
      });

      var clBtn = document.createElement("button");
      clBtn.className = "btn-danger-soft btn-xs";
      clBtn.textContent = "关闭";
      clBtn.addEventListener("click", async function () {
        await chrome.runtime.sendMessage({
          type: "popup_tab_action",
          action: "close_tab",
          payload: { tab_id: t.id },
        });
        refreshStatus();
      });

      actions.appendChild(swBtn);
      actions.appendChild(rlBtn);
      actions.appendChild(clBtn);
      row.appendChild(meta);
      row.appendChild(actions);
      els.tabListBox.appendChild(row);
    });
  }

  function renderStatus(st) {
    if (!st || !st.ok) {
      els.wsDot.className = "dot err";
      els.wsText.textContent = "后台无响应";
      return;
    }
    var connected = !!st.ws_connected;
    els.wsDot.className = "dot " + (connected ? "ok" : st.ws_state === "no_token" ? "warn" : "err");
    var stateLabels = {
      connected: "已连接",
      connecting: "连接中…",
      reconnecting: "重连中…",
      disconnected: "未连接",
      no_token: "未配置令牌",
      error: "连接错误",
    };
    els.wsText.textContent = stateLabels[st.ws_state] || st.ws_state || "未知";

    els.creditNum.textContent =
      st.credits !== null && st.credits !== undefined ? String(st.credits) : "--";
    var tabs = st.tabs || [];
    els.tabCountNum.textContent = String(tabs.length);
    var running = st.active_tasks || [];
    els.activeCountNum.textContent = String(running.length);

    els.activeTasksBox.innerHTML = "";
    running.forEach(function (item) {
      var div = document.createElement("div");
      div.className = "task-active";
      div.textContent =
        "运行中 Tab #" +
        item.tab_id +
        " · " +
        item.action +
        (item.model ? " [" + item.model + "]" : "") +
        " " +
        (item.prompt || "");
      els.activeTasksBox.appendChild(div);
    });

    renderTabs(tabs);

    var cfg = st.config || {};
    if (!loadedConfig && cfg.port) {
      els.portInput.value = cfg.port;
      loadedConfig = true;
    }
    if (cfg.notifications_enabled !== undefined) {
      els.notifyToggle.checked = !!cfg.notifications_enabled;
    }

    if (st.allow_video_generation) {
      els.videoLockBadge.textContent = "视频已解锁";
      els.videoLockBadge.style.background = "#fef3c7";
      els.videoLockBadge.style.color = "#92400e";
    } else {
      els.videoLockBadge.textContent = "视频已硬锁";
      els.videoLockBadge.style.background = "#ffe4e6";
      els.videoLockBadge.style.color = "#be123c";
    }

    var tasks = st.recent_tasks || [];
    if (!tasks.length) {
      els.taskList.innerHTML = "<li>暂无任务</li>";
      return;
    }
    els.taskList.innerHTML = "";
    tasks
      .slice()
      .reverse()
      .forEach(function (task) {
        var li = document.createElement("li");
        var time = (task.time || "").replace("T", " ").replace(/\..*$/, "");
        var action = task.action || "unknown";
        var tabTag = task.tab_id ? " [#" + task.tab_id + "]" : "";
        var status = task.ok === false || task.error ? "失败 " + (task.error || "") : "成功";
        if (task.elapsed_s) {
          status += " (" + task.elapsed_s + "s)";
        }
        li.textContent = time + tabTag + " " + action + " · " + status;
        els.taskList.appendChild(li);
      });
  }

  async function refreshStatus() {
    try {
      var st = await chrome.runtime.sendMessage({ type: "get_status" });
      renderStatus(st);
    } catch (e) {
      els.wsDot.className = "dot err";
      els.wsText.textContent = "后台无响应";
    }
  }

  async function loadInputsFromStorage() {
    try {
      var stored = await chrome.storage.local.get([
        "bridgePort",
        "bridgeToken",
        "notificationsEnabled",
      ]);
      if (stored.bridgePort) {
        els.portInput.value = stored.bridgePort;
      }
      if (stored.bridgeToken) {
        els.tokenInput.value = stored.bridgeToken;
      }
      if (stored.notificationsEnabled !== undefined) {
        els.notifyToggle.checked = !!stored.notificationsEnabled;
      }
      loadedConfig = true;
    } catch (e) {}
  }

  function fileToPayload(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () {
        var dataUrl = String(reader.result || "");
        var b64 = dataUrl.indexOf(",") !== -1 ? dataUrl.split(",", 2)[1] : dataUrl;
        resolve({
          filename: file.name,
          mime_type: file.type || "image/png",
          base64: b64,
          size_bytes: file.size,
        });
      };
      reader.onerror = function () {
        reject(new Error("读取文件失败: " + file.name));
      };
      reader.readAsDataURL(file);
    });
  }

  async function handleQuickUpload(fileList) {
    if (!fileList || !fileList.length) return;
    els.dropZone.textContent = "正在上传 " + fileList.length + " 个文件…";
    try {
      var payloads = [];
      for (var i = 0; i < fileList.length; i++) {
        payloads.push(await fileToPayload(fileList[i]));
      }
      var res = await chrome.runtime.sendMessage({
        type: "popup_upload_files",
        files: payloads,
      });
      if (res && res.ok) {
        showToast("已上传 " + payloads.length + " 个素材到当前小云雀标签页");
      } else {
        showToast("上传失败: " + ((res && (res.message || res.error)) || "未知错误"), true);
      }
    } catch (e) {
      showToast("上传异常: " + e.message, true);
    } finally {
      els.dropZone.textContent = "拖拽图片到此处，或点击选择文件上传";
      els.quickFileInput.value = "";
    }
  }

  els.dropZone.addEventListener("click", function () {
    els.quickFileInput.click();
  });
  els.quickFileInput.addEventListener("change", function () {
    handleQuickUpload(els.quickFileInput.files);
  });
  els.dropZone.addEventListener("dragover", function (e) {
    e.preventDefault();
    els.dropZone.classList.add("dragover");
  });
  els.dropZone.addEventListener("dragleave", function () {
    els.dropZone.classList.remove("dragover");
  });
  els.dropZone.addEventListener("drop", function (e) {
    e.preventDefault();
    els.dropZone.classList.remove("dragover");
    handleQuickUpload(e.dataTransfer && e.dataTransfer.files);
  });

  els.newTabBtn.addEventListener("click", async function () {
    var res = await chrome.runtime.sendMessage({
      type: "popup_tab_action",
      action: "open_tab",
      payload: { url: "https://www.xiaoyunque.com/home", active: true, wait: false },
    });
    if (res && res.ok) {
      showToast("已新建小云雀标签页");
      setTimeout(refreshStatus, 500);
    } else {
      showToast("新建标签失败", true);
    }
  });

  els.refreshCreditsBtn.addEventListener("click", async function () {
    var res = await chrome.runtime.sendMessage({ type: "popup_refresh_credits" });
    if (res && res.ok && res.result) {
      showToast("当前积分余额: " + (res.result.credits ?? "未知"));
      refreshStatus();
    } else {
      showToast("刷新积分失败", true);
    }
  });

  els.notifyToggle.addEventListener("change", async function () {
    await chrome.runtime.sendMessage({
      type: "save_config",
      notificationsEnabled: els.notifyToggle.checked,
    });
    showToast(els.notifyToggle.checked ? "已开启桌面通知" : "已关闭桌面通知");
  });

  els.saveBtn.addEventListener("click", async function () {
    var port = parseInt(els.portInput.value, 10);
    if (!port || port < 1 || port > 65535) {
      showToast("端口无效（1-65535）", true);
      return;
    }
    var token = (els.tokenInput.value || "").trim();
    if (!token) {
      showToast("请输入配对令牌", true);
      return;
    }
    await chrome.storage.local.set({
      bridgePort: port,
      bridgeToken: token,
      notificationsEnabled: els.notifyToggle.checked,
    });
    try {
      await chrome.runtime.sendMessage({
        type: "save_config",
        port: port,
        token: token,
        notificationsEnabled: els.notifyToggle.checked,
      });
    } catch (e) {}
    showToast("已保存，正在重连…");
    setTimeout(refreshStatus, 600);
  });

  els.reconnectBtn.addEventListener("click", async function () {
    try {
      await chrome.runtime.sendMessage({ type: "reconnect" });
      showToast("已触发重连");
    } catch (e) {
      showToast("重连失败: " + e.message, true);
    }
    setTimeout(refreshStatus, 600);
  });

  els.stopBtn.addEventListener("click", async function () {
    els.stopBtn.disabled = true;
    els.stopBtn.textContent = "正在停止…";
    try {
      var res = await chrome.runtime.sendMessage({ type: "emergency_stop" });
      showToast(
        res && res.ok
          ? "已发送紧急停止，通知标签页 " + (res.notified_tabs || 0) + " 个"
          : "停止失败",
        !(res && res.ok)
      );
    } catch (e) {
      showToast("停止失败: " + e.message, true);
    }
    setTimeout(function () {
      els.stopBtn.disabled = false;
      els.stopBtn.textContent = "紧急停止 (STOP)";
    }, 1000);
    refreshStatus();
  });

  els.resumeBtn.addEventListener("click", async function () {
    await chrome.runtime.sendMessage({ type: "resume" });
    showToast("已恢复运行");
    refreshStatus();
  });

  loadInputsFromStorage().then(refreshStatus);
  pollTimer = setInterval(refreshStatus, 2000);
  window.addEventListener("unload", function () {
    if (pollTimer) {
      clearInterval(pollTimer);
    }
  });
})();
