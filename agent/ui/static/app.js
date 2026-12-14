/* SyncPulse Connector UI: the only page script besides the vendored htmx.
   It lives in a file because the Content-Security-Policy allows no inline script. */
(function () {
  "use strict";
  // "show typed" / "hide" on a write-only secret field (auth slot form). Delegated, so it
  // also works on content htmx swaps in.
  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest ? ev.target.closest("button.reveal") : null;
    if (!btn) return;
    var input = document.getElementById(btn.dataset.target);
    if (!input) return;
    var nowMasked = input.classList.toggle("masked");
    btn.textContent = nowMasked ? "show typed" : "hide";
  });

  // Mapping picker. A select marked data-autosubmit submits its form on
  // change; data-resets names fields to clear first (a new auth slot means a new account).
  document.addEventListener("change", function (ev) {
    var el = ev.target;
    if (!el.matches || !el.matches("select[data-autosubmit]")) return;
    if (el.dataset.resets) {
      el.form.querySelectorAll(el.dataset.resets).forEach(function (f) { f.value = ""; });
    }
    if (el.form.requestSubmit) { el.form.requestSubmit(); } else { el.form.submit(); }
  });

  // Filter box over a picker table: hides rows whose text doesn't match. Hidden rows stay
  // in the form, so their choices are still submitted.
  document.addEventListener("input", function (ev) {
    var el = ev.target;
    if (!el.matches || !el.matches("input[data-filter-table]")) return;
    var table = document.getElementById(el.dataset.filterTable);
    if (!table) return;
    var q = el.value.trim().toLowerCase();
    var rows = table.querySelectorAll("tbody tr[data-search]");
    var shown = 0;
    rows.forEach(function (row) {
      var hit = !q || row.dataset.search.indexOf(q) !== -1;
      row.hidden = !hit;
      if (hit) shown += 1;
    });
    var count = document.getElementById("pick-count");
    if (count) {
      count.textContent = q ? shown + " of " + count.dataset.total + " shown" : count.textContent;
    }
  });
})();
