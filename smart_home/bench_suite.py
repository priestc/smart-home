"""The benchmark suite of smart-home's vision model reads, for the service
delegator's benchmarks (its /bench page), so a model can be compared with the
one in use on the household's own receipts and labels.

Cases are the most recent scanned receipts and Nutrition Facts photos, sent
with the same prompt, JSON schema and image size the app uses; the expected
answer is what's stored for them (which came from the model in use and any
corrections by hand, so it can itself be wrong). Only the first reading of a
receipt is benchmarked: the catalog-assisted second reading depends on it.

    smart-home bench-suite                 # define/update the suite
    service-delegator bench run smart-home-vision qwen3.5:9b qwen3-vl:8b-instruct
"""
from __future__ import annotations

import base64
import json
import sqlite3

import httpx

from smart_home import delegated, product_photos, receipts

SUITE = "smart-home-vision"

CHECKS = {
    "receipt": [
        {"name": "Merchant", "type": "text", "path": "merchant", "min": 0.6},
        {"name": "Date", "type": "exact", "path": "purchase_date"},
        {"name": "Total", "type": "number", "path": "total", "tol": 0.005},
        {"name": "Item count", "type": "count", "path": "items"},
        {"name": "Line prices", "type": "multiset", "path": "items[].total_price", "tol": 0.005},
        # Needs no stored answer: the reading is consistent with itself
        {"name": "Adds up", "type": "sum", "items": "items[].total_price", "plus": ["tax"], "equals": "total",
         "tol": 0.02},
    ],
    "nutrition": [
        {"name": "Calories", "type": "number", "path": "calories", "tol": 0.5},
        {"name": "Panel fields", "type": "fields", "tol": 0.01,
         "paths": [k for k in product_photos.NUTRITION_KEYS if k != "serving_size_text"]},
    ],
}


def build(conn: sqlite3.Connection, n_receipts: int = 20, n_nutrition: int = 8) -> dict:
    cases = []
    for rid, merchant, day, total, tax, path in conn.execute(
            "SELECT id, merchant, purchase_date, total, tax, image_path FROM receipts WHERE kind='receipt' "
            "AND status='done' AND image_path != '' ORDER BY id DESC LIMIT ?", (n_receipts,)).fetchall():
        items = [{"total_price": p} for (p,) in conn.execute(
            "SELECT total_price FROM receipt_items WHERE receipt_id=? ORDER BY position", (rid,))]
        with open(path, "rb") as f:
            image = receipts._shrink_for_model(f.read())
        cases.append({
            "key": f"receipt:{rid}", "group": "receipt", "label": f"{merchant or 'Receipt'} {day or ''} (#{rid})",
            "prompt": receipts._PROMPT, "json_schema": receipts._SCHEMA,
            "images": [base64.standard_b64encode(image).decode()],
            "expected": {"merchant": merchant, "purchase_date": day, "total": total, "tax": tax, "items": items},
        })
    props = dict(product_photos._NUTRITION_PROPERTIES)
    schema = {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
    for photo_id, path, name, *facts in conn.execute(
            "SELECT ph.id, ph.image_path, p.name, " + ", ".join(f"n.{k}" for k in product_photos.NUTRITION_KEYS) + " "
            "FROM product_photos ph JOIN product_nutrition n ON n.product_id = ph.product_id "
            "JOIN products p ON p.id = ph.product_id WHERE ph.kind='nutrition' AND n.calories IS NOT NULL "
            "ORDER BY ph.id DESC LIMIT ?", (n_nutrition,)).fetchall():
        with open(path, "rb") as f:
            image = receipts._shrink_for_model(f.read())
        cases.append({
            "key": f"nutrition:{photo_id}", "group": "nutrition", "label": f"{name} (photo #{photo_id})",
            "prompt": product_photos._NUTRITION_PROMPT, "json_schema": schema,
            "images": [base64.standard_b64encode(image).decode()],
            "expected": dict(zip(product_photos.NUTRITION_KEYS, facts)),
        })
    return {"description": "smart-home's receipt and Nutrition Facts reads, against what's stored for them",
            "task": receipts.AI_TASK, "source": "smart-home", "checks": CHECKS, "cases": cases}


def upload(db_path: str, n_receipts: int = 20, n_nutrition: int = 8) -> dict:
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        suite = build(conn, n_receipts, n_nutrition)
    finally:
        conn.close()
    try:
        resp = httpx.put(f"{delegated.SERVICE_DELEGATOR_URL}/api/bench/suites/{SUITE}", json=suite, timeout=120)
    except httpx.HTTPError as e:
        raise RuntimeError(f"Could not reach the service delegator at {delegated.SERVICE_DELEGATOR_URL}: {e}")
    try:
        body = resp.json()
    except json.JSONDecodeError:
        raise RuntimeError(f"Service delegator returned HTTP {resp.status_code}: {resp.text[:300]}")
    if resp.status_code != 200:
        raise RuntimeError(body.get("error") or f"Service delegator returned HTTP {resp.status_code}")
    return {**body, "cases": len(suite["cases"])}
