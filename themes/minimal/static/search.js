(function () {
  var norm = function (s) { return s.toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, ""); };
  var esc = function (s) { return s.replace(/[&<>"]/g, function (c) { return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]; }); };
  var base = document.documentElement.dataset.base || "";
  var input = document.getElementById("q"), box = document.getElementById("results"), data = null;
  function load() {
    if (data) return Promise.resolve(data);
    return fetch(base + "/search.json").then(function (r) { return r.json(); }).then(function (d) {
      data = d.map(function (x) { x._t = norm(x.t + " " + x.s + " " + x.c); return x; });
      return data;
    });
  }
  function run() {
    var q = norm(input.value.trim());
    if (q.length < 2) { box.innerHTML = ""; return; }
    var terms = q.split(/\s+/);
    load().then(function (d) {
      var res = d.filter(function (x) { return terms.every(function (t) { return x._t.indexOf(t) > -1; }); }).slice(0, 60);
      box.innerHTML = res.length ? res.map(function (x) {
        return '<div class="result"><a class="cat" href="#">' + esc(x.c) + '</a><h3><a href="' + base + x.u + '">' + esc(x.t) + '</a></h3><p class="muted">' + esc(x.s) + '</p><time>' + esc(x.d) + '</time></div>';
      }).join("") : '<p class="muted">Sin resultados.</p>';
    });
  }
  input.addEventListener("input", run);
  var p = new URLSearchParams(location.search).get("q");
  if (p) { input.value = p; run(); }
})();
