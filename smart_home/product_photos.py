"""Product pictures, photographed in the iOS app.

Product photos are taken together with a receipt: the products from a
shopping trip are photographed around the time its receipt is scanned. A
photo is paired with a receipt scanned (uploaded) within RECEIPT_WINDOW
before it; if there isn't one, or it's still being read, the photo waits
(status 'waiting') and is paired with the next receipt that finishes
scanning. Waiting photos are matched one at a time once it does.

Most photos are taken when the app asks for one of a receipt item right after
the receipt is scanned; those are assigned to that product directly.

Every photo is read by the local vision model (the same service delegator task
that reads receipts), which "info-scrapes" the package: the product's name,
brand, net weight or count, any price tag, the UPC. That reading is kept on
the photo (info_json) as a draft that can be corrected on the Product Photos
page and then copied to the product with "Use" (name, quantity and unit).

A photo that doesn't have a product yet (taken from the Products tab) is also
matched in the same model call: it's given the products on its receipt that
don't have a picture yet (their names, the text printed for them on receipts,
and the stores they were bought at), and picks the one the photo shows, or
says none of them match. Either way the photo can be moved to another product
by hand, which is also how an unmatched photo gets a product.

A product has several photos, one per part of the package (KINDS): the
label on the front, the Nutrition Facts panel and where the net weight is
printed. The app takes them together, for one item bought recently that has no
picture yet (needing_photos); those come with their product and kind, so no
matching is needed, and what's read from them is copied to the product right
away (apply_info; nutrition photos fill product_nutrition). A product's
picture is its newest front photo (kind 'front', or NULL from before kinds).

Since the app's free-form capture, an item is photographed as a set: as many
photos as wanted, of any part of the package (the first, the front, is its
picture). Those photos are marked `together` and aren't read one at a time:
a little after the last one arrives, every photo of the product is sent to
the model in one call (read_label), which fills in whatever it can find on
any of them: the package info, the Nutrition Facts, the ingredients and the
expiration date. What it found is copied to the product; the facts it
couldn't find (FACTS) are kept in product_labels and shown on the product.

Photos are saved next to the database in product_photos/.
"""
from __future__ import annotations

import base64
import datetime
import json
import os
import re
import sqlite3
import threading

from smart_home import delegated, receipts

AI_TASK = receipts.AI_TASK

# The parts of a package a photo can show. A product's picture is its newest
# front photo; photos from before kinds existed have kind NULL, i.e. 'front'.
KINDS = ["front", "nutrition", "net_weight", "other"]
# SQL: the photo aliased `ph` is a front photo
FRONT_SQL = "COALESCE(ph.kind, 'front') = 'front'"
# Products bought within this many days that have no picture are listed for
# photographing; older ones never get one unless they're bought again.
RECENT_DAYS = 14
# Lines that aren't a product to photograph: fees, deposits and shipping, and
# restaurant meals (by their receipt category)
NOT_PRODUCT_CATEGORIES = ("Fees & Deposits", "Dining Out")
# Fuel pumped into a vehicle isn't photographed either
is_motor_fuel = receipts.is_motor_fuel

# What's read off the package. These are also the fields of info_json, which
# can be edited before "Use" copies name, quantity and unit to the product.
INFO_FIELDS = ["name", "brand", "size_text", "quantity", "unit", "count", "storage", "storage_text",
               "price", "price_text", "upc", "other_text"]
# How a product is kept before it's opened
STORAGE = ["frozen", "refrigerated", "shelf"]

_INFO_PROPERTIES = {
    "name": {"type": "string", "maxLength": 120},
    "brand": {"type": ["string", "null"], "maxLength": 60},
    "size_text": {"type": ["string", "null"], "maxLength": 100},
    "quantity": {"type": ["number", "null"]},
    "unit": {"type": ["string", "null"], "enum": receipts.PACKAGE_UNITS + [None]},
    "count": {"type": ["integer", "null"]},
    "storage": {"type": ["string", "null"], "enum": STORAGE + [None]},
    "storage_text": {"type": ["string", "null"], "maxLength": 100},
    "price": {"type": ["number", "null"]},
    "price_text": {"type": ["string", "null"], "maxLength": 100},
    "upc": {"type": ["string", "null"], "maxLength": 20},
    "other_text": {"type": ["string", "null"], "maxLength": 300},
    "notes": {"type": ["string", "null"], "maxLength": 300},
}

_PROMPT = f"""This is a photo of a grocery or household product, taken at home. Read what's printed on it (the package, and any price tag or sticker) for a household product list.

- name: the product as a person would name it on a shopping list: brand, product, and flavor or variety, without the size (e.g. "Red Baron Classic Crust Supreme Pizza", "Great Value 2% Milk").
- brand: the brand alone (e.g. "Red Baron"), or null if none is visible.
- size_text: every size printed, exactly as printed: net weight or volume and any count (e.g. "130 PIZZA ROLLS NET WT 4.06 LB (1.84kg)", "NET WT 22.3 OZ (632g)", "12 FL OZ"), or null if not visible.
- A package often prints both a count and a net weight (e.g. "130 count" and "1.84 kg"): record both, the weight in quantity and unit and the count in count.
- quantity and unit: the net weight or volume of one package. Units are {", ".join(receipts.PACKAGE_UNITS)}: a weight in oz (use lb only if it's printed only in pounds; convert grams and kilograms to oz: 1 kg = 35.27 oz), fluid ounces as oz. Only if no weight or volume is printed, use the count with unit "ea". Null for both if no size is visible.
- count: how many pieces or items are in the package, as printed (e.g. "130 CT", "24 rolls", "12 cans" gives 130, 24, 12), even when a net weight is printed too; null if no count is printed.
- storage: how it's kept before it's opened. "frozen" if the package says "keep frozen" (or similar) or it's clearly a frozen food; "refrigerated" if it says "keep refrigerated", "perishable, keep cold" or similar, or it's clearly a fresh chilled food (milk, deli salad, raw meat); "shelf" if it's kept at room temperature (canned, boxed, dry goods), including ones that only say "refrigerate after opening". Null if you can't tell.
- storage_text: any storage instruction exactly as printed (e.g. "KEEP FROZEN", "KEEP REFRIGERATED", "REFRIGERATE AFTER OPENING"), or null if none is visible.
- price: the price on a shelf tag, sticker or printed price in the photo, in dollars; null if there is none. price_text: that tag as printed, including any unit price (e.g. "$3.98  24.9¢/oz"), or null.
- upc: the barcode number, digits only, if its digits are readable; otherwise null.
- other_text: other details worth keeping that are printed prominently, e.g. "Family Size", "Organic", "Gluten free", servings; or null.
- notes: one short sentence on anything uncertain (e.g. the size was partly hidden), otherwise null.
"""

_MATCH_PROMPT = """
Also say which of the products below this is. They were bought on the receipt this photo was taken with and don't have a picture yet. Each has an id, a name, and the text the store printed for it on the receipt (often abbreviated, e.g. "GV 2% MLK GAL" is Great Value 2% milk, 1 gallon; "RB CL SUPR" is Red Baron Classic Supreme pizza).

- product_id: the id of the product in the list that this is. Brand, variety and size should agree; a different flavor or variety of the same brand is a different product. Use null if none of them is clearly this product; a wrong match is worse than none. Mention it in notes if two could both be it.

Products:
"""


# A Nutrition Facts panel, per serving: these are also product_nutrition's columns
NUTRITION_FIELDS = [
    ("serving_size_text", "Serving size", None), ("serving_size_g", "Serving size", "g"),
    ("servings_per_container", "Servings per container", None), ("calories", "Calories", None),
    ("total_fat_g", "Total fat", "g"), ("saturated_fat_g", "Saturated fat", "g"), ("trans_fat_g", "Trans fat", "g"),
    ("cholesterol_mg", "Cholesterol", "mg"), ("sodium_mg", "Sodium", "mg"),
    ("total_carbohydrate_g", "Total carbohydrate", "g"), ("dietary_fiber_g", "Dietary fiber", "g"),
    ("total_sugars_g", "Total sugars", "g"), ("added_sugars_g", "Added sugars", "g"), ("protein_g", "Protein", "g"),
    ("vitamin_d_mcg", "Vitamin D", "mcg"), ("calcium_mg", "Calcium", "mg"), ("iron_mg", "Iron", "mg"),
    ("potassium_mg", "Potassium", "mg"),
]
NUTRITION_KEYS = [k for k, _, _ in NUTRITION_FIELDS]

# Facts are kept for one whole item (a whole pizza, not the "1/2 Pizza"
# serving printed): the model says which column it read and what fraction of
# an item the printed serving is, and whole_unit() scales the rest.
_WHOLE_UNIT_RULES = """- serving_fraction: the printed serving size as a fraction of one whole item, when the serving is part of an item: "1/2 Pizza" is 0.5, "1/4 Cake" is 0.25, "1/3 Bar" is 0.333. Use 1 when it isn't a part of one item (e.g. "2/3 cup", "1 slice", "3 cookies", "1 Pizza").
- whole_item: when serving_fraction is under 1, one whole item as a serving size would print it (e.g. "1 Pizza"); otherwise null.
- amounts_column: which column the amounts below are read from. When serving_fraction is under 1 and the panel has a column for one whole item (e.g. "Per Pizza"), read that column and answer "whole". Otherwise read the first "per serving" column (as packaged, when there's also an as-prepared column) and answer "serving". Never mix columns."""

_NUTRITION_PROMPT = f"""This is a photo of the Nutrition Facts panel on a grocery product. Read it exactly.

- serving_size_text: the serving size exactly as printed (e.g. "2/3 cup (55g)", "1/2 Pizza (152g)").
- serving_size_g: the serving's weight in grams if printed (e.g. 55), or its volume in mL if only that is printed; otherwise null.
- servings_per_container: the number of servings per container as printed ("about 8" is 8); null if not printed.
{_WHOLE_UNIT_RULES}
- calories: calories, from the column amounts_column names.
- The rest are amounts from that column in the unit their name ends with: grams (_g), milligrams (_mg) or micrograms (_mcg). Use the amount printed, not the % Daily Value; "less than 1g" is 0.5, "0g" is 0. If only a % Daily Value is printed for a vitamin or mineral, leave it null.
- Use null for anything not on the panel or not readable. Never guess.
- notes: one short sentence on anything uncertain (e.g. part of the panel is cut off or blurry), otherwise null.
"""

_NUTRITION_PROPERTIES = {
    "serving_size_text": {"type": ["string", "null"], "maxLength": 100},
    "serving_size_g": {"type": ["number", "null"]},
    "servings_per_container": {"type": ["number", "null"]},
    "serving_fraction": {"type": ["number", "null"]},
    "whole_item": {"type": ["string", "null"], "maxLength": 60},
    "amounts_column": {"type": "string", "enum": ["serving", "whole"]},
    **{k: {"type": ["number", "null"]} for k in NUTRITION_KEYS
       if k not in ("serving_size_text", "serving_size_g", "servings_per_container")},
    "notes": {"type": ["string", "null"], "maxLength": 300},
}


def whole_unit(data: dict) -> dict:
    """The nutrition facts (NUTRITION_KEYS) for one whole item from a model
    reading: when the printed serving is part of an item ("1/2 Pizza"), the
    serving becomes the whole item, and the amounts are scaled up unless they
    were read from the panel's whole-item column."""
    facts = {k: data.get(k) for k in NUTRITION_KEYS}
    frac = data.get("serving_fraction")
    if not isinstance(frac, (int, float)) or not 0.05 <= frac < 0.99:
        return facts
    scale = 1 / frac
    g, per = facts.get("serving_size_g"), facts.get("servings_per_container")
    if g is not None:
        facts["serving_size_g"] = round(g * scale)
    if per is not None:
        facts["servings_per_container"] = round(per * frac, 2)
    item = (data.get("whole_item") or "").strip() or "1 whole item"
    printed = facts.get("serving_size_text")
    facts["serving_size_text"] = (f"{item} ({facts['serving_size_g']:g}g)" if g is not None else item) + \
        (f", printed as {printed}" if printed else "")
    if data.get("amounts_column") != "whole":
        for k in NUTRITION_KEYS:
            if k in ("serving_size_text", "serving_size_g", "servings_per_container") or facts.get(k) is None:
                continue
            v = facts[k] * scale
            facts[k] = round(v) if k == "calories" else round(v, 1)
    return facts


_NUM = r"(\d+(?:\.\d+)?|\.\d+)"
# Spelled-out units to the abbreviations parse_size looks for
_UNIT_WORDS = [
    (r"FL\.?\s*OZ\.?|FLUID\s+OUNCES?", "FLOZ"), (r"OUNCES?|OZS?\.?", "OZ"), (r"POUNDS?|LBS?\.?", "LB"),
    (r"KILOGRAMS?|KGS?", "KG"), (r"GRAMS?|GR?", "G"), (r"MILLILITERS?|MILLILITRES?|ML", "ML"),
    (r"LITERS?|LITRES?|LTR?", "L"), (r"GALLONS?|GAL", "GAL"), (r"QUARTS?|QTS?", "QT"), (r"PINTS?|PTS?", "PT"),
]
# In order of preference: a US size as printed beats a converted metric one
_TO_OZ = {"GAL": 128, "QT": 32, "PT": 16, "KG": 1000 / 28.349523125, "G": 1 / 28.349523125,
          "L": 1000 / 29.5735295625, "ML": 1 / 29.5735295625}


def parse_size(text: str | None, _net: bool = True) -> tuple[float, str] | None:
    """Net weight or volume from a size as printed, e.g. "NET WT 32 OZ (2 LB) 908g"
    gives (32, "oz"). The model reads the label well but often gets the number
    or the conversion wrong, so this does it instead. An ounce figure as
    printed is preferred; "1 LB 6.3 OZ" is 22.3 oz; a size printed only in
    pounds stays in lb; grams, kilograms, liters etc. are converted to oz.
    The size after "NET" wins over one printed before it: "4 - 10.7 OZ NET
    WT 42.8 OZ" (one of four pizzas, then the package) is 42.8 oz."""
    import re
    if not text:
        return None
    net = re.search(r"\bNET\b", text, re.I) if _net else None
    if net and net.start() > 0:
        found = parse_size(text[net.start():], _net=False)
        if found:
            return found
    t = re.sub(r"(?<=\d),(?=\d{3})", "", text.upper())
    # Fractions: "1 1/2 LB" is 1.5, "1/2 GAL" is 0.5
    t = re.sub(r"(?:(\d+)\s+)?(\d+)\s*/\s*(\d+)",
               lambda m: f"{int(m.group(1) or 0) + int(m.group(2)) / int(m.group(3)):g}"
               if int(m.group(3)) else m.group(0), t)
    # Numbers stuck to a unit ("908G") and words become "908 G". One pass, so
    # an abbreviation already written isn't matched again ("KG" as "K G").
    alts = "|".join(f"(?P<u{i}>{pat})" for i, (pat, _) in enumerate(_UNIT_WORDS))
    t = re.sub(rf"(?<=[\d\s(])(?:{alts})(?![A-Z])",
               lambda m: " " + _UNIT_WORDS[int(m.lastgroup[1:])][1] + " ", t)
    found = {}
    def first(unit: str):
        m = re.search(rf"{_NUM}\s*{unit}\b", t)
        return float(m.group(1)) if m else None
    compound = re.search(rf"{_NUM}\s*LB\s*{_NUM}\s*OZ\b", t)
    if compound:
        lb_oz = float(compound.group(1)) * 16 + float(compound.group(2))
        t = t[:compound.start()] + " " + t[compound.end():]   # its "6.3 OZ" isn't the net weight
    oz = first("OZ")
    if oz:
        return oz, "oz"
    if compound:
        return round(lb_oz, 2), "oz"
    lb = first("LB")
    if lb:
        return lb, "lb"
    floz = first("FLOZ")
    if floz:
        return floz, "oz"
    for unit, factor in _TO_OZ.items():
        v = first(unit)
        if v:
            return round(v * factor, 1), "oz"
    return None


def parse_count(text: str | None) -> int | None:
    """A count printed in the size, e.g. "130 CT" or "24 COUNT"."""
    import re
    m = re.search(r"(\d+)\s*-?\s*(?:CT|COUNT|PK|PACK)\b", (text or "").upper())
    return int(m.group(1)) if m else None


class PhotoError(Exception):
    pass


RECEIPT_WINDOW = datetime.timedelta(hours=1)

_running: set[int] = set()
_running_lock = threading.Lock()
# Held while pairing photos with receipts, so a photo uploaded just as a
# receipt finishes is never left waiting
_pair_lock = threading.Lock()
# Photos are matched one at a time: the GPU runs one model call at a time
# anyway, and two photos can't both claim the same product
_match_lock = threading.Lock()


def image_dir(db_path: str) -> str:
    d = os.path.join(os.path.dirname(os.path.abspath(db_path)), "product_photos")
    os.makedirs(d, exist_ok=True)
    return d


def is_running(photo_id: int) -> bool:
    """Being read: on its own, or with its product's other photos."""
    with _running_lock:
        if photo_id in _running:
            return True
    with _label_lock:
        return any(photo_id in ids for ids in _label_photos.values())


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


HEIC_TYPES = {"image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence"}
_HEIC_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"}


def is_heic(image: bytes) -> bool:
    """An HEIC/HEIF file (an ISO media file with an HEIF brand), whatever type
    the browser called it (it often sends no type for one)."""
    return len(image) >= 12 and image[4:8] == b"ftyp" and image[8:12] in _HEIC_BRANDS


def heic_to_jpeg(image: bytes) -> bytes:
    """iPhone photos are HEIC; browsers can't show them and the model wants
    JPEG, so they're converted (turned upright) when uploaded."""
    import io
    try:
        import pillow_heif
        from PIL import Image, ImageOps
    except ImportError as e:
        raise PhotoError(f"Can't convert HEIC images: {e} (pip install pillow-heif)")
    pillow_heif.register_heif_opener()
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(image)))
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=92)
    except Exception as e:
        raise PhotoError(f"Could not read the HEIC image: {e}")
    return out.getvalue()


def save_upload(db_path: str, image: bytes, media_type: str, kind: str | None = None,
                together: bool = False) -> int:
    """Store the photo and create a 'processing' row. Returns its id.
    `together`: one of a set read with the product's other photos."""
    if media_type in HEIC_TYPES or is_heic(image):
        image, media_type = heic_to_jpeg(image), "image/jpeg"
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(media_type)
    if ext is None:
        raise PhotoError(f"Unsupported image type {media_type!r}; send JPEG, PNG, WebP or HEIC")
    if kind is not None and kind not in KINDS:
        raise PhotoError(f"kind must be one of: {', '.join(KINDS)}")
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        pid = conn.execute(
            "INSERT INTO product_photos (uploaded_at, status, image_path, media_type, kind, together) "
            "VALUES (?, 'processing', '', ?, ?, ?)",
            (_now(), media_type, kind, 1 if together else None),
        ).lastrowid
        path = os.path.join(image_dir(db_path), f"{pid}.{ext}")
        with open(path, "wb") as f:
            f.write(image)
        conn.execute("UPDATE product_photos SET image_path=? WHERE id=?", (path, pid))
        conn.commit()
        return pid
    finally:
        conn.close()


def candidates(conn: sqlite3.Connection, receipt_id: int | None = None) -> list[dict]:
    """Products without a picture, minus savings/coupon lines (negative price).
    With receipt_id, only the products on that receipt."""
    rows = conn.execute("""
        SELECT p.id, p.name,
               (SELECT GROUP_CONCAT(t, ' | ') FROM (SELECT DISTINCT i.raw_text AS t FROM receipt_items i
                    WHERE i.product_id = p.id AND i.raw_text IS NOT NULL)) AS printed,
               (SELECT GROUP_CONCAT(DISTINCT r.merchant) FROM receipt_items i JOIN receipts r ON r.id = i.receipt_id
                    WHERE i.product_id = p.id) AS stores,
               (SELECT ROUND(i.total_price / CASE WHEN i.unit = 'ea' AND i.quantity > 0 THEN i.quantity ELSE 1 END, 2) FROM receipt_items i WHERE i.product_id = p.id
                    ORDER BY i.id DESC LIMIT 1) AS last_price
        FROM products p
        WHERE p.id NOT IN (SELECT ph.product_id FROM product_photos ph
                           WHERE ph.product_id IS NOT NULL AND {front})
          AND (? IS NULL OR p.id IN (SELECT product_id FROM receipt_items WHERE receipt_id = ?))
        ORDER BY p.name COLLATE NOCASE
    """.format(front=FRONT_SQL), (receipt_id, receipt_id)).fetchall()
    return [{"id": r[0], "name": r[1], "printed": r[2], "stores": r[3]}
            for r in rows if r[4] is None or r[4] >= 0]


def _ask(image: bytes, cands: list[dict]) -> dict:
    """Read the package; with cands, also pick which of them it is (product_id)."""
    image = receipts._shrink_for_model(image)
    props = dict(_INFO_PROPERTIES)
    prompt = _PROMPT
    if cands:
        lines = "\n".join(
            f'- id {c["id"]}: {c["name"]}'
            + (f' (printed as {c["printed"]})' if c["printed"] else "")
            + (f' [{c["stores"]}]' if c["stores"] else "")
            for c in cands
        )
        prompt += _MATCH_PROMPT + lines
        # Only an id from the list (or null) is a valid answer
        props["product_id"] = {"type": ["integer", "null"], "enum": [c["id"] for c in cands] + [None]}
    return _call_model(image, prompt, props)


def _ask_nutrition(image: bytes) -> dict:
    return _call_model(receipts._shrink_for_model(image), _NUTRITION_PROMPT, dict(_NUTRITION_PROPERTIES))


def _call_model(image: bytes | list[bytes], prompt: str, props: dict) -> dict:
    """One model call over one image, or several (a list) read together."""
    import httpx

    images = image if isinstance(image, list) else [image]

    schema = {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
    try:
        resp = httpx.post(
            f"{delegated.SERVICE_DELEGATOR_URL}/api/ask",
            json={
                "task": AI_TASK,
                "project": "smart-home",
                "prompt": prompt,
                "images": [base64.standard_b64encode(im).decode("ascii") for im in images],
                "json_schema": schema,
            },
            timeout=900.0,
        )
    except httpx.HTTPError as e:
        raise PhotoError(f"Could not reach the service delegator at {delegated.SERVICE_DELEGATOR_URL}: {e}")
    try:
        body = resp.json()
    except ValueError:
        raise PhotoError(f"Service delegator returned HTTP {resp.status_code}: {resp.text[:300]}")
    if resp.status_code != 200:
        notes = "; ".join(body.get("notes") or [])
        raise PhotoError((body.get("error") or f"Service delegator returned HTTP {resp.status_code}")
                         + (f" ({notes})" if notes else ""))
    text = body.get("text") or ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise PhotoError(f"Unparseable response from {body.get('model')}: {text[:200]}")


def process(db_path: str, photo_id: int, match: bool = True) -> None:
    """Read one photo, and match it to a product on its receipt if it has none
    (and `match`). A nutrition photo's panel is read into its product's
    nutrition facts; any other photo's package info is read, and copied to its
    product if the app took it for that product with a kind (apply_info).
    Records the outcome on its row. Callers queue it with _run_in_background,
    which marks it running."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        row = conn.execute("SELECT image_path, receipt_id, product_id, kind FROM product_photos WHERE id=?",
                           (photo_id,)).fetchone()
        if row is None:
            raise PhotoError(f"Photo {photo_id} not found")
        path, rid, current, kind = row
        match = match and current is None and kind != "nutrition"
        conn.execute("UPDATE product_photos SET info_status='reading', info_error=NULL WHERE id=?", (photo_id,))
        if match:
            conn.execute("UPDATE product_photos SET status='processing', error=NULL WHERE id=?", (photo_id,))
        conn.commit()
        try:
            with open(path, "rb") as f:
                image = f.read()
            if kind == "nutrition":
                _read_nutrition(conn, photo_id, current, image)
                return
            cands = candidates(conn, rid) if match and rid is not None else []
            data = _ask(image, cands)
            info = {k: data.get(k) for k in INFO_FIELDS}
            # Work the net weight out from the size as printed rather than trust the model's arithmetic
            size = parse_size(info.get("size_text"))
            if size:
                info["quantity"], info["unit"] = size
            if info.get("count") is None:
                info["count"] = parse_count(info.get("size_text"))
            conn.execute(
                "UPDATE product_photos SET info_json=?, info_status='done', info_error=NULL, model_seen=?, "
                "model_notes=?, processed_at=? WHERE id=?",
                (json.dumps(info), info.get("name"), data.get("notes"), _now(), photo_id))
            if match:
                _record_match(conn, photo_id, rid, cands, data)
            elif current is not None and kind in AUTO_APPLY:
                if apply_info(conn, current, info, AUTO_APPLY[kind]):
                    conn.execute("UPDATE product_photos SET info_used_at=? WHERE id=?", (_now(), photo_id))
        except Exception as e:
            msg = str(e) if isinstance(e, PhotoError) else f"{type(e).__name__}: {e}"
            conn.execute("UPDATE product_photos SET info_status='error', info_error=?, processed_at=? WHERE id=?",
                         (msg, _now(), photo_id))
            if match:
                conn.execute("UPDATE product_photos SET status='error', error=? WHERE id=?", (msg, photo_id))
            raise
        finally:
            conn.commit()
    finally:
        conn.close()
        with _running_lock:
            _running.discard(photo_id)


def _read_nutrition(conn: sqlite3.Connection, photo_id: int, product_id: int | None, image: bytes) -> None:
    """Read a Nutrition Facts panel onto the photo (info_json) and, if it has
    a product, make it that product's nutrition facts (replacing any edits:
    reading again is asked for)."""
    data = _ask_nutrition(image)
    facts = whole_unit(data)
    if facts.get("calories") is None:
        # A panel cut off or unreadable: keep the product's facts as they are
        conn.execute("UPDATE product_photos SET info_json=?, info_status='error', info_error=?, model_notes=?, "
                     "processed_at=? WHERE id=?",
                     (json.dumps(facts), "No calories could be read from this photo, so the product's nutrition "
                      "facts weren't changed" + (f" ({data['notes']})" if data.get("notes") else ""),
                      data.get("notes"), _now(), photo_id))
        return
    conn.execute("UPDATE product_photos SET info_json=?, info_status='done', info_error=NULL, model_notes=?, "
                 "processed_at=? WHERE id=?", (json.dumps(facts), data.get("notes"), _now(), photo_id))
    if product_id is not None:
        save_nutrition(conn, product_id, facts, photo_id=photo_id, notes=data.get("notes"))
        conn.execute("UPDATE product_photos SET info_used_at=? WHERE id=?", (_now(), photo_id))


def save_nutrition(conn: sqlite3.Connection, product_id: int, facts: dict, photo_id: int | None = None,
                   notes: str | None = None, edited: bool = False) -> None:
    """Replace a product's nutrition facts (photo_id: the photo they were read
    from), or with `edited`, change just the fields given."""
    now = _now()
    exists = conn.execute("SELECT 1 FROM product_nutrition WHERE product_id=?", (product_id,)).fetchone()
    if edited and exists:
        sets = ", ".join(f"{k}=?" for k in facts)
        conn.execute(f"UPDATE product_nutrition SET {sets}{', ' if sets else ''}edited_at=?, updated_at=? "
                     "WHERE product_id=?", (*facts.values(), now, now, product_id))
        return
    cols = {k: facts.get(k) for k in NUTRITION_KEYS}
    conn.execute(f"INSERT OR REPLACE INTO product_nutrition (product_id, photo_id, updated_at, edited_at, notes, "
                 f"{', '.join(cols)}) VALUES (?, ?, ?, ?, ?, {', '.join('?' * len(cols))})",
                 (product_id, photo_id, now, now if edited else None, notes, *cols.values()))


def clean_nutrition(data: dict) -> tuple[dict, str | None]:
    """Validate edited nutrition fields (a subset of NUTRITION_KEYS). Returns (fields, error)."""
    out = {}
    for k, v in data.items():
        if k not in NUTRITION_KEYS:
            return {}, f"Unknown field {k!r}"
        if k == "serving_size_text":
            out[k] = (str(v).strip() if v is not None else "") or None
            continue
        if v in (None, ""):
            out[k] = None
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            return {}, f"{k} must be a number"
        if f < 0:
            return {}, f"{k} can't be negative"
        out[k] = f
    return out, None


# What's copied to the product from a photo the app took for it, by kind: the
# front label gives the name and storage (and the size, when it's printed
# there); the net weight photo gives only the size. Read in the order taken,
# so the net weight photo (taken after the label) has the last word on size.
# Printed details kept on the product as text
PACKAGE_TEXT_FIELDS = ("brand", "size_text", "upc", "other_text")
AUTO_APPLY = {
    "front": ("name", "quantity", "count", "storage", *PACKAGE_TEXT_FIELDS),
    "net_weight": ("quantity", "count"),
}


def apply_info(conn: sqlite3.Connection, product_id: int, info: dict,
               fields=("name", "quantity", "count", "storage", *PACKAGE_TEXT_FIELDS)) -> list[str]:
    """Copy what was read off a package (already cleaned) to its product: the
    name (renaming every receipt-item pointing to it), net weight (quantity
    and unit), count and storage. Fields read as empty don't change the
    product. Returns the fields changed."""
    now = _now()
    changed = []
    if "name" in fields and info.get("name"):
        conn.execute("UPDATE products SET name=?, updated_at=? WHERE id=?", (info["name"], now, product_id))
        conn.execute("UPDATE receipt_items SET description=? WHERE product_id=?", (info["name"], product_id))
        changed.append("name")
    if "quantity" in fields and info.get("quantity") is not None and info.get("unit") in receipts.PACKAGE_UNITS \
            and info["quantity"] > 0:
        conn.execute("UPDATE products SET quantity=?, unit=?, updated_at=? WHERE id=?",
                     (info["quantity"], info["unit"], now, product_id))
        changed.append("quantity")
    if "count" in fields and info.get("count") is not None:
        conn.execute("UPDATE products SET count=?, updated_at=? WHERE id=?", (info["count"], now, product_id))
        changed.append("count")
    if "storage" in fields and info.get("storage") in STORAGE:
        conn.execute("UPDATE products SET storage=?, updated_at=? WHERE id=?", (info["storage"], now, product_id))
        changed.append("storage")
    for k in PACKAGE_TEXT_FIELDS:
        if k in fields and info.get(k):
            conn.execute(f"UPDATE products SET {k}=?, updated_at=? WHERE id=?", (info[k], now, product_id))
            changed.append(k)
    return changed


def _record_match(conn: sqlite3.Connection, photo_id: int, rid: int | None, cands: list[dict], data: dict) -> None:
    pid = data.get("product_id")
    if pid not in {c["id"] for c in cands}:
        pid = None
    claimed = 0
    if pid:
        # Only claim the product if it still has no picture: another photo
        # may have taken it while the model ran. Never cover an existing picture.
        claimed = conn.execute(
            "UPDATE product_photos SET status='matched', product_id=?, match_source='model', model_product_id=? "
            "WHERE id=? AND NOT EXISTS (SELECT 1 FROM product_photos o WHERE o.product_id=? AND o.id != ? "
            "AND COALESCE(o.kind, 'front') = 'front')",
            (pid, pid, photo_id, pid, photo_id),
        ).rowcount
    if claimed:
        return
    if pid:
        why = "That product got a picture from another photo while this one was being read"
    elif rid is None:
        why = "Not paired with a receipt, so there was nothing to match it to"
    elif not cands:
        why = f"Every product on receipt {rid} already has a picture"
    else:
        why = None
    notes = data.get("notes")
    if why:
        notes = f"{why}. {notes}" if notes else why + "."
    conn.execute(
        "UPDATE product_photos SET status='unmatched', product_id=NULL, match_source=NULL, "
        "model_product_id=?, model_notes=? WHERE id=?", (pid, notes, photo_id))


def _run_in_background(db_path: str, photo_ids: list[int], match: bool = True) -> None:
    def _bg():
        for photo_id in photo_ids:
            with _match_lock:
                try:
                    process(db_path, photo_id, match)
                except Exception as e:
                    # Also recorded on the photo's row and shown in the app
                    print(f"Product photo {photo_id} reading failed: {e}", flush=True)

    # Marked running now, so the photos don't look interrupted while queued
    with _running_lock:
        busy = _running.intersection(photo_ids)
        if busy:
            raise PhotoError(f"Photo {min(busy)} is already being read")
        _running.update(photo_ids)
    threading.Thread(target=_bg, daemon=True).start()


def _queue(conn: sqlite3.Connection, photo_ids: list[int], match: bool = True) -> None:
    """Mark photos as queued for reading (and matching, for those without a product)."""
    for i in photo_ids:
        conn.execute("UPDATE product_photos SET info_status='reading', info_error=NULL WHERE id=?", (i,))
        if match:
            conn.execute("UPDATE product_photos SET status='processing', error=NULL "
                         "WHERE id=? AND product_id IS NULL", (i,))
    conn.commit()


def start(db_path: str, photo_id: int, match: bool = True) -> None:
    """Read a new (or re-read) photo. One without a product (and `match`) is
    paired with its receipt and matched too, or left waiting for the next
    receipt. A re-read photo keeps the receipt it had."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        with _pair_lock:
            row = conn.execute("SELECT uploaded_at, receipt_id, product_id, kind, together FROM product_photos "
                               "WHERE id=?", (photo_id,)).fetchone()
            if row is None:
                raise PhotoError(f"Photo {photo_id} not found")
            uploaded, rid, current, kind, together = row
            if together and current is not None:
                # Read again with the product's other photos, right away
                schedule_label_read(db_path, current, delay=0)
                return
            # A Nutrition Facts panel says nothing about which product it is
            match = match and current is None and kind != "nutrition"
            if match and rid is None:
                since = (datetime.datetime.strptime(uploaded, "%Y-%m-%d %H:%M:%S")
                         - RECEIPT_WINDOW).strftime("%Y-%m-%d %H:%M:%S")
                recent = conn.execute(
                    "SELECT id, status FROM receipts WHERE kind='receipt' AND image_path != '' "
                    "AND uploaded_at BETWEEN ? AND ? ORDER BY uploaded_at DESC LIMIT 1",
                    (since, uploaded)).fetchone()
                if recent is None or recent[1] != "done":
                    # None yet, or still being read: on_receipt_scanned picks it up
                    conn.execute("UPDATE product_photos SET status='waiting', error=NULL, product_id=NULL, "
                                 "match_source=NULL WHERE id=?", (photo_id,))
                    conn.commit()
                    return
                rid = recent[0]
                conn.execute("UPDATE product_photos SET receipt_id=? WHERE id=?", (rid, photo_id))
            _queue(conn, [photo_id], match)
        _run_in_background(db_path, [photo_id], match)
    finally:
        conn.close()


def assign_taken_for(db_path: str, photo_id: int, product_id: int, receipt_id: int | None,
                     together: bool = False) -> None:
    """The app took this photo for this product (match_source 'receipt'), so
    it's that product's: no model matching. A front photo becomes its picture
    (the newest front photo is). Then it's read: on its own, or (`together`)
    with the product's other photos once the rest of its set has arrived."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        with _pair_lock:
            conn.execute(
                "UPDATE product_photos SET status='matched', product_id=?, match_source='receipt', receipt_id=?, "
                "processed_at=? WHERE id=?", (product_id, receipt_id, _now(), photo_id))
            conn.commit()
    finally:
        conn.close()
    if together:
        schedule_label_read(db_path, product_id)
    else:
        start(db_path, photo_id, match=False)


def needing_photos(conn: sqlite3.Connection, days: int = RECENT_DAYS) -> list[dict]:
    """Products bought in the last `days` (on a scanned receipt) that still
    need photos, most recently bought first, with the receipt they were last
    bought on, the photos they already have (photo_kinds), and:
      - missing_facts: the FACTS not found on any of its photos yet (as
        {key, title}): its net weight, and for groceries its Nutrition Facts,
        ingredients and expiration date. A product without a picture has
        all of them.
      - missing: for older versions of the app, the kinds of photo to take
        (a label, if it has no picture; Nutrition Facts and net weight).
      - label_error: why reading its photos together failed, if it did.
    A product is listed while it has no picture or something is missing,
    except while its photos are being read.
    Savings/coupon lines (not a positive price) aren't products. Older
    products aren't listed: they come back when they're bought again. Lines
    that aren't products aren't listed either: fees and deposits, restaurant
    meals (NOT_PRODUCT_CATEGORIES) and vehicle fuel."""
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    day = "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10))"
    rows = conn.execute(f"""
        SELECT p.id, p.name, p.zone, i.raw_text, i.receipt_id, r.merchant, {day} AS day, i.category, i.description,
               EXISTS (SELECT 1 FROM product_photos ph WHERE ph.product_id = p.id AND {FRONT_SQL}) AS has_front
        FROM receipt_items i
        JOIN receipts r ON r.id = i.receipt_id
        JOIN products p ON p.id = i.product_id
        WHERE r.kind = 'receipt' AND r.status = 'done' AND i.total_price > 0 AND {day} >= ?
          AND i.category NOT IN ({", ".join("?" * len(NOT_PRODUCT_CATEGORIES))})
        ORDER BY {day} DESC, r.uploaded_at DESC, i.position
    """, (since, *NOT_PRODUCT_CATEGORIES)).fetchall()
    out, seen = [], set()
    for pid, name, zone, raw, rid, merchant, d, category, desc, has_front in rows:
        if pid in seen or is_motor_fuel(category, raw, desc, name):
            continue
        seen.add(pid)
        photos = conn.execute("SELECT COALESCE(kind, 'front'), info_status, id FROM product_photos WHERE product_id=?",
                              (pid,)).fetchall()
        kinds = sorted({k for k, _, _ in photos if k != "front" or has_front}, key=_kind_order)
        label = label_json(conn, pid)
        if (label and label["status"] == "reading") or any(
                st == "reading" and is_running(i) for _, st, i in photos):
            continue   # being read: whatever it finds decides
        if has_front:
            facts = missing_facts(conn, pid, label and label["ingredients"], label and label["expiration_text"])
        else:
            facts = ["net_weight"] + (list(GROCERY_FACTS) if is_grocery(zone) else [])
        if has_front and not facts:
            continue
        missing = ([] if has_front else ["front"]) + [k for k in ("nutrition", "net_weight") if k in facts]
        out.append({"product_id": pid, "name": name, "raw_text": raw or name, "zone": zone,
                    "receipt_id": rid, "merchant": merchant, "day": d, "photo_kinds": kinds,
                    "has_picture": bool(has_front),
                    "missing_facts": [{"key": k, "title": FACTS[k]} for k in FACTS if k in facts],
                    "label_error": label["error"] if label and label["status"] == "error" else None,
                    "missing": sorted(missing, key=_kind_order)})
    return out


def _kind_order(kind: str) -> int:
    return KINDS.index(kind) if kind in KINDS else len(KINDS)


def read_unread(db_path: str) -> int:
    """Read the package info of every photo never read (e.g. from before photos
    were read), except pictures from Amazon. Doesn't match them. Returns how
    many were queued."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        with _pair_lock:
            ids = [r[0] for r in conn.execute(
                # Pictures from Amazon and AliExpress orders are read only when asked, from the product's page
                "SELECT id FROM product_photos WHERE info_status IS NULL AND COALESCE(match_source, '') NOT IN ('amazon', 'aliexpress') "
                "AND together IS NULL "
                "ORDER BY id") if not is_running(r[0])]
            if not ids:
                return 0
            _queue(conn, ids, match=False)
        _run_in_background(db_path, ids, match=False)
        return len(ids)
    finally:
        conn.close()


def clean_info(data: dict) -> tuple[dict, str | None]:
    """Validate edited info fields (a subset of INFO_FIELDS). Returns (fields, error)."""
    out = {}
    for k, v in data.items():
        if k not in INFO_FIELDS:
            return {}, f"Unknown field {k!r}"
        if k == "count":
            if v in (None, ""):
                v = None
            else:
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    return {}, "count must be a whole number"
                if f != int(f) or f <= 0:
                    return {}, "count must be a whole number more than zero"
                v = int(f)
        elif k in ("quantity", "price"):
            if v in (None, ""):
                v = None
            else:
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    return {}, f"{k} must be a number"
                if v <= 0:
                    return {}, f"{k} must be more than zero"
        elif k == "unit":
            v = v or None
            if v is not None and v not in receipts.PACKAGE_UNITS:
                return {}, f'unit must be one of: {", ".join(receipts.PACKAGE_UNITS)}'
        elif k == "storage":
            v = v or None
            if v is not None and v not in STORAGE:
                return {}, f'storage must be one of: {", ".join(STORAGE)}'
        else:
            v = (str(v).strip() if v is not None else "") or None
            if k == "upc" and v is not None and not v.isdigit():
                return {}, "upc must be digits only"
        out[k] = v
    return out, None


def on_receipt_scanned(db_path: str, receipt_id: int) -> None:
    """A receipt finished scanning: pair every waiting photo with it and match
    them. A re-read of an older receipt (uploaded over RECEIPT_WINDOW ago)
    isn't the trip the waiting photos came from, so it leaves them waiting."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        with _pair_lock:
            row = conn.execute("SELECT uploaded_at FROM receipts WHERE id=?", (receipt_id,)).fetchone()
            if row is None or (datetime.datetime.now()
                               - datetime.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")) > RECEIPT_WINDOW:
                return
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM product_photos WHERE status='waiting' ORDER BY id") if not is_running(r[0])]
            if not ids:
                return
            conn.executemany("UPDATE product_photos SET receipt_id=? WHERE id=?", [(receipt_id, i) for i in ids])
            _queue(conn, ids)
        _run_in_background(db_path, ids)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Reading all of a product's photos together

# The facts looked for on a package that can be missing, with their names as
# shown. Nutrition Facts, ingredients and an expiration date are only looked
# for on groceries (zone Grocery, or not sorted into a zone yet).
FACTS = {"net_weight": "Net weight", "nutrition": "Nutrition Facts",
         "ingredients": "Ingredients", "expiration": "Expiration date"}
GROCERY_FACTS = ("nutrition", "ingredients", "expiration")
# Seconds to wait after a photo of a set arrives before reading the set, so
# the photos taken together are read together
LABEL_DELAY = 20
# The most photos sent in one model call (the newest)
LABEL_MAX_PHOTOS = 8
# Image tokens all the photos of one call may use together. Ollama on tank2
# runs with an 8192-token context, and the prompt and answer need ~2500 of it;
# the vision model spends about one token per 32x32 pixels, so a 1600 px
# photo alone is ~1900 tokens. More photos are each sent smaller.
LABEL_IMAGE_TOKENS = 5500


def label_max_dimension(n: int) -> int:
    """The longest side each of `n` photos read together is shrunk to (for a
    4:3 photo), keeping them within LABEL_IMAGE_TOKENS."""
    side = 32 * (LABEL_IMAGE_TOKENS / (0.75 * max(n, 1))) ** 0.5
    return int(min(receipts.MODEL_MAX_DIMENSION, side))

_LABEL_PROMPT = f"""These {{n}} photos are all of the same grocery or household product, taken at home from different sides of its package (the front, the back, the Nutrition Facts panel, the ingredients, where the size or the expiration date is printed...). Read what's printed on them, using whichever photo shows each thing best, for a household product list. If something is printed on none of the photos, or can't be read, use null for it: never guess.

- name: the product as a person would name it on a shopping list: brand, product, and flavor or variety, without the size (e.g. "Red Baron Classic Crust Supreme Pizza", "Great Value 2% Milk").
- brand: the brand alone (e.g. "Red Baron"), or null.
- size_text: every size printed, exactly as printed: net weight or volume and any count (e.g. "130 PIZZA ROLLS NET WT 4.06 LB (1.84kg)", "12 FL OZ"), or null.
- quantity and unit: the net weight or volume of one package. Units are {", ".join(receipts.PACKAGE_UNITS)}: a weight in oz (use lb only if it's printed only in pounds; convert grams and kilograms to oz: 1 kg = 35.27 oz), fluid ounces as oz. Only if no weight or volume is printed, use the count with unit "ea". Null for both if no size is visible.
- count: how many pieces or items are in the package, as printed (e.g. "130 CT", "24 rolls"), even when a net weight is printed too; null if no count is printed.
- storage: "frozen" if it says "keep frozen" or it's clearly a frozen food; "refrigerated" if it says "keep refrigerated" or it's clearly a fresh chilled food; "shelf" if it's kept at room temperature (including ones that only say "refrigerate after opening"). Null if you can't tell.
- storage_text: any storage instruction exactly as printed (e.g. "KEEP FROZEN"), or null.
- upc: the barcode number, digits only, if its digits are readable; otherwise null.
- other_text: other details printed prominently, e.g. "Family Size", "Organic", "Gluten free"; or null.
- variable_weight: true if the package has a scale label printed by the store for this one package, with its own weight and price (e.g. "NET WT 1.43 LB  PRICE/LB $5.12  TOTAL $7.32"), as on deli salads, meat or cheese packed at the store; false otherwise, including a weight printed by the maker as part of the package. When true, quantity and unit are that label's weight.
- ingredients: the ingredients list exactly as printed, after "INGREDIENTS:", including any "CONTAINS:" allergen statement; null if no photo shows it.
- expiration_text: the expiration, best-by, use-by or sell-by date exactly as printed or stamped, with its words (e.g. "BEST BY 03 14 2027", "USE BY JAN 05 27", "EXP 2027/03/14"); null if no photo shows one. Lot numbers and times printed next to it aren't part of it.
- expiration_date: that date as YYYY-MM-DD (two-digit years are 20xx; a date with only a month and year is the last day of that month); null if there isn't one or it's ambiguous.
- Nutrition Facts, from the Nutrition Facts panel if a photo shows one; all null if none does (amounts_column "serving").
  - serving_size_text: the serving size exactly as printed (e.g. "2/3 cup (55g)", "1/2 Pizza (152g)"). serving_size_g: its weight in grams if printed, or its volume in mL if only that is printed. servings_per_container: the number of servings as printed ("about 8" is 8).
  {_WHOLE_UNIT_RULES.replace(chr(10), chr(10) + "  ")}
  - calories: calories, from the column amounts_column names.
  - The rest are amounts from that column in the unit their name ends with: grams (_g), milligrams (_mg) or micrograms (_mcg). Use the amount printed, not the % Daily Value; "less than 1g" is 0.5, "0g" is 0. If only a % Daily Value is printed for a vitamin or mineral, use null.
- notes: one short sentence on anything uncertain (e.g. the Nutrition Facts panel is cut off, the date is smudged), otherwise null.
"""

_LABEL_FIELDS = ["name", "brand", "size_text", "quantity", "unit", "count", "storage", "storage_text", "upc",
                 "other_text", "ingredients", "expiration_text", "expiration_date"]
_LABEL_PROPERTIES = {
    **{k: _INFO_PROPERTIES[k] for k in _LABEL_FIELDS if k in _INFO_PROPERTIES},
    "name": {"type": ["string", "null"], "maxLength": 120},
    "ingredients": {"type": ["string", "null"], "maxLength": 2000},
    "expiration_text": {"type": ["string", "null"], "maxLength": 100},
    "expiration_date": {"type": ["string", "null"], "pattern": r"^\d{4}-\d{2}-\d{2}$"},
    "variable_weight": {"type": "boolean"},
    **{k: v for k, v in _NUTRITION_PROPERTIES.items() if k != "notes"},
    "notes": {"type": ["string", "null"], "maxLength": 300},
}

_label_timers: dict[int, threading.Timer] = {}
_label_lock = threading.Lock()
# Products whose photos are waiting to be read together, or being read
_label_pending: set[int] = set()
# ...and those photos, by product
_label_photos: dict[int, list[int]] = {}


def label_is_running(product_id: int) -> bool:
    with _label_lock:
        return product_id in _label_pending


def _label_photo_ids(conn: sqlite3.Connection, product_id: int) -> list[int]:
    """The photos read together for a product: its newest LABEL_MAX_PHOTOS,
    leaving out pictures from Amazon and AliExpress orders (stock photos)."""
    rows = conn.execute("SELECT id FROM product_photos WHERE product_id=? AND COALESCE(match_source, '') NOT IN ('amazon', 'aliexpress') "
                        "ORDER BY id DESC LIMIT ?", (product_id, LABEL_MAX_PHOTOS)).fetchall()
    return sorted(r[0] for r in rows)


def schedule_label_read(db_path: str, product_id: int, delay: float = LABEL_DELAY) -> None:
    """Read all of a product's photos together, `delay` seconds from now
    (restarting the wait if one is already scheduled), so a set's photos
    arriving one after another are read in one call. Marks the product's
    label and photos as being read meanwhile."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        ids = _label_photo_ids(conn, product_id)
        if not ids:
            raise PhotoError("This product has no photos to read")
        conn.execute("INSERT INTO product_labels (product_id, status, started_at) VALUES (?, 'reading', ?) "
                     "ON CONFLICT(product_id) DO UPDATE SET status='reading', error=NULL, started_at=excluded.started_at",
                     (product_id, _now()))
        conn.executemany("UPDATE product_photos SET info_status='reading', info_error=NULL WHERE id=? AND together=1",
                         [(i,) for i in ids])
        conn.commit()
    finally:
        conn.close()
    with _label_lock:
        old = _label_timers.pop(product_id, None)
        if old:
            old.cancel()
        _label_pending.add(product_id)
        _label_photos[product_id] = ids
        t = threading.Timer(delay, _label_bg, args=(db_path, product_id))
        t.daemon = True
        _label_timers[product_id] = t
        t.start()


def _label_bg(db_path: str, product_id: int) -> None:
    with _label_lock:
        _label_timers.pop(product_id, None)
    try:
        with _match_lock:   # one model call at a time
            read_label(db_path, product_id)
    except Exception as e:
        # Also recorded on product_labels and shown on the product's page
        print(f"Reading product {product_id}'s photos failed: {e}", flush=True)
    finally:
        with _label_lock:
            if product_id not in _label_timers:   # not scheduled again meanwhile
                _label_pending.discard(product_id)
                _label_photos.pop(product_id, None)


def read_label(db_path: str, product_id: int) -> dict:
    """Send every photo of the product to the model in one call and copy what
    it found to the product: name, size, count and storage (apply_info), the
    Nutrition Facts (unless they were corrected by hand), and the ingredients
    and expiration date (product_labels). Records the facts it couldn't find
    anywhere (missing_json). Returns the reading."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        ids = _label_photo_ids(conn, product_id)
        try:
            if not ids:
                raise PhotoError("This product has no photos to read")
            images = []
            dim = label_max_dimension(len(ids))
            for pid_ in ids:
                path = conn.execute("SELECT image_path FROM product_photos WHERE id=?", (pid_,)).fetchone()[0]
                with open(path, "rb") as f:
                    images.append(receipts._shrink_for_model(f.read(), dim))
            data = _call_model(images, _LABEL_PROMPT.replace("{n}", str(len(images))), dict(_LABEL_PROPERTIES))
            info = {k: data.get(k) for k in _LABEL_FIELDS}
            size = parse_size(info.get("size_text"))
            if size:
                info["quantity"], info["unit"] = size
            if info.get("count") is None:
                info["count"] = parse_count(info.get("size_text"))
            if info.get("unit") not in receipts.PACKAGE_UNITS:
                info["quantity"] = info["unit"] = None
            for k in ("ingredients", "expiration_text", "expiration_date"):
                info[k] = (info.get(k) or "").strip() or None
            if info["expiration_date"]:
                try:
                    datetime.date.fromisoformat(info["expiration_date"])
                except ValueError:
                    info["expiration_date"] = None
            facts = whole_unit(data)

            apply_info(conn, product_id, info)
            if data.get("variable_weight") is True:
                # Weighed and priced by the store; never overrides a choice made by hand
                conn.execute("UPDATE products SET label_type='variable' WHERE id=? AND label_type IS NULL",
                             (product_id,))
            edited = conn.execute("SELECT edited_at FROM product_nutrition WHERE product_id=?",
                                  (product_id,)).fetchone()
            has_panel = facts.get("calories") is not None
            if has_panel and not (edited and edited[0]):
                save_nutrition(conn, product_id, facts, photo_id=ids[-1], notes=data.get("notes"))
            # Keep an ingredients list or date read before if none is found this time
            old = conn.execute("SELECT ingredients, expiration_text, expiration_date FROM product_labels "
                               "WHERE product_id=?", (product_id,)).fetchone() or (None, None, None)
            ingredients = info["ingredients"] or old[0]
            exp_text, exp_date = ((info["expiration_text"], info["expiration_date"]) if info["expiration_text"]
                                  else (old[1], old[2]))
            missing = missing_facts(conn, product_id, ingredients, exp_text)
            full = {**info, "nutrition": facts if has_panel else None}
            now = _now()
            conn.execute(
                "UPDATE product_labels SET status='done', error=NULL, read_at=?, photo_ids=?, info_json=?, "
                "missing_json=?, notes=?, ingredients=?, expiration_text=?, expiration_date=? WHERE product_id=?",
                (now, json.dumps(ids), json.dumps(full), json.dumps(missing), data.get("notes"),
                 ingredients, exp_text, exp_date, product_id))
            conn.executemany(
                "UPDATE product_photos SET info_status='done', info_error=NULL, info_json=?, model_notes=?, "
                "processed_at=?, info_used_at=? WHERE id=? AND together=1",
                [(json.dumps({k: info.get(k) for k in INFO_FIELDS}), data.get("notes"), now, now, i) for i in ids])
            return full
        except Exception as e:
            msg = str(e) if isinstance(e, PhotoError) else f"{type(e).__name__}: {e}"
            conn.execute("UPDATE product_labels SET status='error', error=?, read_at=? WHERE product_id=?",
                         (msg, _now(), product_id))
            conn.executemany("UPDATE product_photos SET info_status='error', info_error=? WHERE id=? AND together=1",
                             [(msg, i) for i in ids])
            raise
        finally:
            conn.commit()
    finally:
        conn.close()


def is_grocery(zone: str | None) -> bool:
    return zone in (None, "Grocery")


def missing_facts(conn: sqlite3.Connection, product_id: int, ingredients=None, expiration_text=None) -> list[str]:
    """The FACTS a product still has nothing for, from any source (a reading,
    or entered by hand)."""
    p = conn.execute("SELECT quantity, count, zone FROM products WHERE id=?", (product_id,)).fetchone()
    if p is None:
        return []
    out = []
    if p[0] is None and p[1] is None:
        out.append("net_weight")
    if is_grocery(p[2]):
        if not conn.execute("SELECT 1 FROM product_nutrition WHERE product_id=?", (product_id,)).fetchone():
            out.append("nutrition")
        if not ingredients:
            out.append("ingredients")
        if not expiration_text:
            out.append("expiration")
    return out


def label_json(conn: sqlite3.Connection, product_id: int) -> dict | None:
    """How reading the product's photos together went, and what it found
    that has no other home (ingredients, expiration date), with the facts not
    found (missing, as {key, title}); None if they were never read together."""
    cur = conn.execute("SELECT * FROM product_labels WHERE product_id=?", (product_id,))
    row = cur.fetchone()
    if row is None:
        return None
    r = dict(zip([c[0] for c in cur.description], tuple(row)))
    if r["status"] == "reading" and not label_is_running(product_id):
        r["status"], r["error"] = "error", "Reading was interrupted (the server restarted); read them again"
    try:
        r["info"] = json.loads(r.pop("info_json")) if r.get("info_json") else None
        r["photo_ids"] = json.loads(r["photo_ids"]) if r.get("photo_ids") else []
        keys = json.loads(r.pop("missing_json")) if r.get("missing_json") else []
    except ValueError as e:
        r["status"], r["error"], r["info"], keys = "error", f"Stored reading is not valid JSON: {e}", None, []
    # Facts filled in since (e.g. by hand) aren't missing any more
    still = set(missing_facts(conn, product_id, r["ingredients"], r["expiration_text"]))
    r["missing"] = [{"key": k, "title": FACTS[k]} for k in keys if k in still and k in FACTS]
    return r
