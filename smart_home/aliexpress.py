"""AliExpress orders read from the local email archive (email_archive.py) and
added to receipts, like Amazon's (amazon.py).

AliExpress sends many emails about each order, with its number in the subject.
When several orders are placed at once only one of them gets an "order
confirmed" email, so an order is read from whichever of its emails say most.
There are two layouts:
  - "order confirmed", "order shipped", "awaiting confirmation" and "how did
    it go?" list each item's name (cut short), variant and "x1", then the
    order total. They don't give item prices.
  - "delivery update" (and every email before 2026) has "Placed on <date>",
    the shop, and each item's price ("US $5.22x1") too.
The total is what was paid, with tax, shipping and discounts. An order of one
item is one line for that amount. With several items, the lines are their
prices, and the difference is the tax or a "Discount" line; if no email gives
prices they're one line for the whole order, replaced once an email does.

An order that's "closed" was cancelled or fully refunded, and gets no receipt
(or loses the one it had). A dispute that ends in a partial refund puts a
negative line on the receipt.

Two orders from 2023 are priced in euros. Their amounts are converted at the
European Central Bank's rate for the day of the order (from RATES_URL), which
the receipt's notes say, as the card may have been charged a little differently.

The emails also show each item's picture. It's fetched from AliExpress's image
servers and becomes the product's photo, unless the product already has one.

A product first bought on AliExpress is put in "No zone" rather than left to be
sorted; one that's already known keeps its zone.

Every order is kept in aliexpress_orders with what happened to it, so a
receipt deleted by hand isn't brought back. scan() runs after each archive
sync, and from /receipts.

Alibaba.com (the wholesale site) had sent no order emails when this was
written, so their layout isn't known. An email from it with an order number in
the subject is listed on /receipts as one that can't be read.
"""
from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
import urllib.parse

import httpx

from smart_home import amazon, db, email_archive, gmail, product_photos, receipts

SOURCE = "aliexpress"
MERCHANT = "AliExpress"
# Every order in the archive: the first was in September 2023
START_DATE = "2023-01-01"
STALE_AFTER = amazon.STALE_AFTER

_SUBJECT_RE = re.compile(r"\border (\d{12,20})\b", re.I)
_CLOSED_RE = re.compile(r"\bis closed\s*$", re.I)
_CASE_RE = re.compile(r"^Case (?:result|solution)", re.I)
_REFUND_RE = re.compile(r"\brefund\s+([\d,]+(?:\.\d+)?)\s*USD\b", re.I)
_PLACED_RE = re.compile(r"^Placed on (\w{3} \d{1,2}, ?\d{4})")
_QTY_RE = re.compile(r"^x\s?(\d+)$")
# "US $5.22x1", "€ 2,36x1" (with a decimal comma), "$6.03", "€2.47"
_PRICE = r"(?:US )?([$\u20ac])\s?([\d.,]*\d[.,]\d\d)"
_PRICED_RE = re.compile(rf"^{_PRICE}\s?x\s?(\d+)$")
_TOTAL_RE = re.compile(rf"^{_PRICE}$")
RATES_URL = "https://api.frankfurter.dev/v1/"
# The button above the items in the layout without prices
_BUTTONS = ("Track order", "Confirm received", "Write a review")
# An Alibaba.com subject about a real order has its number; its ads
# ("Your order is protected by Trade Assurance") don't
_ALIBABA_ORDER_RE = re.compile(r"\d{9,}")


# Only pictures on AliExpress's own image servers are fetched, and only a
# product's ("/kf/<id>.jpg"; the emails' logos and icons have a size after it)
IMAGE_HOSTS = ("alicdn.com", "aliexpress-media.com")
# Older emails point to ae01.alicdn.com, which refuses this program (HTTP 403).
# The server newer emails use has the same files and doesn't.
IMAGE_SERVER = "ae-pic-a1.aliexpress-media.com"
_IMAGE_PATH_RE = re.compile(r"^/kf/\w+\.(?:jpe?g|png|webp)$", re.I)
# How many scans try to get an order's pictures before giving up
PICTURE_TRIES = 5


class AliExpressError(Exception):
    pass


class _TextAndImages(gmail._HTMLText):
    """The email's text with each picture's address on a line of its own."""
    MARK = "\x00img "

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "img" and not self._skip:
            self.parts.append(f"\n{self.MARK}{dict(attrs).get('src') or ''}\n")


def _image_url(u: str) -> str | None:
    """Where to fetch it, if it's a product picture on AliExpress's servers."""
    try:
        p = urllib.parse.urlparse(u.strip())
        host = (p.hostname or "").lower()
    except ValueError:
        return None
    if p.scheme != "https" or not any(host.endswith("." + h) for h in IMAGE_HOSTS) or not _IMAGE_PATH_RE.match(p.path):
        return None
    return f"https://{IMAGE_SERVER}{p.path}"


def _read_lines(msg) -> tuple[list[str], dict[int, str]]:
    """(the email's lines of text, {line number: product picture just above it})"""
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            p = _TextAndImages()
            p.feed(email_archive._part_text(part))
            lines: list[str] = []
            images: dict[int, str] = {}
            above = None
            for ln in p.text().splitlines():
                if ln.startswith(p.MARK):
                    above = above or _image_url(ln[len(p.MARK):])
                    continue
                ln = amazon._INVISIBLE_RE.sub("", ln).strip()
                if ln and ln != ".":
                    if above:
                        images[len(lines)] = above
                    above = None
                    lines.append(ln)
            return lines, images
    return [], {}


_now = amazon._now


def _num(s: str) -> float:
    """'1,234.50' or '1.234,50' -> 1234.5 (the last separator is the decimal one)"""
    whole, dec = re.fullmatch(r"([\d.,]*?)(?:[.,](\d{1,2}))?", s).groups()
    return float(f"{re.sub('[.,]', '', whole)}.{dec or 0}")


def _euro_rate(day: str) -> float:
    """Dollars per euro on a day (the last banking day before it)."""
    try:
        resp = httpx.get(f"{RATES_URL}{day}", params={"base": "EUR", "symbols": "USD"}, timeout=30, follow_redirects=True)
        if resp.status_code != 200:
            raise AliExpressError(f"Couldn't get the euro's exchange rate for {day}: HTTP {resp.status_code}")
        return float(resp.json()["rates"]["USD"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        raise AliExpressError(f"Couldn't get the euro's exchange rate for {day}: {type(e).__name__}: {e}")


def _in_dollars(order: dict) -> dict:
    """The order with its amounts in dollars; one in euros also gets euros
    (the printed total) and rate."""
    if order["currency"] == "$":
        return order
    rate = _euro_rate(order["placed_on"])
    return dict(order, currency="$", euros=order["total"], rate=rate, total=round(order["total"] * rate, 2),
                items=[dict(it, each=None if it["each"] is None else round(it["each"] * rate, 2)) for it in order["items"]])


def parse(msg) -> dict:
    """{placed_on, currency, total, items: [{name, variant, quantity, each, image}]} from
    an order email; each (the price of one) is None in the layout without
    prices, and image None if there's no picture above the name.
    Raises AliExpressError if the items or total can't be read."""
    lines, images = _read_lines(msg)
    if not lines:
        raise AliExpressError("The email has no HTML part to read")
    end = next((i for i, ln in enumerate(lines) if ln == "Order total"), None)
    if end is None or end + 1 >= len(lines):
        raise AliExpressError("No order total in the email")
    m = _TOTAL_RE.match(lines[end + 1])
    if not m:
        raise AliExpressError(f"The order total isn't in dollars or euros: {lines[end + 1]!r}")
    out = {"placed_on": None, "currency": m[1], "total": _num(m[2]), "items": []}
    placed = next((i for i, ln in enumerate(lines[:end]) if _PLACED_RE.match(ln)), None)
    if placed is not None:
        day = _PLACED_RE.match(lines[placed])[1].replace(", ", ",")
        out["placed_on"] = datetime.datetime.strptime(day, "%b %d,%Y").date().isoformat()
        start, stop = placed + 2, next((i for i, ln in enumerate(lines[:end]) if ln == "Order ID"), end)  # +2: the shop
    else:
        button = next((i for i, ln in enumerate(lines[:end]) if ln in _BUTTONS), None)
        if button is None:
            raise AliExpressError("Couldn't find the items in the email; its layout may have changed")
        start, stop = button + 1, end
    pending: list[str] = []
    image = None
    for i, ln in enumerate(lines[start:stop], start):
        priced, qty = _PRICED_RE.match(ln), _QTY_RE.match(ln)
        if not priced and not qty:
            image = image or images.get(i)
            pending.append(ln)
            continue
        if not pending:
            raise AliExpressError(f"No product name before {ln!r}")
        out["items"].append({"name": pending[0].rstrip(". \u2026"), "variant": " ".join(pending[1:]).rstrip(". \u2026") or None,
                             "quantity": int(priced[3] if priced else qty[1]),
                             "each": _num(priced[2]) if priced else None, "image": image})
        pending, image = [], None
    if pending or not out["items"]:
        raise AliExpressError(f"Couldn't read the items: {' / '.join(lines[start:stop])[:200]}")
    return out


def _itemized(order: dict) -> bool:
    """Whether each item's cost is known (one item costs the whole total)."""
    return len(order["items"]) == 1 or all(it["each"] is not None for it in order["items"])


def _message(db_path: str, message_id: str):
    found = email_archive.get_message(db_path, message_id)
    if not found:
        raise AliExpressError("The email is no longer in the archive")
    return email_archive.parse(found[1])


def _best(db_path: str, emails: list[dict]) -> tuple[dict, str]:
    """(order, message id) from the email that says most about the order."""
    read, errors, placed = [], [], None
    for em in emails:
        if _CLOSED_RE.search(em["subject"]) or _CASE_RE.match(em["subject"]):
            continue
        try:
            order = parse(_message(db_path, em["message_id"]))
        except AliExpressError as e:
            errors.append(f"{em['subject']}: {e}")
            continue
        placed = placed or order["placed_on"]
        read.append((order, em["message_id"]))
    if not read:
        raise AliExpressError("; ".join(errors[:2]) or "None of the order's emails list its items")
    order, mid = max(read, key=lambda r: (_itemized(r[0]), sum(len(i["name"]) + len(i["variant"] or "") for i in r[0]["items"])))
    return dict(order, placed_on=placed or emails[0]["received_at"][:10]), mid


def _refund(db_path: str, emails: list[dict]) -> float | None:
    """The refund a dispute ended with, from the last email that gives one."""
    amount = None
    for em in emails:
        if _CASE_RE.match(em["subject"]):
            m = _REFUND_RE.search("\n".join(amazon._html_lines(_message(db_path, em["message_id"]))))
            amount = _num(m[1]) if m else amount
    return amount


def _name(it: dict) -> str:
    return it["name"] + (f" ({it['variant']})" if it["variant"] else "")


def _lines(order: dict) -> tuple[list[dict], float | None, str]:
    """(lines, tax, what to note about them)"""
    items, total = order["items"], order["total"]
    if len(items) == 1:
        return ([{"name": _name(items[0]), "quantity": items[0]["quantity"], "price": total}], None,
                "The price is what was paid, with any tax, shipping and discount.")
    if not _itemized(order):
        return ([{"name": " + ".join(_name(it) for it in items), "quantity": None, "price": total}], None,
                "The emails so far don't give each item's price, so this line is the whole order.")
    lines = [{"name": _name(it), "quantity": it["quantity"], "price": round(it["each"] * it["quantity"], 2)} for it in items]
    left = round(total - sum(ln["price"] for ln in lines), 2)
    if left < 0:
        return lines + [{"name": "Discount", "quantity": None, "price": left}], None, "The discount is the total minus the items."
    return lines, left, "Tax is the total minus the items (shipping, if any, is in it too)."


def _set(conn: sqlite3.Connection, oid: str, status: str, reason: str | None, **more) -> None:
    fields = {"status": status, "reason": reason, "processed_at": _now(), **more}
    conn.execute(f"UPDATE aliexpress_orders SET {', '.join(f'{k}=?' for k in fields)} WHERE order_id=?",
                 (*fields.values(), oid))


def _cancel(conn: sqlite3.Connection, oid: str, rid: int | None, reason: str) -> None:
    if rid is not None:
        conn.execute("DELETE FROM receipt_items WHERE receipt_id=?", (rid,))
        conn.execute("DELETE FROM receipts WHERE id=?", (rid,))
        db.prune_products(conn)
        reason += "; its receipt was removed"
    _set(conn, oid, "cancelled", reason, receipt_id=None)


def _add_refund(conn: sqlite3.Connection, rid: int, amount: float) -> None:
    """A partial refund: a negative line, taken off the total."""
    r = conn.execute("SELECT raw_json FROM receipts WHERE id=?", (rid,)).fetchone()
    pos, category = conn.execute("SELECT MAX(position) + 1, category FROM receipt_items WHERE receipt_id=?", (rid,)).fetchone()
    conn.execute("INSERT INTO receipt_items (receipt_id, position, description, total_price, category) "
                 "VALUES (?, ?, 'Refund', ?, ?)", (rid, pos or 0, -amount, category or "Other"))
    conn.execute("UPDATE receipts SET subtotal=ROUND(COALESCE(subtotal, 0) - ?, 2), total=ROUND(COALESCE(total, 0) - ?, 2), "
                 "raw_json=? WHERE id=?", (amount, amount, json.dumps(dict(json.loads(r["raw_json"]), refunded=amount)), rid))


def read_order(conn: sqlite3.Connection, db_path: str, oid: str, emails: list[dict]) -> None:
    """Read one order from its emails (oldest first) into a receipt, replacing
    the one it had, and record the outcome on its aliexpress_orders row.
    Raises on failure (also recorded there and on the receipt)."""
    rid = _receipt_id(conn, oid)
    try:
        if any(_CLOSED_RE.search(em["subject"]) for em in emails):
            _cancel(conn, oid, rid, "AliExpress closed the order (cancelled or refunded)")
            return
        order, mid = _best(db_path, emails)
        order = _in_dollars(order)
        refund = _refund(db_path, emails)
        if refund and refund >= order["total"] - 0.01:
            _cancel(conn, oid, rid, "The order was refunded in full")
            return
        lines, tax, note = _lines(order)
        found = iter(amazon._categories([ln["name"] for ln in lines if ln["price"] >= 0], MERCHANT))
        cats: list[str] = []
        for ln in lines:
            cats.append(next(found) if ln["price"] >= 0 else cats[0])
        if "rate" in order:
            note += (f" Converted from \u20ac{order['euros']:.2f} at the day's rate (${order['rate']:.4f} per euro); "
                     "your card may have been charged a little differently.")
        combined = not _itemized(order)
        fields = dict(uploaded_at=emails[0]["received_at"], status="done", error=None, processed_at=_now(), image_path="",
                      media_type="", merchant=MERCHANT, purchase_date=order["placed_on"],
                      subtotal=round(sum(ln["price"] for ln in lines), 2), tax=tax, total=order["total"],
                      notes=f"From AliExpress's emails (order {oid}). {note}",
                      raw_json=json.dumps(dict(order, orders=[oid], combined=combined)), kind="receipt",
                      source=SOURCE, email_id=mid)
        if rid is None:
            rid = conn.execute(f"INSERT INTO receipts ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                               tuple(fields.values())).lastrowid
        else:
            conn.execute(f"UPDATE receipts SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), rid))
            conn.execute("DELETE FROM receipt_items WHERE receipt_id=?", (rid,))
        newest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM products").fetchone()[0]
        for i, (ln, cat) in enumerate(zip(lines, cats)):
            product = ln["price"] >= 0 and not combined
            key = receipts.name_key(ln["name"], None) if product else None
            pid = db.match_product(conn, key, ln["name"]) if key else None
            if pid is not None and pid > newest:  # just made for this line
                conn.execute("UPDATE products SET zone=? WHERE id=?", (receipts.NO_ZONE, pid))
            qty = ln["quantity"] if (ln["quantity"] or 1) > 1 else None
            conn.execute(
                "INSERT INTO receipt_items (receipt_id, position, description, quantity, unit, total_price, category, "
                "raw_text, name_key, product_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rid, i, ln["name"], qty, "ea" if qty else None, ln["price"], cat, ln["name"] if key else None, key, pid))
        if refund:
            _add_refund(conn, rid, refund)
        db.prune_products(conn)
        # Products without a photo get their picture at the end of the scan
        _set(conn, oid, "imported", None, receipt_id=rid, picture_status=None, picture_tries=0)
    except Exception as e:
        msg = str(e) if isinstance(e, (AliExpressError, amazon.AmazonError)) else f"{type(e).__name__}: {e}"
        conn.rollback()
        _set(conn, oid, "error", msg)
        if rid is not None:
            conn.execute("UPDATE receipts SET status='error', error=?, processed_at=? WHERE id=?", (msg, _now(), rid))
        raise
    finally:
        conn.commit()


def _receipt_id(conn: sqlite3.Connection, oid: str) -> int | None:
    """The order's receipt, if it has one that still exists."""
    r = conn.execute("SELECT r.id FROM aliexpress_orders o JOIN receipts r ON r.id = o.receipt_id WHERE o.order_id=?",
                     (oid,)).fetchone()
    return r[0] if r else None


def _update(conn: sqlite3.Connection, db_path: str, oid: str, emails: list[dict]) -> bool:
    """Apply what has arrived since an order was imported: closed, refunded,
    or the item prices it was missing. Returns whether anything changed."""
    rid = _receipt_id(conn, oid)
    if rid is None:
        return False  # deleted by hand
    raw = json.loads(conn.execute("SELECT raw_json FROM receipts WHERE id=?", (rid,)).fetchone()[0] or "{}")
    if any(_CLOSED_RE.search(em["subject"]) for em in emails):
        _cancel(conn, oid, rid, "AliExpress closed the order (cancelled or refunded)")
        return True
    refund = None if raw.get("refunded") else _refund(db_path, emails)
    if refund and refund >= raw["total"] - 0.01:
        _cancel(conn, oid, rid, "The order was refunded in full")
        return True
    if raw.get("combined"):
        n = conn.execute("SELECT COUNT(*) FROM receipt_items WHERE receipt_id=?", (rid,)).fetchone()[0]
        # Not if it was split up by hand
        if n == 1 and _itemized(_best(db_path, emails)[0]):
            read_order(conn, db_path, oid, emails)
            return True
    if refund:
        _add_refund(conn, rid, refund)
        return True
    return False


def _save_pictures(conn: sqlite3.Connection, db_path: str, oid: str, emails: list[dict]) -> None:
    """Make the email's pictures the photos of an order's products that have
    none, and record the outcome on its aliexpress_orders row. Not read by the
    model, like Amazon's: the product's page has a button for that."""
    errors = []
    rid = _receipt_id(conn, oid)
    try:
        items = _best(db_path, emails)[0]["items"] if rid is not None else []
    except AliExpressError as e:
        items, errors = [], [str(e)]
    for it in items:
        row = conn.execute("SELECT product_id FROM receipt_items WHERE receipt_id=? AND raw_text=? AND product_id IS NOT NULL",
                           (rid, _name(it))).fetchone()
        if row is None or conn.execute("SELECT 1 FROM product_photos WHERE product_id=? AND COALESCE(kind, 'front') = 'front'",
                                       (row[0],)).fetchone():
            continue
        try:
            if not it["image"]:
                raise AliExpressError("no picture in the emails")
            resp = httpx.get(it["image"], timeout=30, follow_redirects=False)
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if resp.status_code != 200:
                raise AliExpressError(f"HTTP {resp.status_code}")
            if ctype not in ("image/jpeg", "image/png", "image/webp"):
                raise AliExpressError(f"not a picture ({ctype or 'no type'})")
            if len(resp.content) > amazon.IMAGE_MAX_BYTES:
                raise AliExpressError("larger than 10 MB")
            photo = product_photos.save_upload(db_path, resp.content, ctype)
            conn.execute("UPDATE product_photos SET status='matched', product_id=?, match_source=?, receipt_id=?, "
                         "processed_at=? WHERE id=?", (row[0], SOURCE, rid, _now(), photo))
            conn.commit()
        except Exception as e:
            conn.rollback()
            errors.append(f"{it['name']}: " + (str(e) if isinstance(e, AliExpressError) else f"{type(e).__name__}: {e}"))
    conn.execute("UPDATE aliexpress_orders SET picture_status=?, picture_tries=picture_tries + 1 WHERE order_id=?",
                 ("; ".join(errors) or "done", oid))
    conn.commit()


def _orders(db_path: str) -> tuple[dict[str, list[dict]], list[dict]]:
    """({order id: its emails, oldest first}, Alibaba.com order emails)"""
    index = email_archive.open_index(db_path)
    try:
        def find(where: str) -> list[dict]:
            return [dict(r) for r in index.execute(
                f"SELECT message_id, received_at, subject FROM messages WHERE {where} AND received_at >= ? "
                "AND deleted_at IS NULL ORDER BY received_at", (START_DATE,))]
        found = find("(sender LIKE '%transaction@notice.aliexpress.com%' OR sender LIKE '%AEBuyer%Services@aliexpress.com%')")
        alibaba = [r for r in find("sender LIKE '%alibaba.com%'") if _ALIBABA_ORDER_RE.search(r["subject"])]
    finally:
        index.close()
    orders: dict[str, list[dict]] = {}
    for r in found:
        if m := _SUBJECT_RE.search(r["subject"]):
            orders.setdefault(m[1], []).append(r)
    return orders, alibaba


_lock = threading.Lock()


def scan(db_path: str) -> dict:
    """Import orders not seen yet, retry ones that failed and apply new emails
    about the rest. Returns {ok, ts, n_new, n_errors, alibaba[, error]}; also
    saved as the setting aliexpress_scan for /receipts to show."""
    with _lock:
        conn = sqlite3.connect(db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        n_new = n_errors = 0
        alibaba: list[dict] = []
        try:
            orders, alibaba = _orders(db_path)
            stale = (datetime.datetime.now() - STALE_AFTER).strftime("%Y-%m-%d %H:%M:%S")
            for oid, emails in orders.items():
                row = conn.execute("SELECT status, processed_at, n_emails FROM aliexpress_orders WHERE order_id=?", (oid,)).fetchone()
                try:
                    if row and row["status"] == "imported":
                        if len(emails) > row["n_emails"]:
                            n_new += _update(conn, db_path, oid, emails)
                            conn.execute("UPDATE aliexpress_orders SET n_emails=? WHERE order_id=?", (len(emails), oid))
                            conn.commit()
                        continue
                    if row is None:
                        # The other process (web server or monitor) may be scanning too
                        claimed = conn.execute(
                            "INSERT OR IGNORE INTO aliexpress_orders (order_id, first_email, n_emails, status, processed_at) "
                            "VALUES (?, ?, ?, 'processing', ?)",
                            (oid, emails[0]["received_at"], len(emails), _now())).rowcount
                    else:
                        claimed = row["status"] == "error" or (row["status"] == "processing" and row["processed_at"] < stale)
                        if claimed:
                            conn.execute("UPDATE aliexpress_orders SET status='processing', processed_at=?, n_emails=? "
                                         "WHERE order_id=?", (_now(), len(emails), oid))
                    conn.commit()
                    if claimed:
                        read_order(conn, db_path, oid, emails)
                        n_new += 1
                except Exception as e:
                    n_errors += 1
                    conn.rollback()
                    if row and row["status"] == "imported":  # read_order records its own
                        _set(conn, oid, "error", f"{type(e).__name__}: {e}")
                        conn.commit()
            for r in conn.execute("SELECT order_id FROM aliexpress_orders WHERE status='imported' "
                                  "AND COALESCE(picture_status, '') != 'done' AND picture_tries < ?", (PICTURE_TRIES,)).fetchall():
                if r[0] in orders:
                    _save_pictures(conn, db_path, r[0], orders[r[0]])
            result = {"ok": True, "ts": _now(), "n_new": n_new, "n_errors": n_errors, "alibaba": alibaba}
        except Exception as e:
            result = {"ok": False, "ts": _now(), "error": f"{type(e).__name__}: {e}", "n_new": n_new,
                      "n_errors": n_errors, "alibaba": alibaba}
        conn.execute("INSERT INTO settings (key, value) VALUES ('aliexpress_scan', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(result),))
        conn.commit()
        conn.close()
        return result


def status(conn: sqlite3.Connection) -> dict:
    """The last scan, and the orders that were cancelled or couldn't be read."""
    row = conn.execute("SELECT value FROM settings WHERE key='aliexpress_scan'").fetchone()
    found = [dict(r) for r in conn.execute("SELECT order_id, first_email, status, reason, picture_status, "
                                           "receipt_id FROM aliexpress_orders "
                                           "ORDER BY first_email DESC")]
    return {"last_scan": json.loads(row[0]) if row else None, "scanning": _lock.locked(),
            "n_imported": sum(o["status"] == "imported" for o in found),
            "no_picture": [o for o in found if o["status"] == "imported" and o["picture_status"] not in (None, "done")],
            "cancelled": [o for o in found if o["status"] == "cancelled"],
            "errors": [o for o in found if o["status"] == "error"]}


def scan_in_background(db_path: str) -> bool:
    """Start scan() unless one is running. Returns whether it started."""
    if _lock.locked():
        return False

    def _bg():
        r = scan(db_path)  # the result, errors included, is shown on /receipts
        if not r["ok"]:
            print(f"AliExpress email scan failed: {r['error']}", flush=True)

    threading.Thread(target=_bg, daemon=True).start()
    return True


_rereading: set[int] = set()


def is_rereading(receipt_id: int) -> bool:
    return receipt_id in _rereading


def reread_in_background(db_path: str, receipt_id: int) -> None:
    _rereading.add(receipt_id)

    def _bg():
        conn = sqlite3.connect(db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT order_id FROM aliexpress_orders WHERE receipt_id=?", (receipt_id,)).fetchone()
            emails = _orders(db_path)[0].get(row["order_id"]) if row else None
            if not emails:
                raise AliExpressError("The order's emails are no longer in the archive")
            read_order(conn, db_path, row["order_id"], emails)
        except Exception as e:
            print(f"Re-reading AliExpress receipt {receipt_id} failed: {e}", flush=True)
            conn.rollback()
            conn.execute("UPDATE receipts SET status='error', error=? WHERE id=?", (str(e), receipt_id))
            conn.commit()
        finally:
            conn.close()
            _rereading.discard(receipt_id)

    threading.Thread(target=_bg, daemon=True).start()
