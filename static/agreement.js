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

  var fields = document.querySelector(".ag-fields");
  if (!fields) return;
  var csrf = fields.querySelector("[name=csrfmiddlewaretoken]").value;
  var error = document.getElementById("ag-error");
  var submit = document.getElementById("ag-submit");
  var blank = document.getElementById("ag-missing");
  var queue = Promise.resolve();
  var pending = 0;
  function blanks(id, list) {
    var el = document.getElementById(id);
    if (!el) return;
    el.hidden = !list.length;
    el.querySelector("span").textContent = list.join(", ");
  }
  fields.addEventListener("change", function (e) {
    var input = e.target;
    var group = input.closest("[data-of]");
    var body = new FormData();
    if (group) {
      body.set("of", group.dataset.of);
      if (group.dataset.id) body.set("id", group.dataset.id);
    }
    body.set(input.name, input.value);
    pending += 1;
    if (submit) submit.disabled = true;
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
        if ("reload" in input.dataset) { location.reload(); return; }
        var text = document.getElementById("ag-text");
        if (text) text.innerHTML = d.text;
        var sha = document.getElementById("id_sha");
        if (sha) sha.value = d.sha;
        blanks("ag-missing", d.missing);
        blanks("ag-request-missing", d.request_missing);
        var card = document.getElementById("ag-request-card");
        if (!card) return;
        card.innerHTML = d.request_html;
        document.getElementById("ag-request").hidden = !!d.request_missing.length;
      }).catch(function () {
        error.hidden = false;
        error.textContent = "Not saved: " + input.parentNode.firstChild.textContent.trim();
      });
    }).then(function () {
      pending -= 1;
      if (submit && !pending) {
        submit.disabled = !blank.hidden || !!fields.querySelector("[aria-invalid]");
      }
    });
  });
})();
