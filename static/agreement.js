(function () {
  var canvas = document.getElementById("pad");
  if (canvas && window.SignaturePad) {
    var drawn = document.getElementById("id_drawn");
    var pad = new SignaturePad(canvas, { penColor: "#1a2340", minWidth: 0.8, maxWidth: 2.4 });
    var resize = function () {
      var ratio = Math.max(window.devicePixelRatio || 1, 1);
      var data = pad.toData();
      canvas.width = canvas.offsetWidth * ratio;
      canvas.height = canvas.offsetHeight * ratio;
      canvas.getContext("2d").scale(ratio, ratio);
      pad.clear();
      if (data.length) pad.fromData(data);
    };
    window.addEventListener("resize", resize);
    resize();
    document.getElementById("clear").addEventListener("click", function () { pad.clear(); });
    canvas.closest("form").addEventListener("submit", function (e) {
      if (pad.isEmpty()) {
        e.preventDefault();
        canvas.parentNode.classList.add("ag-empty");
        return;
      }
      drawn.value = pad.toDataURL("image/png");
    });
    pad.addEventListener("beginStroke", function () { canvas.parentNode.classList.remove("ag-empty"); });
  }

  if (!document.querySelector(".ag-fields")) return;
  var csrf = document.querySelector("[name=csrfmiddlewaretoken]").value;
  var error = document.getElementById("ag-error");
  var queue = Promise.resolve();
  function openTarget() {
    var target = location.hash && document.getElementById(location.hash.slice(1));
    var fold = target && target.closest(".ag-edit");
    if (!fold) return;
    fold.open = true;
    target.scrollIntoView();
    var first = target.querySelector("input, textarea, select, a");
    if (first) first.focus();
  }
  window.addEventListener("hashchange", openTarget);
  window.addEventListener("load", openTarget);
  function blanks(id, list) {
    var el = document.getElementById(id);
    if (!el) return;
    el.hidden = !list.length;
    el.querySelector("span").textContent = list.join(", ");
  }
  document.addEventListener("change", function (e) {
    var input = e.target;
    var fields = input.closest(".ag-fields");
    if (!fields) return;
    var group = input.closest("[data-of]");
    var body = new FormData();
    if (group) {
      body.set("of", group.dataset.of);
      if (group.dataset.id) body.set("id", group.dataset.id);
    }
    body.set(input.name, input.value);
    queue = queue.then(function () {
      return fetch(fields.dataset.save, {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-CSRFToken": csrf },
        body: body
      }).then(function (r) { return r.json(); }).then(function (d) {
        input.toggleAttribute("aria-invalid", !!d.error);
        error.hidden = !d.error;
        error.textContent = d.error || "";
        if (d.error) return;
        if ("unfinished" in d) {
          var left = fields.querySelector(".ag-unfinished");
          left.hidden = !d.unfinished;
          left.textContent = d.unfinished;
          return;
        }
        if ("reload" in input.dataset) { location.reload(); return; }
        if (document.getElementById("ag-doc")) {
          document.getElementById("ag-doc").innerHTML = d.doc_html;
          document.getElementById("ag-signers").innerHTML = d.signers_html;
          return;
        }
        blanks("ag-request-missing", d.request_missing);
        document.getElementById("ag-request-card").innerHTML = d.request_html;
        document.getElementById("ag-request").hidden = !!d.request_missing.length;
      }).catch(function () {
        error.hidden = false;
        error.textContent = "Not saved: " + input.parentNode.firstChild.textContent.trim();
      });
    });
  });
})();
