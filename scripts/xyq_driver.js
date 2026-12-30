// xyq_driver.js — 可通过本地 Go 服务热重载注入小云雀页面的扩展补丁钩子
// 当浏览器开启「允许用户脚本 (Allow User Scripts)」时，background.js 会将本文件
// 动态热注入页面，可在不重载扩展的情况下实时修正点击、弹窗或素材采集逻辑。
(function () {
  "use strict";
  window.__XYQ_HOT_DRIVER_VERSION__ = "3.0.0";
  window.__XYQ_HOT_HOOKS__ = {
    // 若小云雀前端改版导致某按钮点击异常，可在此覆盖定位或点击逻辑后点击「热重载脚本」立即生效
    afterInject: function (meta) {
      if (meta && meta.version) {
        window.__XYQ_HOT_DRIVER_VERSION__ = meta.version;
      }
    }
  };
})();
