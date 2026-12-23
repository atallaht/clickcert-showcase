// App shell: side navigation (collapsed rail + hover-expand on desktop,
// off-canvas drawer on mobile), dark/light theme toggle, About modal.
//
// Desktop: the rail is always 66px; hovering it expands to 250px as an
// overlay (content never reflows). No collapse toggle button. Mobile
// (<=480px): the hamburger opens the drawer; any tap outside it closes it.
(function () {
  var KEY_THEME = "cc-theme";
  var sn = document.getElementById("sidenav");
  var backdrop = document.getElementById("drawer-backdrop");
  var snOpen = document.getElementById("sn-open");
  var mqMobile = window.matchMedia("(max-width: 480px)");

  // ---------- mobile off-canvas ----------
  function closeMobile() {
    if (!sn) return;
    sn.classList.remove("open");
    if (backdrop) backdrop.hidden = true;
    if (snOpen) snOpen.setAttribute("aria-expanded", "false");
  }
  if (snOpen && sn) {
    snOpen.addEventListener("click", function (e) {
      e.stopPropagation();
      if (sn.classList.contains("open")) { closeMobile(); return; }
      if (backdrop) backdrop.hidden = false;
      requestAnimationFrame(function () {
        requestAnimationFrame(function () { sn.classList.add("open"); });
      });
      snOpen.setAttribute("aria-expanded", "true");
    });
  }
  if (backdrop) backdrop.addEventListener("click", closeMobile);

  // click/tap anywhere outside the sidenav closes the (mobile) drawer
  document.addEventListener("click", function (e) {
    if (!sn || !sn.classList.contains("open")) return;
    if (!sn.contains(e.target)) closeMobile();
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeMobile();
  });
  if (mqMobile.addEventListener) {
    mqMobile.addEventListener("change", function (e) {
      if (!e.matches) closeMobile(); // left mobile: snap shut
    });
  }
  if (sn) {
    sn.querySelectorAll("a").forEach(function (a) {
      a.addEventListener("click", function () { if (mqMobile.matches) closeMobile(); });
    });
  }

  // ---------- "pin" across navigation ----------
  // Clicking a nav item pins the drawer open: after the new page loads the
  // sidebar stays expanded even though the pointer no longer overlaps the
  // 66px rail. It unpins as soon as the pointer truly leaves the sidebar.
  var PIN_KEY = "cc-nav-pin";
  var pinned = false;
  try { pinned = sessionStorage.getItem(PIN_KEY) === "1"; } catch (e) {}
  function setPin(v) {
    pinned = v;
    try { v ? sessionStorage.setItem(PIN_KEY, "1")
            : sessionStorage.removeItem(PIN_KEY); } catch (e) {}
    if (sn) sn.classList.toggle("pinned", v);
  }
  if (pinned && sn) sn.classList.add("pinned");

  // pin on click of any nav link; unpin when the pointer leaves the sidebar
  if (sn) {
    sn.addEventListener("click", function (e) {
      if (e.target.closest("a.sidenav-link")) setPin(true);
    });
    sn.addEventListener("mouseleave", function () { if (pinned) setPin(false); });
  }
  if (sn) {
    sn.querySelectorAll(".sidenav-link").forEach(function (el) {
      if (!el.getAttribute("data-tip")) {
        var label = el.querySelector(".sn-label");
        if (label) el.setAttribute("data-tip", label.textContent.trim());
      }
    });
  }

  // ---------- dark / light theme ----------
  var themeBtn = document.getElementById("theme-toggle");

  function applyTheme(mode) {
    document.documentElement.setAttribute("data-theme", mode);
    if (themeBtn) {
      themeBtn.setAttribute("aria-pressed", mode === "dark" ? "true" : "false");
      var lbl = themeBtn.querySelector(".sn-label");
      if (lbl) lbl.textContent = mode === "dark" ? "Dark mode" : "Light mode";
      themeBtn.setAttribute("data-tip", lbl ? lbl.textContent.trim() : mode);
    }
  }
  function readTheme() {
    try { return localStorage.getItem(KEY_THEME); }
    catch (e) { return null; }
  }
  var initialTheme = readTheme();
  if (initialTheme) {
    applyTheme(initialTheme);
  } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
    applyTheme("dark");
  }
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      var mode = document.documentElement.getAttribute("data-theme") === "dark"
        ? "light" : "dark";
      applyTheme(mode);
      try { localStorage.setItem(KEY_THEME, mode); } catch (e) {}
    });
  }

  // ---------- About modal ----------
  var aboutBtn = document.getElementById("about-btn");
  var modal = document.getElementById("about-modal");
  var modalClose = document.getElementById("about-close");

  function openModal() {
    if (!modal) return;
    modal.hidden = false;
    closeMobile();
    if (modalClose) modalClose.focus();
  }
  function closeModal() { if (modal) modal.hidden = true; }

  if (aboutBtn) aboutBtn.addEventListener("click", openModal);
  if (modalClose) modalClose.addEventListener("click", closeModal);
  if (modal) {
    modal.addEventListener("click", function (e) {
      if (e.target === modal) closeModal();  // click on the dimmed backdrop
    });
  }
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && modal && !modal.hidden) closeModal();
  });
})();