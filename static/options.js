// Options page: destructive-action confirmations + Settings tabs.
(function () {
  document.querySelectorAll("button[data-confirm]").forEach(function (btn) {
    btn.closest("form").addEventListener("submit", function (e) {
      if (!window.confirm(btn.dataset.confirm)) e.preventDefault();
    });
  });

  // Settings tabs (Practice / Subscription / Reset): ARIA tabs, arrow-key
  // movement, hash-persisted. No-JS fallback: every panel stays visible
  // stacked — hiding panels only happens here, in JS.
  var tabButtons = document.querySelectorAll('.settings-tabs [role="tab"]');
  if (!tabButtons.length) return;
  var tabs = Array.prototype.slice.call(tabButtons);
  var panels = {};
  tabs.forEach(function (tab) {
    panels[tab.id] = document.getElementById(tab.getAttribute("aria-controls"));
  });

  function select(tab) {
    if (!tab) return;
    tabs.forEach(function (t) {
      var active = t === tab;
      t.setAttribute("aria-selected", active ? "true" : "false");
      t.tabIndex = active ? 0 : -1;
      if (panels[t.id]) panels[t.id].hidden = !active;
    });
    if (window.history.replaceState) {
      window.history.replaceState(null, "",
        "#" + tab.id.replace(/^tab-/, ""));
    }
  }

  tabs.forEach(function (tab, i) {
    tab.addEventListener("click", function () { select(tab); });
    tab.addEventListener("keydown", function (e) {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
      e.preventDefault();
      var j = (i + (e.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length;
      tabs[j].focus();
      select(tabs[j]);
    });
  });

  // Initial tab: a server result hint (post action outcome) wins over the
  // URL hash; default is Practice.
  var initial = (document.querySelector(".settings-tabs").dataset.initialTab
    || (window.location.hash || "").slice(1)).trim();
  var target = document.getElementById("tab-" + initial);
  select(target && panels[target.id] ? target : tabs[0]);
})();
