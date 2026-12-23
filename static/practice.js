// Practice mode: enable submit on selection, POST via fetch, decorate the
// options with the result (owner spec: no banner — the choices themselves
// communicate correct/incorrect), rationale renders below, Next loads the
// following question. Skip posts and navigates.
(function () {
  var form = document.getElementById("qform");
  if (!form) return;
  function recordView() {
    window.recordQuestionView(form.dataset.viewUrl, {
      qid: form.elements.qid.value, served_ref: form.elements.served_ref.value
    });
  }
  recordView();
  document.addEventListener('visibilitychange', recordView);
  var submitBtn = document.getElementById("submit-btn");
  var skipBtn = document.getElementById("skip-btn");
  var fbRegion = document.getElementById("fb-region");
  var radios = form.querySelectorAll('input[name="choice"]');
  if (!submitBtn.hidden) submitBtn.disabled = true;
  var controls = document.getElementById('quality-controls');
  var panel = document.getElementById('quality-panel');
  var qualityForm = document.getElementById('quality-form');
  var up = document.getElementById('quality-up');
  var down = document.getElementById('quality-down');
  var status = document.getElementById('quality-status');
  function closePanel() { panel.hidden = true; down.setAttribute('aria-expanded', 'false'); }
  down.addEventListener('click', function(e) {
    e.preventDefault(); panel.hidden = !panel.hidden;
    down.setAttribute('aria-expanded', String(!panel.hidden));
    if (!panel.hidden) panel.querySelector('input').focus();
  });
  document.getElementById('quality-cancel').addEventListener('click', function() { closePanel(); down.focus(); });
  qualityForm.addEventListener('submit', function(e) {
    e.preventDefault();
    if (qualityForm.dataset.saving === 'true') return;
    var vote = e.submitter === up ? (controls.dataset.savedVote === 'up' ? 'remove' : 'up') : 'down';
    if (vote === 'down' && !qualityForm.querySelector('input[name="reason"]:checked')) {
      status.textContent = 'Choose one primary reason before sending.'; return;
    }
    var fd = new FormData(qualityForm); fd.set('vote',vote); fd.set('ajax','1');
    qualityForm.dataset.saving = 'true';
    up.disabled = down.disabled = true;
    status.textContent = 'Saving feedback…';
    fetch(qualityForm.action, {method:'POST', body:fd, credentials:'same-origin'})
      .then(function(r) { if (!r.ok) throw new Error(); return r.json(); })
      .then(function(data) {
        controls.dataset.savedVote = data.vote;
        up.setAttribute('aria-pressed',String(data.vote === 'up'));
        down.setAttribute('aria-pressed',String(data.vote === 'down'));
        up.value = data.vote === 'up' ? 'remove' : 'up';
        qualityForm.querySelectorAll('input[name="reason"]').forEach(function(r) { r.checked = r.value === data.reason; });
        document.getElementById('quality-comment').value = data.comment || '';
        closePanel(); status.textContent = data.status === 'unchanged' ? 'Feedback unchanged.' :
          (data.vote === '' ? 'Feedback removed.' : 'Feedback saved. Thank you.');
      }).catch(function() { status.textContent = 'Feedback could not be saved. Try again, or continue with Next.'; })
      .finally(function() { qualityForm.dataset.saving = 'false'; up.disabled = down.disabled = false; });
  });

  radios.forEach(function (r) {
    r.addEventListener("change", function () { submitBtn.disabled = false; });
  });

  // Result decoration. The response is: one JSON line (state), then the
  // rationale details block. Row classes: .choice-correct (chosen OR key on
  // a wrong answer), .choice-wrong (chosen on a wrong answer); the glyph is
  // CSS (::before on the radio wrapper via .result-glyph span).
  function decorate(state) {
    var chosen = state.sel;
    var key = state.correct ? state.sel : state.key;
    form.querySelectorAll(".choice[data-letter]").forEach(function (row) {
      var letter = row.dataset.letter;
      var input = row.querySelector("input");
      input.disabled = true;
      if (state.correct) {
        if (letter === chosen) row.classList.add("choice-has-result", "choice-correct");
      } else {
        if (letter === chosen) row.classList.add("choice-has-result", "choice-wrong");
        else if (letter === key) row.classList.add("choice-has-result", "choice-correct", "choice-key");
      }
      // result glyph replaces the radio visually (input stays for a11y)
      var glyph = document.createElement("span");
      glyph.className = "result-glyph" +
        (letter === chosen && !state.correct ? " glyph-x" : "") +
        (letter === key && state.correct ? " glyph-check" : "") +
        (letter === chosen && state.correct ? " glyph-check" : "");
      row.insertBefore(glyph, input);
    });
    fbRegion.setAttribute("aria-live", "polite");
    fbRegion.setAttribute("role", "status");
  }

  form.addEventListener("submit", function (e) {
    if (e.submitter === skipBtn) return;
    e.preventDefault();
    if (!form.querySelector('input[name="choice"]:checked')) return;
    submitBtn.disabled = true; skipBtn.disabled = true;
    var answerData = new FormData(form); answerData.set('ajax','1');
    fetch(form.action, {
      method: "POST",
      body: answerData,
      headers: { "Accept": "text/html" },
      credentials: "same-origin",
    })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then(function (html) {
        var m = html.indexOf("}");
        var state = JSON.parse(html.slice(0, m + 1));
        fbRegion.innerHTML = html.slice(m + 1); // rationale details only
        decorate(state);
        // Two buttons total: Submit is spent; the second button becomes Next.
        submitBtn.style.display = "none";
        skipBtn.textContent = "Next";
        skipBtn.disabled = false;
        skipBtn.classList.add("primary");
        skipBtn.classList.remove("secondary");
        controls.hidden = false;
        // Keep keyboard progression without scrolling past the question/result.
        skipBtn.focus({ preventScroll: true });
      })
      .catch(function () {
        // Fall back to a normal POST so the flow still completes.
        form.submit();
      });
  });

  skipBtn.addEventListener("click", function (e) {
    if (skipBtn.tagName === 'A') return;
    e.preventDefault();
    if (skipBtn.textContent === "Next") {
      window.location.href = form.dataset.nextUrl;
      return;
    }
    var fd = new FormData(form);
    fd.delete("choice");
    var url = form.dataset.skipUrl;
    fetch(url, { method: "POST", body: fd, credentials: "same-origin",
                 headers: { "Accept": "text/html" } })
      .then(function (r) { if (!r.ok) throw new Error(); window.location.href = form.dataset.nextUrl; })
      .catch(function () { form.action = url; form.submit(); });
  });
})();