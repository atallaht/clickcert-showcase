// Practice chooser: row selection -> preview updates + keyboard support.
// Data comes from data-* attributes rendered server-side per row.
(function () {
  var list = document.querySelector(".pool-list");
  var rows = list ? Array.prototype.slice.call(list.querySelectorAll(".pool-row")) : [];
  if (!list || !rows.length) return;

  var title = document.querySelector(".preview-title");
  var statQ = document.querySelectorAll(".stat-value")[0];
  var timeV = document.querySelectorAll(".stat-value")[1];
  var seenV = document.querySelectorAll(".stat-value")[2];
  var includes = document.querySelector(".includes-list");
  var input = document.getElementById("pool-input");

  function select(row, focus) {
    rows.forEach(function (r) {
      var sel = r === row;
      r.classList.toggle("selected", sel);
      r.setAttribute("aria-selected", sel ? "true" : "false");
    });
    var d = row.dataset;
    if (title && d.title) title.textContent = d.title;
    if (statQ && d.count) statQ.textContent = d.count;
    if (timeV && d.time) timeV.textContent = d.time;
    if (seenV && d.seen) seenV.textContent = d.seen;
    if (includes && d.includes) {
      includes.innerHTML = "";
      JSON.parse(d.includes).forEach(function (nm) {
        var li = document.createElement("li");
        li.textContent = nm;
        includes.appendChild(li);
      });
    }
    if (input) input.value = row.dataset.pool;
    if (focus) row.focus();
  }

  rows.forEach(function (row) {
    row.addEventListener("click", function () { select(row, false); });
    row.addEventListener("keydown", function (e) {
      var i = rows.indexOf(row);
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        var n = rows[(i + (e.key === "ArrowDown" ? 1 : rows.length - 1)) % rows.length];
        select(n, true);
      } else if (e.key === " " || e.key === "Enter") {
        e.preventDefault();
        select(row, false);
      } else if (e.key === "Home") {
        e.preventDefault(); select(rows[0], true);
      } else if (e.key === "End") {
        e.preventDefault(); select(rows[rows.length - 1], true);
      }
    });
  });
})();