/* SagaStory : petits comportements de page. Aucun traceur, aucun service extérieur. */
(function () {
  "use strict";

  // Suivi de la fabrication d'un épisode : la page se recharge quand la vidéo est prête.
  function poll(box) {
    var url = box.getAttribute("data-poll");
    var bar = box.querySelector("[data-progress]");
    var label = box.querySelector("[data-label]");
    var delay = 3000;
    function tick() {
      fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) { if (!r.ok) { throw new Error(r.status); } return r.json(); })
        .then(function (data) {
          if (bar && typeof data.progress === "number") { bar.value = data.progress; bar.textContent = data.progress + " %"; }
          if (label && data.label) { label.textContent = data.label; }
          if (["queued", "writing", "images", "voice", "rendering"].indexOf(data.status) === -1) {
            window.location.reload();
            return;
          }
          delay = 3000;
          setTimeout(tick, delay);
        })
        .catch(function () { delay = Math.min(delay * 2, 30000); setTimeout(tick, delay); });
    }
    setTimeout(tick, delay);
  }

  // « Enregistrer la vidéo » : feuille de partage de l'iPhone (Enregistrer la vidéo -> Photos).
  function shareButton(btn) {
    if (!navigator.share || !navigator.canShare || typeof File === "undefined") { return; }
    try {
      if (!navigator.canShare({ files: [new File([""], "test.mp4", { type: "video/mp4" })] })) { return; }
    } catch (e) { return; }
    var file = null;
    var url = btn.getAttribute("data-share-video");
    var name = btn.getAttribute("data-name") || "sagastory.mp4";
    var ready = btn.getAttribute("data-label-ready") || btn.textContent;
    var loading = btn.getAttribute("data-label-loading") || ready;
    btn.hidden = false;
    // Le fichier est préparé à l'avance : Safari n'autorise le partage que juste après le toucher.
    btn.disabled = true;
    btn.textContent = loading;
    fetch(url, { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) { throw new Error(r.status); } return r.blob(); })
      .then(function (blob) {
        file = new File([blob], name, { type: "video/mp4" });
        btn.disabled = false;
        btn.textContent = ready;
      })
      .catch(function () { btn.hidden = true; });
    btn.addEventListener("click", function () {
      if (!file) { return; }
      navigator.share({ files: [file] }).catch(function () { /* partage annulé */ });
    });
  }

  // Choix de la voix : bouton pour écouter un court extrait de la voix choisie.
  function voicePreview(box) {
    var btn = box.querySelector("[data-voice-play]");
    var select = box.querySelector("select[name=voice]");
    if (!btn || !select || typeof Audio === "undefined") { return; }
    var form = box.closest("form");
    var defaults = {};
    try { defaults = JSON.parse(box.getAttribute("data-voice-defaults") || "{}"); } catch (e) { defaults = {}; }
    var audio = null;
    function label(name) { btn.textContent = btn.getAttribute("data-label-" + name); }
    function field(name) { var el = form && form.querySelector("[name=" + name + "]"); return el ? el.value : ""; }
    function stop() { if (audio) { audio.pause(); audio = null; } label("play"); }
    btn.hidden = false;
    select.addEventListener("change", stop);
    btn.addEventListener("click", function () {
      if (audio) { stop(); return; }
      var voice = select.value || defaults[field("genre")] || "onyx";
      var lang = field("language") || "fr";
      audio = new Audio("/app/voix/" + encodeURIComponent(voice) + "/" + encodeURIComponent(lang) + ".mp3");
      label("loading");
      audio.addEventListener("playing", function () { label("stop"); });
      audio.addEventListener("ended", stop);
      audio.addEventListener("error", function () { audio = null; label("error"); setTimeout(function () { if (!audio) { label("play"); } }, 3000); });
      audio.play().catch(function () { /* l'erreur est affichée par l'évènement « error » */ });
    });
  }

  // Formulaires sensibles : demande de confirmation.
  function confirmForm(form) {
    form.addEventListener("submit", function (ev) {
      if (!window.confirm(form.getAttribute("data-confirm"))) { ev.preventDefault(); }
    });
  }

  // Évite le double envoi (double toucher sur mobile).
  function onceSubmit(form) {
    form.addEventListener("submit", function (ev) {
      if (ev.defaultPrevented) { return; }
      if (form.getAttribute("data-sent")) { ev.preventDefault(); return; }
      form.setAttribute("data-sent", "1");
      setTimeout(function () { form.removeAttribute("data-sent"); }, 8000);
    });
  }

  // Apparition douce des blocs au défilement (rien si l'appareil demande moins d'animations).
  function reveal() {
    var items = document.querySelectorAll(".reveal");
    if (!items.length || !("IntersectionObserver" in window)) { return; }
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) { return; }
    document.documentElement.classList.add("js");
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        if (e.isIntersecting) { e.target.classList.add("is-in"); io.unobserve(e.target); }
      });
    }, { rootMargin: "0px 0px -8% 0px", threshold: 0.08 });
    Array.prototype.forEach.call(items, function (el) { io.observe(el); });
  }

  document.addEventListener("DOMContentLoaded", function () {
    reveal();
    Array.prototype.forEach.call(document.querySelectorAll("[data-poll]"), poll);
    Array.prototype.forEach.call(document.querySelectorAll("[data-share-video]"), shareButton);
    Array.prototype.forEach.call(document.querySelectorAll("form[data-confirm]"), confirmForm);
    Array.prototype.forEach.call(document.querySelectorAll("[data-voice-defaults]"), voicePreview);
    Array.prototype.forEach.call(document.querySelectorAll("form[method=post]"), onceSubmit);
  });
})();
