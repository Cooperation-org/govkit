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
  fields.addEventListener("change", function (e) {
    var input = e.target;
    var body = new URLSearchParams();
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
        document.getElementById("ag-text").innerHTML = d.text;
        var sha = document.getElementById("id_sha");
        if (sha) sha.value = d.sha;
        document.getElementById("ag-wire").hidden = !d.wire_ready;
        if (blank) {
          blank.hidden = !d.missing.length;
          blank.querySelector("span").textContent = d.missing.join(", ");
        }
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
