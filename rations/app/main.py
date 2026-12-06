"""Ration Pack – Home Assistant add-on.

Stock register for the family emergency ration pack:
  * stock list with quantities, best before / use by dates
  * rotation date (use in house and replace) and worst-case use-by
  * consume / remove stock, add stock from photos (Claude vision + barcode)
  * WhatsApp reminders through Home Assistant's WhatsApp integration (whatsapp.send_message)
    and/or any Home Assistant notify service
  * pushes sensor.ration_pack_* entities into Home Assistant for dashboards
"""
from __future__ import annotations

import base64
import calendar
import datetime as dt
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

import requests
from flask import Flask, jsonify, request, send_from_directory

# ---------------------------------------------------------------- paths/config
APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STOCK_FILE = DATA_DIR / "stock.json"
HISTORY_FILE = DATA_DIR / "history.json"
STATE_FILE = DATA_DIR / "state.json"
OPTIONS_FILE = DATA_DIR / "options.json"
SEED_FILE = APP_DIR / "seed.json"

SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_API = os.environ.get("HA_API", "http://supervisor/core/api")

logging.basicConfig(level=logging.INFO, format="[rations] %(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("rations")
LOCK = threading.RLock()

DEFAULT_OPTIONS = {
    "anthropic_api_key": "",
    "vision_model": "claude-sonnet-5-5",
    "whatsapp_targets": [],
    "whatsapp_account": "",
    "ha_notify_service": "",
    "reminder_time": "08:00",
    "reminder_frequency": "weekly",
    "reminder_weekday": "mon",
    "warn_days_ahead": 30,
}


def options() -> dict:
    opts = dict(DEFAULT_OPTIONS)
    try:
        opts.update(json.loads(OPTIONS_FILE.read_text()))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return opts


# ---------------------------------------------------------------- shelf rules
# lead = months before best before to move into the kitchen and replace
# ext  = conservative months past best before for emergency use only
SHELF_RULES = {
    "low_acid_tin": {"label": "Low-acid tin (meat, fish, veg, beans, pasta, soup)", "lead": 3, "ext": 24},
    "high_acid_tin": {"label": "High-acid tin/jar (fruit, tomato, pickles)", "lead": 3, "ext": 12},
    "dry_rice_pasta": {"label": "Dry rice / pasta", "lead": 3, "ext": 12},
    "dried_fruit_spread": {"label": "Dried fruit / spread", "lead": 1, "ext": 6},
    "dry_snack_meal": {"label": "Dried snack meal (pot noodle etc.)", "lead": 1, "ext": 6},
    "drink_powder": {"label": "Dry drink powder", "lead": 1, "ext": 6},
    "biscuits_bars": {"label": "Biscuits / dry cereal bars", "lead": 1, "ext": 3},
    "microwave_pouch": {"label": "Microwave rice / pouch", "lead": 1, "ext": 3},
    "soft_bakes": {"label": "Soft-baked bars", "lead": 1, "ext": 1},
    "uht_milk": {"label": "UHT milk", "lead": 1, "ext": 1},
    "bottled_water": {"label": "Bottled water", "lead": 3, "ext": 12},
    "stored_tap_water": {"label": "Self-stored tap water", "lead": 0, "ext": 6},
    "use_by": {"label": "Use-by dated (no extension – safety date)", "lead": 0, "ext": 0},
    "other": {"label": "Other", "lead": 1, "ext": 3},
}

CATEGORIES = [
    "Tinned Fruit & Veg", "Biscuits & Crackers", "Breakfast & Cereal Bars", "Water & Drinks",
    "Ready Meals & Tinned Mains", "Tinned Proteins & Beans", "Soups & Tinned Veg",
    "Condiments & Pickles", "Dried Fruit & Spreads", "Rice, Pasta & Noodles", "Other",
]


# ---------------------------------------------------------------- date helpers
def today() -> dt.date:
    return dt.date.today()


def parse_date(v) -> dt.date | None:
    if not v:
        return None
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def add_months(d: dt.date, months: int) -> dt.date:
    """Excel EDATE behaviour: same day number, clamped to month end."""
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def enrich(item: dict, warn_days: int) -> dict:
    """Add computed rotation fields to a stock line."""
    out = dict(item)
    bbe = parse_date(item.get("bbe"))
    lead = int(item.get("lead_months", 1) or 0)
    ext = int(item.get("ext_months", 3) or 0)
    if item.get("date_type") == "use by":
        ext = 0  # never extend a use-by date
    t = today()
    if not bbe:
        out.update(rotate_by=None, worst_case=None, days_to_rotate=None, status="CHECK", status_text="Best before not recorded")
        return out
    rotate = add_months(bbe, -lead)
    worst = add_months(bbe, ext)
    days = (rotate - t).days
    if t > worst:
        status, text = "DISCARD", "Past worst-case date – discard"
    elif t > bbe:
        status, text = "USE_NOW", "Past best before – use now"
    elif t >= rotate:
        status, text = "ROTATE", "Rotate now – use in house and replace"
    elif days <= warn_days:
        status, text = "SOON", f"Rotate within {days} days"
    else:
        status, text = "OK", "OK"
    out.update(rotate_by=rotate.isoformat(), worst_case=worst.isoformat(), days_to_rotate=days,
               status=status, status_text=text, lead_months=lead, ext_months=ext)
    return out


STATUS_ORDER = {"DISCARD": 0, "USE_NOW": 1, "ROTATE": 2, "SOON": 3, "CHECK": 4, "OK": 5}


# ---------------------------------------------------------------- storage
def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str))
    tmp.replace(path)


def load_stock() -> list[dict]:
    with LOCK:
        if not STOCK_FILE.exists():
            seed = _read(SEED_FILE, [])
            for s in seed:
                s.setdefault("id", uuid.uuid4().hex[:10])
            _write(STOCK_FILE, seed)
            log.info("Seeded stock with %d lines", len(seed))
        return _read(STOCK_FILE, [])


def save_stock(stock: list[dict]) -> None:
    with LOCK:
        _write(STOCK_FILE, stock)
    threading.Thread(target=push_ha_sensors, daemon=True).start()


def log_event(action: str, item: dict, qty=None, note: str = "") -> None:
    with LOCK:
        hist = _read(HISTORY_FILE, [])
        hist.insert(0, {"ts": dt.datetime.now().isoformat(timespec="seconds"), "action": action,
                        "id": item.get("id"), "name": item.get("name"), "qty": qty, "note": note})
        _write(HISTORY_FILE, hist[:500])


def stock_view() -> list[dict]:
    warn = int(options().get("warn_days_ahead", 30))
    rows = [enrich(i, warn) for i in load_stock()]
    rows.sort(key=lambda r: (STATUS_ORDER[r["status"]], r["rotate_by"] or "9999", r["name"].lower()))
    return rows


def summary() -> dict:
    rows = stock_view()
    action = [r for r in rows if r["status"] in ("DISCARD", "USE_NOW", "ROTATE")]
    soon = [r for r in rows if r["status"] == "SOON"]
    check = [r for r in rows if r["status"] == "CHECK"]
    dated = [r for r in rows if r["rotate_by"]]
    nxt = min(dated, key=lambda r: r["rotate_by"]) if dated else None
    water = 0.0
    for r in rows:
        if r.get("category") == "Water & Drinks" and r.get("litres_per_unit"):
            water += float(r["litres_per_unit"]) * float(r.get("qty") or 0)
    return {
        "lines": len(rows),
        "units": sum(int(r.get("qty") or 0) for r in rows),
        "action_count": len(action),
        "soon_count": len(soon),
        "check_count": len(check),
        "water_litres": round(water, 1),
        "next_rotation": nxt["rotate_by"] if nxt else None,
        "next_item": nxt["name"] if nxt else None,
        "action": [_brief(r) for r in action],
        "soon": [_brief(r) for r in soon],
        "check": [_brief(r) for r in check],
    }


def _brief(r: dict) -> dict:
    return {"name": r["name"], "qty": r.get("qty"), "rotate_by": r["rotate_by"],
            "bbe": r.get("bbe"), "status": r["status"], "status_text": r["status_text"]}


# ---------------------------------------------------------------- Home Assistant
def ha_post(path: str, payload: dict) -> bool:
    if not SUPERVISOR_TOKEN:
        return False
    try:
        r = requests.post(f"{HA_API}{path}", json=payload, timeout=10,
                          headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"})
        if r.status_code >= 300:
            log.warning("HA %s -> %s %s", path, r.status_code, r.text[:200])
        return r.status_code < 300
    except requests.RequestException as e:
        log.warning("HA call failed: %s", e)
        return False


def push_ha_sensors() -> None:
    if not SUPERVISOR_TOKEN:
        return
    s = summary()
    base = {"friendly_name_prefix": "Ration Pack"}
    state = "Action needed" if s["action_count"] else ("Due soon" if s["soon_count"] else "OK")
    ha_post("/states/sensor.ration_pack_status", {"state": state, "attributes": {
        "friendly_name": "Ration Pack status", "icon": "mdi:food-variant",
        "action": s["action"], "soon": s["soon"], "check": s["check"],
        "next_rotation": s["next_rotation"], "next_item": s["next_item"]}})
    ha_post("/states/sensor.ration_pack_rotate_now", {"state": s["action_count"], "attributes": {
        "friendly_name": "Ration Pack – rotate now", "icon": "mdi:refresh-circle", "unit_of_measurement": "items",
        "state_class": "measurement", "items": s["action"]}})
    ha_post("/states/sensor.ration_pack_due_soon", {"state": s["soon_count"], "attributes": {
        "friendly_name": "Ration Pack – due soon", "icon": "mdi:calendar-clock", "unit_of_measurement": "items",
        "state_class": "measurement", "items": s["soon"]}})
    ha_post("/states/sensor.ration_pack_next_rotation", {"state": s["next_rotation"] or "unknown", "attributes": {
        "friendly_name": "Ration Pack – next rotation", "icon": "mdi:calendar-refresh", "device_class": "date",
        "item": s["next_item"]}})
    ha_post("/states/sensor.ration_pack_units", {"state": s["units"], "attributes": {
        "friendly_name": "Ration Pack – units in stock", "icon": "mdi:package-variant", "unit_of_measurement": "units",
        "state_class": "measurement", "lines": s["lines"]}})
    ha_post("/states/sensor.ration_pack_water", {"state": s["water_litres"], "attributes": {
        "friendly_name": "Ration Pack – water", "icon": "mdi:water", "unit_of_measurement": "L",
        "device_class": "volume_storage", "state_class": "measurement"}})
    del base


# ---------------------------------------------------------------- notifications
def reminder_text(force_summary: bool = False) -> str | None:
    s = summary()
    if not (s["action"] or s["soon"]) and not force_summary:
        return None
    lines = ["*Ration pack reminder*"]
    if s["action"]:
        lines.append("\n*Rotate now (use in house & replace):*")
        lines += [f"• {i['name']} ×{i['qty']} – {i['status_text']}" for i in s["action"]]
    if s["soon"]:
        lines.append("\n*Due soon:*")
        lines += [f"• {i['name']} ×{i['qty']} – rotate by {_uk(i['rotate_by'])}" for i in s["soon"]]
    if not (s["action"] or s["soon"]):
        lines.append("All stock is in date. Next rotation: "
                     f"{s['next_item']} on {_uk(s['next_rotation'])}." if s["next_rotation"] else "All stock OK.")
    if s["check"]:
        lines.append(f"\n{len(s['check'])} item(s) still need a best before date recording.")
    return "\n".join(lines)


def _uk(iso: str | None) -> str:
    d = parse_date(iso)
    return d.strftime("%d %b %Y") if d else "?"


def wa_targets(o: dict) -> list[str]:
    t = o.get("whatsapp_targets") or []
    if isinstance(t, str):
        t = t.split(",")
    return [x.strip() for x in t if str(x).strip()]


def send_whatsapp(text: str) -> tuple[bool, str]:
    """Send via Home Assistant's WhatsApp integration (whatsapp.send_message),
    the same action the UPS alerts use, plus an optional HA notify service."""
    o = options()
    sent, msgs = False, []
    targets = wa_targets(o)
    if targets:
        data = {"target": targets, "message": text}
        if (o.get("whatsapp_account") or "").strip():
            data["account"] = o["whatsapp_account"].strip()
        ok = ha_post("/services/whatsapp/send_message", data)
        msgs.append(f"WhatsApp via Home Assistant to {', '.join(targets)}: "
                    f"{'sent' if ok else 'failed – check the WhatsApp integration and add-on log'}")
        sent |= ok
    svc = (o.get("ha_notify_service") or "").strip().replace("notify.", "")
    if svc:
        ok = ha_post(f"/services/notify/{svc}", {"title": "Ration pack", "message": text.replace("*", "")})
        msgs.append(f"HA notify.{svc}: {'sent' if ok else 'failed'}")
        sent |= ok
    if not SUPERVISOR_TOKEN:
        msgs.append("Not running inside Home Assistant – no messages can be sent.")
    elif not msgs:
        msgs.append("No reminder recipients set – add WhatsApp numbers in the add-on Configuration tab.")
    return sent, "; ".join(msgs)


def scheduler() -> None:
    days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    while True:
        try:
            o = options()
            now = dt.datetime.now()
            st = _read(STATE_FILE, {})
            if now.minute % 5 == 0 and now.second < 30:
                push_ha_sensors()
            freq = o.get("reminder_frequency", "weekly")
            due_time = now.strftime("%H:%M") == o.get("reminder_time", "08:00")
            day_ok = freq == "daily" or (freq == "weekly" and days[now.weekday()] == o.get("reminder_weekday", "mon"))
            if freq != "off" and due_time and day_ok and st.get("last_reminder") != now.date().isoformat():
                text = reminder_text(force_summary=(freq == "weekly"))
                if text:
                    ok, msg = send_whatsapp(text)
                    log.info("Scheduled reminder: %s", msg)
                st["last_reminder"] = now.date().isoformat()
                _write(STATE_FILE, st)
        except Exception as e:  # keep the loop alive
            log.exception("scheduler error: %s", e)
        time.sleep(30)


# ---------------------------------------------------------------- recognition
VISION_PROMPT = """You are cataloguing items for a UK family emergency food store.
The photos show ONE grocery product: typically the front/label (with barcode) and the printed date
(often dot-matrix on a can end, lid or carton – it may be rotated or upside down).

Return ONLY a JSON object, no prose, with these keys:
{
 "name": "product name as a shopper would search for it, brand first, e.g. \\"Heinz Beanz & Pork Sausages\\"",
 "pack_size": "e.g. 415g tin, 1L carton, 4 x 145g",
 "barcode": "EAN/UPC digits printed under the barcode if legible, else \\"\\"",
 "date_text": "the date exactly as printed, e.g. BBE SEP 2028",
 "date_iso": "YYYY-MM-DD; for month-only dates use the LAST day of that month; \\"\\" if not visible",
 "date_type": "best before" or "use by",
 "date_confidence": "high" | "medium" | "low",
 "category": one of %s,
 "shelf_rule": one of %s,
 "units_in_pack": integer number of individual items in the pack (1 for a single tin),
 "notes": "anything the user should double-check, e.g. partly obscured digits"
}
Dates on UK packs are day-month-year. Only report digits you can actually see."""


def call_claude(images: list[tuple[str, bytes]]) -> dict:
    o = options()
    key = (o.get("anthropic_api_key") or "").strip()
    if not key:
        raise RuntimeError("No Anthropic API key set in the add-on Configuration tab – enter the details manually, "
                           "or add a key to enable photo recognition.")
    content = []
    for mime, data in images[:4]:
        content.append({"type": "image", "source": {"type": "base64", "media_type": mime,
                                                     "data": base64.b64encode(data).decode()}})
    content.append({"type": "text", "text": VISION_PROMPT % (json.dumps(CATEGORIES), json.dumps(list(SHELF_RULES)))})
    r = requests.post(os.environ.get("ANTHROPIC_URL", "https://api.anthropic.com/v1/messages"), timeout=90, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": o.get("vision_model") or "claude-sonnet-5-5", "max_tokens": 800,
              "messages": [{"role": "user", "content": content}]})
    if r.status_code >= 300:
        raise RuntimeError(f"Vision API error {r.status_code}: {r.text[:300]}")
    text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError("Could not read a result from the photos – try a clearer shot of the date.")
    return json.loads(m.group(0))


def ean_ok(code: str) -> bool:
    if not code or not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return False
    digits = [int(c) for c in code]
    check = digits.pop()
    total = sum(d * (3 if (len(digits) - i) % 2 == 1 else 1) for i, d in enumerate(digits))
    return (10 - total % 10) % 10 == check


def lookup_barcode(code: str) -> dict:
    """Match against existing stock first (most reliable for restocking), then Open Food Facts."""
    code = re.sub(r"\D", "", code or "")
    if not code:
        return {}
    for i in load_stock():
        if re.sub(r"\D", "", i.get("barcode") or "") == code:
            return {"source": "stock", "match_id": i["id"], "name": i["name"], "pack_size": i.get("pack_size", ""),
                    "category": i.get("category"), "shelf_rule": i.get("shelf_rule"),
                    "units_in_pack": i.get("units_in_pack", 1)}
    try:
        r = requests.get(f"https://world.openfoodfacts.org/api/v2/product/{code}.json",
                         params={"fields": "product_name,brands,quantity"}, timeout=8,
                         headers={"User-Agent": "HA-RationPack/1.0"})
        p = r.json().get("product") if r.ok else None
        if p and p.get("product_name"):
            brand = (p.get("brands") or "").split(",")[0].strip()
            name = p["product_name"]
            if brand and brand.lower() not in name.lower():
                name = f"{brand} {name}"
            return {"source": "openfoodfacts", "name": name, "pack_size": p.get("quantity", "")}
    except (requests.RequestException, ValueError):
        pass
    return {}


# ---------------------------------------------------------------- web app
app = Flask(__name__, static_folder=str(APP_DIR / "static"), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/meta")
def meta():
    o = options()
    return jsonify({"categories": CATEGORIES, "shelf_rules": SHELF_RULES, "today": today().isoformat(),
                    "warn_days": int(o.get("warn_days_ahead", 30)),
                    "vision": bool((o.get("anthropic_api_key") or "").strip()),
                    "whatsapp": ", ".join(wa_targets(o)),
                    "ha_notify": o.get("ha_notify_service") or ""})


@app.get("/api/stock")
def api_stock():
    return jsonify(stock_view())


@app.get("/api/summary")
def api_summary():
    return jsonify(summary())


@app.get("/api/history")
def api_history():
    return jsonify(_read(HISTORY_FILE, [])[:100])


EDITABLE = ["name", "barcode", "category", "pack_size", "qty", "units_in_pack", "bbe", "bbe_text", "date_type",
            "shelf_rule", "lead_months", "ext_months", "notes", "litres_per_unit", "location"]


def _clean(data: dict, base: dict | None = None) -> dict:
    item = dict(base or {})
    for k in EDITABLE:
        if k in data:
            item[k] = data[k]
    item["name"] = (item.get("name") or "").strip() or "Unnamed item"
    item["qty"] = max(0, int(float(item.get("qty") or 0)))
    rule = item.get("shelf_rule") or "other"
    if item.get("date_type") == "use by":
        rule = "use_by"
    item["shelf_rule"] = rule if rule in SHELF_RULES else "other"
    if "lead_months" not in data and base is None:
        item["lead_months"] = SHELF_RULES[item["shelf_rule"]]["lead"]
    if "ext_months" not in data and base is None:
        item["ext_months"] = SHELF_RULES[item["shelf_rule"]]["ext"]
    if parse_date(item.get("bbe")) is None:
        item["bbe"] = None
    item["barcode"] = re.sub(r"[^\d]", "", item.get("barcode") or "")
    return item


@app.post("/api/stock")
def api_add():
    data = request.get_json(force=True)
    stock = load_stock()
    # Same product with the same date → just add to that line
    bc, bbe = re.sub(r"\D", "", data.get("barcode") or ""), data.get("bbe")
    for i in stock:
        same = (bc and re.sub(r"\D", "", i.get("barcode") or "") == bc) or \
               (i.get("name", "").strip().lower() == (data.get("name") or "").strip().lower())
        if same and i.get("bbe") == bbe and bbe:
            i["qty"] = int(i.get("qty") or 0) + max(0, int(float(data.get("qty") or 0)))
            save_stock(stock)
            log_event("add", i, data.get("qty"), "merged with existing line")
            return jsonify(i)
    item = _clean(data)
    item["id"] = uuid.uuid4().hex[:10]
    item["added"] = today().isoformat()
    stock.append(item)
    save_stock(stock)
    log_event("add", item, item["qty"])
    return jsonify(item), 201


@app.put("/api/stock/<iid>")
def api_edit(iid):
    data = request.get_json(force=True)
    stock = load_stock()
    for n, i in enumerate(stock):
        if i["id"] == iid:
            if data.get("shelf_rule") and data["shelf_rule"] != i.get("shelf_rule") and "lead_months" not in data:
                r = SHELF_RULES.get(data["shelf_rule"], SHELF_RULES["other"])
                data["lead_months"], data["ext_months"] = r["lead"], r["ext"]
            stock[n] = _clean(data, i)
            save_stock(stock)
            log_event("edit", stock[n])
            return jsonify(stock[n])
    return jsonify({"error": "not found"}), 404


@app.post("/api/stock/<iid>/consume")
def api_consume(iid):
    data = request.get_json(silent=True) or {}
    qty = max(1, int(data.get("qty") or 1))
    reason = data.get("reason") or "used"
    stock = load_stock()
    for n, i in enumerate(stock):
        if i["id"] == iid:
            i["qty"] = max(0, int(i.get("qty") or 0) - qty)
            log_event(reason, i, qty)
            if i["qty"] == 0 and not data.get("keep_line"):
                stock.pop(n)
            save_stock(stock)
            return jsonify({"ok": True, "remaining": i["qty"]})
    return jsonify({"error": "not found"}), 404


@app.delete("/api/stock/<iid>")
def api_delete(iid):
    stock = load_stock()
    keep = [i for i in stock if i["id"] != iid]
    if len(keep) == len(stock):
        return jsonify({"error": "not found"}), 404
    gone = next(i for i in stock if i["id"] == iid)
    save_stock(keep)
    log_event("removed", gone, gone.get("qty"))
    return jsonify({"ok": True})


@app.post("/api/recognise")
def api_recognise():
    files = request.files.getlist("photos")
    images = [(f.mimetype or "image/jpeg", f.read()) for f in files if f]
    client_code = re.sub(r"\D", "", request.form.get("barcode", ""))
    result, error = {}, None
    if images:
        try:
            result = call_claude(images)
        except Exception as e:
            error = str(e)
    code = client_code if ean_ok(client_code) else re.sub(r"\D", "", result.get("barcode") or "")
    if code and not ean_ok(code):
        result["notes"] = (result.get("notes", "") + f" Barcode {code} failed its check digit – please verify.").strip()
    result["barcode"] = code
    known = lookup_barcode(code) if code else {}
    if known:
        for k in ("name", "pack_size", "category", "shelf_rule", "units_in_pack"):
            if known.get(k) and (known["source"] == "stock" or not result.get(k)):
                result[k] = known[k]
        result["matched"] = known["source"]
        result["match_id"] = known.get("match_id")
    if result.get("date_type") == "use by":
        result["shelf_rule"] = "use_by"
    rule = SHELF_RULES.get(result.get("shelf_rule") or "other", SHELF_RULES["other"])
    result.setdefault("lead_months", rule["lead"])
    result.setdefault("ext_months", rule["ext"])
    if error and not result.get("name"):
        return jsonify({"error": error, **result}), 200 if code else 422
    if error:
        result["warning"] = error
    return jsonify(result)


@app.get("/api/lookup/<code>")
def api_lookup(code):
    return jsonify(lookup_barcode(code))


@app.get("/api/shopping")
def api_shopping():
    rows = [r for r in stock_view() if r["status"] in ("DISCARD", "USE_NOW", "ROTATE", "SOON")]
    return jsonify([{"name": r["name"], "pack_size": r.get("pack_size", ""), "barcode": r.get("barcode", ""),
                     "qty": r.get("qty"), "rotate_by": r["rotate_by"], "status": r["status"]} for r in rows])


@app.post("/api/notify/test")
def api_notify_test():
    text = reminder_text(force_summary=True) or "Ration pack: test message"
    ok, msg = send_whatsapp(text)
    return jsonify({"ok": ok, "message": msg, "preview": text})


@app.post("/api/ha/push")
def api_push():
    push_ha_sensors()
    return jsonify({"ok": bool(SUPERVISOR_TOKEN)})


if __name__ == "__main__":
    load_stock()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=push_ha_sensors, daemon=True).start()
    port = int(os.environ.get("PORT", 8099))
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=port, threads=6)
    except ImportError:  # local testing without waitress
        app.run(host="0.0.0.0", port=port, threaded=True)
