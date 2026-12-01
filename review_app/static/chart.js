// Hover crosshair and tooltip for server-rendered SVG line charts.
// Loaded as a same-origin file so the page's Content-Security-Policy holds.
(function () {
  "use strict";
  document.querySelectorAll("[data-chart]").forEach(function (figure) {
    var svg = figure.querySelector("svg");
    var hit = svg.querySelector(".hit-area");
    var line = svg.querySelector(".crosshair");
    var tip = figure.querySelector(".tooltip");
    var dots = Array.prototype.slice.call(svg.querySelectorAll(".series-dot"));
    if (!hit || !dots.length) { return; }
    var active = null;

    function toSvgX(clientX) {
      var point = svg.createSVGPoint();
      point.x = clientX;
      point.y = 0;
      return point.matrixTransform(svg.getScreenCTM().inverse()).x;
    }

    function show(dot) {
      if (active) { active.classList.remove("active"); }
      active = dot;
      dot.classList.add("active");
      var x = dot.getAttribute("cx");
      line.setAttribute("x1", x);
      line.setAttribute("x2", x);
      line.removeAttribute("hidden");
      tip.textContent = "";
      var price = document.createElement("strong");
      price.textContent = dot.dataset.price;
      tip.appendChild(price);
      tip.appendChild(document.createTextNode(dot.dataset.date));
      var dotBox = dot.getBoundingClientRect();
      var box = figure.getBoundingClientRect();
      tip.style.left = (dotBox.left + dotBox.width / 2 - box.left) + "px";
      tip.style.top = (dotBox.top - box.top) + "px";
      tip.hidden = false;
    }

    function hide() {
      if (active) { active.classList.remove("active"); }
      active = null;
      line.setAttribute("hidden", "");
      tip.hidden = true;
    }

    hit.addEventListener("pointermove", function (event) {
      var x = toSvgX(event.clientX);
      var nearest = dots.reduce(function (best, dot) {
        return Math.abs(dot.getAttribute("cx") - x) < Math.abs(best.getAttribute("cx") - x) ? dot : best;
      });
      if (nearest !== active) { show(nearest); }
    });
    hit.addEventListener("pointerleave", hide);
  });
})();
