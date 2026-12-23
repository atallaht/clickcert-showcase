// Mock exam: countdown from the SERVER deadline, auto-submit at zero,
// save each answer immediately, navigator state, early-submit warning.
// One question at a time; navigator beside it on desktop, collapsible on mobile.
// Review flags are saved on the server, scoped only to this active attempt.
(function () {
  var timer = document.getElementById("timer");
  var form = document.getElementById("mock-form");
  var submitForm = document.getElementById("submit-form");
  var answeredCount = document.getElementById("answered-count");
  var progressFill = document.getElementById("progress-fill");
  var qnav = document.getElementById("qnav");
  var qnavToggle = document.getElementById("qnav-toggle");
  if (!timer || !form) return;

  var deadline = Number(timer.dataset.deadline) * 1000; // server epoch s -> ms

  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var saveQueue = Promise.resolve();
  var submitting = false;
  var expired = false;
  var submissionGeneration = 0;

  function submissionState(active) {
    submitting = active;
    form.querySelectorAll("input[type=radio]").forEach(function (r) { r.disabled = active || expired; });
    document.getElementById("submit-exam-btn").disabled = active;
    document.getElementById("flag-review").disabled = active || expired;
  }

  function pad(n) { return (n < 10 ? "0" : "") + n; }

  function tick() {
    var remain = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
    var h = Math.floor(remain / 3600), m = Math.floor((remain % 3600) / 60), s = remain % 60;
    timer.textContent = (h ? h + ":" : "") + pad(m) + ":" + pad(s);
    timer.classList.toggle("low", remain <= 300);
    if (remain <= 0) {
      clearInterval(iv);
      autoSubmit();
    }
  }
  function doSubmit(auto) {
    if (submitting && (!auto || expired)) return;
    if (auto) expired = true;
    var generation = ++submissionGeneration;
    submissionState(true);
    closeLeave();
    document.getElementById("submit-error").hidden = true;
    var fd = new FormData();
    fd.append("auto", auto ? "1" : "0");
    fd.append("csrf_token", CSRF);
    // include any answers that changed since their last save
    if (!auto) form.querySelectorAll("input[type=radio]:checked").forEach(function (r) {
      fd.append("qid", r.dataset.qid);
      fd.append("choice", r.value);
      fd.append("position", r.dataset.pos);
    });
    (auto ? Promise.resolve() : saveQueue).then(function () {
      if (generation !== submissionGeneration) return null;
      return fetch(submitForm.action, { method: "POST", body: fd, credentials: "same-origin" });
    })
      .then(function (r) {
        if (!r || generation !== submissionGeneration) return;
        if (r.status === 409) {
          // server refused: some answers unsaved — show the block page
          return r.text().then(function (html) {
            document.open(); document.write(html); document.close();
          });
        }
        if (!r.ok) throw new Error("HTTP " + r.status);
        closeLeave();
        window.location.href = r.url || window.location.href;
      })
      .catch(function () {
        if (generation !== submissionGeneration) return;
        closeLeave();
        submissionState(false);
        var error = document.getElementById("submit-error");
        error.hidden = false;
        error.textContent = auto
          ? "Time has expired. Automatic submission failed. Check your connection and try Submit Exam again; the server deadline still applies."
          : "Exam submission failed. Your selections and review flags are retained. Check your connection and try Submit Exam again.";
      });
  }

  function autoSubmit() {
    // The deadline must not wait for a stalled autosave or confirmation.
    confirmOpen = false;
    if (confirmModal) confirmModal.hidden = true;
    closeLeave();
    doSubmit(true);
  }

  // Save answers as they are selected (server is the source of truth).
  // P1: a failed save must be LOUD — banner + per-question retry — never silent.
  var saveFailures = {};   // qid -> {pos, choice}
  var banner = document.getElementById("save-banner");

  function bannerState() {
    var fails = Object.keys(saveFailures).length;
    if (!banner) return;
    if (!fails) {
      banner.hidden = true;
      banner.textContent = "";
      return;
    }
    banner.hidden = false;
    banner.textContent = "⚠ " + fails + " answer" + (fails > 1 ? "s" : "") +
      " not saved (connection or session problem). ";
    var retry = document.createElement("button");
    retry.type = "button";
    retry.className = "banner-retry";
    retry.textContent = "Retry save";
    retry.addEventListener("click", retryFailed);
    banner.appendChild(retry);
  }

  function postAnswer(r) {
    // Capture the selection now, not from a mutable radio after a response.
    var qid = r.dataset.qid, pos = r.dataset.pos, choice = r.value;
    var fd = new FormData();
    fd.append("csrf_token", CSRF);
    fd.append("qid", qid);
    fd.append("choice", choice);
    fd.append("position", pos);
    var save = saveQueue.then(function () {
      return fetch(form.dataset.answerUrl, {
        method: "POST", body: fd, credentials: "same-origin"
      });
    }).then(function (resp) {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    }).then(function (j) {
      if (j.status === "abandoned") {
        window.location.href = window.MOCK_HOME_URL || "/";
      }
      delete saveFailures[qid];
      bannerState();
    }).catch(function () {
      saveFailures[qid] = { pos: pos, choice: choice };
      bannerState();
    });
    saveQueue = save;
    return save;
  }

  function retryFailed() {
    if (submitting) return;
    Object.keys(saveFailures).forEach(function (qid) {
      var f = saveFailures[qid];
      var r = form.querySelector('input[type=radio][data-qid="' + qid + '"][value="' + f.choice + '"]');
      if (r) postAnswer(r);
    });
  }

  form.addEventListener("change", function (e) {
    var r = e.target;
    if (r.type !== "radio") return;
    postAnswer(r);
    updateAnswered();
  });

  var TOTAL = document.querySelectorAll(".qblock").length;
  var blocks = Array.from(form.querySelectorAll(".qblock"));
  var current = 0;
  var previous = document.getElementById("previous-question");
  var next = document.getElementById("next-question");
  var flagButton = document.getElementById("flag-review");
  var nextFlagged = document.getElementById("next-flagged");
  var flagStatus = document.getElementById("flag-status");

  function updateFlags() {
    var count = 0;
    blocks.forEach(function (block, i) {
      var flagged = block.dataset.flagged === "true";
      var answered = !!block.querySelector("input[type=radio]:checked");
      var btn = document.getElementById("qnav-" + (i + 1));
      btn.classList.toggle("flagged", flagged);
      btn.querySelector(".nav-flag").toggleAttribute("hidden", !flagged);
      btn.setAttribute("aria-label", "Question " + (i + 1) + " — " +
        (answered ? "answered" : "unanswered") + (flagged ? ", flagged for review" : "") +
        (i === current ? ", current question" : ""));
      if (flagged) count++;
    });
    var flagged = blocks[current].dataset.flagged === "true";
    flagButton.setAttribute("aria-pressed", String(flagged));
    document.getElementById("flag-label").textContent = flagged ? "Flagged for review" : "Flag for review";
    flagButton.setAttribute("aria-label", flagged ? "Flagged for review" : "Flag for review");
    flagButton.title = flagged ? "Remove review flag" : "Flag this question for review";
    nextFlagged.disabled = count === 0;
    document.getElementById("flag-count").textContent = count + " flagged for review";
  }
  flagButton.addEventListener("click", function () {
    var block = blocks[current];
    var value = block.dataset.flagged !== "true";
    flagButton.disabled = true;
    flagStatus.hidden = true;
    var save = saveQueue.then(function () {
      return fetch(form.dataset.flagUrl, {
        method: "POST", credentials: "same-origin",
        body: new URLSearchParams({ csrf_token: CSRF, qid: block.dataset.qid, flagged: value ? "1" : "0" })
      });
    }).then(function (resp) {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    }).then(function (data) {
      block.dataset.flagged = String(data.flagged);
      updateFlags();
    }).catch(function () {
      flagStatus.hidden = false;
      flagStatus.textContent = "Review flag not saved. Check your connection and try the flag button again.";
    }).finally(function () { flagButton.disabled = submitting || expired; });
    saveQueue = save;
  });
  nextFlagged.addEventListener("click", function () {
    for (var step = 1; step <= TOTAL; step++) {
      var index = (current + step) % TOTAL;
      if (blocks[index].dataset.flagged === "true") { showQuestion(index, true); return; }
    }
  });

  function showQuestion(index, focus) {
    if (index < 0 || index >= TOTAL) return;
    current = index;
    blocks.forEach(function (block, i) {
      block.hidden = i !== current;
      var btn = document.getElementById("qnav-" + (i + 1));
      btn.classList.toggle("current", i === current);
      if (i === current) btn.setAttribute("aria-current", "step");
      else btn.removeAttribute("aria-current");
    });
    previous.disabled = current === 0;
    next.disabled = current === TOTAL - 1;
    updateFlags();
    if (!submitting && !expired) window.recordQuestionView(form.dataset.viewUrl, {qid: blocks[current].dataset.qid});
    if (focus) blocks[current].querySelector("h2").focus({ preventScroll: true });
  }
  previous.addEventListener("click", function () { showQuestion(current - 1, true); });
  next.addEventListener("click", function () { showQuestion(current + 1, true); });
  qnav.addEventListener("click", function (e) {
    var btn = e.target.closest(".qnav-btn");
    if (!btn) return;
    e.preventDefault();
    showQuestion(Number(btn.dataset.pos) - 1, true);
  });
  showQuestion(0, false);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) showQuestion(current, false);
  });

  function updateAnswered() {
    var n = form.querySelectorAll("input[type=radio]:checked").length;
    if (answeredCount) {
      answeredCount.textContent = n + " of " + TOTAL + " answered";
    }
    if (progressFill) {
      progressFill.style.width = TOTAL ? Math.round(100 * n / TOTAL) + "%" : "0";
    }
    form.querySelectorAll("input[type=radio]:checked").forEach(function (r) {
      var btn = document.getElementById("qnav-" + r.dataset.pos);
      if (btn && !btn.classList.contains("answered")) {
        btn.classList.add("answered");
        btn.setAttribute("aria-label", "Question " + r.dataset.pos + " — answered");
      }
    });
    updateFlags();
  }
  updateAnswered();

  // qnav collapse (collapsed by default in markup): chevron toggles.
  function setNavigator(open) {
    qnav.dataset.open = open ? "true" : "false";
    qnav.classList.toggle("collapsed", !open);
    qnavToggle.setAttribute("aria-expanded", open ? "true" : "false");
    qnavToggle.setAttribute("aria-label", open ? "Hide question navigator" : "Show question navigator");
  }
  var mobile = window.matchMedia("(max-width: 860px)");
  setNavigator(!mobile.matches);
  mobile.addEventListener("change", function () { setNavigator(!mobile.matches); });
  if (qnavToggle && qnav) {
    qnavToggle.addEventListener("click", function () {
      var open = qnav.dataset.open === "true";
      qnav.dataset.open = open ? "false" : "true";
      qnav.classList.toggle("collapsed", open);
      qnavToggle.setAttribute("aria-expanded", open ? "false" : "true");
      qnavToggle.setAttribute("aria-label", open ? "Show question navigator" : "Hide question navigator");
    });
  }

  // Early-submit warning if anything is unanswered: instead of the browser's
  // native confirm() (a jarring, unstyled system dialog), show the app's own
  // submit-confirm modal. Cancel (or ESC / backdrop click) returns to the exam;
  // "Submit anyway" re-enters the flow below and submits for real.
  var confirmModal = document.getElementById("submit-confirm-modal");
  var confirmMsg = document.getElementById("submit-confirm-msg");
  var confirmCancel = document.getElementById("submit-confirm-cancel");
  var confirmGo = document.getElementById("submit-confirm-go");
  var confirmSubmitBtn = document.getElementById("submit-exam-btn");
  var confirmOpen = false;

  function openConfirm(unanswered) {
    if (!confirmModal || !confirmMsg) {  // markup missing: fall back to direct submit
      doSubmit(false);
      return;
    }
    confirmMsg.textContent = unanswered + " question" + (unanswered > 1 ? "s are" : " is") +
      " unanswered. Unanswered items are counted as incorrect in the practice score. Submit the exam anyway?";
    confirmOpen = true;
    confirmModal.hidden = false;
    // default focus on CANCEL (the safe action) so a reflexive Enter keeps working
    if (confirmCancel) confirmCancel.focus();
  }

  function closeConfirm() {
    if (!confirmModal) return;
    confirmOpen = false;
    confirmModal.hidden = true;
    if (confirmSubmitBtn) confirmSubmitBtn.focus();  // hand focus back to the exam
  }

  if (confirmCancel) confirmCancel.addEventListener("click", closeConfirm);
  if (confirmModal) {
    confirmModal.addEventListener("click", function (e) {
      if (e.target === confirmModal) closeConfirm();  // click on dimmed backdrop cancels
    });
  }
  if (confirmGo) {
    confirmGo.addEventListener("click", function () {
      confirmOpen = false;
      if (confirmModal) confirmModal.hidden = true;
      doSubmit(false);  // no second confirmation: this click IS the confirmation
    });
  }
  document.addEventListener("keydown", function (e) {
    if (!confirmOpen || !confirmModal) return;
    if (e.key === "Escape") { closeConfirm(); return; }
    if (e.key === "Tab") {
      // keep Tab cycling inside the dialog while it's open
      var focusables = [confirmGo, confirmCancel].filter(Boolean);
      if (!focusables.length) return;
      var idx = focusables.indexOf(document.activeElement);
      var next = e.shiftKey
        ? focusables[(idx <= 0 ? focusables.length : idx) - 1]
        : focusables[(idx + 1) % focusables.length];
      e.preventDefault();
      next.focus();
    }
  });

  submitForm.addEventListener("submit", function (e) {
    if (expired) { e.preventDefault(); doSubmit(true); return; }
    if (confirmOpen) { e.preventDefault(); return; }  // modal click already handled
    var total = TOTAL;
    var answered = form.querySelectorAll("input[type=radio]:checked").length;
    if (answered < total) {
      e.preventDefault();
      openConfirm(total - answered);
      return;
    }
    // send all currently selected radios with the submit POST
    e.preventDefault();
    doSubmit(false);
  });
  // Capture outgoing links before shell handlers; question fragments/reloads stay local.
  var leaveModal = document.getElementById("leave-confirm-modal");
  var leaveCancel = document.getElementById("leave-confirm-cancel");
  var leaveGo = document.getElementById("leave-confirm-go");
  var leaveMessage = document.getElementById("leave-confirm-msg");
  var leaveDefaultMessage = leaveMessage.textContent;
  var leaveIntent = null;
  var leaveFocus = null;

  function closeLeave() {
    leaveIntent = null;
    leaveModal.hidden = true;
    if (leaveFocus && leaveFocus.isConnected) leaveFocus.focus({ preventScroll: true });
    leaveFocus = null;
  }
  function openLeave(action, source) {
    if (leaveIntent) return;
    leaveIntent = action;
    leaveFocus = source;
    leaveGo.disabled = submitting || expired;
    leaveMessage.textContent = submitting
      ? "Your exam is being submitted. Stay on this page until submission finishes."
      : expired ? "Time has expired. Stay on this page and submit the exam before leaving."
      : leaveDefaultMessage;
    leaveModal.hidden = false;
    leaveCancel.focus();
  }
  function guardLink(e) {
    if (e.type === "auxclick" && e.button !== 1) return;
    var link = e.target.closest("a[href]");
    if (!link) return;
    var destination = new URL(link.href, window.location.href);
    if (!/^https?:$/.test(destination.protocol)) return;
    if (destination.origin === location.origin && destination.pathname === location.pathname && destination.search === location.search) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    var target = link.target || "_self";
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1) target = "_blank";
    openLeave(function () {
      if (target === "_self") window.location.assign(destination.href);
      else window.open(destination.href, target, "noopener");
    }, link);
  }
  var confirmedForm = null;
  document.addEventListener("submit", function (e) {
    var outgoing = e.target;
    if (outgoing === submitForm || outgoing === form) return;
    if (outgoing === confirmedForm) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    var submitter = e.submitter;
    openLeave(function () {
      confirmedForm = outgoing;
      try { outgoing.requestSubmit(submitter || undefined); }
      finally { confirmedForm = null; }
    }, submitter || document.activeElement);
  }, true);
  document.addEventListener("click", guardLink, true);
  document.addEventListener("auxclick", guardLink, true);
  leaveCancel.addEventListener("click", closeLeave);
  leaveGo.addEventListener("click", function () {
    var action = leaveIntent;
    closeLeave();
    // The countdown may be delayed; the absolute deadline wins over departure.
    if (Date.now() >= deadline) { autoSubmit(); return; }
    if (action && !submitting && !expired) action();
  });
  leaveModal.addEventListener("click", function (e) {
    if (e.target === leaveModal) closeLeave();
  });
  document.addEventListener("keydown", function (e) {
    if (!leaveIntent) return;
    if (e.key === "Escape") { e.preventDefault(); closeLeave(); }
    if (e.key === "Tab") {
      e.preventDefault();
      (document.activeElement === leaveCancel ? leaveGo : leaveCancel).focus();
    }
  });

  // Initialize the entire exam before a zero-time page can submit.
  var iv = setInterval(tick, 1000);
  tick();
})();