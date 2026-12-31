"""Other apps on the home network that may read a small part of this one's data.

An app sends the browser to /apps/connect. Pressing "Grant access" there sends it back to the app with a code that works
once, for five minutes, and the app's server trades it for its key at /api/apps/token. The app proves it's the one that
asked with a verifier whose hash came along in the first step (PKCE, S256), so a code seen in passing is useless. Only a
hash of the key is kept here. /apps lists the granted apps and revokes them.

A key opens only its scope's address (SCOPES), nothing else. The rest of smart-home has no login at all, so this keeps
apps to what they were given, but it isn't a wall around the site.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import html
import re
import secrets
import sqlite3
from urllib.parse import urlencode, urlsplit

from flask import Blueprint, Response, jsonify, redirect, request

SCOPES = {"filament": "Your 3D printer filament purchases: product name, date, store and quantity. "
                      "No prices, order numbers, or anything else you bought.",
          "filament_prices": "What you paid for your 3D printer filament: product name, date, store, quantity and price before tax. "
                             "No order numbers, or anything else you bought.",
          "projects": "The products in your Projects zone, except filament: name, picture, and the dates and quantities you bought. "
                      "No prices, stores, order numbers, or products in other zones."}
PROJECTS_ZONE = "Projects"
CODE_LIFE = 300  # seconds


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS apps (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            name         TEXT NOT NULL,
            address      TEXT NOT NULL,
            scope        TEXT NOT NULL,
            granted_at   TEXT NOT NULL,
            last_used_at TEXT,
            key_hash     TEXT UNIQUE,
            code_hash    TEXT,
            code_expires REAL,
            challenge    TEXT
        )
    """)


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---- What was bought -----------------------------------------------------------------

_MATERIAL = re.compile(r"\b(PLA|PETG|PCTG|TPU|ABS|ASA|PA\d*|PC|PVA|HIPS|Nylon)\b", re.I)
_ACCESSORY = re.compile(r"\b(dryer|dehydrator|storage box|holder|rack|cutter|sensor|welder|connector|winder|desiccant|ptfe|"
                        r"empty spools?|sample cards?)\b", re.I)


def is_filament(name: str) -> bool:
    """Whether a product name is a spool of filament, not something to go with it."""
    if re.match(r"refund\b", name, re.I) or not re.search(r"\bfilament", name, re.I) or not _MATERIAL.search(name):
        return False
    return not _ACCESSORY.search(name)


def _bought(conn: sqlite3.Connection, where: str, *args) -> list[dict]:
    """The receipt lines `where` picks, newest first, each with its count. An item refunded in full isn't there."""
    rows = conn.execute(f"""
        SELECT i.id, i.receipt_id, i.product_id, COALESCE(i.raw_text, i.description) AS name, i.quantity, i.unit, i.total_price,
               r.merchant, COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10)) AS date
        FROM receipt_items i JOIN receipts r ON r.id = i.receipt_id
        WHERE r.status = 'done' AND (({where}) OR COALESCE(i.raw_text, i.description) LIKE 'refund:%')
        ORDER BY date DESC, i.receipt_id DESC, i.position""", args).fetchall()
    key = lambda s: re.sub(r"[^0-9a-z]", "", s.lower())
    refund = lambda r: re.match(r"refund\b", r["name"], re.I)
    refunds = [(r["receipt_id"], key(re.sub(r"^refund[^:]*:", "", r["name"], flags=re.I)), -r["total_price"])
               for r in rows if re.match(r"refund:", r["name"], re.I)]
    out = []
    for r in rows:
        if refund(r):
            continue
        k = key(r["name"])
        if any(rid == r["receipt_id"] and len(f) >= 10 and (k.startswith(f) or f.startswith(k)) and paid >= r["total_price"] - .01
               for rid, f, paid in refunds):
            continue
        # A quantity is a count of the product only when its unit says so (or there is none), not e.g. "1 kg"
        n = r["quantity"] if r["unit"] in (None, "", "ea") else None
        out.append({"product_id": r["product_id"], "name": r["name"], "date": r["date"], "store": r["merchant"],
                    "quantity": int(n) if n and n >= 1 else 1, "price": r["total_price"]})
    return out


def filament(conn: sqlite3.Connection, prices: bool = False) -> list[dict]:
    """Filament purchases from every store, newest first. A price is for the whole line, not each."""
    return [{k: b[k] for k in ("name", "date", "store", "quantity") + (("price",) if prices else ())}
            for b in _bought(conn, "i.raw_text LIKE '%filament%' OR i.description LIKE '%filament%'") if is_filament(b["name"])]


def projects(conn: sqlite3.Connection) -> list[dict]:
    """The products in the Projects zone that aren't filament, by name, each with its purchases, newest first."""
    bought: dict[int, list[dict]] = {}
    for b in _bought(conn, "i.product_id IN (SELECT id FROM products WHERE zone = ?)", PROJECTS_ZONE):
        bought.setdefault(b["product_id"], []).append({"date": b["date"], "quantity": b["quantity"]})
    rows = conn.execute("""
        SELECT p.id, p.name, EXISTS (SELECT 1 FROM product_photos ph WHERE ph.product_id = p.id AND COALESCE(ph.kind, 'front') = 'front') AS photo
        FROM products p WHERE p.zone = ? ORDER BY p.name COLLATE NOCASE""", (PROJECTS_ZONE,)).fetchall()
    return [{"id": p["id"], "name": p["name"], "photo": f"/api/products/{p['id']}/photo" if p["photo"] else None, "purchases": bought[p["id"]]}
            for p in rows if p["id"] in bought and not is_filament(p["name"])]


# ---- Pages and addresses --------------------------------------------------------------

def _return_url(url: str) -> str | None:
    """The app's own address, if it is one on the home network."""
    try:
        u = urlsplit(url)
        host = u.hostname or ""
        u.port
    except ValueError:
        return None
    ok = u.scheme in ("http", "https") and not u.username and not u.query and not u.fragment and "\\" not in url
    return u.netloc if ok and (host.endswith(".lan") or host in ("localhost", "127.0.0.1")) else None


def blueprint(connect, css: str, js: str) -> Blueprint:
    bp = Blueprint("apps", __name__)

    def page(title: str, body: str, status: int = 200) -> Response:
        r = Response(f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} &mdash; Smart Home</title><style>{css}
.card {{ max-width: 44rem; }} .card p {{ margin: .6rem 0; line-height: 1.45; }} .actions {{ display: flex; gap: .6rem; margin-top: 1.1rem; }} .btn {{ text-decoration: none; }}</style></head>
<body><h1>{title}</h1>{body}</body></html>""", status=status, mimetype="text/html")
        r.headers["X-Frame-Options"] = "DENY"       # no other page may put the Grant button inside itself
        r.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        r.headers["Referrer-Policy"] = "same-origin"
        return r

    def same_site() -> bool:
        return (request.headers.get("Origin") or "").split("://", 1)[-1] == request.host

    def asked(d) -> tuple[dict | None, str]:
        """The request to connect in the address or form, checked."""
        a = {k: (d.get(k) or "").strip() for k in ("name", "scope", "return", "state", "challenge")}
        if not re.fullmatch(r"[\w .&'-]{1,40}", a["name"]):
            return None, "The app didn't give a usable name."
        if a["scope"] not in SCOPES:
            return None, f"The app asked for something that can't be shared: {a['scope'] or 'nothing named'}."
        a["address"] = _return_url(a["return"])
        if not a["address"]:
            return None, "The app's address isn't one on the home network."
        if not re.fullmatch(r"[\w-]{43}", a["challenge"]) or not re.fullmatch(r"[\w-]{16,128}", a["state"]):
            return None, "The app's request is incomplete."
        return a, ""

    @bp.get("/apps")
    def apps_page():
        return page("Connected apps", """
<div class="card"><h2>Granted access</h2><div id="list" class="muted">Loading&hellip;</div></div>
<script>""" + js + """
async function load() {
  try {
    const {apps} = await fetchJSON('/api/apps');
    document.getElementById('list').innerHTML = apps.length ? '<table><tr><th>App</th><th>Can read</th><th>Granted</th><th>Last used</th><th></th></tr>'
      + apps.map(a => `<tr><td><strong>${esc(a.name)}</strong><div class="muted">${esc(a.address)}</div></td><td>${esc(a.can_read)}</td><td>${new Date(a.granted_at).toLocaleDateString()}</td>
        <td>${a.last_used_at ? new Date(a.last_used_at).toLocaleString() : 'never'}</td><td><button class="btn danger" data-id="${a.id}">Revoke</button></td></tr>`).join('') + '</table>'
      : 'No apps are connected. An app asks for access from its own page, such as 3D Studio under Filament or Inventory.';
    clearNetworkError();
  } catch (e) { showNetworkError(`Could not load the apps: ${e.message}`); }
}
document.getElementById('list').addEventListener('click', async e => {
  const b = e.target.closest('[data-id]');
  if (!b) return;
  if (!b.dataset.sure) { b.dataset.sure = 1; b.textContent = 'Really revoke?'; return; }
  b.disabled = true;
  try { await sendJSON('/api/apps/' + b.dataset.id, 'DELETE', {}); } catch (err) { b.disabled = false; return showNetworkError(`Could not revoke it: ${err.message}`); }
  load();
});
load();
</script>""")

    @bp.get("/apps/connect")
    def connect_page():
        a, problem = asked(request.args)
        if not a:
            return page("Can't connect this app", f'<div class="card"><p class="err">{html.escape(problem)}</p></div>', 400)
        e = {k: html.escape(v, quote=True) for k, v in a.items()}
        fields = "".join(f'<input type="hidden" name="{k}" value="{e[k]}">' for k in ("name", "scope", "return", "state", "challenge"))
        back = html.escape(a["return"] + "?" + urlencode({"error": "declined", "state": a["state"]}), quote=True)
        return page(f"Give {e['name']} access?", f"""<div class="card">
<p><strong>{e['name']}</strong> at <strong>{e['address']}</strong> wants to read:</p><p>{html.escape(SCOPES[a['scope']])}</p>
<p class="muted">It can only read, not change anything. You can take this back at any time on the Connected apps page.</p>
<form method="post" action="/apps/connect" class="actions">{fields}<button class="btn" type="submit">Grant access</button><a class="btn secondary" href="{back}">Don't allow</a></form></div>""")

    @bp.post("/apps/connect")
    def grant():
        if not same_site():
            return page("Can't connect this app", '<div class="card"><p class="err">This request didn\'t come from the Grant access page.</p></div>', 403)
        a, problem = asked(request.form)
        if not a:
            return page("Can't connect this app", f'<div class="card"><p class="err">{html.escape(problem)}</p></div>', 400)
        code, now = secrets.token_urlsafe(32), datetime.datetime.now().timestamp()
        with connect() as conn:
            conn.execute("DELETE FROM apps WHERE key_hash IS NULL AND code_expires < ?", (now,))
            conn.execute("INSERT INTO apps (name, address, scope, granted_at, code_hash, code_expires, challenge) VALUES (?,?,?,?,?,?,?)",
                         (a["name"], a["address"], a["scope"], _now(), _hash(code), now + CODE_LIFE, a["challenge"]))
        return redirect(a["return"] + "?" + urlencode({"code": code, "state": a["state"]}), 303)

    @bp.post("/api/apps/token")
    def token():
        d = request.get_json(silent=True) or {}
        code, verifier = str(d.get("code") or ""), str(d.get("verifier") or "")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        key = "sh_" + secrets.token_urlsafe(32)
        with connect() as conn:
            row = conn.execute("SELECT * FROM apps WHERE code_hash=? AND key_hash IS NULL", (_hash(code),)).fetchone()
            if row:
                if row["code_expires"] < datetime.datetime.now().timestamp() or not hmac.compare_digest(row["challenge"], challenge):
                    conn.execute("DELETE FROM apps WHERE id=?", (row["id"],))         # one try only
                    row = None
                elif not conn.execute("UPDATE apps SET key_hash=?, code_hash=NULL, code_expires=NULL, challenge=NULL WHERE id=? AND key_hash IS NULL",
                                      (_hash(key), row["id"])).rowcount:
                    row = None
                else:                                                                # connecting again replaces the old key
                    conn.execute("DELETE FROM apps WHERE name=? AND address=? AND scope=? AND id!=?", (row["name"], row["address"], row["scope"], row["id"]))
        if not row:
            return jsonify({"error": "That code is wrong, used or expired. Connect again."}), 400
        r = jsonify({"key": key, "scope": row["scope"]})
        r.headers["Cache-Control"] = "no-store"
        return r

    def app_for(conn, scope: str | None = None):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        row = conn.execute("SELECT * FROM apps WHERE key_hash=?", (_hash(auth[len("Bearer "):]),)).fetchone()
        return row if row and scope in (None, row["scope"]) else None

    def read(scope: str, get):
        """What the key's scope opens, or why not."""
        with connect() as conn:
            row = app_for(conn, scope)
            if not row:
                return jsonify({"error": "This key isn't valid. It may have been revoked."}), 401
            conn.execute("UPDATE apps SET last_used_at=? WHERE id=?", (_now(), row["id"]))
            return get(conn)

    @bp.get("/api/apps/filament")
    def filament_purchases():
        return read("filament", lambda conn: jsonify({"purchases": filament(conn)}))

    @bp.get("/api/apps/filament-prices")
    def filament_prices():
        return read("filament_prices", lambda conn: jsonify({"purchases": filament(conn, prices=True)}))

    @bp.get("/api/apps/projects")
    def project_products():
        def get(conn):
            if not conn.execute("SELECT 1 FROM wc_zones WHERE name=?", (PROJECTS_ZONE,)).fetchone():
                return jsonify({"error": f"There is no zone called {PROJECTS_ZONE} any more."}), 404
            return jsonify({"products": projects(conn)})
        return read("projects", get)

    @bp.delete("/api/apps/self")
    def disconnect():
        with connect() as conn:
            row = app_for(conn)
            if not row:
                return jsonify({"error": "This key isn't valid."}), 401
            conn.execute("DELETE FROM apps WHERE id=?", (row["id"],))
        return jsonify({"ok": True})

    @bp.get("/api/apps")
    def list_apps():
        with connect() as conn:
            rows = conn.execute("SELECT id, name, address, scope, granted_at, last_used_at FROM apps WHERE key_hash IS NOT NULL ORDER BY name").fetchall()
        return jsonify({"apps": [dict(r, can_read=SCOPES.get(r["scope"], r["scope"])) for r in rows]})

    @bp.delete("/api/apps/<int:app_id>")
    def revoke(app_id):
        if not same_site():
            return jsonify({"error": "This request came from another site"}), 403
        with connect() as conn:
            if not conn.execute("DELETE FROM apps WHERE id=?", (app_id,)).rowcount:
                return jsonify({"error": "It was already revoked"}), 404
        return jsonify({"ok": True})

    return bp
