// The fixed public sample is graded in this page only; no account or study writes.
(function () {
  "use strict";
  var card = document.getElementById("landing-demo");
  if (!card) return;
  var form = document.getElementById("demo-form");
  var submit = document.getElementById("demo-submit");
  var reset = document.getElementById("demo-reset");
  var status = document.getElementById("demo-status");
  var feedback = document.getElementById("demo-feedback");
  var heading = document.getElementById("demo-explanation-title");
  var read = document.getElementById("demo-read");
  var overview = document.getElementById("demo-overview");
  var review = document.getElementById("demo-review");
  var hero = card.closest(".hero-inner");
  var marketing = hero.querySelector(".hero-copy");
  var layoutAnimations = [];
  var layoutRun = 0;
  function stopLayoutAnimation() {
    layoutRun += 1;
    layoutAnimations.forEach(function (animation) { animation.cancel(); });
    layoutAnimations = [];
    ["overflow", "position", "left", "top", "width", "height", "maxWidth"].forEach(function (property) {
      card.style[property] = "";
    });
  }
  function transitionLayout(update, complete) {
    var before = card.getBoundingClientRect();
    var beforeHeight = hero.getBoundingClientRect().height;
    stopLayoutAnimation();
    update();
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || !card.animate) {
      if (complete) complete();
      return;
    }
    var after = card.getBoundingClientRect();
    var heroBox = hero.getBoundingClientRect();
    var run = layoutRun;
    var timing = { duration: 220, easing: "ease", fill: "none" };
    // Temporarily position the measured box within the hero. Animating width
    // inside a centered flex row would otherwise add a second sideways shift.
    card.style.overflow = "hidden";
    card.style.position = "absolute";
    card.style.maxWidth = "none";
    card.style.width = after.width + "px";
    card.style.height = after.height + "px";
    card.style.left = (after.left - heroBox.left) + "px";
    card.style.top = (after.top - heroBox.top) + "px";
    layoutAnimations = [
      hero.animate([{ height: beforeHeight + "px" }, { height: heroBox.height + "px" }], timing),
      card.animate([
        { width: before.width + "px", height: before.height + "px",
          left: (before.left - heroBox.left) + "px", top: (before.top - heroBox.top) + "px" },
        { width: after.width + "px", height: after.height + "px",
          left: card.style.left, top: card.style.top }
      ], timing)
    ];
    Promise.all(layoutAnimations.map(function (animation) { return animation.finished; }))
      .then(function () {
        if (run !== layoutRun) return;
        stopLayoutAnimation();
        if (complete) complete();
      }).catch(function () { /* A new action or resize cancelled this layout. */ });
  }
  window.addEventListener("resize", stopLayoutAnimation);
  function explanationView() {
    card.classList.remove("demo-reviewing");
    review.textContent = "Review question";
    review.setAttribute("aria-expanded", "false");
  }
  review.addEventListener("click", function () {
    stopLayoutAnimation();
    var reviewing = card.classList.toggle("demo-reviewing");
    review.textContent = reviewing ? "Back to explanation" : "Review question";
    review.setAttribute("aria-expanded", String(reviewing));
    if (!reviewing) heading.focus({ preventScroll: true });
  });
  function collapse() {
    explanationView();
    review.hidden = true;
    hero.classList.remove("demo-expanded");
    marketing.hidden = false;
    feedback.hidden = true;
    overview.hidden = true;
    read.hidden = !answered;
    read.setAttribute("aria-expanded", "false");
  }
  read.addEventListener("click", function () {
    transitionLayout(function () {
      explanationView();
      hero.querySelector(".hero-visual").classList.add("in");
      marketing.classList.add("in");
      review.hidden = false;
      hero.classList.add("demo-expanded");
      // Responsive CSS hides marketing only in the desktop expanded layout.
      feedback.hidden = false;
      overview.hidden = false;
      read.hidden = true;
      read.setAttribute("aria-expanded", "true");
      heading.focus({ preventScroll: true });
    }, function () {
      heading.scrollIntoView({ block: "center", behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
    });
  });
  overview.addEventListener("click", function () {
    transitionLayout(function () {
      collapse();
      read.focus({ preventScroll: true });
    });
  });
  var choices = form.querySelectorAll('input[name="demo-choice"]');
  var correct = card.dataset.correct;
  var answered = false;

  form.addEventListener("change", function () {
    if (!answered) submit.disabled = !form.querySelector('input[name="demo-choice"]:checked');
  });
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var selected = form.querySelector('input[name="demo-choice"]:checked');
    if (!selected || answered) return;
    answered = true;
    choices.forEach(function (input) {
      input.disabled = true;
      var row = input.closest(".demo-option");
      var mark = row.querySelector(".demo-mark");
      if (input.value === correct) {
        row.classList.add("demo-correct");
        mark.textContent = input.checked ? "✓" : "○";
      } else if (input.checked) {
        row.classList.add("demo-incorrect");
        mark.textContent = "×";
      }
    });
    status.textContent = selected.value === correct
      ? "Correct. Answer " + correct + " is correct."
      : "Not quite. You chose " + selected.value + "; the correct answer is " + correct + ".";
    read.hidden = false;
    submit.hidden = true;
    reset.hidden = false;
    reset.focus({ preventScroll: true });
  });
  reset.addEventListener("click", function () {
    stopLayoutAnimation();
    form.reset();
    answered = false;
    choices.forEach(function (input) {
      input.disabled = false;
      var row = input.closest(".demo-option");
      row.classList.remove("demo-correct", "demo-incorrect");
      row.querySelector(".demo-mark").textContent = "";
    });
    status.textContent = "";
    feedback.hidden = true;
    collapse();
    read.hidden = true;
    read.setAttribute("aria-expanded", "false");
    submit.hidden = false;
    submit.disabled = true;
    reset.hidden = true;
    choices[0].focus({ preventScroll: true });
  });
})();
