/* Benchy website — progressive enhancement only. */
(function () {
  "use strict";

  const navToggle = document.querySelector(".nav-toggle");
  const nav = document.getElementById("site-nav");
  if (navToggle && nav) {
    navToggle.addEventListener("click", function () {
      const open = nav.classList.toggle("open");
      navToggle.setAttribute("aria-expanded", open ? "true" : "false");
    });
    nav.addEventListener("click", function (event) {
      if (event.target.closest("a")) {
        nav.classList.remove("open");
        navToggle.setAttribute("aria-expanded", "false");
      }
    });
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      try {
        document.execCommand("copy") ? resolve() : reject(new Error("copy failed"));
      } catch (error) {
        reject(error);
      } finally {
        document.body.removeChild(area);
      }
    });
  }

  document.querySelectorAll(".copy").forEach(function (button) {
    button.addEventListener("click", function () {
      const block = button.closest(".code, .quickstart-inner");
      const code = block && block.querySelector("code");
      if (!code) return;
      const original = button.textContent;
      copyText(code.innerText.replace(/\n$/, "")).then(
        function () {
          button.textContent = "Copied";
          window.setTimeout(function () { button.textContent = original; }, 1400);
        },
        function () {
          button.textContent = "Select";
        }
      );
    });
  });

  const docNav = document.querySelector(".docs-nav");
  const docLinks = docNav ? Array.from(docNav.querySelectorAll('a[href^="#"]')) : [];
  if (docLinks.length && "IntersectionObserver" in window) {
    const byId = new Map();
    docLinks.forEach(function (link) {
      byId.set(link.getAttribute("href").slice(1), link);
    });
    const sections = Array.from(document.querySelectorAll(".docs-content h2[id]"));
    const visible = new Set();
    const observer = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) visible.add(entry.target.id);
          else visible.delete(entry.target.id);
        });
        let active = null;
        for (const section of sections) {
          if (visible.has(section.id)) { active = section.id; break; }
        }
        if (active && byId.has(active)) {
          docLinks.forEach(function (link) { link.classList.remove("active"); });
          byId.get(active).classList.add("active");
        }
      },
      { rootMargin: "-90px 0px -60% 0px", threshold: 0 }
    );
    sections.forEach(function (section) { observer.observe(section); });
  }

  document.querySelectorAll("[data-year]").forEach(function (node) {
    node.textContent = String(new Date().getFullYear());
  });

  /* ---------- art direction / motion ---------- */
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)").matches;

  // Reading progress.
  const progress = document.createElement("div");
  progress.className = "scroll-progress";
  progress.setAttribute("aria-hidden", "true");
  const progressBar = document.createElement("span");
  progress.appendChild(progressBar);
  document.body.appendChild(progress);

  let progressFrame = false;
  function paintProgress() {
    const root = document.documentElement;
    const max = root.scrollHeight - window.innerHeight;
    const ratio = max > 0 ? Math.min(1, Math.max(0, window.scrollY / max)) : 0;
    progressBar.style.transform = "scaleX(" + ratio + ")";
    progressFrame = false;
  }
  window.addEventListener("scroll", function () {
    if (!progressFrame) {
      progressFrame = true;
      window.requestAnimationFrame(paintProgress);
    }
  }, { passive: true });
  paintProgress();

  // Trailing cursor ring (fine pointers only, never on touch or reduced motion).
  if (finePointer && !reduceMotion) {
    document.documentElement.classList.add("has-cursor");
    const dot = document.createElement("div");
    dot.className = "cursor-dot";
    dot.setAttribute("aria-hidden", "true");
    const ring = document.createElement("div");
    ring.className = "cursor-ring";
    ring.setAttribute("aria-hidden", "true");
    document.body.appendChild(dot);
    document.body.appendChild(ring);

    let mouseX = window.innerWidth / 2;
    let mouseY = window.innerHeight / 2;
    let ringX = mouseX;
    let ringY = mouseY;
    let visible = false;
    let pressed = false;

    window.addEventListener("pointermove", function (event) {
      mouseX = event.clientX;
      mouseY = event.clientY;
      if (!visible) {
        visible = true;
        dot.style.opacity = "1";
        ring.style.opacity = "1";
      }
      dot.style.transform = "translate3d(" + mouseX + "px," + mouseY + "px,0)";
      const interactive = event.target.closest("a, button, .btn, [data-cursor]");
      ring.classList.toggle("active", Boolean(interactive));
    }, { passive: true });
    window.addEventListener("pointerdown", function () { pressed = true; });
    window.addEventListener("pointerup", function () { pressed = false; });
    document.addEventListener("pointerleave", function () {
      visible = false;
      dot.style.opacity = "0";
      ring.style.opacity = "0";
    });

    (function follow() {
      ringX += (mouseX - ringX) * 0.16;
      ringY += (mouseY - ringY) * 0.16;
      ring.style.transform =
        "translate3d(" + ringX + "px," + ringY + "px,0)" + (pressed ? " scale(0.82)" : "");
      window.requestAnimationFrame(follow);
    })();
  }

  // Pointer spotlight on cards and the hero.
  document.addEventListener("pointermove", function (event) {
    const surface = event.target.closest(".card, .panel, .kpi, .report-score, .report-table-card, .hero");
    if (!surface) return;
    const rect = surface.getBoundingClientRect();
    surface.style.setProperty("--mx", (event.clientX - rect.left) + "px");
    surface.style.setProperty("--my", (event.clientY - rect.top) + "px");
  }, { passive: true });

  // Subtle 3D tilt on the hero terminal.
  const terminal = document.querySelector(".terminal[data-tilt]");
  if (terminal && finePointer && !reduceMotion) {
    const stage = terminal.closest(".hero-visual") || terminal;
    stage.addEventListener("pointermove", function (event) {
      const rect = terminal.getBoundingClientRect();
      const px = (event.clientX - rect.left) / rect.width - 0.5;
      const py = (event.clientY - rect.top) / rect.height - 0.5;
      terminal.style.setProperty("--ry", (px * 7).toFixed(2) + "deg");
      terminal.style.setProperty("--rx", (-py * 7).toFixed(2) + "deg");
    }, { passive: true });
    stage.addEventListener("pointerleave", function () {
      terminal.style.setProperty("--rx", "0deg");
      terminal.style.setProperty("--ry", "0deg");
    });
  }

  // Count-up numbers, once, when they enter the viewport.
  const counters = Array.from(document.querySelectorAll("[data-count]"));
  function runCounter(node) {
    const raw = node.getAttribute("data-count") || "";
    const target = parseFloat(raw);
    if (!Number.isFinite(target)) return;
    const decimals = raw.includes(".") ? raw.split(".")[1].length : 0;
    const duration = 1500;
    const start = performance.now();
    function tick(now) {
      const t = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - t, 3);
      node.textContent = (target * eased).toFixed(decimals);
      if (t < 1) window.requestAnimationFrame(tick);
      else node.textContent = target.toFixed(decimals);
    }
    window.requestAnimationFrame(tick);
  }
  if (!reduceMotion && "IntersectionObserver" in window) {
    const counterObserver = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        counterObserver.unobserve(entry.target);
        runCounter(entry.target);
      });
    }, { threshold: 0.6 });
    counters.forEach(function (node) { counterObserver.observe(node); });
  }
})();
