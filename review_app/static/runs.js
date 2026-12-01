// While jobs are queued or running, reload the Runs page every 15 seconds,
// but never while the user has a form open or is typing.
(function () {
  "use strict";
  if (!document.querySelector("[data-active-jobs]")) { return; }
  window.setInterval(function () {
    var busy = document.querySelector("details.panel[open]") ||
      (document.activeElement && /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName));
    if (!busy) { window.location.reload(); }
  }, 15000);
})();
