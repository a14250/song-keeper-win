/* ============================================================================
   Liquid Glass Global — tiny interaction layer (no dependencies)
   ----------------------------------------------------------------------------
   - Pointer-tracked specular highlight for glass surfaces (--lg-mx / --lg-my)
   - Press feedback on pointerdown + spring release class on pointerup
   - Skips specular on touch/coarse pointers and under reduced motion
   - Auto-initialises; call window.LiquidGlass.refresh() after adding DOM
   ========================================================================== */
(function () {
  "use strict";

  var SELECTOR = [
    ".lg-glass",
    ".lg-button",
    ".lg-icon-btn",
    ".lg-field",
    ".lg-segmented"
  ].join(",");

  var reducedMotion = window.matchMedia
    ? window.matchMedia("(prefers-reduced-motion: reduce)")
    : { matches: false };
  var finePointer = window.matchMedia
    ? window.matchMedia("(hover: hover) and (pointer: fine)")
    : { matches: true };

  function clamp01(n) {
    return n < 0 ? 0 : n > 1 ? 1 : n;
  }

  function bindSpecular(el) {
    if (el.dataset.lgSpecular === "off" || el.dataset.lgBound === "1") return;
    el.dataset.lgBound = "1";

    var raf = 0;
    var lastEvent = null;

    function update() {
      raf = 0;
      if (!lastEvent) return;
      var rect = el.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      var x = clamp01((lastEvent.clientX - rect.left) / rect.width) * 100;
      var y = clamp01((lastEvent.clientY - rect.top) / rect.height) * 100;
      el.style.setProperty("--lg-mx", x.toFixed(2) + "%");
      el.style.setProperty("--lg-my", y.toFixed(2) + "%");
    }

    el.addEventListener("pointermove", function (e) {
      if (e.pointerType !== "mouse" && e.pointerType !== "pen") return;
      if (reducedMotion.matches || !finePointer.matches) return;
      lastEvent = e;
      if (!raf) raf = window.requestAnimationFrame(update);
    });

    el.addEventListener("pointerleave", function () {
      lastEvent = null;
      if (raf) {
        window.cancelAnimationFrame(raf);
        raf = 0;
      }
      el.style.removeProperty("--lg-mx");
      el.style.removeProperty("--lg-my");
    });
  }

  function bindPress(el) {
    if (el.dataset.lgPress === "off") return;

    var pressed = false;
    var releaseTimer = 0;

    function down(e) {
      if (el.disabled || el.getAttribute("aria-disabled") === "true") return;
      if (e.button !== undefined && e.button !== 0) return;
      pressed = true;
      window.clearTimeout(releaseTimer);
      el.classList.remove("is-releasing");
      el.classList.add("is-pressed");
    }

    function up() {
      if (!pressed) return;
      pressed = false;
      el.classList.remove("is-pressed");
      if (reducedMotion.matches) return;
      // Restart the pop animation even on rapid clicks
      el.classList.remove("is-releasing");
      void el.offsetWidth;
      el.classList.add("is-releasing");
      window.clearTimeout(releaseTimer);
      releaseTimer = window.setTimeout(function () {
        el.classList.remove("is-releasing");
      }, 420);
    }

    el.addEventListener("pointerdown", down);
    el.addEventListener("pointerup", up);
    el.addEventListener("pointercancel", up);
    el.addEventListener("pointerleave", up);
    el.addEventListener("blur", up);
    el.addEventListener("animationend", function () {
      el.classList.remove("is-releasing");
    });
  }

  function init(root) {
    var scope = root || document;
    var nodes = scope.querySelectorAll("[data-lg], " + SELECTOR);
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (el.dataset.lg === "off") continue;
      bindSpecular(el);
      if (el.matches(".lg-button, .lg-icon-btn, [data-lg-press]")) bindPress(el);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      init(document);
    });
  } else {
    init(document);
  }

  window.LiquidGlass = {
    init: init,
    refresh: function () {
      init(document);
    }
  };
})();