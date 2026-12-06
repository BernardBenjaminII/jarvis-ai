/* JARVIS Bayt al-Hikma R1D: non-invasive navigation registration. */
(() => {
  "use strict";
  function mount() {
    if (document.getElementById("jarvis-bayt-al-hikma-launcher")) return;
    const anchor = document.querySelector('[data-view="knowledge"]');
    if (!anchor || !anchor.parentElement) return;
    const button = document.createElement("button");
    button.id = "jarvis-bayt-al-hikma-launcher";
    button.type = "button";
    button.className = typeof anchor.className === "string" ? anchor.className : "";
    button.classList.remove("active", "is-active", "selected");
    button.textContent = "Bayt al-Hikma";
    button.title = "Open JARVIS Bayt al-Hikma — Library";
    button.setAttribute("aria-label", "Bayt al-Hikma library");
    button.addEventListener("click", event => {
      event.preventDefault();
      event.stopPropagation();
      window.location.assign("/api/knowledge/bayt-al-hikma/");
    });
    anchor.insertAdjacentElement("afterend", button);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount, {once:true});
  else mount();
})();
