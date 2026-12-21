"""A one-page web interface for the job API, served at / by modal_app.api.

The page holds no secret: it asks for the API token, keeps it in this browser tab only
(sessionStorage) and sends it as a bearer token to the same origin's /jobs endpoints.
Results are put on the page as text, never as HTML.
"""

CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>kenly-qgen</title>
<style>
  :root { color-scheme: dark light; --bg:#0b0d12; --card:#121620; --line:#262c3a; --fg:#e7e9ee; --mut:#98a0b3; --acc:#5b5bf0; --bad:#ef6a6a; --ok:#2fbf8a; }
  @media (prefers-color-scheme: light) { :root { --bg:#f6f7fb; --card:#fff; --line:#dfe3ec; --fg:#141821; --mut:#5b6476; } }
  * { box-sizing: border-box }
  body { margin:0; font:15px/1.5 system-ui, sans-serif; background:var(--bg); color:var(--fg) }
  main { max-width: 920px; margin: 0 auto; padding: 32px 16px 64px }
  h1 { font-size: 22px; margin: 0 0 4px } h2 { font-size: 17px; margin: 0 0 12px }
  p.mut, .mut { color: var(--mut) }
  section { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 20px; margin-top: 16px }
  label { display:block; font-size: 13px; color: var(--mut); margin: 10px 0 4px }
  input, select, textarea { width:100%; padding: 9px 10px; border-radius: 8px; border:1px solid var(--line); background: transparent; color: var(--fg); font: inherit }
  textarea { font: 13px/1.45 ui-monospace, monospace; min-height: 120px }
  .row { display:grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)) }
  button { margin-top: 14px; padding: 9px 16px; border-radius: 8px; border: 1px solid var(--line); background: transparent; color: var(--fg); font: inherit; cursor: pointer }
  button.primary { background: var(--acc); border-color: var(--acc); color: #fff }
  button:disabled { opacity: .5; cursor: default }
  .err { color: var(--bad) } .ok { color: var(--ok) }
  pre { white-space: pre-wrap; font: 13px/1.45 ui-monospace, monospace; margin: 0 }
  .bar { display:flex; gap: 8px; flex-wrap: wrap; align-items: center }
</style>
</head>
<body>
<main>
  <h1>kenly-qgen</h1>
  <p class="mut">Draft Kenly quiz questions from a docs site. Drafts are verified automatically, then need your review before upload.</p>

  <section>
    <h2>API token</h2>
    <label for="token">KENLY_QGEN_API_TOKEN (kept in this tab only)</label>
    <input id="token" type="password" autocomplete="off" spellcheck="false">
  </section>

  <section>
    <h2>New job</h2>
    <form id="f">
      <label for="url">Docs URL</label>
      <input id="url" type="url" required placeholder="https://docs.evnx.dev">
      <div class="row">
        <div><label for="kind">Kind</label>
          <select id="kind"><option value="tool">Tool quiz</option><option value="domain">Domain quiz (no product names)</option></select></div>
        <div><label for="subject">Subject</label><input id="subject" maxlength="120" placeholder="the evnx CLI"></div>
        <div><label for="prefix">Id prefix</label><input id="prefix" pattern="[a-z0-9-]{1,24}" value="gen"></div>
      </div>
      <div class="row">
        <div><label for="b">Beginner</label><input id="b" type="number" min="0" max="60" value="15"></div>
        <div><label for="e">Expert</label><input id="e" type="number" min="0" max="60" value="24"></div>
        <div><label for="m">Master</label><input id="m" type="number" min="0" max="60" value="30"></div>
        <div><label for="pages">Max pages</label><input id="pages" type="number" min="1" max="500" value="500"></div>
      </div>
      <label for="products">Product names a domain question must not need (comma-separated)</label>
      <input id="products" placeholder="evnx, dotenvx">
      <label for="existing">Existing questions to avoid repeating (Kenly Markdown, optional)</label>
      <textarea id="existing" maxlength="500000"></textarea>
      <label style="display:flex; gap:.5rem; align-items:center; font-weight:normal"><input id="fresh" type="checkbox" style="width:auto"> Fetch a fresh copy of the site (ignore the copy saved in the last 24 h)</label>
      <button class="primary" id="go" type="submit">Start job</button>
      <p id="formmsg" class="mut"></p>
    </form>
  </section>

  <section>
    <h2>Job</h2>
    <div class="bar">
      <input id="jobid" placeholder="fc-… (filled in when you start a job)" style="flex:1; min-width: 220px">
      <button id="check" type="button" style="margin-top:0">Check</button>
    </div>
    <p id="status" class="mut">No job yet.</p>
    <pre id="report"></pre>
    <div id="out" hidden>
      <label for="md">Draft questions (review before upload)</label>
      <textarea id="md" readonly style="min-height: 360px"></textarea>
      <div class="bar">
        <button id="dl-md" type="button">Download .md</button>
        <button id="dl-rej" type="button">Download rejected.json</button>
        <button id="copy" type="button">Copy</button>
      </div>
    </div>
  </section>
</main>
<script>
(() => {
  const $ = (id) => document.getElementById(id);
  const store = { get: (k) => { try { return sessionStorage.getItem(k) || "" } catch { return "" } },
                  set: (k, v) => { try { sessionStorage.setItem(k, v) } catch {} } };
  $("token").value = store.get("qgen-token");
  $("jobid").value = store.get("qgen-job");
  $("token").addEventListener("input", () => store.set("qgen-token", $("token").value.trim()));
  let timer = null, last = null;

  async function call(path, opts = {}) {
    const token = $("token").value.trim();
    if (!token) throw new Error("Enter the API token first.");
    const r = await fetch(path, { ...opts, headers: { "authorization": "Bearer " + token, "content-type": "application/json" } });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401) throw new Error("The API token was refused.");
    if (!r.ok) throw new Error((body && body.detail && JSON.stringify(body.detail)) || ("HTTP " + r.status));
    return body;
  }

  $("f").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    $("go").disabled = true; $("formmsg").className = "mut"; $("formmsg").textContent = "Starting…";
    try {
      const body = {
        url: $("url").value.trim(), kind: $("kind").value, subject: $("subject").value.trim(),
        prefix: $("prefix").value.trim() || "gen",
        counts: [$("b"), $("e"), $("m")].map((x) => Number(x.value || 0)),
        products: $("products").value.split(",").map((s) => s.trim()).filter(Boolean),
        existing_markdown: $("existing").value, max_pages: Number($("pages").value || 500),
        fresh: $("fresh").checked,
      };
      const { id } = await call("/jobs", { method: "POST", body: JSON.stringify(body) });
      $("jobid").value = id; store.set("qgen-job", id);
      $("formmsg").className = "ok"; $("formmsg").textContent = "Started " + id + ". The first run of the day can take a few minutes to warm up the model.";
      poll();
    } catch (e) { $("formmsg").className = "err"; $("formmsg").textContent = e.message; }
    finally { $("go").disabled = false; }
  });

  async function check() {
    const id = $("jobid").value.trim();
    if (!id) return;
    store.set("qgen-job", id);
    try {
      const j = await call("/jobs/" + encodeURIComponent(id));
      if (j.status === "running") {
        $("status").className = "mut";
        const p = j.progress;
        if (p && p.steps) {
          const mark = { done: "✓", active: "…", waiting: "·" };
          $("status").textContent = p.steps.map((s) => mark[s.state] + " " + s.label +
            (s.total ? " " + (s.done || 0) + "/" + s.total : "") + (s.note ? " (" + s.note + ")" : "")).join("\n") +
            "\n" + Math.round(p.elapsed_s) + " s so far";
          $("status").style.whiteSpace = "pre-line";
        } else { $("status").textContent = "Running… checked " + new Date().toLocaleTimeString(); }
        return false;
      }
      clearInterval(timer); timer = null;
      if (j.status === "failed") { $("status").className = "err"; $("status").textContent = "Failed: " + (j.error || "unknown error"); return true; }
      last = j;
      $("status").className = "ok"; $("status").textContent = "Done: " + j.report.passed + " of " + j.report.drafted + " drafts passed verification.";
      $("report").textContent = JSON.stringify(j.report, null, 2);
      $("md").value = j.markdown; $("out").hidden = false;
      return true;
    } catch (e) { $("status").className = "err"; $("status").textContent = e.message; clearInterval(timer); timer = null; return true; }
  }
  function poll() { clearInterval(timer); check(); timer = setInterval(check, 5000); }
  $("check").addEventListener("click", poll);

  function download(name, text, type) {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type })); a.download = name; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  const base = () => ($("prefix").value.trim() || "gen") + ".draft";
  $("dl-md").addEventListener("click", () => last && download(base() + ".md", last.markdown, "text/markdown"));
  $("dl-rej").addEventListener("click", () => last && download(base() + ".rejected.json", last.rejected, "application/json"));
  $("copy").addEventListener("click", () => navigator.clipboard && navigator.clipboard.writeText($("md").value));
})();
</script>
</body>
</html>
"""
