/* ManagerAgent 静态看板交互增强：过滤、折叠、无依赖 */
(function () {
  "use strict";

  document.querySelectorAll("[data-filter-input]").forEach(function (input) {
    var target = document.querySelector(input.getAttribute("data-filter-input"));
    if (!target) return;
    var items = Array.prototype.slice.call(target.querySelectorAll("[data-search]"));
    input.addEventListener("input", function () {
      var q = input.value.trim().toLowerCase();
      var count = 0;
      items.forEach(function (el) {
        var hit = !q || (el.getAttribute("data-search") || "").toLowerCase().indexOf(q) >= 0;
        el.classList.toggle("hidden", !hit);
        if (hit) count++;
      });
      var hint = document.querySelector("[data-filter-count]");
      if (hint) hint.textContent = q ? "匹配 " + count + " / " + items.length : "";
    });
  });

  document.querySelectorAll("details[data-detail]").forEach(function (d) {
    var key = "ma_detail_" + d.getAttribute("data-detail");
    try {
      if (localStorage.getItem(key) === "1") d.open = true;
      d.addEventListener("toggle", function () { localStorage.setItem(key, d.open ? "1" : "0"); });
    } catch (e) { /* 忽略受限存储 */ }
  });

  var now = new Date();
  document.querySelectorAll("[data-relative-time]").forEach(function (el) {
    var iso = el.getAttribute("data-relative-time");
    var t = Date.parse(iso);
    if (isNaN(t)) return;
    var s = Math.max(0, Math.floor((now.getTime() - t) / 1000));
    var txt = s < 60 ? s + "秒前" : s < 3600 ? Math.floor(s / 60) + "分钟前"
      : s < 86400 ? Math.floor(s / 3600) + "小时前" : Math.floor(s / 86400) + "天前";
    el.textContent = txt;
    el.title = iso;
  });
})();
