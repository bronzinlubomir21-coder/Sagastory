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

  // « Ma voix » : chaque phrase est enregistrée en direct au micro puis envoyée et vérifiée.
  function voiceRecorder(box) {
    var stream = null, rec = null, current = null, timer = null;
    var csrf = (document.querySelector("input[name=csrf]") || {}).value || "";
    var counter = box.querySelector("[data-count]");
    var finish = document.querySelector("[data-voice-finish]");
    var L = function (k) { return box.getAttribute("data-label-" + k) || ""; };
    function refresh() {
      var items = box.querySelectorAll("[data-take]");
      var done = box.querySelectorAll("[data-take][data-done='1']").length;
      if (counter) { counter.textContent = done + " / " + items.length; }
      if (finish) { finish.disabled = done < items.length; }
    }
    function setState(item, text, bad) {
      var st = item.querySelector("[data-state]");
      st.textContent = text;
      st.className = "take-state" + (bad ? " is-bad" : "");
    }
    function send(item, blob) {
      var form = new FormData();
      var ext = (blob.type.indexOf("mp4") >= 0 || blob.type.indexOf("aac") >= 0) ? "m4a" : "webm";
      form.append("audio", blob, "prise." + ext);
      setState(item, L("sending"));
      fetch(box.getAttribute("data-url") + item.getAttribute("data-take"), {
        method: "POST", body: form, credentials: "same-origin", headers: { "X-CSRF-Token": csrf }
      }).then(function (r) { return r.json(); }).then(function (res) {
        if (res.ok) {
          item.setAttribute("data-done", "1");
          setState(item, "✓ " + res.seconds + " s");
          item.querySelector("[data-rec]").textContent = L("again");
        } else {
          setState(item, res.error || L("error"), true);
        }
        refresh();
      }).catch(function () { setState(item, L("error"), true); });
    }
    function stop() {
      if (timer) { clearTimeout(timer); timer = null; }
      if (rec && rec.state !== "inactive") { rec.stop(); }
    }
    function start(item) {
      var go = function () {
        var mine = [], r;
        current = item;
        try { r = new MediaRecorder(stream); } catch (e) { setState(item, L("mic"), true); return; }
        rec = r;
        r.ondataavailable = function (e) { if (e.data && e.data.size) { mine.push(e.data); } };
        r.onstop = function () {
          var btn = item.querySelector("[data-rec]");
          btn.classList.remove("is-recording");
          btn.textContent = item.getAttribute("data-done") === "1" ? L("again") : L("start");
          send(item, new Blob(mine, { type: r.mimeType || "audio/mp4" }));
        };
        rec.start();
        var btn = item.querySelector("[data-rec]");
        btn.classList.add("is-recording");
        btn.textContent = L("stop");
        setState(item, L("listening"));
        timer = setTimeout(stop, 25000);
      };
      if (stream) { go(); return; }
      if (!navigator.mediaDevices || !window.MediaRecorder) { setState(item, L("mic"), true); return; }
      navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
        .then(function (s) { stream = s; go(); })
        .catch(function () { setState(item, L("mic"), true); });
    }
    Array.prototype.forEach.call(box.querySelectorAll("[data-take]"), function (item) {
      item.querySelector("[data-rec]").addEventListener("click", function () {
        if (rec && rec.state === "recording") {
          if (current === item) { stop(); }  // une seule phrase à la fois
          return;
        }
        start(item);
      });
    });
    refresh();
  }

  document.addEventListener("DOMContentLoaded", function () {
    reveal();
    Array.prototype.forEach.call(document.querySelectorAll("[data-voice-rec]"), voiceRecorder);
    Array.prototype.forEach.call(document.querySelectorAll("[data-poll]"), poll);
    Array.prototype.forEach.call(document.querySelectorAll("[data-share-video]"), shareButton);
    Array.prototype.forEach.call(document.querySelectorAll("form[data-confirm]"), confirmForm);
    Array.prototype.forEach.call(document.querySelectorAll("[data-voice-defaults]"), voicePreview);
    Array.prototype.forEach.call(document.querySelectorAll("form[method=post]"), onceSubmit);
  });
})();
