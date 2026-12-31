/* 小云雀网页版内容脚本 v3.0 (content_xyq.js)
 *
 * 特性：
 *  1. 零硬编码混淆类名，所有定位器/正则/时序均由本地 Go 服务热加载下发 (xyq_selectors.json)
 *  2. 统一走小云雀 Agent 模式：默认选中 GLM 5.3，主动清空所有已挂载技能，允许画布与 FFmpeg
 *  3. 支持单任务粘性会话 (thread_id 追踪与同窗口续发) 与自动拒绝小云雀建议 (reply_agent)
 *  4. 支持全量 DOM 探测 (inspect_dom) 与偏好面板实测 (configure_agent_preferences)
 */
(function () {
  "use strict";

  if (window.__XYQ_BRIDGE_CONTENT_V3__) {
    return;
  }
  window.__XYQ_BRIDGE_CONTENT_V3__ = true;

  let emergencyStopped = false;
  let scriptVersion = "builtin-3.0.0";

  let hotConfig = {
    schema_version: "3.0.0",
    agent_mode: {
      mode_label: "Agent模式",
      default_reasoning_model: "GLM 5.3",
      reasoning_model_aliases: ["GLM 5.3", "GLM-5.3", "GLM5.3"],
      preference_tabs: {
        video: "视频偏好",
        image: "图片偏好",
        reasoning: "推理模型",
      },
      disallow_skills: true,
    },
    selectors: {
      prompt_input: [
        "textarea[placeholder*='描述你的想法']",
        "textarea[placeholder*='输入你的创作灵感']",
        "textarea[placeholder*='输入']",
        "textarea",
        "[contenteditable='true']",
      ],
      add_material_button: [
        "[aria-label='添加素材']",
        "[aria-label*='添加素材']",
        "[aria-label*='上传素材']",
        "[aria-label*='上传']",
      ],
      mode_selector_button: ["[aria-label='选择创作模式']", "[aria-label*='创作模式']"],
      model_preference_button: [
        "[aria-label*='模型选择']",
        "[aria-label*='偏好设置']",
        "[aria-label*='创作偏好']",
        "[aria-label*='选择模型']",
      ],
      skills_button: ["[aria-label='技能']", "[aria-label*='技能']"],
      send_button: [
        "[aria-label='开始生成']",
        "[aria-label*='开始生成']",
        "[aria-label*='发送']",
        "[aria-label*='提交']",
      ],
      cancel_button: [
        "[aria-label*='停止生成']",
        "[aria-label*='取消生成']",
        "[aria-label*='终止任务']",
        "[aria-label*='停止']",
      ],
      file_input: "input[type='file']",
      overlay_containers: [
        "[role='menu']",
        "[role='listbox']",
        "[role='dialog']",
        "[role='tooltip']",
        "[data-radix-popper-content-wrapper]",
        "[class*='popover']",
        "[class*='dropdown']",
        "[class*='modal']",
        "[class*='Select']",
        "[class*='Popup']",
      ],
    },
    patterns: {
      generating: "生成中|正在生成|排队中|创作中|终止任务|渲染中|处理中|loading|generating",
      in_progress_reply: "生成中|正在生成|排队中|终止任务|停止生成|创作中|渲染中|处理中",
      needs_user_input:
        "建议将|建议修改|建议调整|是否需要|是否确认|您看是否|请确认|需要我帮你|要我先|时长略长|语速偏快|超出时长|是否延长|是否精简|请选择|确认后我再|如果确认",
      fast_fail: "余额不足|积分不足|审核未通过|内容违规|审核拦截|生成失败|任务失败|暂时无法生成",
      media_cdn: "byteimg\\.com|volces\\.com|ibytedtos\\.com|toutiaoimg\\.com|bytecdn|douyinvod\\.com|vlabvod\\.com",
    },
    timings: {
      click_settle_ms: 400,
      popover_wait_ms: 550,
      upload_item_delay_ms: 900,
      post_upload_wait_ms: 1500,
      send_enable_timeout_ms: 12000,
      media_settle_ms: 900,
    },
  };

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function makeError(code, message) {
    const err = new Error(message || code);
    err.code = code;
    return err;
  }

  function makeRegex(patternStr, fallbackStr) {
    try {
      return new RegExp(patternStr || fallbackStr, "i");
    } catch (e) {
      return new RegExp(fallbackStr, "i");
    }
  }

  function isVisible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 && rect.height <= 0) return false;
    const style = window.getComputedStyle(el);
    return style.visibility !== "hidden" && style.display !== "none" && style.opacity !== "0";
  }

  function qsa(selector, root) {
    try {
      return Array.from((root || document).querySelectorAll(selector));
    } catch (e) {
      return [];
    }
  }

  function elementLabel(el) {
    if (!el) return "";
    const parts = [];
    if (el.getAttribute) {
      parts.push(el.getAttribute("aria-label") || "");
      parts.push(el.getAttribute("title") || "");
    }
    parts.push(el.innerText || el.textContent || "");
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function realClick(el) {
    if (!el) return false;
    try {
      if (window.__XYQ_HOT_HOOKS__ && typeof window.__XYQ_HOT_HOOKS__.beforeClick === "function") {
        window.__XYQ_HOT_HOOKS__.beforeClick(el);
      }
      el.scrollIntoView({ block: "nearest", inline: "nearest" });
    } catch (e) {}
    try {
      el.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new PointerEvent("pointerup", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true }));
    } catch (e) {}
    if (typeof el.click === "function") {
      el.click();
    } else {
      el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, view: window }));
    }
    return true;
  }

  function pressEscape() {
    try {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true }));
      document.dispatchEvent(new KeyboardEvent("keyup", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true }));
    } catch (e) {}
  }

  function findFirstVisible(selectorList, root) {
    if (!Array.isArray(selectorList)) return null;
    for (const sel of selectorList) {
      const list = qsa(sel, root).filter(isVisible);
      if (list.length > 0) return list[0];
    }
    return null;
  }

  function findByExactOrFuzzyText(candidates, root, exactFirst = true) {
    const scope = root || document;
    const list = Array.isArray(candidates) ? candidates : [candidates];
    const cleanCandidates = list.map((s) => String(s || "").trim()).filter(Boolean);
    if (cleanCandidates.length === 0) return null;

    // Fast pre-filter by textContent length (zero layout/reflow) before touching getBoundingClientRect/getComputedStyle.
    const rawNodes = qsa("button, [role='button'], [role='menuitem'], [role='option'], [role='tab'], li, span, div", scope);
    const exactPool = [];
    const fuzzyPool = [];

    for (let i = 0; i < rawNodes.length; i++) {
      const el = rawNodes[i];
      const rawTxt = el.textContent || "";
      if (!rawTxt || rawTxt.length > 80) continue;
      const lowerTxt = rawTxt.replace(/\s+/g, " ").trim().toLowerCase();
      if (!lowerTxt) continue;
      for (let c = 0; c < cleanCandidates.length; c++) {
        const lowerTarget = cleanCandidates[c].toLowerCase();
        if (lowerTxt === lowerTarget) {
          exactPool.push({ el, prio: c, depth: el.children ? el.children.length : 0 });
          break;
        } else if (lowerTxt.includes(lowerTarget) && lowerTxt.length <= Math.max(lowerTarget.length + 24, 40)) {
          fuzzyPool.push({ el, prio: c, depth: el.children ? el.children.length : 0 });
          break;
        }
      }
    }

    const pickVisible = (pool) => {
      pool.sort((a, b) => a.prio - b.prio || a.depth - b.depth);
      for (let i = 0; i < pool.length; i++) {
        const el = pool[i].el;
        if (!isVisible(el)) continue;
        const rect = el.getBoundingClientRect();
        if (rect.width <= 520 && rect.height <= 140) return el;
      }
      return null;
    };

    if (exactFirst) {
      const exactHit = pickVisible(exactPool);
      if (exactHit) return exactHit;
    }
    return pickVisible(fuzzyPool);
  }

  function getOverlayRoots() {
    const sels = (hotConfig.selectors && hotConfig.selectors.overlay_containers) || [];
    const seen = new Set();
    const out = [];
    for (const sel of sels) {
      for (const el of qsa(sel)) {
        if (!seen.has(el) && isVisible(el)) {
          seen.add(el);
          out.push(el);
        }
      }
    }
    return out;
  }

  function extractThreadId(urlStr) {
    const u = String(urlStr || window.location.href);
    try {
      const parsed = new URL(u);
      for (const key of ["thread_id", "conversation_id", "session_id", "chat_id", "agent_id", "task_id", "id"]) {
        const v = parsed.searchParams.get(key);
        if (v && v.length >= 6) return v;
      }
      const m = parsed.pathname.match(/\/(?:agent|chat|session|thread|project|detail|creation)\/([a-zA-Z0-9_-]{6,})/i);
      if (m && m[1]) return m[1];
    } catch (e) {}
    return "";
  }

  function findPromptInput() {
    const sels = (hotConfig.selectors && hotConfig.selectors.prompt_input) || [];
    const candidates = [];
    const seen = new Set();
    for (let prio = 0; prio < sels.length; prio++) {
      for (const el of qsa(sels[prio]).filter(isVisible)) {
        if (seen.has(el)) continue;
        seen.add(el);
        const r = el.getBoundingClientRect();
        if (r.width < 120 || r.height < 18) continue;
        candidates.push({ el, prio, top: r.top, width: r.width });
      }
    }
    if (candidates.length === 0) return findFirstVisible(sels);
    candidates.sort((a, b) => b.top - a.top || a.prio - b.prio || b.width - a.width);
    return candidates[0].el;
  }

  function findSendButton() {
    const bySel = findFirstVisible(hotConfig.selectors.send_button);
    if (bySel) return bySel;
    const input = findPromptInput();
    if (!input) return null;
    let container = input.parentElement;
    for (let i = 0; i < 4 && container && container !== document.body; i++) {
      const btns = qsa("button, [role='button']", container).filter(isVisible);
      for (let j = btns.length - 1; j >= 0; j--) {
        const lbl = elementLabel(btns[j]);
        if (/开始生成|发送|提交|生成/.test(lbl)) {
          return btns[j];
        }
      }
      if (btns.length > 0 && i >= 1) {
        const last = btns[btns.length - 1];
        const r = last.getBoundingClientRect();
        if (r.width >= 24 && r.width <= 64 && r.height >= 24 && r.height <= 64) {
          return last;
        }
      }
      container = container.parentElement;
    }
    return null;
  }

  function findCancelButton() {
    const bySel = findFirstVisible(hotConfig.selectors.cancel_button);
    if (bySel) return bySel;
    return findByExactOrFuzzyText(["停止生成", "终止任务", "取消生成"], document, false);
  }

  function extractCredits() {
    const headerEls = qsa("header *, nav *, [class*='header'] *, [class*='credit'] *, [class*='point'] *").filter(isVisible);
    for (const el of headerEls) {
      const txt = (el.innerText || "").trim();
      if (/^\d{2,7}$/.test(txt)) {
        const lbl = elementLabel(el.parentElement || el);
        if (/消耗|扣除|花费/.test(lbl)) continue;
        if (/积分|余额|会员|权益|credit|coin/i.test(lbl)) {
          return Number(txt);
        }
      }
    }
    const bodyText = document.body ? document.body.innerText || "" : "";
    const patterns = [/(?:剩余积分|可用积分|我的积分|积分余额)\s*[:：]?\s*(\d{1,7})/];
    for (const re of patterns) {
      const m = bodyText.match(re);
      if (m && m[1]) {
        return Number(m[1]);
      }
    }
    return null;
  }

  function isLoggedIn() {
    const bodyText = document.body ? document.body.innerText || "" : "";
    if (/立即登录|登录\/注册|扫码登录|手机号登录/.test(bodyText) && !findPromptInput()) {
      return false;
    }
    if (findPromptInput() || extractCredits() !== null) {
      return true;
    }
    return !/登录/.test((document.title || "").trim());
  }

  function setInputValue(el, text) {
    if (!el) throw makeError("PROMPT_INPUT_NOT_FOUND", "未找到小云雀提示词输入框");
    el.focus();
    if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
      const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
      if (setter) {
        setter.call(el, text);
      } else {
        el.value = text;
      }
      el.dispatchEvent(new InputEvent("input", { bubbles: true, data: text, inputType: "insertText" }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    } else if (el.isContentEditable) {
      let inserted = false;
      try {
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(el);
        sel.removeAllRanges();
        sel.addRange(range);
        document.execCommand("delete", false, null);
        inserted = Boolean(document.execCommand("insertText", false, text));
      } catch (e) {
        inserted = false;
      }
      if (!inserted || !(el.innerText || "").trim()) {
        el.textContent = text;
        el.dispatchEvent(new InputEvent("beforeinput", { bubbles: true, cancelable: true, data: text, inputType: "insertText" }));
        el.dispatchEvent(new InputEvent("input", { bubbles: true, data: text, inputType: "insertText" }));
      }
    }
  }

  function collectMedia() {
    const cdnRe = makeRegex(
      hotConfig.patterns.media_cdn,
      "douyinpic\\.com|byteimg\\.com|volces\\.com|ibytedtos\\.com|toutiaoimg\\.com|bytecdn|douyinvod\\.com|vlabvod\\.com|everphoto-jianying-assets"
    );
    const imgSet = new Set();
    const vidSet = new Set();
    const audSet = new Set();

    for (const img of qsa("img")) {
      if (img.closest("aside, nav, header, [class*='sidebar'], [class*='sider'], [class*='history-list'], [class*='project-list']")) {
        continue;
      }
      const src = img.currentSrc || img.src || "";
      if (!src || src.startsWith("data:") || src.startsWith("blob:")) continue;
      if (!cdnRe.test(src)) continue;
      const rect = img.getBoundingClientRect();
      if (rect.width < 100 && rect.height < 100) continue;
      const natW = img.naturalWidth || rect.width;
      const natH = img.naturalHeight || rect.height;
      if (natW < 160 && natH < 160) continue;
      if (/avatar|icon|logo|emoji|badge/i.test(src)) continue;
      imgSet.add(src);
    }

    for (const vid of qsa("video, video source")) {
      const src = vid.currentSrc || vid.src || "";
      if (src && !src.startsWith("data:") && (cdnRe.test(src) || /^https?:\/\//i.test(src))) {
        vidSet.add(src);
      }
    }

    const audioExtRe = /\.(wav|mp3|m4a|aac|ogg|flac)(\?|$)/i;
    for (const aud of qsa("audio, audio source")) {
      const src = aud.currentSrc || aud.src || aud.getAttribute("src") || "";
      if (src && !src.startsWith("data:") && /^https?:\/\//i.test(src)) {
        audSet.add(src);
      }
    }
    for (const el of qsa("a[href], [data-url], [data-src], [data-audio-url]")) {
      const cand = el.href || el.getAttribute("href") || el.getAttribute("data-url") || el.getAttribute("data-src") || el.getAttribute("data-audio-url") || "";
      if (cand && /^https?:\/\//i.test(cand) && audioExtRe.test(cand)) {
        audSet.add(cand);
      }
    }
    try {
      const entries = performance.getEntriesByType("resource") || [];
      for (const entry of entries) {
        const name = String((entry && entry.name) || "");
        if (name && /^https?:\/\//i.test(name) && audioExtRe.test(name)) {
          audSet.add(name);
        }
      }
    } catch (e) {}

    return {
      images: Array.from(imgSet),
      videos: Array.from(vidSet),
      audios: Array.from(audSet),
    };
  }

  function findComposerRoot() {
    const input = findPromptInput();
    if (!input) return null;
    const sendBtn = findSendButton();
    let cur = input.parentElement;
    let best = cur;
    for (let i = 0; i < 14 && cur && cur !== document.body; i++) {
      const rect = cur.getBoundingClientRect();
      if (rect.height > window.innerHeight * 0.88 && i >= 4) break;
      const files = qsa("input[type='file']", cur);
      const hasMultiFile = files.some((f) => f.multiple);
      const hasSend = Boolean(sendBtn && cur.contains(sendBtn));
      if (hasMultiFile) {
        return cur;
      }
      if (files.length > 0 || hasSend) {
        best = cur;
      }
      cur = cur.parentElement;
    }
    return best || input.parentElement || document.body;
  }

  function countComposerAttachments(composer, fileNames) {
    if (!composer) return { count: 0, imgCount: 0, blobCount: 0, matchedName: false };
    let imgCount = 0;
    let chipCount = 0;
    const seen = new Set();
    for (const img of qsa("img", composer)) {
      if (!isVisible(img)) continue;
      const r = img.getBoundingClientRect();
      if (r.width >= 20 && r.height >= 20) {
        seen.add(img);
        imgCount++;
      }
    }
    const blobCount = qsa("img[src^='blob:']").filter(isVisible).length;
    for (const mediaEl of qsa("audio, video", composer)) {
      if (!seen.has(mediaEl)) {
        seen.add(mediaEl);
        chipCount++;
      }
    }
    for (const chip of qsa("[class*='file'], [class*='asset'], [class*='material'], [class*='upload'], [class*='audio'], [class*='attach'], [class*='reference'], [class*='media'], [class*='preview'], [class*='thumb']", composer)) {
      if (!isVisible(chip)) continue;
      const r = chip.getBoundingClientRect();
      if (r.width < 24 || r.height < 18 || r.width > 460 || r.height > 200) continue;
      if (chip.querySelector("textarea, [contenteditable='true']")) continue;
      if (chip.querySelector("img, audio, video, [aria-label*='删除'], [aria-label*='移除'], [aria-label*='关闭'], [class*='close'], [class*='delete'], [class*='remove']")) {
        chipCount++;
      }
    }
    const txt = (composer.innerText || "").toLowerCase();
    const audioBadges = (txt.match(/audio\s*[·•\-]|\.(?:wav|mp3|m4a)\b/gi) || []).length;
    let matchedName = false;
    if (Array.isArray(fileNames)) {
      for (const fn of fileNames) {
        const base = String(fn || "").replace(/\.[^.]+$/, "").toLowerCase();
        if (base && base.length >= 2 && txt.includes(base)) {
          matchedName = true;
          break;
        }
        if (/\.(wav|mp3|m4a)$/i.test(String(fn || "")) && audioBadges > 0) {
          matchedName = true;
        }
      }
    }
    return { count: imgCount + chipCount + audioBadges, imgCount, blobCount, matchedName };
  }

  function isComposerUploading(composer) {
    if (!composer) return false;
    const txt = composer.innerText || "";
    if (/上传中|正在上传|解析中|uploading/i.test(txt)) return true;
    return Boolean(composer.querySelector("[class*='loading'], [class*='spinner'], [class*='progress'], [role='progressbar']"));
  }

  function extractLatestAgentReply() {
    const candidates = qsa(
      "main p, main [class*='message'], main [class*='markdown'], main [class*='bubble'], main [class*='reply'], [class*='chat'] [class*='content']"
    ).filter((el) => {
      if (!isVisible(el)) return false;
      if (el.closest("textarea, nav, header, aside, button, [role='button'], [aria-label*='模型选择'], [aria-label*='偏好设置']")) return false;
      const txt = (el.innerText || "").trim();
      if (/^(自定义模型|智能匹配模型|创作偏好|Agent模式)/.test(txt) && txt.length < 30) return false;
      if (txt.startsWith("【直接执行｜") || txt.startsWith("按原指令直接执行即可")) return false;
      return txt.length >= 8 && txt.length <= 4000;
    });
    if (candidates.length === 0) return "";
    const last = candidates[candidates.length - 1];
    return (last.innerText || "").replace(/\s+/g, " ").trim().slice(0, 1500);
  }

  async function clearActiveSkills() {
    const cleared = [];
    const input = findPromptInput();
    let scope = input ? input.parentElement : document.body;
    for (let i = 0; i < 4 && scope && scope.parentElement && scope.parentElement !== document.body; i++) {
      scope = scope.parentElement;
    }
    const chips = qsa("[class*='skill'], [class*='tag'], [class*='chip'], [data-skill]", scope || document).filter(isVisible);
    for (const chip of chips) {
      const txt = elementLabel(chip);
      if (!txt || txt === "技能" || txt.length > 40) continue;
      if (/Agent模式|GLM|Seedance|Seedream|画布|FFmpeg/i.test(txt)) continue;
      const closeBtn = chip.querySelector("button, [aria-label*='删除'], [aria-label*='移除'], [aria-label*='关闭'], svg");
      if (closeBtn && isVisible(closeBtn)) {
        realClick(closeBtn);
        cleared.push(txt);
        await sleep(250);
      }
    }
    return cleared;
  }

  async function actionInspectDOM() {
    const input = findPromptInput();
    const sendBtn = findSendButton();
    const cancelBtn = findCancelButton();
    const modeBtn = findFirstVisible(hotConfig.selectors.mode_selector_button) || findByExactOrFuzzyText(["Agent模式", "智能体", "生图", "生视频"]);
    const prefBtn =
      findFirstVisible(hotConfig.selectors.model_preference_button) ||
      findByExactOrFuzzyText(["模型选择", "偏好设置", "创作偏好", "GLM 5.3", "GLM-5.3"]);
    const skillBtn = findFirstVisible(hotConfig.selectors.skills_button) || findByExactOrFuzzyText(["技能"]);
    const media = collectMedia();

    const visibleButtons = [];
    for (const el of qsa("button, [role='button'], [role='tab']").filter(isVisible)) {
      const lbl = elementLabel(el);
      if (!lbl || lbl.length > 60) continue;
      const r = el.getBoundingClientRect();
      visibleButtons.push({
        label: lbl,
        aria: el.getAttribute("aria-label") || "",
        tag: el.tagName.toLowerCase(),
        x: Math.round(r.left),
        y: Math.round(r.top),
        w: Math.round(r.width),
        h: Math.round(r.height),
        disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true"),
      });
      if (visibleButtons.length >= 60) break;
    }

    return {
      url: window.location.href,
      title: document.title,
      thread_id: extractThreadId(window.location.href),
      logged_in: isLoggedIn(),
      credits: extractCredits(),
      script_version: scriptVersion,
      hot_driver_version: window.__XYQ_HOT_DRIVER_VERSION__ || "",
      has_prompt_input: Boolean(input),
      prompt_placeholder: input ? input.getAttribute("placeholder") || "" : "",
      has_send_button: Boolean(sendBtn),
      send_button_label: sendBtn ? elementLabel(sendBtn) : "",
      send_button_disabled: sendBtn ? Boolean(sendBtn.disabled || sendBtn.getAttribute("aria-disabled") === "true") : true,
      has_cancel_button: Boolean(cancelBtn),
      mode_button_label: modeBtn ? elementLabel(modeBtn) : "",
      pref_button_label: prefBtn ? elementLabel(prefBtn) : "",
      skills_button_label: skillBtn ? elementLabel(skillBtn) : "",
      media_counts: {
        images: media.images.length,
        videos: media.videos.length,
        audios: media.audios.length,
      },
      composer_file_inputs: (() => {
        const comp = findComposerRoot();
        return qsa("input[type='file']").map((inp) => ({
          accept: inp.getAttribute("accept") || "",
          multiple: Boolean(inp.multiple),
          in_composer: Boolean(comp && comp.contains(inp)),
          class_name: String(inp.className || "").slice(0, 80),
        }));
      })(),
      composer_attachments: countComposerAttachments(findComposerRoot(), []).count,
      visible_buttons: visibleButtons,
    };
  }

  async function actionCheckLogin() {
    return {
      logged_in: isLoggedIn(),
      has_prompt_input: Boolean(findPromptInput()),
      credits: extractCredits(),
      url: window.location.href,
      thread_id: extractThreadId(window.location.href),
      script_version: scriptVersion,
    };
  }

  async function actionConfigureAgentPreferences(payload) {
    const report = {
      mode_selected: false,
      reasoning_model_selected: false,
      image_model_selected: false,
      video_model_selected: false,
      audio_model_selected: false,
      skills_cleared: [],
      overlay_items_seen: [],
      notes: [],
    };
    const timings = hotConfig.timings || {};
    const settleMs = timings.click_settle_ms || 400;
    const popoverWaitMs = timings.popover_wait_ms || 550;

    const modeLabel = (payload && payload.mode) || (hotConfig.agent_mode && hotConfig.agent_mode.mode_label) || "Agent模式";
    const modeBtn = findFirstVisible(hotConfig.selectors.mode_selector_button) || findByExactOrFuzzyText([modeLabel, "智能体", "创作模式"]);
    if (modeBtn) {
      const curLbl = elementLabel(modeBtn);
      if (curLbl.includes(modeLabel) || /Agent/i.test(curLbl)) {
        report.mode_selected = true;
      } else {
        realClick(modeBtn);
        await sleep(popoverWaitMs);
        const overlays = getOverlayRoots();
        let target = null;
        for (const root of overlays) {
          target = findByExactOrFuzzyText([modeLabel, "Agent", "智能体"], root);
          if (target) break;
        }
        if (!target) target = findByExactOrFuzzyText([modeLabel, "Agent"]);
        if (target) {
          realClick(target);
          await sleep(settleMs);
          report.mode_selected = true;
        } else {
          report.notes.push("未在下拉菜单中找到 " + modeLabel);
        }
      }
    } else {
      report.notes.push("页面未找到创作模式切换按钮（可能已在 Agent 对话页）");
    }

    if (!payload || payload.disallow_skills !== false) {
      report.skills_cleared = await clearActiveSkills();
    }

    const wantReasoning =
      (payload && payload.agent_model) || (hotConfig.agent_mode && hotConfig.agent_mode.default_reasoning_model) || "GLM 5.3";
    const wantImageModel = payload && payload.image_model;
    const wantVideoModel = payload && payload.video_model;
    const prefBtn =
      findFirstVisible(hotConfig.selectors.model_preference_button) ||
      findByExactOrFuzzyText(["偏好", "模型", "GLM 5.3", "GLM-5.3", "Seedream", "Seedance"]);

    if (prefBtn) {
      realClick(prefBtn);
      await sleep(popoverWaitMs);
      const overlays = getOverlayRoots();
      const searchScope = overlays.length > 0 ? overlays[overlays.length - 1] : document;

      report.overlay_items_seen = qsa("button, [role='tab'], [role='option'], [role='menuitem'], li, span", searchScope)
        .filter(isVisible)
        .map((el) => (el.innerText || "").replace(/\s+/g, " ").trim())
        .filter((t) => t && t.length <= 40)
        .slice(0, 40);

      const reasoningTabLabel =
        (hotConfig.agent_mode && hotConfig.agent_mode.preference_tabs && hotConfig.agent_mode.preference_tabs.reasoning) || "推理模型";
      const reasoningTab = findByExactOrFuzzyText([reasoningTabLabel, "思考模型", "对话模型"], searchScope);
      if (reasoningTab) {
        realClick(reasoningTab);
        await sleep(settleMs);
      }
      const aliases = Array.from(
        new Set([wantReasoning].concat((hotConfig.agent_mode && hotConfig.agent_mode.reasoning_model_aliases) || []))
      );
      const modelEl = findByExactOrFuzzyText(aliases, searchScope, false) || findByExactOrFuzzyText(aliases, document, false);
      if (modelEl) {
        realClick(modelEl);
        await sleep(settleMs);
        report.reasoning_model_selected = true;
      } else {
        report.notes.push("未在偏好面板中找到推理模型: " + wantReasoning);
      }

      const selectOption = async (label, exact) => {
        if (!label) return false;
        const el =
          findByExactOrFuzzyText([String(label)], searchScope, exact) ||
          findByExactOrFuzzyText([String(label)], document, exact);
        if (el) {
          realClick(el);
          await sleep(250);
          return true;
        }
        return false;
      };

      if (wantImageModel) {
        const imgTabLabel =
          (hotConfig.agent_mode && hotConfig.agent_mode.preference_tabs && hotConfig.agent_mode.preference_tabs.image) || "图片偏好";
        const imgTab = findByExactOrFuzzyText([imgTabLabel, "图片模型"], searchScope);
        if (imgTab) {
          realClick(imgTab);
          await sleep(settleMs);
        }
        const imgModelEl = findByExactOrFuzzyText([wantImageModel], searchScope, false) || findByExactOrFuzzyText([wantImageModel], document, false);
        if (imgModelEl) {
          realClick(imgModelEl);
          await sleep(settleMs);
          report.image_model_selected = true;
        }
        if (payload.image_ratio) {
          await selectOption(payload.image_ratio, true);
        }
        if (payload.image_resolution) {
          await selectOption(payload.image_resolution, true);
        }
        if (payload.image_count) {
          await selectOption(payload.image_count, true);
        }
      }

      if (wantVideoModel) {
        const vidTabLabel =
          (hotConfig.agent_mode && hotConfig.agent_mode.preference_tabs && hotConfig.agent_mode.preference_tabs.video) || "视频偏好";
        const vidTab = findByExactOrFuzzyText([vidTabLabel, "视频模型"], searchScope);
        if (vidTab) {
          realClick(vidTab);
          await sleep(settleMs);
        }
        const vidModelEl = findByExactOrFuzzyText([wantVideoModel], searchScope, false) || findByExactOrFuzzyText([wantVideoModel], document, false);
        if (vidModelEl) {
          realClick(vidModelEl);
          await sleep(settleMs);
          report.video_model_selected = true;
        }
        if (payload.video_ratio) {
          await selectOption(payload.video_ratio, true);
        }
        if (payload.video_resolution) {
          await selectOption(payload.video_resolution, true);
        }
        if (payload.video_duration) {
          await selectOption(payload.video_duration, true);
        }
      }

      if (payload.audio_model) {
        const audioTab = findByExactOrFuzzyText(["音频偏好", "音频模型"], searchScope);
        if (audioTab) {
          realClick(audioTab);
          await sleep(settleMs);
        }
        const audioModelEl =
          findByExactOrFuzzyText([payload.audio_model], searchScope, false) ||
          findByExactOrFuzzyText([payload.audio_model], document, false);
        if (audioModelEl) {
          realClick(audioModelEl);
          await sleep(settleMs);
          report.audio_model_selected = true;
        } else {
          report.notes.push("未在偏好面板中找到音频模型: " + payload.audio_model);
        }
      }

      pressEscape();
      await sleep(250);
    } else {
      report.notes.push("未找到模型/偏好设置按钮");
    }

    return report;
  }

  function acceptMatchesFile(acceptStr, fileObj) {
    const acc = String(acceptStr || "").trim().toLowerCase();
    if (!acc || acc === "*" || acc === "*/*") return true;
    const mime = String((fileObj && fileObj.type) || "").toLowerCase();
    const name = String((fileObj && fileObj.name) || "").toLowerCase();
    const ext = name.includes(".") ? name.slice(name.lastIndexOf(".")) : "";
    const parts = acc.split(",").map((s) => s.trim()).filter(Boolean);
    for (const p of parts) {
      if (p === "*" || p === "*/*") return true;
      if (p.endsWith("/*") && mime.startsWith(p.slice(0, -1))) return true;
      if (p === mime) return true;
      if (p.startsWith(".") && ext && p === ext) return true;
    }
    return false;
  }

  function setInputFilesNative(fileInput, fileList) {
    try {
      fileInput.value = "";
    } catch (e) {}
    const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "files");
    if (desc && typeof desc.set === "function") {
      desc.set.call(fileInput, fileList);
    } else {
      fileInput.files = fileList;
    }
    fileInput.dispatchEvent(new Event("input", { bubbles: true }));
    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
  }

  async function actionUploadFiles(payload) {
    const filesSpec = (payload && payload.files) || [];
    if (filesSpec.length === 0) return { uploaded: 0, verified: true };

    const dt = new DataTransfer();
    const fileNames = [];
    const fileObjs = [];
    for (const f of filesSpec) {
      const binStr = atob(f.base64 || "");
      const bytes = new Uint8Array(binStr.length);
      for (let i = 0; i < binStr.length; i++) {
        bytes[i] = binStr.charCodeAt(i);
      }
      const fname = f.name || f.filename || "asset.png";
      const fileObj = new File([bytes], fname, {
        type: f.mime_type || "application/octet-stream",
      });
      dt.items.add(fileObj);
      fileNames.push(fname);
      fileObjs.push(fileObj);
    }

    const composer = findComposerRoot();
    const beforeState = countComposerAttachments(composer, fileNames);
    const firstFile = fileObjs[0];

    const waitForAttachment = async (maxMs) => {
      const end = Date.now() + maxMs;
      while (Date.now() < end) {
        const cur = countComposerAttachments(composer, fileNames);
        const added =
          cur.count > beforeState.count ||
          cur.blobCount > beforeState.blobCount ||
          (!beforeState.matchedName && cur.matchedName);
        if (added && !isComposerUploading(composer)) {
          return { ok: true, after: cur.count, blobAfter: cur.blobCount, matchedName: cur.matchedName };
        }
        await sleep(350);
      }
      const cur = countComposerAttachments(composer, fileNames);
      const added =
        cur.count > beforeState.count ||
        cur.blobCount > beforeState.blobCount ||
        (!beforeState.matchedName && cur.matchedName);
      return { ok: added, after: cur.count, blobAfter: cur.blobCount, matchedName: cur.matchedName };
    };

    const scoreInputs = () => {
      const all = qsa(hotConfig.selectors.file_input || "input[type='file']");
      return all
        .map((inp) => {
          let score = 0;
          const inComp = Boolean(composer && composer.contains(inp));
          if (inComp) score += 100;
          const acc = inp.getAttribute("accept") || "";
          if (acceptMatchesFile(acc, firstFile)) score += 50;
          if (inp.multiple) score += 10;
          return { inp, score, inComp, acc };
        })
        .sort((a, b) => b.score - a.score);
    };

    let method = "none";
    let chosenAccept = "";
    let verified = false;
    let afterCount = beforeState.count;

    // Strategy 1: Best composer-scoped (or matching) input[type=file].
    let ranked = scoreInputs();
    if (ranked.length > 0 && ranked[0].score >= 100) {
      chosenAccept = ranked[0].acc;
      method = "composer_file_input";
      setInputFilesNative(ranked[0].inp, dt.files);
      const chk = await waitForAttachment(4500);
      verified = chk.ok;
      afterCount = chk.after;
    }

    // Strategy 2: Capture native file-input clicks via a capturing document listener (no prototype mutation).
    if (!verified) {
      let capturedInput = null;
      const captureFileInputClick = (ev) => {
        const target = ev && ev.target;
        if (target instanceof HTMLInputElement && target.type === "file") {
          capturedInput = target;
          ev.preventDefault();
          ev.stopImmediatePropagation();
        }
      };
      document.addEventListener("click", captureFileInputClick, true);
      try {
        const addBtn =
          findFirstVisible(hotConfig.selectors.add_material_button, composer) ||
          findFirstVisible(hotConfig.selectors.add_material_button) ||
          findByExactOrFuzzyText(["添加素材", "上传素材", "本地上传", "参考素材", "上传"], composer || document, false);
        if (addBtn) {
          realClick(addBtn);
          await sleep(550);
          if (!capturedInput) {
            const overlays = getOverlayRoots();
            for (const root of overlays) {
              const localItem = findByExactOrFuzzyText(["本地上传", "从本地上传", "上传文件", "上传素材", "本地文件"], root, false);
              if (localItem) {
                realClick(localItem);
                await sleep(500);
                break;
              }
            }
          }
        }
      } finally {
        document.removeEventListener("click", captureFileInputClick, true);
      }

      const targetInput = capturedInput || (scoreInputs()[0] && scoreInputs()[0].inp);
      if (targetInput) {
        chosenAccept = targetInput.getAttribute("accept") || "";
        method = capturedInput ? "intercepted_button_file_input" : "post_click_file_input";
        setInputFilesNative(targetInput, dt.files);
        pressEscape();
        const chk = await waitForAttachment(8000);
        verified = chk.ok;
        afterCount = chk.after;
      }
    }

    // Strategy 3: Synthetic paste / drag-and-drop fallback onto composer.
    if (!verified) {
      const promptEl = findPromptInput();
      if (promptEl) {
        try {
          promptEl.focus();
          const pasteEv = new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true });
          promptEl.dispatchEvent(pasteEv);
          const chk = await waitForAttachment(3500);
          if (chk.ok) {
            verified = true;
            afterCount = chk.after;
            method = "synthetic_paste";
          }
        } catch (e) {}
      }
    }

    if (!verified && composer) {
      try {
        composer.dispatchEvent(new DragEvent("dragenter", { dataTransfer: dt, bubbles: true, cancelable: true }));
        composer.dispatchEvent(new DragEvent("dragover", { dataTransfer: dt, bubbles: true, cancelable: true }));
        composer.dispatchEvent(new DragEvent("drop", { dataTransfer: dt, bubbles: true, cancelable: true }));
        const chk = await waitForAttachment(4500);
        if (chk.ok) {
          verified = true;
          afterCount = chk.after;
          method = "synthetic_drop";
        }
      } catch (e) {}
    }

    // Wait for any in-flight upload progress to settle.
    const settleDeadline = Date.now() + 12000;
    while (Date.now() < settleDeadline && isComposerUploading(composer)) {
      await sleep(400);
    }
    await sleep((hotConfig.timings && hotConfig.timings.post_upload_wait_ms) || 1200);

    return {
      uploaded: filesSpec.length,
      verified,
      before_count: beforeState.count,
      after_count: afterCount,
      method,
      input_accept: chosenAccept,
      matched_inputs_count: qsa("input[type='file']").length,
    };
  }

  async function actionAgentSubmit(payload) {
    if (emergencyStopped) throw makeError("EMERGENCY_STOPPED", "扩展处于紧急停止状态");
    const promptText = String((payload && payload.prompt) || "").trim();
    if (!promptText) throw makeError("EMPTY_PROMPT", "提交的提示词不能为空");

    if (!payload || payload.disallow_skills !== false) {
      await clearActiveSkills();
    }

    const baseline = collectMedia();
    const creditsBefore = extractCredits();
    const input = findPromptInput();
    if (!input) throw makeError("PROMPT_INPUT_NOT_FOUND", "未找到小云雀输入框");

    setInputValue(input, promptText);
    await sleep(350);

    const timeoutMs = (hotConfig.timings && hotConfig.timings.send_enable_timeout_ms) || 12000;
    const deadline = Date.now() + timeoutMs;
    let sendBtn = null;
    while (Date.now() < deadline) {
      sendBtn = findSendButton();
      if (sendBtn && !sendBtn.disabled && sendBtn.getAttribute("aria-disabled") !== "true") {
        break;
      }
      await sleep(300);
    }

    if (sendBtn && !sendBtn.disabled && sendBtn.getAttribute("aria-disabled") !== "true") {
      realClick(sendBtn);
    } else {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
      input.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
    }

    await sleep(1200);
    const tid = extractThreadId(window.location.href);
    if (tid && payload && payload.agent_id) {
      chrome.runtime.sendMessage({
        type: "XYQ_CONTENT_EVENT",
        event: "thread_bound",
        payload: { agent_id: payload.agent_id, thread_id: tid, url: window.location.href },
      });
    }

    return {
      submitted: true,
      url: window.location.href,
      thread_id: tid,
      credits_before: creditsBefore,
      baseline_images: baseline.images,
      baseline_videos: baseline.videos,
      baseline_audios: baseline.audios,
    };
  }

  async function actionGetProgress(payload) {
    const media = collectMedia();
    const cancelBtn = findCancelButton();
    const genRe = makeRegex(hotConfig.patterns.generating, "生成中|正在生成|排队中|创作中|终止任务|技能学习|读取文件|思考中|正在调用|大约还需|正在理解|理解素材");
    const needInputRe = makeRegex(
      hotConfig.patterns.needs_user_input,
      "建议将|建议修改|建议调整|是否需要|是否确认|您看是否|请确认|需要我帮你|要我先|时长略长|超出时长|是否延长|是否精简|请选择|确认后我再|如果确认"
    );
    const completionRe = makeRegex(
      hotConfig.patterns.completion,
      "已生成|生成完成|已完成|已为你生成|已为您生成|已按原指令|重新生成完成|本轮消耗|归入同一分组|满意吗|还满意|下一段|继续生成"
    );
    const fastFailRe = makeRegex(hotConfig.patterns.fast_fail, "余额不足|积分不足|审核未通过|生成失败|没有可用的生图工具|没有生图入口|无法发起生成|请开新会话");

    const agentReply = extractLatestAgentReply();
    const bodySnippet = (document.body ? document.body.innerText || "" : "").slice(-3000);
    const generating = Boolean(cancelBtn) || genRe.test(agentReply) || /生成中|正在生成|排队中|终止任务|技能学习|读取文件|大约还需|正在理解|理解素材/.test(bodySnippet.slice(-800));
    const needsUserInput = !generating && !completionRe.test(agentReply) && !agentReply.includes("按原指令直接执行即可") && !agentReply.includes("【直接执行｜") && needInputRe.test(agentReply);
    const fastFail = !generating && fastFailRe.test(agentReply);

    const tid = extractThreadId(window.location.href);
    if (tid && payload && payload.agent_id) {
      chrome.runtime.sendMessage({
        type: "XYQ_CONTENT_EVENT",
        event: "thread_bound",
        payload: { agent_id: payload.agent_id, thread_id: tid, url: window.location.href },
      });
    }

    return {
      url: window.location.href,
      thread_id: tid,
      credits: extractCredits(),
      generating,
      needs_user_input: needsUserInput,
      fast_fail: fastFail,
      agent_reply: agentReply,
      images: media.images,
      videos: media.videos,
      audios: media.audios,
      script_version: scriptVersion,
    };
  }

  async function actionReplyAgent(payload) {
    if (emergencyStopped) throw makeError("EMERGENCY_STOPPED", "扩展处于紧急停止状态");
    const text = String((payload && payload.reply_text) || "").trim();
    if (!text) throw makeError("EMPTY_REPLY", "回复文本为空");
    const input = findPromptInput();
    if (!input) throw makeError("PROMPT_INPUT_NOT_FOUND", "未找到对话回复输入框");
    setInputValue(input, text);
    await sleep(300);
    if (!payload || payload.click_send !== false) {
      const btn = findSendButton();
      if (btn && !btn.disabled) {
        realClick(btn);
      } else {
        input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
      }
    }
    return { replied: true, reply_text: text };
  }

  async function actionCancelTask() {
    const btn = findCancelButton();
    if (!btn) return { cancelled: false, note: "未检测到正在生成的取消按钮" };
    realClick(btn);
    await sleep(400);
    return { cancelled: true };
  }

  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (!msg || !msg.type) return;

    if (msg.type === "XYQ_PING") {
      sendResponse({ pong: true, script_version: scriptVersion });
      return;
    }

    if (msg.type === "XYQ_SET_EMERGENCY_STOP") {
      emergencyStopped = Boolean(msg.stopped);
      sendResponse({ ok: true, emergency_stopped: emergencyStopped });
      return;
    }

    if (msg.type === "XYQ_HOT_RELOAD_BUNDLE") {
      const bundle = msg.bundle || {};
      if (bundle.selectors && typeof bundle.selectors === "object") {
        hotConfig = Object.assign({}, hotConfig, bundle.selectors);
      }
      if (bundle.version) {
        scriptVersion = bundle.version;
      }
      if (window.__XYQ_HOT_HOOKS__ && typeof window.__XYQ_HOT_HOOKS__.afterInject === "function") {
        try {
          window.__XYQ_HOT_HOOKS__.afterInject({ version: scriptVersion });
        } catch (e) {}
      }
      sendResponse({ ok: true, script_version: scriptVersion });
      return;
    }

    if (msg.type === "XYQ_ACTION") {
      (async () => {
        try {
          let result;
          switch (msg.action) {
            case "inspect_dom":
              result = await actionInspectDOM();
              break;
            case "check_login":
              result = await actionCheckLogin();
              break;
            case "get_credits":
              result = { credits: extractCredits(), logged_in: isLoggedIn() };
              break;
            case "configure_agent_preferences":
              result = await actionConfigureAgentPreferences(msg.payload || {});
              break;
            case "upload_files":
              result = await actionUploadFiles(msg.payload || {});
              break;
            case "agent_submit":
              result = await actionAgentSubmit(msg.payload || {});
              break;
            case "get_progress":
              result = await actionGetProgress(msg.payload || {});
              break;
            case "reply_agent":
              result = await actionReplyAgent(msg.payload || {});
              break;
            case "cancel_task":
              result = await actionCancelTask();
              break;
            default:
              throw makeError("UNKNOWN_ACTION", "不支持的内容脚本指令: " + msg.action);
          }
          sendResponse({ ok: true, result });
        } catch (err) {
          sendResponse({
            ok: false,
            error_code: (err && err.code) || "ACTION_FAILED",
            error: (err && err.message) || String(err),
          });
        }
      })();
      return true;
    }
  });
})();
