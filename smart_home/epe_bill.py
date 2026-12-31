"""The PDF of an El Paso Electric bill, fetched through the "Click here to view
your bill" link in the "Your El Paso Electric Bill is Ready" email, and the
charges printed on it.

The link goes through several hops:
  1. a SendGrid click-tracking link, which redirects to
  2. https://myaccount.epelectric.com/bill-view/<base64 of the bill id>, a
     JavaScript page that asks the portal's "bill-view" public service for the
     bill. The request is POSTed to /public but the answer only comes back over
     a websocket opened with a random nonce, AES-ECB encrypted with the
     nonce's first 32 characters as the key. The answer is
  3. https://starscore.epelectric.com/CustomerDocumentService/Document.aspx?token=...,
     another JavaScript page that sends the browser to
  4. .../Handlers/CustomerDocumentHandler.ashx?token=... with the same token,
     which returns the PDF.

The PDF is turned into text with pdftotext -layout (poppler-utils) and the
"billing charges" column is read line by line. Two layouts have been seen
(before and after the November 2026 redesign); both put the charges in one
column that starts at "Customer Charge" and ends at the "$ total" line.

A bill can have several sections, each with its own meter, service dates,
charges and total: the December 2026 bill has one for the net meter installed
with the solar and one for the meter it replaced.
"""
from __future__ import annotations

import base64
import json
import re
import time
import subprocess
import urllib.parse
import uuid

import httpx

PORTAL = "https://myaccount.epelectric.com"
DOC_HANDLER = "https://starscore.epelectric.com/CustomerDocumentService/Handlers/CustomerDocumentHandler.ashx"
SENDERS = ("myaccount.epelectric.com",)
TIMEOUT = 60
# The portal answers in about a second
ANSWER_TIMEOUT = 20
PDF_ATTEMPTS = 4


class BillPDFError(Exception):
    pass


def is_bill_email(sender: str, subject: str) -> bool:
    return any(s in (sender or "").lower() for s in SENDERS) and "bill" in (subject or "").lower()


# ---- Fetching ------------------------------------------------------------------

def bill_token(html: str) -> str:
    """The bill-view token behind the email's links (each is a tracking link,
    so they're followed one redirect to see where they go)."""
    hrefs = re.findall(r'href=["\']([^"\']+)', html)
    if not hrefs:
        raise BillPDFError("The bill email has no links")
    seen = []
    with httpx.Client(timeout=TIMEOUT, follow_redirects=False) as client:
        for href in dict.fromkeys(hrefs):
            href = href.replace("&amp;", "&")
            if not href.startswith("http"):
                continue
            path = urllib.parse.urlparse(href).path
            if "/bill-view/" not in path:
                try:
                    resp = client.get(href)
                except httpx.HTTPError as e:
                    raise BillPDFError(f"Could not follow the bill link: {e}")
                path = urllib.parse.urlparse(resp.headers.get("location", "")).path
                seen.append(resp.headers.get("location") or f"HTTP {resp.status_code}")
            if "/bill-view/" in path:
                return path.rstrip("/").rsplit("/", 1)[1]
    raise BillPDFError("None of the email's links lead to a bill (they go to: "
                       + ", ".join(seen[:3]) + ")")


def _aes_decrypt(data: str, key: str) -> str:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    d = Cipher(algorithms.AES(key.encode()), modes.ECB()).decryptor()
    raw = d.update(base64.b64decode(data)) + d.finalize()
    u = padding.PKCS7(128).unpadder()
    return (u.update(raw) + u.finalize()).decode()


def document_url(token: str) -> str:
    """Ask the portal's bill-view service for the bill's document address."""
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect
    nonce, request_id = str(uuid.uuid4()), str(uuid.uuid4())
    ws_url = PORTAL.replace("https:", "wss:") + f"/websockets?nonce={nonce}"
    try:
        with connect(ws_url, origin=PORTAL, open_timeout=TIMEOUT) as ws:
            # The answer is only sent to a connection that has said ping (as
            # the portal's page does before each request)
            ws.send("ping")
            if ws.recv(timeout=ANSWER_TIMEOUT) != "pong":
                raise BillPDFError("The El Paso Electric portal's websocket didn't answer ping")
            # The portal runs on several servers behind a load balancer; its
            # affinity cookie sends the request to the one holding the websocket
            cookies = {}
            for name, value in ws.response.headers.raw_items():
                if name.lower() == "set-cookie":
                    k, _, v = value.split(";", 1)[0].partition("=")
                    cookies[k.strip()] = v.strip()
            resp = httpx.post(f"{PORTAL}/public", timeout=TIMEOUT, cookies=cookies,
                              json={"serviceName": "bill-view", "parameters": {"billToken": token}},
                              headers={"accessor": "WEB", "useWebSockets": "true",
                                       "requestId": request_id, "nonce": nonce})
            if resp.status_code != 200:
                raise BillPDFError(f"The El Paso Electric portal refused the bill request "
                                   f"(HTTP {resp.status_code}): {resp.text[:200]}")
            deadline = time.monotonic() + ANSWER_TIMEOUT
            while True:
                msg = ws.recv(timeout=max(0.1, deadline - time.monotonic()))
                if msg in ("pong", "CLOSING_CONNECTION"):
                    continue
                try:
                    body = json.loads(_aes_decrypt(msg, nonce[:32]))
                except (ValueError, TypeError) as e:
                    raise BillPDFError(f"Unreadable answer from the El Paso Electric portal: {e}")
                if body.get("requestId") != request_id:
                    continue
                answer = body.get("response") or {}
                if not answer.get("billData"):
                    raise BillPDFError(f"The El Paso Electric portal has no bill for this link: "
                                       f"{json.dumps(answer)[:200]}")
                return answer["billData"]
    except TimeoutError:
        raise BillPDFError(f"The El Paso Electric portal didn't answer the request for bill {token} within "
                           f"{ANSWER_TIMEOUT} seconds")
    except (OSError, WebSocketException, httpx.HTTPError) as e:
        raise BillPDFError(f"Could not reach the El Paso Electric portal: {e}")


def fetch_pdf(html: str) -> bytes:
    """The bill PDF linked from a bill email's HTML."""
    doc = document_url(bill_token(html))
    doc_token = urllib.parse.parse_qs(urllib.parse.urlparse(doc).query).get("token")
    if not doc_token:
        raise BillPDFError(f"The bill's document address has no token: {doc[:200]}")
    # The document service now and then answers "Failed to render the
    # document" (as application/pdf) and works when asked again
    for attempt in range(PDF_ATTEMPTS):
        if attempt:
            time.sleep(3)
        try:
            resp = httpx.get(DOC_HANDLER, params={"token": doc_token[0]}, timeout=TIMEOUT, follow_redirects=True)
        except httpx.HTTPError as e:
            raise BillPDFError(f"Could not download the bill PDF: {e}")
        if resp.status_code == 200 and resp.content.startswith(b"%PDF"):
            return resp.content
    raise BillPDFError(f"Downloading the bill PDF gave HTTP {resp.status_code} instead of a PDF "
                       f"{PDF_ATTEMPTS} times: {resp.content[:100].decode(errors='replace')!r}")


# ---- Parsing ---------------------------------------------------------------------

# A credit is printed in parentheses: (5.94)
_AMOUNT = r"\(?-?[\d,]+\.\d\d\)?"
_LINE_RE = re.compile(rf"^(?P<text>.*?)\s*(?P<amount>{_AMOUNT})(?P<cr>\s*CR)?$")
_TOTAL_RE = re.compile(rf"^(Total\s+)?\$\s*(?P<amount>{_AMOUNT})$")
# "Energy Charge - Non-Summer  408 kWh  @  $0.05816" -> name, quantity, rate
_DETAIL_RE = re.compile(r"^(?P<name>.*?)\s+(?P<qty>[\d,.]+\s*(?:kWh|Meter\(s\)|kW|Day\(s\)))"
                        r"(?:\s+@)?(?:\s+\$?(?P<rate>-?[\d.]+))?$")
_DATE = r"\d\d/\d\d/\d{4}"


def pdf_text(pdf: bytes) -> str:
    try:
        out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=pdf, capture_output=True, timeout=60)
    except FileNotFoundError:
        raise BillPDFError("pdftotext isn't installed (apt install poppler-utils)")
    except subprocess.TimeoutExpired:
        raise BillPDFError("pdftotext took over a minute on the bill PDF")
    if out.returncode != 0:
        raise BillPDFError(f"pdftotext failed: {out.stderr.decode(errors='replace')[:300]}")
    return out.stdout.decode("utf-8", errors="replace")


def _money(s: str) -> float:
    neg = s.startswith("(") and s.endswith(")")
    v = round(float(s.strip("()").replace(",", "")), 2)
    return -v if neg else v


def _iso(mdy: str) -> str:
    m, d, y = mdy.split("/")
    return f"{y}-{m}-{d}"


def _parse_charges(lines: list[str], start: int) -> tuple[list[dict], float]:
    """The charge lines from the "Customer Charge" on line start down to that
    section's total, and the total."""
    # Text in other columns (usage chart, messages) sits left of the charges
    col = max(0, lines[start].index("Customer Charge") - 2)
    items, total, last = [], None, None
    for ln in lines[start:]:
        seg = ln[col:].strip() if len(ln) > col else ""
        if not seg or seg == "@":
            continue
        m = _TOTAL_RE.match(seg)
        if m:
            total = _money(m["amount"])
            break
        m = _LINE_RE.match(seg)
        if not m:
            # The rest of a name wrapped onto the next line ("- Secondary")
            if last is None or re.search(r"\d", seg):
                raise BillPDFError(f"Unexpected line in the bill's charges: {seg!r}")
            last["description"] = last["description"].rstrip(" -") + " - " + seg.lstrip("- ").rstrip(" @")
            continue
        label = re.sub(r"\s+@$", "", m["text"].strip())
        if re.match(r"^Total\b", label):
            last = None  # a subtotal such as "Total Energy Charges"
            continue
        amount = _money(m["amount"]) * (-1 if m["cr"] else 1)
        label = re.sub(r"\s{2,}", " ", label)
        d = _DETAIL_RE.match(label)
        item = {"description": (d["name"] if d else label).strip().rstrip(" -"),
                "quantity": d["qty"].strip() if d else None,
                "rate": float(d["rate"]) if d and d["rate"] else None,
                "amount": amount}
        items.append(item)
        last = item
    if total is None:
        raise BillPDFError("Couldn't find the total under the bill's charges")
    for item in items:
        # The line the same way whichever layout printed it:
        # "Energy Charge - Non-Summer  408 kWh @ $0.05816  23.73"
        detail = (item["quantity"] or "") + (f" @ ${item['rate']:g}" if item["rate"] is not None else "")
        item["raw_text"] = "  ".join(x for x in (item["description"], detail, f"{item['amount']:.2f}") if x)
    if not items:
        raise BillPDFError("No charges found on the bill PDF")
    added = round(sum(i["amount"] for i in items), 2)
    if abs(added - total) >= 0.005:
        raise BillPDFError(f"The charges read from the PDF add up to ${added:.2f}, not the printed total ${total:.2f}")
    return items, total


def _kwh(label: str, text: str) -> float | None:
    m = re.search(rf"(-?[\d,.]+)\s*kWh\s+(?:{label})\b", text)
    return float(m[1].replace(",", "")) if m else None


def _parse_meter(text: str) -> dict:
    """The meter table above a section's charges."""
    out = {"meter": None, "exchanged": False, "period_start": None, "period_end": None}
    m = re.search(r"Start Date", text, re.I)
    if m:
        after = text[m.start():m.start() + 2000]
        dates = re.findall(_DATE, after)
        if len(dates) >= 2:
            out["period_start"], out["period_end"] = _iso(dates[0]), _iso(dates[1])
        m = (re.search(rf"(\S+)(?:\s+\(Exchanged\))?\s+{_DATE}\s+{_DATE}", after)
             or re.search(r"MTR#:\s*(\w+)", text))
        out["meter"] = m[1] if m else None
        # The meter that was replaced is marked "(Exchanged)"
        out["exchanged"] = "(Exchanged)" in after
    # DEL is energy delivered to the house; RCVD (with net metering) is what
    # the solar sent back; NET is the first minus the second
    out["kwh_delivered"] = _kwh("DEL", text)
    out["kwh_received"] = _kwh("RCVD|REC", text)
    out["kwh_net"] = _kwh("NET", text)
    if out["kwh_received"] is None and (out["kwh_net"] is not None or re.search(r"Net Metering", text)):
        raise BillPDFError("This is a net metering bill, but the kWh sent to the grid (RCVD) couldn't be found on it")
    return out


def parse_text(text: str) -> dict:
    """The charges and figures printed on a bill, from pdftotext -layout output.
    Raises BillPDFError when the charges can't be found or don't add up."""
    lines = text.splitlines()
    # Followed only by its amount: not the glossary's "Customer Charge", nor
    # the "Customer Charge Reversal" adjustment on the September 2026 bill
    starts = [i for i, ln in enumerate(lines) if re.search(rf"Customer Charge\s+{_AMOUNT}\s*$", ln)]
    if not starts:
        raise BillPDFError("No \"Customer Charge\" line in the bill PDF; its layout may have changed")
    items, sections = [], []
    for n, start in enumerate(starts):
        found, total = _parse_charges(lines, start)
        items += found
        # A section's meter table is between the previous section's charges and its own
        above = "\n".join(lines[starts[n - 1] if n else 0:start])
        sections.append({**_parse_meter(above), "total": total, "n_items": len(found)})
    if len(sections) == 1:
        # The older layout may print the meter table elsewhere on the page
        sections[0].update(_parse_meter(text))
    total = round(sum(s["total"] for s in sections), 2)

    out = {"items": items, "total": total, "sections": sections}
    m = re.search(rf"Current Billing Charges\s+({_AMOUNT})", text)
    out["current_charges"] = _money(m[1]) if m else None
    if out["current_charges"] is not None and abs(out["current_charges"] - total) >= 0.005:
        raise BillPDFError(f"The bill's {len(sections)} section(s) add up to ${total:.2f}, not the printed "
                           f"current charges ${out['current_charges']:.2f}")
    # A credit or fee on the account outside the charges (e.g. (7.83) on the
    # September 2026 bill): it's part of what this bill cost, so it's added
    # as a line and to amount
    m = re.search(rf"Adjustments(?:/Misc Fees)?\s+({_AMOUNT})", text)
    out["adjustments"] = _money(m[1]) if m else 0.0
    if out["adjustments"]:
        items.append({"description": "Adjustments", "quantity": None, "rate": None,
                      "amount": out["adjustments"], "raw_text": f"Adjustments  {out['adjustments']:.2f}"})
    out["amount"] = round((out["current_charges"] or total) + out["adjustments"], 2)
    m = re.search(rf"Billing Date\s*:?\s+({_DATE})", text, re.I)
    out["billing_date"] = _iso(m[1]) if m else None
    out["period_start"] = min((s["period_start"] for s in sections if s["period_start"]), default=None)
    out["period_end"] = max((s["period_end"] for s in sections if s["period_end"]), default=None)
    for k in ("kwh_delivered", "kwh_received"):
        found = [s[k] for s in sections if s[k] is not None]
        out[k] = sum(found) if found else None
    return out


def parse_pdf(pdf: bytes) -> dict:
    return parse_text(pdf_text(pdf))
