/* CivicVoice front-end behaviour (no external libraries) */
(function () {
  "use strict";
  var root = document.documentElement;

  // ---- theme toggle -------------------------------------------------------
  try {
    var saved = localStorage.getItem("cv-theme");
    if (saved) root.setAttribute("data-theme", saved);
  } catch (e) {}
  var themeBtn = document.getElementById("themeBtn");
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      root.setAttribute("data-theme", next);
      try { localStorage.setItem("cv-theme", next); } catch (e) {}
    });
  }

  // ---- mobile menu --------------------------------------------------------
  var menuBtn = document.getElementById("menuBtn");
  if (menuBtn) menuBtn.addEventListener("click", function () {
    document.getElementById("nav").classList.toggle("open");
  });

  // ---- dismissible flash messages ----------------------------------------
  document.querySelectorAll(".alert .x").forEach(function (b) {
    b.addEventListener("click", function () { b.parentElement.remove(); });
  });

  // ---- confirm dialogs ----------------------------------------------------
  document.querySelectorAll("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (!confirm(f.getAttribute("data-confirm"))) e.preventDefault();
    });
  });

  // ---- prevent double submit ---------------------------------------------
  document.querySelectorAll("form").forEach(function (f) {
    f.addEventListener("submit", function () {
      if (f.hasAttribute("data-confirm")) return;
      setTimeout(function () {
        f.querySelectorAll("button[type=submit]").forEach(function (b) { b.disabled = true; });
      }, 0);
    });
  });

  // ---- select-all checkbox for bulk actions ------------------------------
  var all = document.getElementById("selectAll");
  if (all) all.addEventListener("change", function () {
    document.querySelectorAll("input[name=ids]").forEach(function (c) { c.checked = all.checked; });
  });

  // ---- character counters -------------------------------------------------
  document.querySelectorAll("[data-counter]").forEach(function (el) {
    var out = document.getElementById(el.getAttribute("data-counter"));
    var max = el.getAttribute("maxlength");
    function upd() { if (out) out.textContent = el.value.length + (max ? " / " + max : ""); }
    el.addEventListener("input", upd); upd();
  });

  // ---- photo preview ------------------------------------------------------
  var photos = document.getElementById("photos");
  var preview = document.getElementById("photoPreview");
  if (photos && preview) photos.addEventListener("change", function () {
    preview.innerHTML = "";
    Array.prototype.slice.call(photos.files, 0, 5).forEach(function (file) {
      if (!file.type.match(/^image\//)) return;
      var img = document.createElement("img");
      img.src = URL.createObjectURL(file);
      preview.appendChild(img);
    });
  });

  // ---- geolocation button -------------------------------------------------
  var geoBtn = document.getElementById("geoBtn");
  if (geoBtn) geoBtn.addEventListener("click", function () {
    var status = document.getElementById("geoStatus");
    if (!navigator.geolocation) { status.textContent = "Location is not supported by this browser."; return; }
    status.textContent = "Finding your location...";
    navigator.geolocation.getCurrentPosition(function (pos) {
      document.getElementById("latitude").value = pos.coords.latitude.toFixed(6);
      document.getElementById("longitude").value = pos.coords.longitude.toFixed(6);
      status.textContent = "Location captured (accuracy about " + Math.round(pos.coords.accuracy) + " m).";
    }, function () { status.textContent = "Could not get your location. You can still describe it in words."; },
    { enableHighAccuracy: true, timeout: 10000 });
  });

  // ---- duplicate report suggestions --------------------------------------
  var simBox = document.getElementById("similarBox");
  if (simBox) {
    var county = document.getElementById("county_id"), cat = document.getElementById("category_id"),
        village = document.getElementById("village"), timer = null;
    function esc(s) { var d = document.createElement("div"); d.textContent = s == null ? "" : s; return d.innerHTML; }
    function check() {
      if (!county.value || !cat.value) { simBox.hidden = true; return; }
      var url = simBox.getAttribute("data-url") + "?county=" + encodeURIComponent(county.value) +
        "&category=" + encodeURIComponent(cat.value) + "&village=" + encodeURIComponent(village.value);
      fetch(url).then(function (r) { return r.json(); }).then(function (rows) {
        if (!rows.length) { simBox.hidden = true; return; }
        simBox.hidden = false;
        simBox.innerHTML = "<strong>Is it one of these already reported?</strong> Upvoting an existing report helps get it fixed faster.<ul>" +
          rows.map(function (r) {
            return "<li><a href='" + esc(r.url) + "' target='_blank'>" + esc(r.title) + "</a> <span class='muted small'>" +
              esc(r.village || "") + " &middot; " + esc(r.status) + " &middot; " + r.upvotes + " upvotes</span></li>";
          }).join("") + "</ul>";
      }).catch(function () {});
    }
    [county, cat].forEach(function (el) { el.addEventListener("change", check); });
    village.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(check, 500); });
    check();
  }

  // ---- upvote without reloading ------------------------------------------
  document.querySelectorAll("form.upvote-form").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      e.preventDefault();
      fetch(f.action, { method: "POST", body: new FormData(f), headers: { "X-Requested-With": "fetch" } })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          var n = f.querySelector(".n"); if (n) n.textContent = d.upvotes;
          f.querySelector("button").classList.toggle("secondary");
          f.querySelector("button").disabled = false;
        }).catch(function () { f.submit(); });
    });
  });

  // ---- tiny line chart (canvas) ------------------------------------------
  var cv = document.getElementById("trendChart");
  if (cv && cv.getContext) {
    fetch(cv.getAttribute("data-url") + "?days=" + (cv.getAttribute("data-days") || 30))
      .then(function (r) { return r.json(); }).then(function (d) {
        var ctx = cv.getContext("2d"), dpr = window.devicePixelRatio || 1;
        var w = cv.clientWidth, h = cv.clientHeight;
        cv.width = w * dpr; cv.height = h * dpr; ctx.scale(dpr, dpr);
        var style = getComputedStyle(root);
        var text = style.getPropertyValue("--muted").trim(), grid = style.getPropertyValue("--border").trim();
        var max = Math.max(1, Math.max.apply(null, d.created.concat(d.resolved)));
        var pad = { l: 30, r: 10, t: 10, b: 22 }, pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        ctx.font = "11px system-ui"; ctx.fillStyle = text; ctx.strokeStyle = grid;
        for (var i = 0; i <= 4; i++) {
          var y = pad.t + ph - (ph * i / 4);
          ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
          ctx.fillText(Math.round(max * i / 4), 2, y + 4);
        }
        function line(arr, color) {
          ctx.beginPath(); ctx.strokeStyle = color; ctx.lineWidth = 2;
          arr.forEach(function (v, i) {
            var x = pad.l + pw * i / Math.max(1, arr.length - 1), y = pad.t + ph - ph * v / max;
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
          });
          ctx.stroke();
        }
        line(d.created, "#f59e0b"); line(d.resolved, "#16a34a");
        ctx.fillStyle = text;
        [0, Math.floor(d.labels.length / 2), d.labels.length - 1].forEach(function (i) {
          ctx.fillText(d.labels[i], pad.l + pw * i / Math.max(1, d.labels.length - 1) - 12, h - 6);
        });
      });
  }
})();
