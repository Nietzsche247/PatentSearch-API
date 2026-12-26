/* The maintenance fee report page (release AU; lapse_accounts/renewal_page.py). Sends the pasted numbers with the visitor's
   key to POST /api/v1/renewal/ and draws one card per patent from the answer, placing the sentences the answer carries
   (rows[].display, windows[].dates_text, record_text, amount_text, peers.text) as given; card() makes the markup of
   _renewal_card.html. The CSV and JSON downloads are made here from that one answer (its export table), never by a second
   request. The key stays in this page while it is open and goes to this site's /api/v1/ only. */
(function () {
  "use strict";
  var form = document.getElementById("rn-form");
  var keyIn = document.getElementById("rn-key");
  var listIn = document.getElementById("rn-list");
  var go = document.getElementById("rn-go");
  var statusEl = document.getElementById("rn-status");
  var alertEl = document.getElementById("rn-alert");
  var result = document.getElementById("rn-result");
  var heading = document.getElementById("rn-result-h");
  var summaryEl = document.getElementById("rn-summary");
  var cards = document.getElementById("rn-cards");
  var controls = document.getElementById("rn-controls");
  var current = null;

  function el(tag, attrs, text) {
    var e = document.createElement(tag);
    if (attrs) { for (var k in attrs) { if (Object.prototype.hasOwnProperty.call(attrs, k)) { e.setAttribute(k, attrs[k]); } } }
    if (text !== undefined && text !== null) { e.textContent = text; }
    return e;
  }
  function fact(dl, name, value, user) {
    if (!value) { return; }
    dl.appendChild(el("dt", null, name));
    var dd = el("dd");
    if (user) { dd.appendChild(el("span", { "data-user-content": "true" }, value)); } else { dd.textContent = value; }
    dl.appendChild(dd);
  }
  function card(r) {
    var a = el("article", { "class": "rn-card", id: "rn-" + r.patent_id });
    var h = el("h3", { "class": "rn-head" });
    h.appendChild(el("a", { href: r.permalink }, "US " + r.patent_id));
    h.appendChild(document.createTextNode(" "));
    h.appendChild(el("span", { "class": "rn-kind" }, r.kind_text));
    a.appendChild(h);
    if (r.title) {
      var t = el("p", { "class": "rn-title" });
      t.appendChild(el("span", { "data-user-content": "true" }, r.title));
      a.appendChild(t);
    }
    var d = r.display || {};
    var dl = el("dl", { "class": "rn-facts" });
    fact(dl, "Status", d.status);
    fact(dl, "Fee dates count from", d.fee_dates_from);
    fact(dl, "Owner at grant", r.owner_at_grant, true);
    fact(dl, "Entity size", d.entity);
    fact(dl, "Next fee", d.next_fee);
    fact(dl, "Lapse", d.lapse);
    a.appendChild(dl);
    if (r.note) { a.appendChild(el("p", { "class": "rn-note" }, r.note)); }
    if (r.windows && r.windows.length) {
      var wrap = el("div", { "class": "pr-scroll", tabindex: "0", role: "region", "aria-label": "Maintenance fees of US " + r.patent_id });
      var table = el("table", { "class": "rn-win" });
      var head = el("thead"), hr = el("tr");
      ["Fee", "Window", "Fee record", "Amount"].forEach(function (n) { hr.appendChild(el("th", { scope: "col" }, n)); });
      head.appendChild(hr);
      table.appendChild(head);
      var body = el("tbody");
      r.windows.forEach(function (w) {
        var tr = el("tr", { "class": "rec-" + w.record });
        tr.appendChild(el("th", { scope: "row" }, w.name));
        tr.appendChild(el("td", null, w.dates_text));
        var rec = el("td", null, w.record_text);
        if (w.peers) { rec.appendChild(el("span", { "class": "rn-peer" }, w.peers.text)); }
        tr.appendChild(rec);
        tr.appendChild(el("td", null, w.amount_text));
        body.appendChild(tr);
      });
      table.appendChild(body);
      wrap.appendChild(table);
      a.appendChild(wrap);
    }
    var links = el("p", { "class": "rn-links" });
    links.appendChild(el("a", { href: r.links.uspto_patent_center, rel: "nofollow" }, "US " + r.patent_id + " at USPTO Patent Center"));
    a.appendChild(links);
    return a;
  }
  function draw(body) {
    current = body;
    summaryEl.textContent = body.summary || "";
    while (cards.firstChild) { cards.removeChild(cards.firstChild); }
    (body.rows || []).forEach(function (r) { cards.appendChild(card(r)); });
    result.hidden = false;
    controls.hidden = false;
  }
  function csvField(v) {
    var s = v === null || v === undefined ? "" : String(v);
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }
  function save(name, type, text) {
    var blob = new Blob([text], { type: type });
    var url = URL.createObjectURL(blob);
    var link = el("a", { href: url, download: name });
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }
  document.getElementById("rn-csv").addEventListener("click", function () {
    if (!current || !current.export) { return; }
    var lines = [current.export.columns.map(csvField).join(",")];
    current.export.rows.forEach(function (row) { lines.push(row.map(csvField).join(",")); });
    save("patentref-renewal-" + current.data_version + ".csv", "text/csv;charset=utf-8", lines.join("\r\n") + "\r\n");
  });
  document.getElementById("rn-json").addEventListener("click", function () {
    if (!current) { return; }
    save("patentref-renewal-" + current.data_version + ".json", "application/json", JSON.stringify(current, null, 1));
  });
  document.getElementById("rn-print").addEventListener("click", function () { window.print(); });

  var example = document.getElementById("rn-example");
  if (example) {
    try { current = JSON.parse(example.textContent); controls.hidden = false; } catch (e) { current = null; }
  }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    alertEl.textContent = "";
    var key = keyIn.value.trim();
    var list = listIn.value.trim();
    if (!key) { alertEl.textContent = "Enter your API key. No key yet? The sign-up page gives one with no charge."; keyIn.focus(); return; }
    if (!list) { alertEl.textContent = "Paste at least one US patent number."; listIn.focus(); return; }
    go.disabled = true;
    statusEl.textContent = "Building the report.";
    fetch("/api/v1/renewal/", {
      method: "POST",
      headers: { "X-Api-Key": key, "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ patents: list, output: "json" }),
      credentials: "omit"
    }).then(function (resp) {
      if (resp.ok) { return resp.json().then(function (body) { return { ok: true, body: body, left: resp.headers.get("X-Renewal-Reports-Left-Today") }; }); }
      var reason = resp.headers.get("X-Status-Reason");
      if (!reason) {
        if (resp.status === 403) { reason = "The key was not accepted. Check it on the sign-up page."; }
        else if (resp.status === 429) { reason = "Too many requests for now. Wait a minute and send the report again."; }
        else { reason = "The report could not be built (HTTP " + resp.status + "). Try again in a few minutes."; }
      }
      return { ok: false, reason: reason };
    }).then(function (got) {
      go.disabled = false;
      if (!got.ok) { statusEl.textContent = ""; alertEl.textContent = got.reason; return; }
      draw(got.body);
      statusEl.textContent = "Report built." + (got.left !== null && got.left !== undefined ? " Reports left today for your account: " + got.left + "." : "");
      heading.focus();
    }, function () {
      go.disabled = false;
      statusEl.textContent = "";
      alertEl.textContent = "The report could not be reached. Check the connection and try again.";
    });
  });
})();
