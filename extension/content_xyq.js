/* 小云雀网页版内容脚本 v2.0（content_xyq.js）
 *
 * 仅使用多层语义定位：ARIA 标签、文本/角色、原生元素（textarea / contenteditable / file input / img / audio）。
 * 严禁依赖 CSS Modules 混淆类名。
 *
 * 功能：
 *  - inspect_dom / check_login / get_credits / get_progress
 *  - discover_models_and_pricing（只读探测所有创作模式、模型、比例/分辨率/时长及积分消耗，绝不点击发送/生成）
 *  - inspect_task_center（读取任务中心进行中/已完成/失败任务列表）
 *  - select_mode / select_model（精准切换创作模式与模型/比例/分辨率，默认拒绝视频生成模式）
 *  - upload_files / send_prompt / generate_image / generate_audio / agent_chat / cancel_task
 */
(function () {
  "use strict";

  if (window.__XYQ_BRIDGE_CONTENT_LOADED__) {
    return;
  }
  window.__XYQ_BRIDGE_CONTENT_LOADED__ = true;

  var VIDEO_TEXT_RE = /视频|video/i;
  var GENERATING_TEXT_RE = /生成中|正在生成|排队中|创作中|生成中\.\.\.|loading|generating/i;
  var READONLY_ACTIONS = {
    discover_models_and_pricing: true,
    inspect_dom: true,
    inspect_task_center: true,
    get_credits: true,
    get_progress: true,
    check_login: true,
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

  var emergencyStopped = false;
  var currentAbort = false;

  function sleep(ms) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
    });
  }

  function makeError(code, message) {
    var err = new Error(message || code);
    err.code = code;
    return err;
  }

  function isVideoCommand(action, payload) {
    var act = String(action || "").toLowerCase();
    if (!act) {
      return true;
    }
    if (READONLY_ACTIONS[act]) {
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

  function isVisible(el) {
    if (!el || !el.getBoundingClientRect) {
      return false;
    }
    var rect = el.getBoundingClientRect();
    if (rect.width <= 0 && rect.height <= 0) {
      return false;
    }
    var style = window.getComputedStyle(el);
    return style.visibility !== "hidden" && style.display !== "none" && style.opacity !== "0";
  }

  function qsa(selector, root) {
    try {
      return Array.prototype.slice.call((root || document).querySelectorAll(selector));
    } catch (e) {
      return [];
    }
  }

  function elementLabel(el) {
    if (!el) {
      return "";
    }
    var parts = [];
    if (el.getAttribute) {
      parts.push(el.getAttribute("aria-label") || "");
      parts.push(el.getAttribute("title") || "");
    }
    parts.push(el.innerText || el.textContent || "");
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function dispatchRealClick(el) {
    try {
      el.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new PointerEvent("pointerup", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true }));
    } catch (e) {}
    el.click();
    return true;
  }

  /** 所有正常操作点击统一走这里：命中“视频/video”文字立即抛红线错误。 */
  function safeClick(el) {
    if (!el) {
      throw makeError("ELEMENT_NOT_FOUND", "待点击元素不存在");
    }
    var label = elementLabel(el);
    if (VIDEO_TEXT_RE.test(label)) {
      throw makeError(
        "VIDEO_GENERATION_BLOCKED",
        "安全红线：禁止点击视频相关入口（" + label.slice(0, 40) + "）"
      );
    }
    return dispatchRealClick(el);
  }

  /** 只读探测点击：仅允许点击模式/模型下拉面板项，绝不允许点击发送/生成按钮。 */
  function inspectOnlyClick(el) {
    if (!el) {
      return false;
    }
    var label = elementLabel(el);
    var compact = label.replace(/\s+/g, "");
    if (/开始生成|立即生成|发送|提交|开始创作/.test(label) || /^生成(\d*积分?)?$/.test(compact)) {
      throw makeError("INSPECT_GUARD", "只读探测禁止点击生成/发送按钮: " + label);
    }
    return dispatchRealClick(el);
  }

  function pressEscape() {
    try {
      document.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true })
      );
      document.dispatchEvent(
        new KeyboardEvent("keyup", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true })
      );
    } catch (e) {}
  }

  // ---------------------------------------------------------------------
  // 基础 DOM 定位（严禁依赖 CSS Modules 混淆类名）
  // ---------------------------------------------------------------------

  function findPromptInput() {
    var textareas = qsa("textarea").filter(isVisible);
    var placeholders = [/描述你的想法/, /输入你的创作灵感/, /描述.*想法/, /灵感/, /提示词/, /输入/];
    for (var p = 0; p < placeholders.length; p++) {
      for (var i = 0; i < textareas.length; i++) {
        var ph = textareas[i].getAttribute("placeholder") || "";
        if (placeholders[p].test(ph)) {
          return textareas[i];
        }
      }
    }
    if (textareas.length) {
      return textareas[0];
    }
    var editables = qsa('[contenteditable="true"]').filter(isVisible);
    return editables.length ? editables[0] : null;
  }

  function findLowestCommonAncestor(a, b) {
    if (!a || !b) {
      return null;
    }
    var ancestors = [];
    var cur = a;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      ancestors.push(cur);
      cur = cur.parentElement;
    }
    cur = b;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      if (ancestors.indexOf(cur) !== -1) {
        return cur;
      }
      cur = cur.parentElement;
    }
    return null;
  }

  function findAddMaterialButton() {
    var selectors = [
      '[aria-label="添加素材"]',
      '[aria-label*="添加素材"]',
      '[aria-label*="上传素材"]',
      '[aria-label*="上传"]',
    ];
    for (var i = 0; i < selectors.length; i++) {
      var found = qsa(selectors[i]).filter(isVisible);
      if (found.length) {
        return found[0];
      }
    }
    var candidates = qsa('button, [role="button"], label').filter(isVisible);
    for (var j = 0; j < candidates.length; j++) {
      var text = (candidates[j].innerText || candidates[j].textContent || "").replace(/\s+/g, "");
      if (text.indexOf("添加素材") !== -1) {
        return candidates[j];
      }
    }
    return null;
  }

  function findComposerContainer() {
    var input = findPromptInput();
    if (!input) {
      return null;
    }
    var addBtn = findAddMaterialButton();
    if (addBtn) {
      var lca = findLowestCommonAncestor(input, addBtn);
      if (lca && lca.getBoundingClientRect().height < 680) {
        return lca;
      }
    }
    var node = input.parentElement;
    var best = node;
    for (var i = 0; i < 12 && node && node !== document.body; i++) {
      var rect = node.getBoundingClientRect();
      var ctrlCount = qsa('button, [role="button"], svg, input[type="file"]', node).length;
      if (ctrlCount >= 2 && rect.height < 600 && rect.width >= 280) {
        best = node;
        if (ctrlCount >= 4 && rect.height >= 90) {
          return node;
        }
      }
      node = node.parentElement;
    }
    return best;
  }

  function findComposerIconButtons(composer) {
    if (!composer) {
      return [];
    }
    var svgs = qsa("svg", composer);
    var results = [];
    var seen = [];
    for (var i = 0; i < svgs.length; i++) {
      var svg = svgs[i];
      if (!isVisible(svg)) {
        continue;
      }
      var target = null;
      var cur = svg.parentElement;
      for (var d = 0; d < 4 && cur && cur !== composer; d++) {
        var r = cur.getBoundingClientRect();
        if (r.width >= 18 && r.width <= 80 && r.height >= 18 && r.height <= 80) {
          var tag = cur.tagName;
          var role = cur.getAttribute("role") || "";
          var style = window.getComputedStyle(cur);
          var clickable =
            tag === "BUTTON" ||
            role === "button" ||
            style.cursor === "pointer" ||
            !!cur.getAttribute("aria-label");
          if (clickable) {
            target = cur;
            if (tag === "BUTTON" || role === "button") {
              break;
            }
          } else if (!target) {
            target = cur;
          }
        }
        cur = cur.parentElement;
      }
      if (!target || seen.indexOf(target) !== -1 || !isVisible(target)) {
        continue;
      }
      var lbl = elementLabel(target);
      if (VIDEO_TEXT_RE.test(lbl)) {
        continue;
      }
      seen.push(target);
      results.push(target);
    }
    return results;
  }

  function findSendButton() {
    var aria = qsa(
      '[aria-label="开始生成"], [aria-label*="开始生成"], [aria-label*="发送"], [aria-label*="提交"]'
    ).filter(isVisible);
    if (aria.length) {
      return aria[0];
    }
    var candidates = qsa('button, [role="button"], [role="tab"], a').filter(isVisible);
    var exact = /^(发送|生成|立即生成|开始生成|开始创作)$/;
    for (var i = 0; i < candidates.length; i++) {
      var text = (candidates[i].innerText || candidates[i].textContent || "").replace(/\s+/g, "").trim();
      if (exact.test(text)) {
        return candidates[i];
      }
    }
    var composer = findComposerContainer();
    var promptEl = findPromptInput();
    if (composer && promptEl) {
      var inputRect = promptEl.getBoundingClientRect();
      var compRect = composer.getBoundingClientRect();
      var pool = findComposerIconButtons(composer).concat(qsa('button, [role="button"]', composer));
      var seenPool = [];
      var iconBtns = pool.filter(function (el) {
        if (!isVisible(el) || seenPool.indexOf(el) !== -1) {
          return false;
        }
        seenPool.push(el);
        var lbl = elementLabel(el);
        if (VIDEO_TEXT_RE.test(lbl) || lbl.indexOf("添加素材") !== -1 || lbl.indexOf("偏好") !== -1) {
          return false;
        }
        var r = el.getBoundingClientRect();
        var isRightSide =
          r.left >= inputRect.left + inputRect.width * 0.5 || r.right >= compRect.right - 96;
        var isCompact = r.width >= 18 && r.width <= 76 && r.height >= 18 && r.height <= 76;
        return isRightSide && isCompact && lbl.length <= 6;
      });
      if (iconBtns.length) {
        iconBtns.sort(function (a, b) {
          var ra = a.getBoundingClientRect();
          var rb = b.getBoundingClientRect();
          return rb.right - ra.right || rb.bottom - ra.bottom;
        });
        return iconBtns[0];
      }
    }
    return null;
  }

  function findModeSelectorButton() {
    var btns = qsa('[aria-label="选择创作模式"], [aria-label*="创作模式"]').filter(isVisible);
    return btns.length ? btns[0] : null;
  }

  function findModelSelectorButton() {
    var btns = qsa(
      '[aria-label*="模型选择"], [aria-label*="偏好设置"], [aria-label*="选择模型"]'
    ).filter(isVisible);
    if (btns.length) {
      return btns[0];
    }
    var composer = findComposerContainer();
    if (composer) {
      var cands = qsa('button, [role="button"]', composer).filter(isVisible);
      for (var i = 0; i < cands.length; i++) {
        var t = elementLabel(cands[i]);
        if (/美感版|Flash|Pro|Seedream|Seedance|图片|模型|K\b|16:9|9:16|1:1/.test(t)) {
          return cands[i];
        }
      }
    }
    return null;
  }

  // ---------------------------------------------------------------------
  // 积分、当前模式、模型与任务中心读取
  // ---------------------------------------------------------------------

  function getCreditsInfo() {
    var balance = null;
    var estimated = null;
    var currentMode = "";
    var currentModel = "";

    // 1) 顶部积分余额（例如 "积分余额 7331" 或 "7331" 位于顶部栏）
    var allNodes = qsa("button, [role='button'], div, span").filter(isVisible);
    for (var i = 0; i < allNodes.length; i++) {
      var el = allNodes[i];
      var lbl = elementLabel(el);
      var mBal = lbl.match(/积分余额[^\d]{0,6}(\d[\d,]*)/);
      if (mBal) {
        balance = parseInt(mBal[1].replace(/,/g, ""), 10);
        break;
      }
      var title = el.getAttribute ? el.getAttribute("title") || "" : "";
      if (title.indexOf("预计消耗积分") !== -1) {
        var mEst = (el.innerText || el.textContent || "").match(/(\d+)/);
        if (mEst) {
          estimated = parseInt(mEst[1], 10);
        }
      }
    }
    // 兼容顶部纯数字积分按钮（右上角或左侧栏）
    if (balance === null) {
      for (var j = 0; j < allNodes.length; j++) {
        var el2 = allNodes[j];
        var r2 = el2.getBoundingClientRect();
        if (r2.top > 120) continue;
        var txt2 = (el2.innerText || el2.textContent || "").trim();
        if (/^\d{2,7}$/.test(txt2) && el2.querySelector && el2.querySelector("svg")) {
          balance = parseInt(txt2, 10);
          break;
        }
      }
    }

    // 2) 当前创作模式与模型按钮文字
    var modeBtn = findModeSelectorButton();
    if (modeBtn) {
      currentMode = (modeBtn.innerText || modeBtn.textContent || "").replace(/\s+/g, " ").trim();
    }
    var modelBtn = findModelSelectorButton();
    if (modelBtn) {
      currentModel = (modelBtn.innerText || modelBtn.textContent || "").replace(/\s+/g, " ").trim();
    }

    // 3) 若未从 title="预计消耗积分" 读到，则检查发送按钮附近的积分徽标
    if (estimated === null) {
      var sendBtn = findSendButton();
      var composer = findComposerContainer();
      if (sendBtn && composer) {
        var sr = sendBtn.getBoundingClientRect();
        var compNodes = qsa("div, span, button", composer).filter(isVisible);
        for (var k = 0; k < compNodes.length; k++) {
          var cn = compNodes[k];
          var cr = cn.getBoundingClientRect();
          if (Math.abs(cr.top - sr.top) < 40 && cr.right <= sr.left + 30 && cr.left >= sr.left - 120) {
            var ctxt = (cn.innerText || cn.textContent || "").trim();
            if (/^\d{1,4}$/.test(ctxt)) {
              estimated = parseInt(ctxt, 10);
              break;
            }
          }
        }
      }
    }

    return {
      credits: balance,
      estimated_credits: estimated,
      current_mode: currentMode,
      current_model: currentModel,
      url: location.href,
      checked_at: new Date().toISOString(),
    };
  }

  function findVisibleOverlays() {
    var overlays = qsa(
      '[role="menu"], [role="listbox"], [role="dialog"], [role="tooltip"], [data-radix-popper-content-wrapper], [class*="popover"], [class*="dropdown"], [class*="modal"], [class*="drawer"], [class*="Select"], [class*="Popup"]'
    ).filter(isVisible);
    // 兜底：高 z-index 浮层
    if (!overlays.length) {
      qsa("body > div").forEach(function (d) {
        if (!isVisible(d)) return;
        var st = window.getComputedStyle(d);
        var z = parseInt(st.zIndex, 10) || 0;
        if (z >= 100 && (d.innerText || "").trim().length > 0) {
          overlays.push(d);
        }
      });
    }
    return overlays;
  }

  function extractOverlayOptions(overlays) {
    var items = [];
    var seen = {};
    overlays.forEach(function (ov) {
      var nodes = qsa('[role="menuitem"], [role="option"], button, [role="button"], li, div', ov).filter(
        isVisible
      );
      nodes.forEach(function (el) {
        var r = el.getBoundingClientRect();
        if (r.width < 30 || r.height < 18 || r.height > 160) return;
        var txt = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
        if (!txt || txt.length > 120 || seen[txt]) return;
        // 跳过整块容器（包含过多换行子项）
        if (el.children && el.children.length > 6) return;
        seen[txt] = true;
        items.push({
          text: txt,
          aria: el.getAttribute("aria-label") || "",
          selected:
            el.getAttribute("aria-selected") === "true" ||
            el.getAttribute("aria-checked") === "true" ||
            el.getAttribute("data-state") === "checked" ||
            el.getAttribute("data-state") === "active",
          el: el,
        });
      });
    });
    return items;
  }

  async function selectMode(targetMode, allowVideoInspect) {
    targetMode = String(targetMode || "").trim();
    if (!targetMode) {
      throw makeError("EMPTY_MODE", "mode 不能为空");
    }
    if (!allowVideoInspect && VIDEO_TEXT_RE.test(targetMode)) {
      throw makeError("VIDEO_GENERATION_BLOCKED", "安全红线：禁止切换到视频生成模式");
    }
    var modeBtn = findModeSelectorButton();
    if (modeBtn) {
      var cur = (modeBtn.innerText || modeBtn.textContent || "").replace(/\s+/g, "").trim();
      if (cur.indexOf(targetMode.replace(/\s+/g, "")) !== -1) {
        return { switched: false, already_active: true, mode: cur };
      }
      inspectOnlyClick(modeBtn);
      await sleep(450);
      var opts = extractOverlayOptions(findVisibleOverlays());
      var normTarget = targetMode.toLowerCase().replace(/\s+/g, "");
      var matched = opts.find(function (o) {
        return o.text.toLowerCase().replace(/\s+/g, "").indexOf(normTarget) !== -1;
      });
      if (matched) {
        if (allowVideoInspect) {
          inspectOnlyClick(matched.el);
        } else {
          safeClick(matched.el);
        }
        await sleep(500);
        return { switched: true, mode: matched.text };
      }
      pressEscape();
      await sleep(200);
    }
    // 兜底：页面上的模式标签页按钮
    var tabBtns = qsa('[role="tab"], button, [role="button"]').filter(isVisible);
    for (var i = 0; i < tabBtns.length; i++) {
      var t = (tabBtns[i].innerText || tabBtns[i].textContent || "").replace(/\s+/g, "").trim();
      if (t && t.length <= 16 && t.indexOf(targetMode.replace(/\s+/g, "")) !== -1) {
        if (allowVideoInspect) {
          inspectOnlyClick(tabBtns[i]);
        } else {
          safeClick(tabBtns[i]);
        }
        await sleep(500);
        return { switched: true, mode: t };
      }
    }
    return { switched: false, mode: targetMode, error: "MODE_NOT_FOUND" };
  }

  async function selectModel(payload) {
    payload = payload || {};
    var modelName = String(payload.model || "").trim();
    var ratio = String(payload.ratio || "").trim();
    var resolution = String(payload.resolution || "").trim();
    var modelBtn = findModelSelectorButton();
    if (!modelBtn) {
      return { ok: false, error: "MODEL_BUTTON_NOT_FOUND", credits: getCreditsInfo() };
    }
    inspectOnlyClick(modelBtn);
    await sleep(500);
    var overlays = findVisibleOverlays();
    var opts = extractOverlayOptions(overlays);
    var clicked = [];

    function clickOptionByText(needle) {
      if (!needle) return null;
      var norm = needle.toLowerCase().replace(/\s+/g, "");
      // 优先精确包含最短文本
      var matches = opts.filter(function (o) {
        return o.text.toLowerCase().replace(/\s+/g, "").indexOf(norm) !== -1;
      });
      if (!matches.length) return null;
      matches.sort(function (a, b) {
        return a.text.length - b.text.length;
      });
      safeClick(matches[0].el);
      return matches[0].text;
    }

    if (modelName) {
      var mHit = clickOptionByText(modelName);
      if (mHit) {
        clicked.push({ kind: "model", text: mHit });
        await sleep(350);
        opts = extractOverlayOptions(findVisibleOverlays());
      }
    }
    if (ratio) {
      var rHit = clickOptionByText(ratio);
      if (rHit) {
        clicked.push({ kind: "ratio", text: rHit });
        await sleep(250);
        opts = extractOverlayOptions(findVisibleOverlays());
      }
    }
    if (resolution) {
      var resHit = clickOptionByText(resolution);
      if (resHit) {
        clicked.push({ kind: "resolution", text: resHit });
        await sleep(250);
      }
    }

    pressEscape();
    await sleep(300);
    var afterCredits = getCreditsInfo();
    return {
      selected: clicked,
      current_model: afterCredits.current_model,
      estimated_credits: afterCredits.estimated_credits,
      credits: afterCredits.credits,
    };
  }

  /** 只读全站功能、模式、模型与积分探测（绝不点击发送/生成按钮）。 */
  async function discoverModelsAndPricing(payload) {
    payload = payload || {};
    var probePrices = !!payload.probe_prices;
    var result = {
      url: location.href,
      title: document.title,
      credits: getCreditsInfo().credits,
      nav_items: [],
      modes: [],
      mode_details: {},
      checked_at: new Date().toISOString(),
    };

    // 1) 抓取页面导航/功能入口文字
    var seenNav = {};
    qsa('nav a, nav button, aside a, aside button, header button, [role="tab"]').forEach(function (el) {
      if (!isVisible(el)) return;
      var t = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      if (t && t.length <= 24 && !seenNav[t]) {
        seenNav[t] = true;
        result.nav_items.push(t);
      }
    });

    // 2) 打开创作模式菜单读取所有模式
    var modeBtn = findModeSelectorButton();
    var originalMode = modeBtn
      ? (modeBtn.innerText || modeBtn.textContent || "").replace(/\s+/g, " ").trim()
      : "";
    if (modeBtn) {
      inspectOnlyClick(modeBtn);
      await sleep(500);
      var modeOpts = extractOverlayOptions(findVisibleOverlays());
      result.modes = modeOpts
        .map(function (o) {
          return o.text;
        })
        .filter(function (t) {
          return t.length <= 40;
        });
      pressEscape();
      await sleep(300);
    }

    // 3) 依次只读探测核心模式（图片生成 / 视频生成 / 音频生成）的模型与积分
    var inspectTargets = Array.isArray(payload.modes) && payload.modes.length
      ? payload.modes
      : ["图片生成", "视频生成", "音频生成"];
    var modelNameRe = /(图片模型|旗舰生图|图片美学|Seedream|Qwen|Anycook|Seedance|HappyWan|HappyHorse|影灵|Wan\s*3|Seed Audio)/i;

    try {
      for (var i = 0; i < inspectTargets.length; i++) {
        if (emergencyStopped || currentAbort) {
          throw makeError("CANCELLED", "只读探测已被紧急停止中断");
        }
        var modeName = inspectTargets[i];
        var sw = await selectMode(modeName, true);
        await sleep(500);
        var modeCredits = getCreditsInfo();
        var detail = {
          switched: !!sw.switched || !!sw.already_active,
          current_mode: modeCredits.current_mode,
          current_model: modeCredits.current_model,
          estimated_credits: modeCredits.estimated_credits,
          panel_text: "",
          options: [],
          probed_models: [],
        };
        var mBtn = findModelSelectorButton();
        if (mBtn) {
          inspectOnlyClick(mBtn);
          await sleep(550);
          var ovs = findVisibleOverlays();
          detail.panel_text = ovs
            .map(function (ov) {
              return (ov.innerText || "").replace(/\n{2,}/g, "\n").trim();
            })
            .filter(Boolean)
            .join("\n---\n")
            .slice(0, 3000);
          var rawOpts = extractOverlayOptions(ovs);
          detail.options = rawOpts
            .map(function (o) {
              return { text: o.text, selected: o.selected };
            })
            .slice(0, 60);

          if (probePrices) {
            var modelNames = [];
            var seenM = {};
            rawOpts.forEach(function (o) {
              if (modelNameRe.test(o.text) && o.text.length <= 120) {
                var shortKey = o.text.split(/\s+NEW|\s+Beta|\s+限时优惠/)[0].trim();
                if (shortKey && !seenM[shortKey]) {
                  seenM[shortKey] = true;
                  modelNames.push({ key: shortKey, full: o.text });
                }
              }
            });
            pressEscape();
            await sleep(250);

            for (var m = 0; m < modelNames.length; m++) {
              if (emergencyStopped || currentAbort) {
                throw makeError("CANCELLED", "模型价格探测已被紧急停止中断");
              }
              var targetModel = modelNames[m];
              var curBtn = findModelSelectorButton();
              if (!curBtn) break;
              inspectOnlyClick(curBtn);
              await sleep(350);
              var curOpts = extractOverlayOptions(findVisibleOverlays());
              var hit = curOpts.find(function (o) {
                return o.text.indexOf(targetModel.key) !== -1;
              });
              if (hit) {
                inspectOnlyClick(hit.el);
                await sleep(280);
                pressEscape();
                await sleep(260);
                var cInfo = getCreditsInfo();
                detail.probed_models.push({
                  name: targetModel.key,
                  description: targetModel.full,
                  current_model_label: cInfo.current_model,
                  estimated_credits: cInfo.estimated_credits,
                });
              } else {
                pressEscape();
                await sleep(200);
              }
            }
          } else {
            pressEscape();
            await sleep(300);
          }
        }
        result.mode_details[modeName] = detail;
      }
    } finally {
      // 4) 无论探测是否中途抛错，始终切回“图片生成”安全模式，绝不遗留在视频模式
      try {
        pressEscape();
        await sleep(200);
        await selectMode("图片生成", false);
        await sleep(350);
        await selectModel({ model: "Seedream 4.0 美感版" });
        await sleep(250);
      } catch (restoreErr) {}
    }

    result.restored_mode = getCreditsInfo().current_mode;
    result.restored_model = getCreditsInfo().current_model;
    result.restored_estimated_credits = getCreditsInfo().estimated_credits;
    result.original_mode = originalMode;
    return result;
  }

  /** 读取任务中心（进行中 / 已完成 / 失败任务列表）。 */
  async function inspectTaskCenter() {
    var btns = qsa('button, [role="button"], div, span').filter(function (el) {
      if (!isVisible(el)) return false;
      var t = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      return /^任务中心(\s*\d+)?$/.test(t);
    });
    if (!btns.length) {
      return { found: false, tasks: [], raw_text: "", url: location.href };
    }
    safeClick(btns[0]);
    await sleep(600);
    var ovs = findVisibleOverlays();
    var rawText = ovs
      .map(function (ov) {
        return (ov.innerText || "").trim();
      })
      .filter(Boolean)
      .join("\n---\n")
      .slice(0, 3000);
    var lines = rawText
      .split(/\r?\n/)
      .map(function (s) {
        return s.trim();
      })
      .filter(Boolean);
    pressEscape();
    await sleep(250);
    return {
      found: true,
      button_text: (btns[0].innerText || "").replace(/\s+/g, " ").trim(),
      lines: lines.slice(0, 80),
      raw_text: rawText,
      checked_at: new Date().toISOString(),
    };
  }

  // ---------------------------------------------------------------------
  // 图片/音频检测与生成
  // ---------------------------------------------------------------------

  function findImageModeTab() {
    var labels = ["图片生成", "图片偏好"];
    for (var k = 0; k < labels.length; k++) {
      var target = labels[k];
      var candidates = qsa('[role="tab"], button, [role="button"], [role="radio"], label, span').filter(
        function (el) {
          var text = (el.innerText || el.textContent || "").replace(/\s+/g, "");
          return isVisible(el) && text.length <= 12 && text === target;
        }
      );
      if (candidates.length) {
        return candidates[0];
      }
    }
    return null;
  }

  function detectActiveVideoMode() {
    var modeBtn = findModeSelectorButton();
    if (modeBtn) {
      var mt = (modeBtn.innerText || modeBtn.textContent || "").trim();
      if (VIDEO_TEXT_RE.test(mt)) {
        return mt;
      }
    }
    var selected = qsa('[aria-selected="true"], [aria-checked="true"], [data-state="active"]');
    for (var i = 0; i < selected.length; i++) {
      var text = (selected[i].innerText || selected[i].textContent || "").trim();
      if (text && text.length <= 20 && VIDEO_TEXT_RE.test(text)) {
        return text;
      }
    }
    return "";
  }

  function ensureNonVideoMode() {
    var activeVideo = detectActiveVideoMode();
    var modeSelectors = qsa('[aria-label="选择创作模式"]').filter(isVisible);
    for (var m = 0; m < modeSelectors.length; m++) {
      var mText = (modeSelectors[m].innerText || modeSelectors[m].textContent || "")
        .replace(/\s+/g, "")
        .trim();
      if (mText.indexOf("图片生成") !== -1 || mText.indexOf("图片偏好") !== -1) {
        return { mode: "image", clicked: null, already_active: true, switched_from_video: false };
      }
    }
    var imageTab = findImageModeTab();
    if (imageTab) {
      var clickedLabel = (imageTab.innerText || imageTab.textContent || "").replace(/\s+/g, "").trim();
      safeClick(imageTab);
      return { mode: "image", clicked: clickedLabel || "图片模式", switched_from_video: !!activeVideo };
    }
    if (activeVideo) {
      throw makeError(
        "VIDEO_GENERATION_BLOCKED",
        "安全红线：当前处于视频偏好模式且未找到图片模式入口，拒绝继续"
      );
    }
    return { mode: "image", clicked: null, switched_from_video: false };
  }

  function collectByteimgUrls() {
    var urls = [];
    var seen = {};
    function push(u) {
      if (u && u.indexOf("byteimg.com") !== -1 && !seen[u]) {
        seen[u] = true;
        urls.push(u);
      }
    }
    qsa("img").forEach(function (img) {
      push(img.currentSrc || img.src || "");
    });
    qsa('[style*="byteimg.com"]').forEach(function (el) {
      var bg = el.style && (el.style.backgroundImage || "");
      var m = /url\(["']?([^"')]+)["']?\)/g;
      var match;
      while ((match = m.exec(bg))) {
        push(match[1]);
      }
    });
    return urls;
  }

  function isMediaCdnUrl(src) {
    if (!src || src.indexOf("data:image/svg") === 0) {
      return false;
    }
    return /(byteimg\.com|volces\.com|ibytedtos\.com|toutiaoimg\.com|bytecdn)/i.test(src);
  }

  function canonicalImageKey(src) {
    var base = String(src || "").split("?")[0];
    var idx = base.indexOf("~tplv-");
    if (idx !== -1) {
      base = base.slice(0, idx);
    }
    return base;
  }

  function collectHdImages() {
    var byKey = {};
    var order = [];
    var composer = findComposerContainer();
    qsa("img").forEach(function (img) {
      if (composer && composer.contains(img)) {
        return;
      }
      var src = img.currentSrc || img.src || "";
      if (!isMediaCdnUrl(src)) {
        return;
      }
      var w = img.naturalWidth || 0;
      var h = img.naturalHeight || 0;
      if (w >= 256) {
        var key = canonicalImageKey(src);
        var area = w * h;
        if (!byKey[key]) {
          byKey[key] = { url: src, naturalWidth: w, naturalHeight: h, area: area };
          order.push(key);
        } else if (area > byKey[key].area) {
          byKey[key] = { url: src, naturalWidth: w, naturalHeight: h, area: area };
        }
      }
    });
    return order.map(function (k) {
      var item = byKey[k];
      return { url: item.url, naturalWidth: item.naturalWidth, naturalHeight: item.naturalHeight };
    });
  }

  function collectAudioUrls() {
    var urls = [];
    var seen = {};
    qsa("audio, audio source").forEach(function (el) {
      var src = el.currentSrc || el.src || el.getAttribute("src") || "";
      if (src && !seen[src]) {
        seen[src] = true;
        urls.push(src);
      }
    });
    return urls;
  }

  function isGenerating() {
    if (qsa('[aria-busy="true"]').some(isVisible)) {
      return true;
    }
    var busySelectors = ['[role="progressbar"]', '[aria-label*="停止生成"]', '[aria-label*="取消生成"]'];
    for (var i = 0; i < busySelectors.length; i++) {
      if (qsa(busySelectors[i]).some(isVisible)) {
        return true;
      }
    }
    var nodes = qsa("button, [role='button'], span, div");
    var inspected = 0;
    for (var j = 0; j < nodes.length && inspected < 400; j++) {
      var el = nodes[j];
      if (!isVisible(el)) {
        continue;
      }
      var text = (el.innerText || el.textContent || "").trim();
      if (!text || text.length > 24) {
        continue;
      }
      inspected += 1;
      if (GENERATING_TEXT_RE.test(text) && text.indexOf("生成视频") === -1) {
        return true;
      }
    }
    return false;
  }

  function extractAgentReply() {
    try {
      var text = (document.body && document.body.innerText) || "";
      text = text.replace(/\s+\n/g, "\n").trim();
      return text.slice(-800);
    } catch (e) {
      return "";
    }
  }

  function describeInput(el) {
    if (!el) {
      return null;
    }
    return {
      tag: el.tagName ? el.tagName.toLowerCase() : "",
      placeholder: el.getAttribute ? el.getAttribute("placeholder") || "" : "",
      aria_label: el.getAttribute ? el.getAttribute("aria-label") || "" : "",
      contenteditable: el.getAttribute ? el.getAttribute("contenteditable") || "" : "",
    };
  }

  function setNativeValue(el, value) {
    if (el.tagName === "TEXTAREA") {
      var textareaSetter = Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        "value"
      ).set;
      el.focus();
      textareaSetter.call(el, value);
    } else if (el.tagName === "INPUT") {
      var inputSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      el.focus();
      inputSetter.call(el, value);
    } else if (el.isContentEditable) {
      el.focus();
      try {
        var sel = window.getSelection();
        var range = document.createRange();
        range.selectNodeContents(el);
        sel.removeAllRanges();
        sel.addRange(range);
        var ok = document.execCommand && document.execCommand("insertText", false, value);
        if (!ok) {
          el.textContent = value;
        }
      } catch (e) {
        el.textContent = value;
      }
    } else {
      el.value = value;
    }
    try {
      el.dispatchEvent(
        new InputEvent("input", { bubbles: true, cancelable: false, inputType: "insertText", data: value })
      );
    } catch (e) {
      el.dispatchEvent(new Event("input", { bubbles: true }));
    }
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function base64ToUint8Array(b64) {
    var clean = String(b64 || "");
    if (clean.indexOf("data:") === 0 && clean.indexOf(",") !== -1) {
      clean = clean.split(",", 2)[1];
    }
    clean = clean.replace(/\s+/g, "");
    var binary = atob(clean);
    var len = binary.length;
    var bytes = new Uint8Array(len);
    for (var i = 0; i < len; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  }

  function buildFileFromPayload(item, index) {
    var bytes = base64ToUint8Array(item.base64 || item.data || "");
    var mime = item.mime_type || "image/png";
    var name = item.filename || "ref_" + Date.now() + "_" + index + ".png";
    return new File([bytes], name, { type: mime, lastModified: Date.now() });
  }

  function findFileInput() {
    var inputs = qsa('input[type="file"]');
    if (!inputs.length) {
      return null;
    }
    function acceptsImage(inp) {
      var accept = (inp.getAttribute("accept") || "").toLowerCase();
      return accept.indexOf("image") !== -1 || accept.indexOf(".png") !== -1 || accept.indexOf(".jpg") !== -1;
    }
    var composer = findComposerContainer();
    if (composer) {
      var inComposer = qsa('input[type="file"]', composer).find(acceptsImage);
      if (inComposer) {
        return inComposer;
      }
    }
    var multiImage = inputs.find(function (inp) {
      return !!inp.multiple && acceptsImage(inp);
    });
    if (multiImage) {
      return multiImage;
    }
    var anyImage = inputs.find(function (inp) {
      var accept = (inp.getAttribute("accept") || "").toLowerCase();
      return !accept || acceptsImage(inp) || accept.indexOf(".*") !== -1;
    });
    return anyImage || inputs[0];
  }

  async function waitForFileInput(timeoutMs) {
    var deadline = Date.now() + timeoutMs;
    var input = findFileInput();
    while (!input && Date.now() < deadline) {
      await sleep(150);
      input = findFileInput();
    }
    return input;
  }

  async function uploadFiles(files) {
    if (!Array.isArray(files) || !files.length) {
      return { uploaded: 0, filenames: [], skipped: true };
    }
    var input = findFileInput();
    if (!input) {
      var addBtn = findAddMaterialButton();
      if (addBtn) {
        safeClick(addBtn);
        await sleep(300);
        input = await waitForFileInput(4000);
      }
    }
    if (!input) {
      throw makeError("FILE_INPUT_NOT_FOUND", "未找到 input[type=file] 且添加素材入口不可用");
    }
    var dt = new DataTransfer();
    var filenames = [];
    for (var i = 0; i < files.length; i++) {
      var file = buildFileFromPayload(files[i], i);
      dt.items.add(file);
      filenames.push(file.name);
    }
    try {
      input.files = dt.files;
    } catch (e) {
      try {
        Object.defineProperty(input, "files", { value: dt.files, configurable: true });
      } catch (e2) {
        throw makeError("FILE_INJECT_FAILED", "无法向 input[type=file] 注入文件: " + e2.message);
      }
    }
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    try {
      var zone = input.closest("form, [aria-label*='添加素材'], [aria-label*='上传']") || input.parentElement;
      if (zone) {
        ["dragenter", "dragover", "drop"].forEach(function (type) {
          var ev = new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt });
          zone.dispatchEvent(ev);
        });
      }
    } catch (e) {}
    return { uploaded: files.length, filenames: filenames, input_found: true };
  }

  async function waitForSendEnabled(timeoutMs) {
    var deadline = Date.now() + (timeoutMs || 12000);
    var btn = findSendButton();
    while (Date.now() < deadline) {
      btn = findSendButton();
      if (btn && !btn.disabled && btn.getAttribute("aria-disabled") !== "true") {
        return btn;
      }
      await sleep(250);
    }
    return btn;
  }

  async function sendPrompt(prompt, options) {
    options = options || {};
    var input = findPromptInput();
    if (!input) {
      throw makeError("PROMPT_INPUT_NOT_FOUND", "未找到提示词输入框（textarea / contenteditable）");
    }
    setNativeValue(input, prompt);
    await sleep(350);
    var clicked = false;
    var button = await waitForSendEnabled(12000);
    if (typeof options.onBeforeClick === "function") {
      options.onBeforeClick();
    }
    var buttonText = "";
    if (options.clickSend !== false) {
      if (button) {
        buttonText = (button.innerText || button.textContent || "").trim();
        safeClick(button);
        clicked = true;
      } else {
        input.dispatchEvent(
          new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true })
        );
        input.dispatchEvent(
          new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true })
        );
      }
    }
    return { filled: true, clicked: clicked, button_text: buttonText };
  }

  function snapshotBaseline() {
    var baseline = {};
    collectByteimgUrls().forEach(function (u) {
      baseline[u] = true;
    });
    qsa("img").forEach(function (img) {
      var src = img.currentSrc || img.src || "";
      if (src) {
        baseline[src] = true;
      }
    });
    return baseline;
  }

  async function waitForNewImages(baseline, timeoutMs) {
    var deadline = Date.now() + timeoutMs;
    var observer = null;
    var mutationResolve = null;
    try {
      observer = new MutationObserver(function () {
        if (mutationResolve) {
          mutationResolve();
          mutationResolve = null;
        }
      });
      observer.observe(document.body || document.documentElement, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["src", "style", "aria-busy", "disabled"],
      });
    } catch (e) {
      observer = null;
    }

    function freshImages() {
      return collectHdImages().filter(function (img) {
        return !baseline[img.url];
      });
    }

    try {
      while (Date.now() < deadline) {
        if (emergencyStopped || currentAbort) {
          throw makeError("CANCELLED", "任务已被取消或紧急停止");
        }
        var fresh = freshImages();
        if (fresh.length > 0 && !isGenerating()) {
          await sleep(900);
          var settled = freshImages();
          if (settled.length >= fresh.length && !isGenerating()) {
            return { images: settled };
          }
        }
        await new Promise(function (resolve) {
          var timer = setTimeout(function () {
            mutationResolve = null;
            resolve();
          }, 350);
          mutationResolve = function () {
            clearTimeout(timer);
            resolve();
          };
        });
      }
      var partial = freshImages();
      throw makeError(
        "GENERATE_TIMEOUT",
        "等待新生成高清图片超时，已捕获 " + partial.length + " 张"
      );
    } finally {
      if (observer) {
        observer.disconnect();
      }
    }
  }

  async function waitForNewAudio(baselineAudio, timeoutMs) {
    var deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (emergencyStopped || currentAbort) {
        throw makeError("CANCELLED", "音频生成已被取消或紧急停止");
      }
      var fresh = collectAudioUrls().filter(function (u) {
        return !baselineAudio[u];
      });
      if (fresh.length > 0 && !isGenerating()) {
        await sleep(800);
        return { audio_urls: fresh };
      }
      await sleep(500);
    }
    throw makeError("AUDIO_TIMEOUT", "等待音频生成结果超时");
  }

  function findCancelButton() {
    var selectors = [
      '[aria-label*="停止生成"]',
      '[aria-label*="取消生成"]',
      '[aria-label*="停止"]',
      '[aria-label*="取消"]',
    ];
    for (var i = 0; i < selectors.length; i++) {
      var found = qsa(selectors[i]).filter(isVisible);
      if (found.length) {
        return found[0];
      }
    }
    var candidates = qsa('button, [role="button"]').filter(isVisible);
    for (var j = 0; j < candidates.length; j++) {
      var text = (candidates[j].innerText || candidates[j].textContent || "").replace(/\s+/g, "");
      if (/^(停止生成|停止创作|取消生成|停止|取消)$/.test(text)) {
        return candidates[j];
      }
    }
    return null;
  }

  function checkLogin() {
    var url = location.href || "";
    var host = location.hostname || "";
    var path = location.pathname || "";
    var isXYQ = /(^|\.)xiaoyunque\.com$/i.test(host);
    var looksLogin = /(^|\/)(login|signin|sign-in|passport|auth)(\/|$)/i.test(path);
    var hasInput = !!findPromptInput();
    var hasWorkspacePath = /^\/(home|novel|canvas|create|project)/i.test(path);
    var loginButton = qsa("button, a").some(function (el) {
      if (!isVisible(el)) {
        return false;
      }
      var text = (el.innerText || el.textContent || "").replace(/\s+/g, "").trim();
      return text === "登录" || text === "立即登录";
    });
    var loggedIn = isXYQ && !looksLogin && (hasInput || hasWorkspacePath) && !(loginButton && !hasInput);
    var creditInfo = getCreditsInfo();
    return {
      url: url,
      host: host,
      path: path,
      logged_in: loggedIn,
      has_prompt_input: hasInput,
      has_workspace_path: hasWorkspacePath,
      credits: creditInfo.credits,
      current_mode: creditInfo.current_mode,
      current_model: creditInfo.current_model,
    };
  }

  function inspectDom() {
    var keyElements = {};
    var selectors = {
      add_material: '[aria-label="添加素材"], [aria-label*="添加素材"], [aria-label*="上传"]',
      model_preference: '[aria-label*="模型选择"], [aria-label*="偏好"]',
      mode_selector: '[aria-label="选择创作模式"], [aria-label*="创作模式"]',
      send_button: '[aria-label="开始生成"], [aria-label*="开始生成"], [aria-label*="发送"], [aria-label*="提交"]',
      download_button: '[aria-label*="下载"]',
    };
    Object.keys(selectors).forEach(function (key) {
      var found = qsa(selectors[key]);
      keyElements[key] = { count: found.length, visible: found.some(isVisible) };
    });
    var sendBtn = findSendButton();
    var imageModeBtn = findImageModeTab();
    var fileInputs = qsa('input[type="file"]').map(function (inp) {
      var p = inp.parentElement;
      return {
        accept: inp.getAttribute("accept") || "",
        multiple: !!inp.multiple,
        parent_text: p ? (p.innerText || p.textContent || "").replace(/\s+/g, " ").trim().slice(0, 30) : "",
      };
    });
    var composer = findComposerContainer();
    var composerControls = [];
    if (composer) {
      var seenCtrl = [];
      var allCtrls = qsa('button, [role="button"], [role="tab"]', composer).concat(findComposerIconButtons(composer));
      allCtrls.forEach(function (el) {
        if (!isVisible(el) || seenCtrl.indexOf(el) !== -1 || composerControls.length >= 25) {
          return;
        }
        seenCtrl.push(el);
        var r = el.getBoundingClientRect();
        composerControls.push({
          tag: el.tagName ? el.tagName.toLowerCase() : "",
          text: (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 24),
          aria: el.getAttribute("aria-label") || "",
          title: el.getAttribute("title") || "",
          disabled: !!el.disabled || el.getAttribute("aria-disabled") === "true",
          has_svg: !!el.querySelector("svg"),
          x: Math.round(r.left),
          y: Math.round(r.top),
          w: Math.round(r.width),
          h: Math.round(r.height),
        });
      });
    }
    var buttons = [];
    var seen = {};
    qsa('[role="tab"], button, [role="button"]').forEach(function (el) {
      if (!isVisible(el)) return;
      var text = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      if (text && text.length <= 20 && !seen[text] && buttons.length < 40) {
        seen[text] = true;
        buttons.push(text);
      }
    });
    var images = collectHdImages();
    var login = checkLogin();
    var credits = getCreditsInfo();
    var sendRect = sendBtn ? sendBtn.getBoundingClientRect() : null;
    return {
      url: location.href,
      title: document.title,
      logged_in: login.logged_in,
      credits: credits.credits,
      estimated_credits: credits.estimated_credits,
      current_mode: credits.current_mode,
      current_model: credits.current_model,
      prompt_input: describeInput(findPromptInput()),
      image_mode_button: imageModeBtn ? elementLabel(imageModeBtn).slice(0, 24) : null,
      send_button_detected: sendBtn
        ? {
            tag: sendBtn.tagName ? sendBtn.tagName.toLowerCase() : "",
            text: elementLabel(sendBtn).slice(0, 24),
            disabled: !!sendBtn.disabled || sendBtn.getAttribute("aria-disabled") === "true",
            has_svg: !!sendBtn.querySelector("svg"),
            x: Math.round(sendRect.left),
            y: Math.round(sendRect.top),
            w: Math.round(sendRect.width),
            h: Math.round(sendRect.height),
          }
        : null,
      textarea_count: qsa("textarea").length,
      contenteditable_count: qsa('[contenteditable="true"]').length,
      file_input_count: fileInputs.length,
      file_inputs: fileInputs,
      composer_controls: composerControls,
      byteimg_image_count: collectByteimgUrls().length,
      hd_image_count: images.length,
      audio_count: collectAudioUrls().length,
      key_elements: keyElements,
      buttons: buttons,
      has_aria_busy: qsa('[aria-busy="true"]').some(isVisible),
      generating: isGenerating(),
      checked_at: new Date().toISOString(),
    };
  }

  function getProgress() {
    var c = getCreditsInfo();
    return {
      url: location.href,
      generating: isGenerating(),
      hd_image_count: collectHdImages().length,
      audio_count: collectAudioUrls().length,
      credits: c.credits,
      estimated_credits: c.estimated_credits,
      current_mode: c.current_mode,
      current_model: c.current_model,
      checked_at: new Date().toISOString(),
    };
  }

  async function handleGenerateImage(payload) {
    payload = payload || {};
    currentAbort = false;
    var prompt = String(payload.prompt || "").trim();
    var files = payload.reference_files || payload.files || [];
    if (!prompt && !files.length) {
      throw makeError("EMPTY_PROMPT", "prompt 与 reference_files 不能同时为空");
    }
    var timeoutMs = Number(payload.timeout_ms) || 150000;
    if (timeoutMs < 5000) timeoutMs = 5000;
    if (timeoutMs > 170000) timeoutMs = 170000;

    var creditsBefore = getCreditsInfo().credits;
    var baseline = snapshotBaseline();

    // 1) 确保处于图片模式
    var modeResult = ensureNonVideoMode();
    if (modeResult && modeResult.clicked) {
      await sleep(500);
    }

    // 2) 若指定了模型/比例/分辨率，则先切换
    var modelSelectRes = null;
    if (payload.model || payload.ratio || payload.resolution) {
      modelSelectRes = await selectModel({
        model: payload.model,
        ratio: payload.ratio,
        resolution: payload.resolution,
      });
      await sleep(350);
    }

    var preCreditInfo = getCreditsInfo();

    // 3) 上传参考图（如有）
    var uploadResult = null;
    if (files.length) {
      uploadResult = await uploadFiles(files);
      await sleep(2000);
    }

    // 4) 填写提示词并发送
    if (emergencyStopped || currentAbort) {
      throw makeError("EMERGENCY_STOPPED", "紧急停止已触发，取消发送图片生成指令");
    }
    var sendResult = await sendPrompt(prompt, {
      clickSend: true,
      onBeforeClick: function () {
        var latest = snapshotBaseline();
        Object.keys(latest).forEach(function (u) {
          baseline[u] = true;
        });
      },
    });
    var startedAt = Date.now();
    await sleep(3000);

    // 5) 等待新生成的高清图片出现
    var waitResult = await waitForNewImages(baseline, timeoutMs);
    var images = waitResult.images.map(function (item) {
      return item.url;
    });
    var creditsAfter = getCreditsInfo().credits;
    return {
      images: images,
      urls: images,
      image_details: waitResult.images,
      count: images.length,
      prompt: prompt,
      prompt_sent: true,
      upload: uploadResult,
      mode: modeResult,
      model_selected: modelSelectRes,
      current_model: preCreditInfo.current_model,
      estimated_credits: preCreditInfo.estimated_credits,
      credits_before: creditsBefore,
      credits_after: creditsAfter,
      send: sendResult,
      agent_reply: extractAgentReply(),
      elapsed_ms: Date.now() - startedAt,
    };
  }

  async function handleGenerateAudio(payload) {
    payload = payload || {};
    currentAbort = false;
    var prompt = String(payload.prompt || "").trim();
    if (!prompt) {
      throw makeError("EMPTY_PROMPT", "音频生成 prompt 不能为空");
    }
    var timeoutMs = Number(payload.timeout_ms) || 120000;
    var creditsBefore = getCreditsInfo().credits;
    var baselineAudio = {};
    collectAudioUrls().forEach(function (u) {
      baselineAudio[u] = true;
    });

    var modeSw = await selectMode("音频生成", false);
    if (modeSw && modeSw.error) {
      throw makeError("AUDIO_MODE_UNAVAILABLE", "无法切换到音频生成模式: " + modeSw.error);
    }
    if (payload.model) {
      await selectModel({ model: payload.model });
    }
    if (emergencyStopped || currentAbort) {
      throw makeError("EMERGENCY_STOPPED", "紧急停止已触发，取消发送音频生成指令");
    }
    var sendRes = await sendPrompt(prompt, { clickSend: true });
    var startedAt = Date.now();
    await sleep(2500);
    var waitRes = await waitForNewAudio(baselineAudio, timeoutMs);
    var creditsAfter = getCreditsInfo().credits;
    return {
      audio_urls: waitRes.audio_urls,
      urls: waitRes.audio_urls,
      count: waitRes.audio_urls.length,
      prompt: prompt,
      mode: modeSw,
      send: sendRes,
      credits_before: creditsBefore,
      credits_after: creditsAfter,
      elapsed_ms: Date.now() - startedAt,
    };
  }

  async function handleAgentChat(payload) {
    payload = payload || {};
    currentAbort = false;
    var prompt = String(payload.prompt || "").trim();
    var files = payload.reference_files || payload.files || [];
    if (!prompt && !files.length) {
      throw makeError("EMPTY_PROMPT", "agent_chat prompt 不能为空");
    }
    var timeoutMs = Number(payload.timeout_ms) || 120000;
    var baseline = snapshotBaseline();
    var beforeReply = extractAgentReply();

    if (payload.agent_mode) {
      await selectMode(payload.agent_mode, false);
    }
    var uploadRes = null;
    if (files.length) {
      uploadRes = await uploadFiles(files);
      await sleep(1800);
    }
    if (emergencyStopped || currentAbort) {
      throw makeError("EMERGENCY_STOPPED", "紧急停止已触发，取消发送 Agent 对话指令");
    }
    var sendRes = await sendPrompt(prompt, {
      clickSend: true,
      onBeforeClick: function () {
        var latest = snapshotBaseline();
        Object.keys(latest).forEach(function (u) {
          baseline[u] = true;
        });
      },
    });
    var startedAt = Date.now();
    await sleep(2500);

    var deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (emergencyStopped || currentAbort) {
        throw makeError("CANCELLED", "Agent 对话已取消");
      }
      var freshImgs = collectHdImages().filter(function (img) {
        return !baseline[img.url];
      });
      var nowReply = extractAgentReply();
      if (!isGenerating() && (freshImgs.length > 0 || nowReply !== beforeReply)) {
        await sleep(1000);
        if (!isGenerating()) {
          var imgs = freshImgs.map(function (i) {
            return i.url;
          });
          return {
            images: imgs,
            urls: imgs,
            count: imgs.length,
            prompt: prompt,
            upload: uploadRes,
            send: sendRes,
            agent_reply: extractAgentReply(),
            elapsed_ms: Date.now() - startedAt,
          };
        }
      }
      await sleep(500);
    }
    throw makeError("AGENT_TIMEOUT", "等待小云雀 Agent 回复超时");
  }

  function cancelTask() {
    currentAbort = true;
    var btn = findCancelButton();
    var clicked = false;
    var label = "";
    if (btn) {
      label = elementLabel(btn).slice(0, 40);
      try {
        btn.click();
        clicked = true;
      } catch (e) {
        clicked = false;
      }
    }
    return { cancelled: true, clicked: clicked, button: label };
  }

  async function handleCommand(action, payload) {
    if (
      emergencyStopped &&
      action !== "check_login" &&
      action !== "inspect_dom" &&
      action !== "get_credits" &&
      action !== "get_progress"
    ) {
      throw makeError("EMERGENCY_STOPPED", "紧急停止已触发，请刷新页面或由用户恢复后再操作");
    }
    if (isVideoCommand(action, payload)) {
      throw makeError("VIDEO_GENERATION_BLOCKED", "安全红线：禁止任何视频生成/视频偏好指令");
    }
    switch (action) {
      case "inspect_dom":
        return inspectDom();
      case "check_login":
        return checkLogin();
      case "get_credits":
        return getCreditsInfo();
      case "get_progress":
        return getProgress();
      case "discover_models_and_pricing":
        return await discoverModelsAndPricing(payload);
      case "inspect_task_center":
        return await inspectTaskCenter();
      case "select_mode":
        return await selectMode(payload && payload.mode, false);
      case "select_model":
        return await selectModel(payload);
      case "upload_files": {
        var files = (payload && (payload.files || payload.reference_files)) || [];
        return await uploadFiles(files);
      }
      case "send_prompt": {
        var prompt = String((payload && payload.prompt) || "");
        if (!prompt) {
          throw makeError("EMPTY_PROMPT", "prompt 不能为空");
        }
        var modeRes = ensureNonVideoMode();
        var sendRes = await sendPrompt(prompt, { clickSend: true });
        sendRes.mode = modeRes;
        return sendRes;
      }
      case "generate_image":
        return await handleGenerateImage(payload);
      case "generate_audio":
        return await handleGenerateAudio(payload);
      case "agent_chat":
        return await handleAgentChat(payload);
      case "cancel_task":
        return cancelTask();
      default:
        throw makeError("UNSUPPORTED_ACTION", "不支持的内容脚本指令: " + action);
    }
  }

  function handleEmergencyStop() {
    emergencyStopped = true;
    currentAbort = true;
    var result = cancelTask();
    return { stopped: true, cancel: result };
  }

  chrome.runtime.onMessage.addListener(function (message, sender, sendResponse) {
    if (!message || typeof message !== "object") {
      return false;
    }
    var type = message.type || "";
    if (type === "emergency_stop") {
      try {
        sendResponse({ ok: true, result: handleEmergencyStop() });
      } catch (e) {
        sendResponse({ ok: true, result: { stopped: true } });
      }
      return false;
    }
    if (type === "resume") {
      emergencyStopped = false;
      currentAbort = false;
      sendResponse({ ok: true, result: { resumed: true, stopped: false } });
      return false;
    }
    if (type === "command" || type === "ping") {
      if (type === "ping") {
        sendResponse({ ok: true, result: { alive: true, url: location.href, stopped: emergencyStopped } });
        return false;
      }
      var action = message.action || "";
      var payload = message.payload || {};
      handleCommand(action, payload)
        .then(function (result) {
          sendResponse({ ok: true, result: result });
        })
        .catch(function (err) {
          sendResponse({
            ok: false,
            error: (err && err.code) || "CONTENT_SCRIPT_ERROR",
            message: (err && err.message) || String(err),
          });
        });
      return true;
    }
    return false;
  });

  window.__XYQ_BRIDGE__ = {
    isVideoCommand: isVideoCommand,
    handleCommand: handleCommand,
    inspectDom: inspectDom,
    checkLogin: checkLogin,
    getCreditsInfo: getCreditsInfo,
    discoverModelsAndPricing: discoverModelsAndPricing,
    emergencyStop: handleEmergencyStop,
  };
})();
