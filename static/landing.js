// ClickCert landing: scroll reveals, sticky nav state, FAQ accordion.
// All progressive enhancement — the page is fully readable without JS.
(function () {
  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // 1. reveal-on-scroll
  var reveals = document.querySelectorAll(".reveal");
  if (!reduced && "IntersectionObserver" in window) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        if (e.isIntersecting) {
          e.target.classList.add("in");
          io.unobserve(e.target);
        }
      });
    }, { threshold: 0.12, rootMargin: "0px 0px -40px 0px" });
    reveals.forEach(function (el) { io.observe(el); });
  } else {
    reveals.forEach(function (el) { el.classList.add("in"); });
  }

  // 2. sticky nav: opaque after scrolling past the hero's top third
  var nav = document.getElementById("site-nav");
  if (nav) {
    var onScroll = function () {
      nav.classList.toggle("scrolled", window.scrollY > 24);
    };
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
  }

  // 3. FAQ accordion — single-open, aria-correct
  var qs = document.querySelectorAll(".faq-q");
  qs.forEach(function (btn) {
    btn.addEventListener("click", function () {
      var open = btn.getAttribute("aria-expanded") === "true";
      // close all
      qs.forEach(function (b) {
        b.setAttribute("aria-expanded", "false");
        document.getElementById(b.getAttribute("aria-controls")).classList.remove("open");
      });
      if (!open) {
        btn.setAttribute("aria-expanded", "true");
        document.getElementById(btn.getAttribute("aria-controls")).classList.add("open");
      }
    });
  });
})();