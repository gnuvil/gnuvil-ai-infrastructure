"""Adapt the pinned upstream client for chat-only use on a shared GPU."""
from pathlib import Path
import sys

web = Path(sys.argv[1])


def replace(file, old, new):
    path = web / file
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f"Unexpected Strata client in {file}: {old}")
    path.write_text(text.replace(old, new))


html = (web / "index.html").read_text()
theme = html.split("<script>", 1)[1].split("</script>", 1)[0]
(web / "theme.js").write_text(theme)
replace("index.html", f"<script>{theme}</script>",
        '<meta name="csrf" content="__PORTAL_CSRF__"><script src="web/theme.js"></script>')
replace("tokens.css", "../fonts/outfit-latin-wght", "fonts/outfit-latin-wght")
replace("tokens.css", "../fonts/outfit-latin-ext-wght", "fonts/outfit-latin-ext-wght")
replace("app.js", 'if (apiKey) h.Authorization = "Bearer " + apiKey;',
        """if (json) h["X-CSRF-Token"] = document.querySelector('meta[name="csrf"]').content;""")
replace("app.js", 'let apiKey = store.get("apikey", "");', 'let apiKey = "";')
replace("app.js", '["chat", "images", "monitor", "experts", "about"].includes(name)', '["chat", "about"].includes(name)')
replace("app.js", 'if (tab === "about") loadConfig();', '')
replace("app.js", "loadDrawer(); loadShared(); loadMcp();", "loadDrawer();")
replace("app.js", 'StrataExperts.probe().then', 'Promise.resolve(false).then')
replace("app.js", "loadHealth().then(loadMcp);", """loadHealth();
  for (const id of ["tab-btn-monitor", "unload-btn"]) $(id).hidden = true;
  $("api-key").closest(".st-field").hidden = true;
  $("s-share").closest(".toggle-row").hidden = true;""")
replace("app.js", "  poll();", """  async function status() {
    try {
      const r = await fetch("health");
      if (!r.ok) throw new Error();
      const state = await r.json();
      setPill(state.busy ? "reading" : "idle", state.busy ? "Busy" : tr("pill.idle", "Idle"));
    } catch { setPill("error", tr("pill.unreachable", "Server not reachable")); }
    setTimeout(status, 15000);
  }
  status();""")
